"""Shape-generic optimizations; no workload names or physics equations."""
from collections import defaultdict
from collections import Counter
import numpy as np
import heapq
from .indexing import compose_maps,AffineMap,ComposedMap
from ._schedule import Node,ProgramError
from .mmio_codegen import tile_statistics

ELEMENTWISE = frozenset(('add','add_any','sub','mul','div','neg','abs','sqrt',
    'acos','atan2','sin','cos','min','max','lt','le','gt','ge','eq','ne','select_n',
    'sign','convert_element_type','bitcast_convert','integer_pow','and','or','xor','not',
    'rsqrt','tanh','round_nearest_even','remainder','shift_right_arithmetic'))


def eliminate_common_subexpressions(plan):
    """Reuse identical pure expressions without reassociating arithmetic.

    Operand order, dtype, shape and semantic parameters must match exactly.
    Constants use their bits, distinguishing signed zero and NaN payloads.
    Loop bodies are optimized independently. Structurally identical loops may
    share all outputs only when both regions contain whitelisted pure CPU ops.
    """
    substitutions={};constants={};expressions={};removed=Counter();constant_count=0
    def root(vid):
        while vid in substitutions:vid=substitutions[vid]
        return vid
    def freeze(value):
        if isinstance(value,dict):return tuple((k,freeze(v)) for k,v in sorted(value.items()) if k!='source')
        if isinstance(value,(list,tuple)):return tuple(map(freeze,value))
        if isinstance(value,range):return ('range',value.start,value.stop,value.step)
        if isinstance(value,AffineMap):return ('affine',value.shape,value.steps,value.offset)
        if isinstance(value,ComposedMap):return ('compose',freeze(value.outer),freeze(value.inner))
        if isinstance(value,np.ndarray):return ('array',str(value.dtype),value.shape,value.tobytes())
        return value
    def pure_region_key(region):
        # Canonical SSA identities make independently outlined regions comparable.
        # Exclude backend operations, nested loops and unknown operations; their
        # execution/side-effect contracts are not assumed here.
        allowed=ELEMENTWISE|{'index','gather','concatenate','stack','reduce','reduce_sum'}
        # Use canonical SSA numbers, not recursively nested expression trees.
        # Repeated squaring would make hashing the latter exponential in depth.
        keys={v:i for i,v in enumerate(region.inputs)};records=[]
        def add_record(vid,record):
            keys[vid]=len(region.inputs)+len(records);records.append(record)
        def value_key(vid):
            if vid not in keys:
                v=region.values[vid]
                if v.data is None:return None
                add_record(vid,('constant',v.dtype,v.shape,np.asarray(v.data).tobytes()))
            return keys[vid]
        for node in region.nodes:
            if node.op not in allowed or node.params.get('regions') or len(node.outputs)!=1:return None
            arguments=tuple(value_key(i) for i in node.inputs)
            if any(k is None for k in arguments):return None
            v=region.values[node.output]
            add_record(node.output,(node.op,arguments,v.shape,v.dtype,freeze(node.params)))
        outputs=tuple(value_key(i) for i in region.outputs)
        if any(k is None for k in outputs):return None
        return tuple((region.values[i].shape,region.values[i].dtype) for i in region.inputs),tuple(records),outputs
    for v in plan.values:
        if v.data is not None:
            key=(v.dtype,v.shape,np.asarray(v.data).tobytes())
            if key in constants:substitutions[v.id]=constants[key];constant_count+=1
            else:constants[key]=v.id
    kept=[];region_reports=[]
    for n in plan.nodes:
        n.inputs=[root(i) for i in n.inputs]
        for child in n.params.get('regions',[]):region_reports.append(eliminate_common_subexpressions(child))
        if n.op=='while':
            regions=tuple(pure_region_key(child) for child in n.params['regions'])
            if any(k is None for k in regions):kept.append(n);continue
            key=('pure_while',tuple(n.inputs),tuple((plan.values[i].shape,plan.values[i].dtype) for i in n.outputs),
                 freeze({k:v for k,v in n.params.items() if k!='regions'}),regions)
            if key in expressions:
                substitutions.update(zip(n.outputs,expressions[key]));removed['while']+=1
            else:expressions[key]=tuple(n.outputs);kept.append(n)
            continue
        if len(n.outputs)!=1:
            kept.append(n);continue
        v=plan.values[n.output]
        key=(n.op,tuple(n.inputs),v.shape,v.dtype,freeze(n.params))
        if key in expressions:
            substitutions[n.output]=expressions[key];removed[n.op]+=1
        else:expressions[key]=n.output;kept.append(n)
    plan.nodes=kept;plan.outputs=[root(i) for i in plan.outputs]
    plan.dce();plan.validate()
    return dict(eliminated_nodes=sum(removed.values()),operations=dict(removed),
                deduplicated_constants=constant_count,regions=region_reports,
                float_reassociation=False)


def batch_shared_integer_matmuls(plan,*,schedule_policy='traffic'):
    """Fill unused physical rows/columns with dots sharing either operand.

    Initial scope is rank-2 INT8 dots totaling at most four rows or columns,
    matching one core's capacity. Preserve K order and INT32 results exactly.
    Reject dependent dots; a stable topological sort delays their consumers
    until the combined result exists. This is useful for digit planes but has
    no knowledge of quantization, JAX source, or any model's identity.
    """
    producers={out:n for n in plan.nodes for out in n.outputs};groups=defaultdict(list)
    for n in plan.nodes:
        if n.op!='matmul':continue
        a,b=[plan.values[i] for i in n.inputs];out=plan.values[n.output]
        if len(a.shape)==2 and a.dtype==b.dtype=='int8' and out.dtype=='int32':
            groups[('rhs',n.inputs[1],a.shape[1],b.shape[-1])].append(n)
            groups[('lhs',n.inputs[0],a.shape[1],a.shape[0])].append(n)
    removed=set();replacement=[];records=[]
    for (side,shared,k,fixed),candidates in groups.items():
        members=[n for n in candidates if n.output not in removed]
        if len(members)<2:continue
        axis=0 if side=='rhs' else 1
        extent=sum(plan.values[n.output].shape[axis] for n in members)
        if extent>4:continue
        rows,cols=(extent,fixed) if axis==0 else (fixed,extent)
        forbidden={n.output for n in members};seen=set()
        def depends(vid):
            pending=[vid]
            while pending:
                value=pending.pop()
                if value in forbidden:return True
                if value in seen:continue
                seen.add(value);n=producers.get(value)
                if n is not None:pending.extend(n.inputs)
            return False
        if any(depends(i) for n in members for i in n.inputs):continue
        before=[tile_statistics(plan.values[n.output].shape[0],k,plan.values[n.output].shape[1],policy=schedule_policy) for n in members]
        after=tile_statistics(rows,k,cols,policy=schedule_policy)
        saving=sum(s['register_transactions_min'] for s in before)-after['register_transactions_min']
        if saving<=0:continue
        joined=plan.value((rows,k) if axis==0 else (k,cols),'int8')
        combined=plan.value((rows,cols),'int32')
        replacement.append(Node('concatenate',[n.inputs[axis] for n in members],joined,dict(axis=axis)))
        replacement.append(Node('matmul',[joined,shared] if axis==0 else [shared,joined],combined))
        offset=0
        for n in members:
            shape=plan.values[n.output].shape;size=plan.values[n.output].size
            mapping=range(offset*cols,offset*cols+size) if axis==0 else AffineMap(shape,(cols,1),offset)
            replacement.append(Node('index',[combined],n.output,dict(map=mapping)))
            offset+=shape[axis];removed.add(n.output)
        records.append(dict(original_outputs=[n.output for n in members],combined_output=combined,
                            shape_mkn=[rows,k,cols],shared_operand=side,saved_register_transactions=saving,
                            original_launches=sum(s['launches'] for s in before),combined_launches=after['launches'],
                            activation_copy_elements=extent*k))
    if records:
        nodes=[n for n in plan.nodes if n.output not in removed]+replacement
        owner={out:i for i,n in enumerate(nodes) for out in n.outputs}
        dependencies=[{owner[v] for v in n.inputs if v in owner} for n in nodes]
        users=defaultdict(list)
        for i,deps in enumerate(dependencies):
            for dep in deps:users[dep].append(i)
        ready=[i for i,deps in enumerate(dependencies) if not deps];heapq.heapify(ready)
        ordered=[]
        while ready:
            i=heapq.heappop(ready);ordered.append(nodes[i])
            for user in users[i]:
                dependencies[user].remove(i)
                if not dependencies[user]:heapq.heappush(ready,user)
        if len(ordered)!=len(nodes):raise ProgramError('shared matmul batching introduced a dependency cycle')
        plan.nodes=ordered;plan.dce();plan.validate()
    return dict(groups=records,eliminated_matmuls=sum(len(r['original_outputs'])-1 for r in records),
                float_reassociation=False,scope='independent rank-2 INT8 dots totaling <=4 rows or columns')


def compose_indices(plan):
    """Compose static reorders without changing floating-point evaluation."""
    producers={};count=0
    for node in plan.nodes:
        for child in node.params.get('regions',[]):
            count+=compose_indices(child)
        if node.op=='index':
            previous=producers.get(node.inputs[0])
            if previous is not None and previous.op=='index':
                node.params['map']=compose_maps(previous.params['map'],node.params['map'])
                node.inputs=list(previous.inputs);count+=1
        producers[node.output]=node
    plan.dce()
    return count


def elementwise_groups(plan,devices):
    """Fuse same-shape single-consumer chains using typed scalar temporaries.

    Multiple uses in the same consumer compute the producer once. Returned
    intermediates and nodes shared with another consumer are materialized.
    Reductions/scatters are barriers, preserving their accumulation order.
    """
    producers={n.output:n for n in plan.nodes};users=defaultdict(set)
    for n in plan.nodes:
        for i in n.inputs:users[i].add(n.output)
        if n.op=='lookup_linear':
            # The table is indexed at another element, even when its shape
            # happens to equal the coordinates. Never substitute its current
            # loop-element scalar for that random-access source.
            users[n.inputs[1]].add(('lookup_table',n.output))
    for i in plan.outputs:users[i].add(None)
    groups={};inlined=set();claimed=set()
    # An interpolation lookup is a scalar CPU operation. Fuse its surrounding
    # pointwise DAG into one loop, including otherwise-offloaded add/multiply,
    # so temporary arrays do not cross DDR for each arithmetic instruction.
    # Keep externally shared values materialized and retain topological order.
    # No ordinary graph without a lookup changes placement.
    for node in reversed(plan.nodes):
        shape=plan.values[node.output].shape
        def candidate(n):
            return (n.output not in claimed and plan.values[n.output].shape==shape and
                    n.op in ELEMENTWISE|{'lookup_linear'} and
                    devices[n.output] in ('cpu','stream_elementwise'))
        if not candidate(node):continue
        region={};pending=[node]
        while pending:
            current=pending.pop()
            if current.output in region or not candidate(current):continue
            region[current.output]=current
            pending.extend(producers[v] for v in current.inputs if v in producers)
        changed=True
        while changed:
            removed={v for v in region if v!=node.output and any(u not in region for u in users[v])}
            changed=bool(removed)
            for v in removed:del region[v]
        if len(region)<2 or not any(n.op=='lookup_linear' for n in region.values()):continue
        group=[n for n in plan.nodes if n.output in region]
        groups[node.output]=group;claimed.update(region)
        inlined.update(v for v in region if v!=node.output)
        for v in region:devices[v]='cpu'
    def eligible(n):return n.op in ELEMENTWISE and devices[n.output]=='cpu'
    for node in reversed(plan.nodes):
        if node.output in claimed or node.output in inlined or not eligible(node):continue
        shape=plan.values[node.output].shape;group=[];seen=set()
        def visit(n):
            if n.output in seen:return
            seen.add(n.output)
            for value in n.inputs:
                child=producers.get(value)
                if (child is not None and child.output not in claimed and eligible(child) and
                    plan.values[value].shape==shape and users[value]=={n.output}):
                    visit(child)
            group.append(n)
        visit(node)
        if len(group)>1:
            groups[node.output]=group
            inlined.update(n.output for n in group[:-1])
    return groups,inlined
