"""Liveness-planned C emission for lowered StableHLO operations."""
from pathlib import Path
import numpy as np
from ._schedule import ProgramError
from .target import CPU, legalize
from .optimize import elementwise_groups
from .mmio_codegen import emit_mmio_kernel
from .indexing import AffineMap, ComposedMap, identity_map, map_array
import re
import copy
from collections import defaultdict
from .prepack import add_prepacked_inputs,map_spec,evaluate_map

def emit_c(program, path, *, target=CPU, math_mode='libm', allow_approximation=False, symbol='t3p', fusion=True, prepack_constants=True, specialize_matmuls=True, gemm_policy='auto',borrow_inputs=False,prepack_inputs=()):
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', symbol):
        raise ProgramError('symbol must be a C identifier beginning with a letter')
    if math_mode not in ('libm', 'freestanding'):
        raise ProgramError('math_mode must be libm or freestanding')
    p=copy.deepcopy(program) if prepack_inputs else program
    p.validate();live=p.dce();nodes=p.nodes
    if any(p.values[i].size==0 for i in live):
        raise ProgramError('live empty tensor storage is unsupported; empty intermediates must specialize away')
    placement=legalize(p,target,math_mode=math_mode,allow_approximation=allow_approximation,
                      gemm_policy=gemm_policy,specialize_matmuls=specialize_matmuls)
    devices={item['value']:item['device'] for item in placement}
    input_prepacking=add_prepacked_inputs(p,placement,prepack_inputs)
    live=p.dce()
    groups,inlined=elementwise_groups(p,devices) if fusion else ({},set())
    for item in placement:
        if item['device']!=devices[item['value']]:
            item['device']=devices[item['value']]
            item['fusion_reason']='CPU interpolation region retains scalar temporaries'
    ctypes={'float32':'float','int32':'int32_t','uint32':'uint32_t','bool':'uint8_t','int8':'int8_t','uint8':'uint8_t'}
    borrowed={vid:index for index,vid in enumerate(p.inputs)} if borrow_inputs else {}
    borrowed.update({p.inputs[e['input_index']]:e['input_index'] for e in input_prepacking['buffers']})
    uses_input_context=bool(borrowed)
    aliases={};physical_float_layouts={}
    def root(i):
        while i in aliases:i=aliases[i]
        return i
    for n in nodes:
        if n.op=='index' and len(n.params['map'])==p.values[n.inputs[0]].size and identity_map(n.params['map']) and p.values[n.output].dtype==p.values[n.inputs[0]].dtype:
            aliases[n.output]=root(n.inputs[0])
    users=defaultdict(set)
    for n in nodes:
        for i in n.inputs:users[i].add(n.output)
    # Compact affine reorders remain read-only views even with multiple users.
    # Shared arbitrary index tables stay materialized to avoid repeated gathers.
    views={n.output:n for n in nodes if fusion and n.op=='index' and n.output not in aliases
           and n.output not in p.outputs and (len(users[n.output])==1 or
               isinstance(n.params['map'],(range,AffineMap,ComposedMap)))}
    def storage_root(i):
        i=root(i)
        while i in views:i=root(views[i].inputs[0])
        return i
    def static_value(i, seen=None):
        """Return a materialized constant, including a static index view."""
        seen=set() if seen is None else seen
        if i in seen:return None
        seen.add(i)
        # Identity index aliases may reshape the same storage. Packing follows
        # the logical operand shape, including its per-batch matrix boundaries.
        shape=p.values[i].shape
        i=root(i);v=p.values[i]
        if v.data is not None:return np.asarray(v.data).reshape(shape)
        if i in views:
            parent=static_value(views[i].inputs[0],seen)
            if parent is not None:return np.asarray(parent).ravel()[map_array(views[i].params['map'])].reshape(shape)
        return None
    last={i:-1 for i in live}
    for index,n in enumerate(nodes):
        if n.output in inlined or n.output in views:continue
        group=groups.get(n.output,[n]);local={child.output for child in group}
        for child in group:
            for i in child.inputs:
                if i not in local:last[storage_root(i)]=index
    for i in p.outputs:last[storage_root(i)]=len(nodes)
    offsets={};active=[];free=[];high=0
    allocation_words=lambda vid: ((p.values[vid].size+15)//16)*16 if target.stream_projection else p.values[vid].size
    def allocate(vid,index):
        nonlocal active,high
        if p.values[vid].data is not None or vid in borrowed or vid in aliases or vid in inlined or vid in views:return
        keep=[]
        for a in active:
            if last[a]<index:free.append((offsets[a],allocation_words(a)))
            else:keep.append(a)
        active=keep
        free.sort();merged=[]
        for off,size in free:
            if merged and merged[-1][0]+merged[-1][1]==off:merged[-1]=(merged[-1][0],merged[-1][1]+size)
            else:merged.append((off,size))
        free[:]=merged;size=allocation_words(vid)
        for j,(off,length) in enumerate(free):
            if length>=size:
                offsets[vid]=off;free.pop(j)
                if length>size:free.append((off+size,length-size))
                break
        else:offsets[vid]=high;high+=size
        active.append(vid)
    for vid in p.inputs:allocate(vid,-1)
    for index,n in enumerate(nodes):
        for output in n.outputs:allocate(output,index)
    high=max(16 if target.stream_projection else 1,high)  # C does not permit an empty workspace array.
    declarations=[];constants={};map_cache={};const_names={};bit_constants=set();splat_constants=set();max_packed=1;max_accum=1
    packed_constants={};packed_constant_bytes=0;packed_matmuls=0
    mmio_kernels=[];specialized_matmuls=[];mmio_kernel_cache={}
    stream_projections=[];stream_float_matmuls=[];stream_vectors=[];stream_copies=[];stream_update_rows=[];stream_x_words=0;stream_scale_words=0;stream_y_words=0

    for v in p.values:
        if v.id not in live or v.data is None:continue
        raw_bits=v.data.view(np.uint32).ravel() if v.dtype=='float32' else v.data.ravel()
        is_splat=v.size>1 and bool(np.all(raw_bits==raw_bits[0]))
        data_for_emit=v.data.ravel()[:1] if is_splat else v.data.ravel()
        key=(v.dtype,data_for_emit.tobytes(),is_splat)
        if key not in constants:
            name=f'k{len(constants)}';constants[key]=name
            if is_splat:splat_constants.add(name)
            typ=ctypes[v.dtype]
            if v.dtype=='float32':
                if not np.isfinite(data_for_emit).all():
                    typ='uint32_t';bit_constants.add(name)
                    items=[str(int(x))+'U' for x in data_for_emit.view(np.uint32)]
                else:items=[float(x).hex()+'f' for x in data_for_emit]
            else:items=[str(int(x))+('U' if typ=='uint32_t' else '') for x in data_for_emit]
            declarations.append(('_Alignas(64) ' if target.stream_projection or target.stream_float_matmul else '')+f'static const {typ} {name}[{len(items)}]={{'+','.join(items)+'};')
        const_names[v.id]=constants[key]
    def member(v):return 'f' if v.dtype=='float32' else 'u' if v.dtype=='uint32' else 'i'
    scalar_refs={}
    def ref(vid,index='i'):
        if vid in scalar_refs:return scalar_refs[vid]
        vid=root(vid);v=p.values[vid]
        if vid in borrowed:return f'((const {ctypes[v.dtype]}*)inputs[{borrowed[vid]}])[{index}]'
        if vid in views:
            node=views[vid]
            return ref(node.inputs[0],map_expr(node.params['map'],index))
        if v.data is not None:
            cname=const_names[vid]
            idx='0' if cname in splat_constants else index
            expr=f'{cname}[{idx}]'
            return f't3p_f32({expr})' if cname in bit_constants else expr
        if vid in physical_float_layouts:index=map_expr(physical_float_layouts[vid],index)
        return f'w[{offsets[root(vid)]}+({index})].{member(v)}'
    def map_expr(mapping,index='i'):
        if isinstance(mapping,range):return f'({mapping.start}+{mapping.step}*({index}))'
        if isinstance(mapping,AffineMap):return mapping.expression(index)
        if isinstance(mapping,ComposedMap):return map_expr(mapping.outer,map_expr(mapping.inner,index))
        a=np.asarray(mapping,dtype=np.int32)
        if len(a)==1 or np.all(a==a[0]):return str(int(a[0]))
        d=np.diff(a)
        if np.all(d==d[0]):return f'({int(a[0])}+{int(d[0])}*({index}))'
        for width in (3,2,4,6):
            if len(a)%width==0 and np.all(a>=0):
                blocks=a.reshape(-1,width)
                if np.all(blocks==blocks[:,0,None]+np.arange(width)) and np.all(blocks[:,0]%width==0):
                    return f'({map_expr(blocks[:,0]//width,f"({index})/{width}")}*{width}+({index})%{width})'
        key=tuple(a.tolist())
        if key not in map_cache:
            name=f'map{len(map_cache)}';map_cache[key]=name
            declarations.append(f'static const int32_t {name}[{len(a)}]={{'+','.join(map(str,a))+'};')
        return f'{map_cache[key]}[{index}]'
    def broadcast(vid,shape):
        v=p.values[vid]
        if v.size==1:return ref(vid,'0')
        if v.shape==shape:return ref(vid)
        ids=np.arange(v.size).reshape(v.shape)
        try:ids=np.broadcast_to(ids,shape).ravel()
        except ValueError as exc:raise ProgramError(f'broadcast {v.shape} to {shape}') from exc
        return ref(vid,map_expr(ids))
    def contiguous_float_pointer(vid):
        if storage_root(vid) in physical_float_layouts:
            view=affine_float_view(vid)
            if view is None:return None
            pointer,offset,steps=view;shape=p.values[vid].shape
            if any(dim>1 and step!=int(np.prod(shape[i+1:])) for i,(dim,step) in enumerate(zip(shape,steps))):return None
            return f'({pointer}+{offset})'
        vid=root(vid)
        if p.values[vid].dtype!='float32':return None
        if vid in views:
            mapping=views[vid].params['map'];parent=contiguous_float_pointer(views[vid].inputs[0])
            if parent is not None:
                if isinstance(mapping,range) and mapping.step==1:return f'({parent}+{mapping.start})'
                if identity_map(mapping):return parent
            view=affine_float_view(vid)
            if view is None:return None
            pointer,offset,steps=view;shape=p.values[vid].shape
            if any(dim>1 and step!=int(np.prod(shape[i+1:])) for i,(dim,step) in enumerate(zip(shape,steps))):return None
            return f'({pointer}+{offset})'
        if p.values[vid].data is not None:
            cname=const_names[vid]
            if cname in bit_constants or cname in splat_constants:return None
        return f'&({ref(vid,"0")})'
    def affine_float_view(vid):
        # Prove the physical affine layout over this small matrix's entire
        # logical domain. Never infer a stride from a few samples alone.
        shape=p.values[vid].shape
        if p.values[vid].size>1048576:return None
        mapped=np.arange(p.values[vid].size,dtype=np.int64);current=root(vid)
        while current in views:
            view=views[current];mapped=evaluate_map(map_spec(view.params['map']),mapped)
            current=root(view.inputs[0])
        if current in physical_float_layouts:mapped=evaluate_map(map_spec(physical_float_layouts[current]),mapped)
        value=p.values[current]
        if value.dtype!='float32':return None
        if current in borrowed:pointer=f'((const float*)inputs[{borrowed[current]}])'
        elif value.data is not None:
            cname=const_names[current]
            if cname in bit_constants or cname in splat_constants:return None
            pointer=f'&{cname}[0]'
        else:pointer=f'&w[{offsets[current]}].f'
        offset=int(mapped[0]);steps=[];expected=np.full(mapped.shape,offset,dtype=np.int64)
        logical=np.arange(len(mapped),dtype=np.int64)
        for axis,dim in enumerate(shape):
            stride=int(np.prod(shape[axis+1:]));step=int(mapped[stride])-offset if dim>1 else 0
            steps.append(step);expected+=(logical//stride)%dim*step
        if not np.array_equal(expected,mapped):return None
        return pointer,offset,steps
    def scalar_float_ref(vid):
        """Prove a broadcast denotes one scalar, including folded splats."""
        value=p.values[root(vid)]
        if value.size==1:return ref(vid,'0')
        if value.data is not None and const_names[value.id] in splat_constants:
            return ref(vid,'0')
        view=affine_float_view(vid)
        if view is not None and all(step==0 for step in view[2]):return ref(vid,'0')
        return None
    nested_headers=[];nested_reports=[];loop_fields=[];loop_bytes=0
    body=['if(!workspace||(!outputs&&!output_views))return -1;']
    if p.inputs:body.append('if(!inputs)return -1;')
    for index,vid in enumerate(p.inputs):
        v=p.values[vid]
        body.append(f'if(!inputs[{index}])return -1;')
        if vid not in borrowed:body.append(f'for(uint32_t i=0;i<{v.size};i++) {ref(vid)}=((const {ctypes[v.dtype]}*)inputs[{index}])[i];')
    for index in range(len(p.outputs)):body.append(f'if(!output_views&&(!outputs||!outputs[{index}]))return -1;')
    def loop(size,statement):body.append(f'for(uint32_t i=0;i<{size};i++){{{statement}}}')
    def wrap(expr,dtype):
        if dtype=='float32':return expr
        if dtype=='int32':return f't3p_i32((uint32_t)({expr}))'
        if dtype=='int8':return f't3p_i8((uint32_t)({expr}))'
        return f'({ctypes[dtype]})({expr})'
    def addition(a,b,dtype):
        if dtype=='float32':return f't3p_fadd({a},{b})' if math_mode=='freestanding' else f'({a}+{b})'
        return wrap(f'(uint32_t)({a})+(uint32_t)({b})',dtype)
    def combine(a,b,dtype,op):
        if op=='add':return addition(a,b,dtype)
        if op=='mul':
            if dtype=='float32':return f't3p_fmul({a},{b})' if math_mode=='freestanding' else f'({a}*{b})'
            return wrap(f'(uint32_t)({a})*(uint32_t)({b})',dtype)
        if op in ('min','max'):
            return f't3p_{op}({a},{b})' if dtype=='float32' else f'({a}{"<" if op=="min" else ">"}{b}?{a}:{b})'
        if op in ('and','or','xor'):return wrap(f'(uint32_t)({a})'+{'and':'&','or':'|','xor':'^'}[op]+f'(uint32_t)({b})',dtype)
        if op=='set':return b
        if op=='keep':return a
        raise ProgramError(f'unknown reducer {op}')
    def element_expr(n,a):
        out=p.values[n.output]
        if n.op=='bitcast_convert':
            source=p.values[n.inputs[0]]
            bits=f't3p_u32_bits({a[0]})' if source.dtype=='float32' else f'(uint32_t)({a[0]})'
            return f't3p_f32({bits})' if out.dtype=='float32' else f't3p_i32({bits})' if out.dtype=='int32' else bits
        if n.op=='floor':return f't3p_floor({a[0]})'
        if n.op=='round_nearest_even':return f't3p_round_even({a[0]})'
        if n.op=='remainder':return f't3p_rem_{"i32" if out.dtype=="int32" else "u32"}({a[0]},{a[1]})'
        if n.op=='shift_right_arithmetic':return f't3p_sra_i32({a[0]},(uint32_t)({a[1]}))'
        ops={'add':'+','add_any':'+','sub':'-','mul':'*','div':'/','lt':'<','le':'<=','gt':'>','ge':'>=','eq':'==','ne':'!='}
        fops={'add':'t3p_fadd','add_any':'t3p_fadd','sub':'t3p_fsub','mul':'t3p_fmul','div':'t3p_div'}
        fcmp={'lt':'t3p_flt','le':'t3p_fle','gt':'t3p_fgt','ge':'t3p_fge','eq':'t3p_feq','ne':'t3p_fne'}
        if n.op in fops and out.dtype=='float32' and math_mode=='freestanding':
            expr=f'{fops[n.op]}({a[0]},{a[1]})'
        elif n.op in fcmp and p.values[n.inputs[0]].dtype=='float32' and math_mode=='freestanding':
            expr=f'{fcmp[n.op]}({a[0]},{a[1]})'
        elif n.op in ops:expr=f'({a[0]} {ops[n.op]} {a[1]})'
        elif n.op=='neg':expr=f't3p_fneg({a[0]})' if out.dtype=='float32' and math_mode=='freestanding' else f'(-{a[0]})'
        elif n.op=='abs':expr=f't3p_fabs({a[0]})' if out.dtype=='float32' and math_mode=='freestanding' else f'({a[0]}<0?-{a[0]}:{a[0]})'
        elif n.op=='sqrt':expr=f'{"sqrtf" if math_mode=="libm" else "t3p_sqrt"}({a[0]})'
        elif n.op=='rsqrt':expr=f'(1.f/sqrtf({a[0]}))' if math_mode=='libm' else f't3p_div(1.f,t3p_sqrt({a[0]}))'
        elif n.op=='tanh':expr=f'{"tanhf" if math_mode=="libm" else "t3p_tanh"}({a[0]})'
        elif n.op=='acos':expr=f'{"acosf" if math_mode=="libm" else "t3p_acos"}({a[0]})'
        elif n.op=='atan2':expr=f'{"atan2f" if math_mode=="libm" else "t3p_atan2"}({a[0]},{a[1]})'
        elif n.op in ('sin','cos','exp'):expr=f'{n.op+"f" if math_mode=="libm" else "t3p_"+n.op}({a[0]})'
        elif n.op in ('and','or','xor'):expr=combine(a[0],a[1],out.dtype,n.op)
        elif n.op=='not':expr=f'(!{a[0]})' if out.dtype=='bool' else wrap(f'~(uint32_t)({a[0]})',out.dtype)
        elif n.op in ('min','max'):
            expr=f't3p_{n.op}({a[0]},{a[1]})' if out.dtype=='float32' else f'({a[0]} {"<" if n.op=="min" else ">"} {a[1]} ? {a[0]} : {a[1]})'
        elif n.op=='sign':
            expr=f'(t3p_fgt({a[0]},0.f)?1.f:(t3p_flt({a[0]},0.f)?-1.f:{a[0]}))' if out.dtype=='float32' and math_mode=='freestanding' else f'({a[0]}>0?1:({a[0]}<0?-1:{a[0]}))'
        elif n.op=='select_n':
            if len(a)!=3:raise ProgramError('select_n supports two cases')
            expr=f'({a[0]}?{a[2]}:{a[1]})'
        elif n.op=='convert_element_type':
            source=p.values[n.inputs[0]]
            if out.dtype=='bool':expr=f't3p_fne({a[0]},0.f)' if source.dtype=='float32' and math_mode=='freestanding' else f'({a[0]}!=0)'
            elif source.dtype=='float32' and out.dtype!='float32':
                expr=f't3p_to_{out.dtype}({a[0]})'
            elif out.dtype=='float32' and source.dtype!='float32' and math_mode=='freestanding':
                expr=f't3p_i32_to_f32((int32_t)({a[0]}))' if source.dtype in ('int32','int8') else f't3p_u32_to_f32((uint32_t)({a[0]}))'
            else:expr=f'({ctypes[out.dtype]})({a[0]})'
        elif n.op=='integer_pow' and n.params['exponent']==2:
            expr=f't3p_fmul({a[0]},{a[0]})' if out.dtype=='float32' and math_mode=='freestanding' else f'({a[0]}*{a[0]})'
        else:raise ProgramError(f'C lowering missing for {n.op}')
        if out.dtype!='float32':
            if n.op in ('add','add_any','sub','mul'):
                expr=wrap(f'((uint32_t)({a[0]}) {ops[n.op]} (uint32_t)({a[1]}))',out.dtype)
            elif n.op in ('neg','abs'):
                neg=wrap(f'(0U-(uint32_t)({a[0]}))',out.dtype)
                expr=neg if n.op=='neg' else f'({a[0]}<0?{neg}:{a[0]})'
            elif n.op=='integer_pow':expr=wrap(f'(uint32_t)({a[0]})*(uint32_t)({a[0]})',out.dtype)
            elif n.op=='convert_element_type' and source.dtype!='float32' and out.dtype!='bool':expr=wrap(a[0],out.dtype)
        return expr
    def stride(shape,axis):return int(np.prod(shape[axis+1:]))
    def coord(shape,axis,index='i'):return f'((({index})/{stride(shape,axis)})%{shape[axis]})'
    def indexed_address(n,iteration_shape,scatter):
        operand,indices=[p.values[i] for i in n.inputs[:2]];par=n.params
        ivd=par['index_vector_dim']
        window=par['update_window_dims' if scatter else 'offset_dims']
        collapsed=par['inserted_window_dims' if scatter else 'collapsed_slice_dims']
        batching=par['input_batching_dims' if scatter else 'operand_batching_dims']
        index_batching=par['scatter_indices_batching_dims' if scatter else 'start_indices_batching_dims']
        index_map=par['scattered_dims_to_operand_dims' if scatter else 'start_index_map']
        iter_batch=[d for d in range(len(iteration_shape)) if d not in window]
        index_axes=[d for d in range(len(indices.shape)) if d!=ivd]
        index_coords={axis:coord(iteration_shape,d) for axis,d in zip(index_axes,iter_batch)}
        index_base='+'.join(f'({index_coords[d]})*{stride(indices.shape,d)}' for d in index_axes) or '0'
        operand_window=[d for d in range(len(operand.shape)) if d not in collapsed and d not in batching]
        window_coords={axis:coord(iteration_shape,d) for axis,d in zip(operand_window,window)}
        code=['uint32_t address=0;']
        for axis,dim in enumerate(operand.shape):
            start='0'
            if axis in index_map:
                component=index_map.index(axis)
                index=f'({index_base})+{component*stride(indices.shape,ivd) if ivd<len(indices.shape) else 0}'
                start=ref(n.inputs[1],index)
            code.append(f'int64_t position{axis}=(int64_t)({start});')
            if not scatter:
                bound=dim-par['slice_sizes'][axis]
                code.append(f'if(position{axis}<0)position{axis}=0;if(position{axis}>{bound})position{axis}={bound};')
            if axis in batching:
                code.append(f'position{axis}+=(int64_t)({index_coords[index_batching[batching.index(axis)]]});')
            if axis in window_coords:
                code.append(f'position{axis}+=(int64_t)({window_coords[axis]});')
            if scatter:code.append(f'if(position{axis}<0||position{axis}>={dim})continue;')
            code.append(f'address+=(uint32_t)position{axis}*{stride(operand.shape,axis)};')
        return ''.join(code)
    def lookup_code(n,destination,declare=False):
        count=p.values[n.inputs[1]].size;suffix=str(n.output)
        position='position'+suffix;lower='lower'+suffix;fraction='fraction'+suffix
        left='left'+suffix;right='right'+suffix
        return (
            f'float {position}=t3p_min(t3p_max({ref(n.inputs[0])},0.f),{float(count-1).hex()}f);'
            f'int32_t {lower}=t3p_to_int32({position});if({lower}>{count-2}){lower}={count-2};'
            f'float {fraction}=t3p_fsub({position},t3p_i32_to_f32({lower}));'
            f'float {left}={ref(n.inputs[1],lower)},{right}={ref(n.inputs[1],lower+"+1")};'
            f'{"float " if declare else ""}{destination}=t3p_fadd({left},t3p_fmul(t3p_fsub({right},{left}),{fraction}));')
    for n in nodes:
        if n.output in aliases or n.output in inlined or n.output in views:continue
        out=p.values[n.output];dest=ref(out.id)
        a=[broadcast(i,out.shape) for i in n.inputs] if n.output not in groups and n.op not in ('index','reduce_sum','scatter-add','concatenate','stack','tpu_affine','matmul','w8a24_projection','gelu_gate','silu_gate','rms_norm','rms_norm_direct','softmax_rows','rotary_pairs','lookup_linear','while','reduce','reduce_window','gather','scatter','dynamic_slice','dynamic_update_slice') else []
        if devices[out.id]=='stream_elementwise':
            av,bv=[p.values[i] for i in n.inputs]
            ar,br=scalar_float_ref(av.id),scalar_float_ref(bv.id)
            if ar is not None and br is None:av,bv=bv,av;ar,br=br,ar
            scalar=br is not None
            pointers=[];copied=[]
            for value,field,extent in ((av,'stream_x',out.size),(bv,'stream_scales',1 if scalar else out.size)):
                pointer=contiguous_float_pointer(value.id);view=affine_float_view(value.id)
                if field=='stream_scales' and scalar and view is not None:
                    pointer=f'({view[0]}+{view[1]})'
                copy_operand=pointer is None or view is None or view[1]%16!=0
                if copy_operand:
                    pointer=f'workspace->{field}'
                    if field=='stream_x':stream_x_words=max(stream_x_words,extent)
                    else:stream_scale_words=max(stream_scale_words,extent)
                    source=br if field=='stream_scales' and scalar else ref(value.id,'0' if value.size==1 else 'i')
                    loop(extent,f'{pointer}[i]={source};')
                pointers.append(pointer);copied.append(copy_operand)
            opcode=(5 if n.op=='add' else 6)+(2 if scalar else 0)
            body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,{pointers[0]},{pointers[1]},&({ref(out.id,"0")}),{out.size},{opcode}))return -9;')
            stream_vectors.append(dict(value=out.id,operation=n.op,elements=out.size,scalar_rhs=scalar,copied_inputs=copied))
        elif n.output in groups:
            statements=[]
            for child in groups[n.output]:
                value=p.values[child.output]
                name=f'scalar{child.output}'
                if child.op=='lookup_linear':
                    statements.append(lookup_code(child,name,declare=True))
                else:
                    operands=[broadcast(i,value.shape) for i in child.inputs]
                    statements.append(f'{ctypes[value.dtype]} {name}={element_expr(child,operands)};')
                scalar_refs[child.output]=name
            statements.append(f'{dest}={scalar_refs[n.output]};')
            scalar_refs.clear()
            loop(out.size,''.join(statements))
        elif n.op in ('dynamic_slice','dynamic_update_slice'):
            update=n.op=='dynamic_update_slice';operand=p.values[n.inputs[0]]
            window=p.values[n.inputs[1]].shape if update else out.shape
            if update:
                pointer=contiguous_float_pointer(n.inputs[0]) if out.dtype=='float32' else None
                layout=affine_float_view(n.inputs[0]) if pointer is not None else None
                if target.stream_vector and 16<=out.size and out.size%16==0 and layout is not None and layout[1]%16==0:
                    if out.size<=65536:
                        body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,{pointer},0,&({ref(out.id,"0")}),{out.size},1))return -9;')
                    else:
                        body.append(f'for(uint32_t copy_offset=0;copy_offset<{out.size}U;copy_offset+=65536U){{')
                        body.append(f'uint32_t copy_length={out.size}U-copy_offset;if(copy_length>65536U)copy_length=65536U;')
                        body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,({pointer})+copy_offset,0,&({ref(out.id,"copy_offset")}),copy_length,1))return -9;')
                        body.append('}')
                    stream_copies.append(dict(value=out.id,elements=out.size))
                else:loop(out.size,f'{dest}={ref(n.inputs[0])};')
            body.append('{')
            for axis,(dim,size) in enumerate(zip(operand.shape,window)):
                start=ref(n.inputs[(2 if update else 1)+axis],'0')
                body.append(f'int64_t start{axis}=(int64_t)({start});if(start{axis}<0)start{axis}=0;'
                            f'if(start{axis}>{dim-size})start{axis}={dim-size};')
            address='+'.join(f'((uint32_t)start{axis}+{coord(window,axis)})*{stride(operand.shape,axis)}'
                             for axis in range(len(window))) or '0'
            statement=(f'{ref(out.id,"address")}={ref(n.inputs[1])};' if update else
                       f'{dest}={ref(n.inputs[0],"address")};')
            update_pointer=contiguous_float_pointer(n.inputs[1]) if update and target.stream_vector and out.dtype=='float32' else None
            update_layout=affine_float_view(n.inputs[1]) if update_pointer is not None else None
            cut=len(window)-1;chunk=window[-1] if window else 1
            while cut>0 and window[cut]==operand.shape[cut]:
                cut-=1;chunk*=window[cut]
            if update_layout is not None and update_layout[1]%16==0 and chunk>=16 and chunk%16==0:
                # Copy contiguous rows of the update, even when the destination
                # rows are separated by cache strides. Dynamic starts can make
                # a row unaligned; preserve the scalar path for those rows.
                rows=int(np.prod(window[:cut]));prefix=window[:cut]
                base='+'.join(f'(uint32_t)start{axis}*{stride(operand.shape,axis)}U' for axis in range(len(window))) or '0'
                row_offset='+'.join(f'{coord(prefix,axis,"row")}*{stride(operand.shape,axis)}U' for axis in range(cut)) or '0'
                body.append(f'for(uint32_t row=0;row<{rows}U;row++){{uint32_t address=({base})+({row_offset});')
                body.append('if((address&15U)==0){')
                body.append(f'for(uint32_t copy_offset=0;copy_offset<{chunk}U;copy_offset+=65536U){{')
                body.append(f'uint32_t copy_length={chunk}U-copy_offset;if(copy_length>65536U)copy_length=65536U;')
                body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,({update_pointer})+row*{chunk}U+copy_offset,0,&({ref(out.id,"address+copy_offset")}),copy_length,1))return -9;')
                body.append('}}else{')
                loop(chunk,f'{ref(out.id,"address+i")}={ref(n.inputs[1],f"row*{chunk}U+i")};')
                body.append('}}')
                stream_update_rows.append(dict(value=out.id,rows=rows,row_elements=chunk,elements=int(np.prod(window)),runtime_alignment_guard=True))
            else:loop(int(np.prod(window)),f'uint32_t address={address};'+statement)
            body.append('}')
        elif n.op=='lookup_linear':
            loop(out.size,lookup_code(n,dest))
        elif n.op=='gather':
            loop(out.size,indexed_address(n,out.shape,False)+f'{dest}={ref(n.inputs[0],"address")};')
        elif n.op=='scatter':
            loop(out.size,f'{dest}={ref(n.inputs[0])};')
            update=p.values[n.inputs[2]];destination=ref(out.id,'address')
            loop(update.size,indexed_address(n,update.shape,True)+f'{destination}={combine(destination,ref(update.id),out.dtype,n.params["reducer"])};')
        elif n.op=='reduce_window':
            operand=p.values[n.inputs[0]];par=n.params;window=par['window_dimensions']
            code=[f'{dest}={ref(n.inputs[1],"0")};',f'for(uint32_t window_i=0;window_i<{int(np.prod(window))};window_i++){{',
                  'uint32_t address=0;int valid=1;']
            for axis,dim in enumerate(operand.shape):
                step=par['window_strides'][axis];dilation=par['window_dilations'][axis];base=par['base_dilations'][axis]
                position=f'{coord(out.shape,axis)}*{step}+{coord(window,axis,"window_i")}*{dilation}'
                code.append(f'int64_t p{axis}=(int64_t)({position})-({par["padding"][axis][0]});')
                code.append(f'if(p{axis}<0||p{axis}>={(dim-1)*base+1}||p{axis}%{base})valid=0;'
                            f'else address+=(uint32_t)(p{axis}/{base})*{stride(operand.shape,axis)};')
            code.append(f'if(valid){dest}={combine(dest,ref(operand.id,"address"),out.dtype,par["reducer"])};}}')
            loop(out.size,''.join(code))
        elif n.op=='reduce':
            loop(out.size,f'{dest}={ref(n.inputs[1],"0")};')
            destination=ref(out.id,map_expr(n.params['map']))
            loop(p.values[n.inputs[0]].size,f'{destination}={combine(destination,ref(n.inputs[0]),out.dtype,n.params["reducer"])};')
        elif n.op=='while':
            label=f'loop{n.output}';count=n.params['carry_count'];region_names=[];sizes=[]
            for role,region in zip(('cond','body'),n.params['regions']):
                name=f'{symbol}_{label}_{role}';region_names.append(name)
                code,report=emit_c(region,None,target=target,math_mode=math_mode,
                                   allow_approximation=allow_approximation,symbol=name,fusion=fusion,
                                   prepack_constants=prepack_constants,specialize_matmuls=specialize_matmuls,gemm_policy=gemm_policy)
                nested_headers.append(code);nested_reports.append(report);sizes.append(report['workspace_bytes'])
            fields=[];size=0
            for index,vid in enumerate(n.inputs):
                v=p.values[vid];fields.append(f'{ctypes[v.dtype]} arg{index}[{v.size}];')
                alignment=min(4,np.dtype(v.dtype).itemsize);size=(size+alignment-1)//alignment*alignment
                size+=v.size*np.dtype(v.dtype).itemsize
            fields.append(f'union {{{region_names[0]}_workspace cond;{region_names[1]}_workspace body;}} scratch;')
            loop_fields.append('struct {'+''.join(fields)+f'}} {label};')
            loop_bytes+=(size+3)//4*4+max(sizes)
            body.append('{')
            for index,vid in enumerate(n.inputs):
                loop(p.values[vid].size,f'workspace->{label}.arg{index}[i]={ref(vid)};')
            for role,slots in zip(('cond','body'),n.params['bindings']):
                ptrs=','.join(f'workspace->{label}.arg{s}' for s in slots) or '0'
                body.append(f'const void *{role}_inputs[]={{'+ptrs+'};')
            body.append('uint8_t predicate;void *cond_outputs[]={&predicate};')
            body.append('void *body_outputs[]={'+','.join(f'workspace->{label}.arg{i}' for i in range(count))+'};')
            body.append('for(;;){')
            body.append(f'int status={region_names[0]}_run(cond_inputs,cond_outputs,&workspace->{label}.scratch.cond,backend);if(status)return status;if(!predicate)break;')
            body.append(f'status={region_names[1]}_run(body_inputs,body_outputs,&workspace->{label}.scratch.body,backend);if(status)return status;')
            body.append('}')
            for index,vid in enumerate(n.outputs):
                loop(p.values[vid].size,f'{ref(vid)}=workspace->{label}.arg{index}[i];')
            body.append('}')
        elif n.op in ('rms_norm','rms_norm_direct','softmax_rows','rotary_pairs'):
            x=p.values[n.inputs[0]];m,k=x.shape
            xp=contiguous_float_pointer(x.id);xv=affine_float_view(x.id)
            copied_x=xp is None or xv is None or xv[1]%16!=0 or (m>1 and k%16!=0)
            copied_s=False;sp='0';scale=None
            if n.op!='softmax_rows':
                scale=p.values[n.inputs[1]];sp=contiguous_float_pointer(scale.id);sv=affine_float_view(scale.id)
                if n.op=='rotary_pairs':
                    copied_s=sv is None or sv[1]%16!=0 or (k>1 and sv[2][-1]!=1) or (m>1 and sv[2][-2]%16!=0)
                    if not copied_s:sp=f'({sv[0]}+{sv[1]}+row*{sv[2][-2]})'
                else:copied_s=sp is None or sv is None or sv[1]%16!=0
            copied_y=m>1 and k%16!=0
            if copied_s:stream_scale_words=max(stream_scale_words,k);sp='workspace->stream_scales'
            if copied_s and n.op in ('rms_norm','rms_norm_direct'):loop(k,f'{sp}[i]={ref(scale.id)};')
            body.append(f'for(uint32_t row=0;row<{m};row++){{')
            if copied_s and n.op=='rotary_pairs':loop(k,f'{sp}[i]={ref(scale.id,f"row*{k}+i")};')
            if copied_x:
                stream_x_words=max(stream_x_words,k);xp='workspace->stream_x'
                loop(k,f'{xp}[i]={ref(x.id,f"row*{k}+i")};')
            else:xp=f'({xp}+row*{k})'
            yp=f'&({ref(out.id,f"row*{k}")})'
            if copied_y:stream_y_words=max(stream_y_words,k)
            device_y='workspace->stream_y' if copied_y else yp
            opcode={'rms_norm':2,'rms_norm_direct':10,'softmax_rows':3,'rotary_pairs':4}[n.op]
            body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,{xp},{sp},{device_y},{k},{opcode}))return -9;')
            if copied_y:loop(k,f'({yp})[i]=workspace->stream_y[i];')
            body.append('}')
            stream_vectors.append(dict(value=out.id,operation=n.op,elements=k,rows=m,
                copied_inputs=[copied_x,copied_s],copied_output=copied_y))
        elif n.op in ('gelu_gate','silu_gate'):
            op_code=0 if n.op=='gelu_gate' else 9
            # A strided batch may still have long, aligned contiguous rows.
            # Preserve those physical views instead of flattening via CPU DDR
            # copies (e.g. two interleaved gate channels in a batched MLP).
            views_for_rows=[affine_float_view(i) for i in n.inputs]
            chunk=1;cut=len(out.shape)
            if all(view is not None for view in views_for_rows):
                for axis in reversed(range(len(out.shape))):
                    if out.shape[axis]>1 and any(view[2][axis]!=chunk for view in views_for_rows):break
                    chunk*=out.shape[axis];cut=axis
                aligned=all(view[1]%16==0 and all(dim<=1 or step%16==0
                    for dim,step in zip(out.shape[:cut],view[2][:cut])) for view in views_for_rows)
                if 16<=chunk<out.size and chunk%16==0 and aligned:
                    rows=out.size//chunk;pointers=[]
                    for view in views_for_rows:
                        offset=map_expr(AffineMap(out.shape[:cut],tuple(view[2][:cut]),view[1]),'row')
                        pointers.append(f'({view[0]}+({offset}))')
                    body.append(f'for(uint32_t row=0;row<{rows};row++){{')
                    body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,{pointers[0]},{pointers[1]},&({ref(out.id,f"row*{chunk}")}),{chunk},{op_code}))return -9;')
                    body.append('}')
                    stream_vectors.append(dict(value=out.id,operation=n.op,elements=chunk,rows=rows,
                        copied_inputs=[False,False],layout='contiguous_rows'))
                    continue
            pointers=[];copied=[]
            for argument,field in zip(n.inputs,('stream_x','stream_scales')):
                view=affine_float_view(argument);pointer=contiguous_float_pointer(argument)
                if pointer is None or view is None or view[1]%16:
                    pointer=f'workspace->{field}';loop(out.size,f'{pointer}[i]={ref(argument)};')
                    if field=='stream_x':stream_x_words=max(stream_x_words,out.size)
                    else:stream_scale_words=max(stream_scale_words,out.size)
                    copied.append(True)
                else:copied.append(False)
                pointers.append(pointer)
            body.append(f'if(tiny3tpu_stream_vector(backend?backend->user:0,{pointers[0]},{pointers[1]},&({ref(out.id,"0")}),{out.size},{op_code}))return -9;')
            stream_vectors.append(dict(value=out.id,operation=n.op,elements=out.size,rows=1,copied_inputs=copied))
        elif n.op=='w8a24_projection':
            x,weight,scale=[p.values[i] for i in n.inputs];m,k=x.shape;cols=weight.shape[0]
            xp=contiguous_float_pointer(x.id);sp=contiguous_float_pointer(scale.id)
            xv=affine_float_view(x.id);sv=affine_float_view(scale.id)
            if xp is None or xv is None or xv[1]%16:
                stream_x_words=max(stream_x_words,x.size);xp='workspace->stream_x'
                loop(x.size,f'workspace->stream_x[i]={ref(x.id)};')
            if sp is None or sv is None or sv[1]%16:
                stream_scale_words=max(stream_scale_words,scale.size);sp='workspace->stream_scales'
                loop(scale.size,f'workspace->stream_scales[i]={ref(scale.id)};')
            prepared=n.params.get('prepacked_w')
            if prepared:wp=f'((const int8_t*)inputs[{prepared[0]}])'
            else:
                weights=static_value(weight.id)
                if weights is None:
                    raise ProgramError('stream projection runtime weights require prepack_inputs for the immutable source')
                wp=f'{symbol}_stream_weights_{out.id}'
                declarations.append(f'_Alignas(64) static const int8_t {wp}[{weight.size}]={{'+','.join(map(str,weights.ravel().tolist()))+'};')
                packed_constant_bytes+=weight.size
            body.append(f'if(tiny3tpu_stream_projection(backend?backend->user:0,{xp},{wp},{sp},&({ref(out.id,"0")}),{m},{k},{cols}))return -7;')
            stream_projections.append(dict(value=out.id,shape_mkn=[m,k,cols],prepared_weight_input=prepared[0] if prepared else None,
                                           copied_activation=xp=='workspace->stream_x',copied_scales=sp=='workspace->stream_scales'))
        elif n.op=='matmul':
            lhs,rhs=[p.values[i] for i in n.inputs];m,k=lhs.shape[-2:];cols=rhs.shape[-1]
            batches=lhs.shape[0] if len(lhs.shape)==3 else 1
            body.append(f'for(uint32_t batch=0;batch<{batches};batch++){{')
            if devices[out.id]=='stream_float':
                av,bv=affine_float_view(lhs.id),affine_float_view(rhs.id)
                original_m,original_cols=m,cols
                def matrix_storage(view,rows,columns):
                    if view is None:return None
                    steps=view[2]
                    if (rows==1 or steps[-2]==columns) and (columns==1 or steps[-1]==1):return 0
                    if (rows==1 or steps[-2]==1) and (columns==1 or steps[-1]==rows):return 1
                    return None
                def transpose_view(view):
                    return None if view is None else (view[0],view[1],view[2][:-2]+[view[2][-1],view[2][-2]])
                swapped_a,swapped_b=transpose_view(bv),transpose_view(av)
                # The same K-ordered scalar products can compute C^T=B^T A^T.
                # Compare dispatch/slot costs and preserve the chosen physical
                # result layout in all subsequent views instead of copying C.
                original_cost=m*(16*((cols+15)//16)*k+(k*cols+15)//16+128)
                swapped_cost=cols*(16*((m+15)//16)*k+(k*m+15)//16+128)
                swap=(m<=4096 and m*k<=65536 and swapped_a is not None and
                      (k==1 or swapped_a[2][-1]==1) and matrix_storage(swapped_b,k,m) is not None and
                      (av is None or (k>1 and av[2][-1]!=1) or swapped_cost<original_cost))
                if swap:
                    av,bv=swapped_a,swapped_b;m,cols=cols,m
                    shape=out.shape
                    physical_float_layouts[out.id]=AffineMap(shape,((original_m*original_cols,1,original_m)
                        if len(shape)==3 else (1,original_m)))
                # Each descriptor begins at a 64-byte boundary, including
                # later rows and batches. Explicit staging handles odd shapes.
                def aligned_vectors(view,row_count):
                    return (view is not None and view[1]%16==0 and
                            (len(view[2])!=3 or batches==1 or view[2][0]%16==0) and
                            (row_count==1 or view[2][-2]%16==0))
                direct_a=aligned_vectors(av,m) and (k==1 or av[2][-1]==1)
                transposed=matrix_storage(bv,k,cols) if aligned_vectors(bv,1) else None
                if transposed is None:
                    stream_scale_words=max(stream_scale_words,k*cols);bp='workspace->stream_scales';transposed=0
                    source=(ref(lhs.id,f"batch*{original_m*k}+(i%{cols})*{k}+i/{cols}") if swap else
                            ref(rhs.id,f"batch*{k*cols}+i"))
                    loop(k*cols,f'workspace->stream_scales[i]={source};')
                else:
                    pointer,offset,steps=bv;batch_step=steps[0] if len(steps)==3 else 0
                    bp=f'({pointer}+{offset}+batch*{batch_step})'
                body.append(f'for(uint32_t row=0;row<{m};row++){{')
                if not direct_a:
                    stream_x_words=max(stream_x_words,k);ap='workspace->stream_x'
                    source=(ref(rhs.id,f"batch*{k*original_cols}+i*{original_cols}+row") if swap else
                            ref(lhs.id,f"batch*{m*k}+row*{k}+i"))
                    loop(k,f'workspace->stream_x[i]={source};')
                else:
                    pointer,offset,steps=av;batch_step=steps[0] if len(steps)==3 else 0
                    ap=f'({pointer}+{offset}+batch*{batch_step}+row*{steps[-2]})'
                output_pointer=(f'&w[{offsets[out.id]}+batch*{m*cols}+row*{cols}].f' if swap else
                                f'&({ref(out.id,f"batch*{m*cols}+row*{cols}")})')
                copy_output=(m>1 or batches>1) and cols%16!=0
                if copy_output:stream_y_words=max(stream_y_words,cols)
                device_output='workspace->stream_y' if copy_output else output_pointer
                body.append(f'if(tiny3tpu_stream_f32_gemv(backend?backend->user:0,{ap},{bp},{device_output},{k},{cols},{transposed}))return -8;')
                if copy_output:loop(cols,f'({output_pointer})[i]=workspace->stream_y[i];')
                body.append('}')
                stream_float_matmuls.append(dict(value=out.id,shape_mkn=[original_m,k,original_cols],physical_shape_mkn=[m,k,cols],batches=batches,
                    copied_output=copy_output,copied_activation=not direct_a,copied_weights=bp=='workspace->stream_scales',weight_transposed=bool(transposed),transposed_output=swap))
            elif devices[out.id]=='tpu':
                max_packed=max(max_packed,m*k+k*cols);max_accum=max(max_accum,m*cols)
                lhs_static=static_value(lhs.id) if prepack_constants and target.qgemm else None
                rhs_static=static_value(rhs.id) if prepack_constants and target.qgemm else None
                def packed_operand(value, is_a):
                    nonlocal packed_constant_bytes
                    if value is None:return None
                    matrices=value.reshape((-1,)+value.shape[-2:]) if value.ndim==3 else value.reshape((1,)+value.shape)
                    rows,inner=((matrices.shape[-2],matrices.shape[-1]) if is_a
                                else (matrices.shape[-1],matrices.shape[-2]))
                    kt=(inner+3)//4;rt=(rows+3)//4;words_per_batch=rt*kt*4
                    words=[]
                    for matrix in matrices:
                        for tile_row in range(rt):
                            for tile_k in range(kt):
                                for lane in range(4):
                                    word=0
                                    if is_a:
                                        for k_lane in range(4):
                                            row=tile_row*4+lane;kpos=tile_k*4+k_lane
                                            byte=int(matrix[row,kpos])&255 if row<rows and kpos<inner else 0
                                            word|=byte<<(8*k_lane)
                                    else:
                                        kpos=tile_k*4+lane
                                        for col_lane in range(4):
                                            col=tile_row*4+col_lane
                                            byte=int(matrix[kpos,col])&255 if kpos<inner and col<rows else 0
                                            word|=byte<<(8*col_lane)
                                    words.append(word)
                    raw=np.asarray(words,dtype=np.uint32).tobytes()
                    key=(is_a,tuple(value.shape),raw)
                    if key not in packed_constants:
                        name=f'packed{len(packed_constants)}';packed_constants[key]=name
                        items=np.frombuffer(raw,dtype=np.uint32)
                        declarations.append(f'static const uint32_t {name}[{len(items)}]={{'+','.join(f'{int(x)}U' for x in items)+'};')
                        packed_constant_bytes+=len(raw)
                    return packed_constants[key],words_per_batch
                packed_a=packed_operand(lhs_static,True)
                packed_b=packed_operand(rhs_static,False)
                def prepared_operand(role):
                    entry=n.params.get('prepacked_'+role)
                    return (f'((const uint32_t*)inputs[{entry[0]}])',entry[1]) if entry else None
                packed_a=packed_a or prepared_operand('a')
                packed_b=packed_b or prepared_operand('b')
                if packed_a or packed_b:packed_matmuls+=1
                specialized = specialize_matmuls and target.mmio_kernels and k <= 131071
                if specialized:
                    name=f'{symbol}_mmio_{out.id}'
                    # Projections with the same shape/layout share machine
                    # code. Workspace bases and packed constant pointers vary
                    # per invocation; all tiling and lane decisions stay fixed.
                    def contiguous(vid):
                        base=root(vid)
                        return base not in views and base not in borrowed and p.values[base].data is None
                    shared=(packed_a or contiguous(lhs.id)) and (packed_b or contiguous(rhs.id))
                    context=f'{symbol}_mmio_context context={{w,batch'+(',inputs' if uses_input_context else '')+'};'
                    kernel_ref=(lambda vid,index:ref(vid,index).replace('inputs[','context->inputs[')) if uses_input_context else ref
                    def in_context(packed):
                        return (packed[0].replace('inputs[','context->inputs['),packed[1]) if packed else None
                    kernel_pa=in_context(packed_a);kernel_pb=in_context(packed_b)
                    key=None
                    if shared:
                        key=(m,k,cols,bool(packed_a),bool(packed_b))
                        def base(vid,size):return f'w+{offsets[root(vid)]}+batch*{size}'
                        pa=f'{packed_a[0]}+batch*{packed_a[1]}' if packed_a else '0'
                        pb=f'{packed_b[0]}+batch*{packed_b[1]}' if packed_b else '0'
                        ap='0' if packed_a else base(lhs.id,m*k)
                        bp='0' if packed_b else base(rhs.id,k*cols)
                        context=f'{symbol}_mmio_operands context={{{ap},{bp},{base(out.id,m*cols)},{pa},{pb}}};'
                        def kernel_ref(vid,index):
                            # Use formal operand roles, even when A and B are
                            # the same SSA value. The shared body must also
                            # work for a later call with distinct operands.
                            field=('lhs','rhs','output')[vid]
                            return f'{field}_data[{index}].i'
                        kernel_pa=('packed_lhs',packed_a[1]) if packed_a else None
                        kernel_pb=('packed_rhs',packed_b[1]) if packed_b else None
                    if key is not None and key in mmio_kernel_cache:
                        name,details=mmio_kernel_cache[key]
                    else:
                        context_type=f'{symbol}_mmio_operands' if shared else f'{symbol}_mmio_context'
                        operand_ids=(0,1,2) if shared else (lhs.id,rhs.id,out.id)
                        kernel,details=emit_mmio_kernel(name,context_type,f'{symbol}_word',
                            m,k,cols,*operand_ids,kernel_ref,kernel_pa,kernel_pb,
                            batch_expression='0U' if shared else 'context->batch',base_pointers=bool(shared),
                            schedule_policy=target.mmio_schedule)
                        mmio_kernels.append(kernel)
                        if key is not None:mmio_kernel_cache[key]=(name,details)
                    specialized_matmuls.append(dict(value=out.id,shape_mkn=[m,k,cols],**details))
                    body.append('if(!backend)return -5;')
                    body.append(context)
                    body.append('int kernel_status=TINY3TPU_MMIO_KERNEL_UNSUPPORTED;')
                    body.append(f'if(backend->run_mmio_kernel)kernel_status=backend->run_mmio_kernel(backend->user,{name},&context);')
                    body.append('if(kernel_status!=0&&kernel_status!=TINY3TPU_MMIO_KERNEL_UNSUPPORTED)return -5;')
                    body.append('if(kernel_status==TINY3TPU_MMIO_KERNEL_UNSUPPORTED){')
                if packed_a or packed_b:
                    pa=f'{packed_a[0]}+batch*{packed_a[1]}' if packed_a else '0'
                    pb=f'{packed_b[0]}+batch*{packed_b[1]}' if packed_b else '0'
                    body.append('if(!backend)return -5;')
                    body.append('if(backend->run_packed){')
                    if not packed_a:loop(m*k,f'workspace->packed[i]=(int8_t){ref(lhs.id,f"batch*{m*k}+i")};')
                    if not packed_b:loop(k*cols,f'workspace->packed[{m*k}+i]=(int8_t){ref(rhs.id,f"batch*{k*cols}+i")};')
                    raw_a='0' if packed_a else 'workspace->packed'
                    raw_b='0' if packed_b else f'workspace->packed+{m*k}'
                    body.append(f'if(backend->run_packed(backend->user,{raw_a},{raw_b},{pa},{pb},workspace->accum,{m},{k},{cols}))return -5;')
                    body.append('}else{if(!backend->run)return -5;')
                    loop(m*k,f'workspace->packed[i]=(int8_t){ref(lhs.id,f"batch*{m*k}+i")};')
                    loop(k*cols,f'workspace->packed[{m*k}+i]=(int8_t){ref(rhs.id,f"batch*{k*cols}+i")};')
                    body.append(f'if(backend->run(backend->user,workspace->packed,workspace->packed+{m*k},workspace->accum,{m},{k},{cols}))return -5;}}')
                else:
                    body.append('if(!backend||!backend->run)return -5;')
                    loop(m*k,f'workspace->packed[i]=(int8_t){ref(lhs.id,f"batch*{m*k}+i")};')
                    loop(k*cols,f'workspace->packed[{m*k}+i]=(int8_t){ref(rhs.id,f"batch*{k*cols}+i")};')
                    body.append(f'if(backend->run(backend->user,workspace->packed,workspace->packed+{m*k},workspace->accum,{m},{k},{cols}))return -5;')
                loop(m*cols,f'{ref(out.id,f"batch*{m*cols}+i")}=workspace->accum[i];')
                if specialized:body.append('}')
            else:
                typ='float' if out.dtype=='float32' else 'int32_t'
                body.append(f'for(uint32_t i=0;i<{m};i++)for(uint32_t j=0;j<{cols};j++){{{typ} sum=0;for(uint32_t t=0;t<{k};t++)sum+={ref(lhs.id,f"batch*{m*k}+i*{k}+t")}*{ref(rhs.id,f"batch*{k*cols}+t*{cols}+j")};{ref(out.id,f"batch*{m*cols}+i*{cols}+j")}=sum;}}')
            body.append('}')
        elif n.op=='tpu_affine':
            body.append('if(!backend||!backend->run)return -5;')
            k=len(n.inputs);cols=out.shape[1];digits=n.params['digits'];scale=1<<n.params['fraction_bits']
            for g,group in enumerate(n.params['groups']):
                rows=len(group['rows']);max_packed=max(max_packed,rows*digits*k);max_accum=max(max_accum,rows*digits*cols)
                wname=f'tpu_weights_{n.output}_{g}';flat=np.asarray(group['weights']).ravel()
                declarations.append(f'static const int8_t {wname}[{len(flat)}]={{'+','.join(map(str,flat))+'};')
                body.append('{')
                rowmap=map_expr(group['rows'])
                for c,vid in enumerate(n.inputs):
                    source=ref(vid,rowmap)
                    loop(rows,f'float scaled={source}*{float(scale).hex()}f;if(!t3p_finite(scaled)||scaled>=2147483520.f||scaled< -2147483520.f)return -4;int32_t remain=(int32_t)(scaled+(scaled<0?-.5f:.5f));for(uint32_t digit=0;digit<{digits};digit++){{int32_t low=(int32_t)(((uint32_t)remain+128U)&255U)-128;workspace->packed[(digit*{rows}+i)*{k}+{c}]=(int8_t)low;remain=(remain-low)/256;}}if(remain)return -4;')
                body.append(f'if(backend->run(backend->user,workspace->packed,{wname},workspace->accum,{rows*digits},{k},{cols}))return -5;')
                for c in range(cols):
                    terms='+'.join(f'((int64_t)workspace->accum[({d*rows}+i)*{cols}+{c}]*INT64_C({256**d}))' for d in range(digits))
                    loop(rows,f'{ref(out.id,f"({rowmap})*{cols}+{c}")}=(float)({terms})/{float(scale).hex()}f;')
                body.append('}')
        elif n.op=='index':loop(out.size,f'{dest}={ref(n.inputs[0],map_expr(n.params["map"]))};')
        elif n.op=='reduce_sum':
            loop(out.size,f'{dest}=0;')
            destination=ref(out.id,map_expr(n.params['map']))
            loop(p.values[n.inputs[0]].size,f'{destination}={addition(destination,ref(n.inputs[0]),out.dtype)};')
        elif n.op=='scatter-add':
            loop(out.size,f'{dest}={ref(n.inputs[0])};')
            target_index=map_expr(n.params['map']);destination=ref(out.id,'t')
            loop(len(n.params['map']),f'int32_t t={target_index};if(t>=0) {destination}={addition(destination,ref(n.inputs[1]),out.dtype)};')
        elif n.op in ('concatenate','stack'):
            labels=[];start=0
            for vid in n.inputs:
                v=p.values[vid];labels.append(np.arange(start,start+v.size).reshape(v.shape));start+=v.size
            mapping=(np.concatenate if n.op=='concatenate' else np.stack)(labels,axis=n.params['axis']).ravel();start=0
            for vid in n.inputs:
                size=p.values[vid].size;targets=np.empty(size,np.int32)
                for target_index,source in enumerate(mapping):
                    if start<=source<start+size:targets[source-start]=target_index
                loop(size,f'{ref(out.id,map_expr(targets))}={ref(vid)};');start+=size
        elif n.op=='exp' and devices[out.id]=='cordic':
            loop(out.size,f'float value;if(t3p_cordic_exp({a[0]},&value))return -6;{dest}=value;')
        else:
            loop(out.size,f'{dest}={element_expr(n,a)};')
    def output_pointer(vid):
        vid=root(vid);v=p.values[vid]
        if v.dtype=='float32':
            pointer=contiguous_float_pointer(vid)
            if pointer is not None:return pointer
        if storage_root(vid) in physical_float_layouts:return None
        if vid in views:
            mapping=views[vid].params['map'];parent=output_pointer(views[vid].inputs[0])
            if parent is None:return None
            if isinstance(mapping,range) and mapping.step==1:return f'({parent}+{mapping.start})'
            if identity_map(mapping):return parent
            return None
        if v.data is not None:
            cname=const_names[vid]
            if cname in splat_constants and v.size>1:return None
            return f'&{cname}[0]'
        if vid in borrowed:return f'((const {ctypes[v.dtype]}*)inputs[{borrowed[vid]}])'
        if np.dtype(v.dtype).itemsize!=4 and v.size>1:return None
        return f'&({ref(vid,"0")})'
    borrowed_outputs=[]
    for index,vid in enumerate(p.outputs):
        v=p.values[vid];pointer=output_pointer(vid)
        borrowed_outputs.append(dict(index=index,contiguous=pointer is not None))
        if pointer is not None:body.append(f'if(output_views)output_views[{index}]={pointer};else{{')
        body.append(f'if(!outputs||!outputs[{index}])return -1;')
        loop(v.size,f'(({ctypes[v.dtype]}*)outputs[{index}])[i]={ref(vid)};')
        if pointer is not None:body.append('}')
        else:body.append(f'if(output_views)output_views[{index}]=outputs[{index}];')
    high=max(1,high)
    guard=symbol.upper()+'_GENERATED_PROGRAM_H'
    header=[f'#ifndef {guard}',f'#define {guard}','#include <stdint.h>','#include "tiny3tpu_program_math.h"','#include "tiny3tpu_runtime.h"']
    if mmio_kernels:header.append('#include "tiny3tpu_mmio_backend.h"')
    if math_mode=='libm':header.append('#include <math.h>')
    if target.cordic_exp:header.append('#include "tiny3tpu_cordic.h"')
    if stream_projections or stream_float_matmuls or stream_vectors or stream_copies or stream_update_rows:header.append('#include "tiny3tpu_projection_backend.h"')
    # Staging precedes values so all DMA float buffers start at a 64-byte
    # offset when the caller provides a 64-byte aligned workspace base.
    stream_x_words=(stream_x_words+15)//16*16;stream_scale_words=(stream_scale_words+15)//16*16;stream_y_words=(stream_y_words+15)//16*16
    stream_fields=(f'float stream_x[{stream_x_words}];' if stream_x_words else '')+(f'float stream_scales[{stream_scale_words}];' if stream_scale_words else '')+(f'float stream_y[{stream_y_words}];' if stream_y_words else '')
    header += nested_headers
    header += [f'#define {symbol.upper()}_INPUT_COUNT {len(p.inputs)}',f'#define {symbol.upper()}_OUTPUT_COUNT {len(p.outputs)}',f'#define {symbol.upper()}_WORKSPACE_WORDS {high}',
               f'typedef union {{float f;int32_t i;uint32_t u;}} {symbol}_word;',
               f'typedef struct {{'+stream_fields+f'{symbol}_word values[{high}];int8_t packed[{max_packed}];int32_t accum[{max_accum}];'+''.join(loop_fields)+f'}} {symbol}_workspace;']
    if mmio_kernels:header.append(f'typedef struct {{{symbol}_word *w;uint32_t batch;'+
                                  ('const void *const *inputs;' if uses_input_context else '')+f'}} {symbol}_mmio_context;')
    if mmio_kernels:header.append(f'typedef struct {{{symbol}_word *lhs,*rhs,*output;'
                                 f'const uint32_t *packed_a,*packed_b;}} {symbol}_mmio_operands;')
    for kind,ids in (('INPUT',p.inputs),('OUTPUT',p.outputs)):
        for index,vid in enumerate(ids):
            header.append(f'#define {symbol.upper()}_{kind}_{index}_ELEMENTS {p.values[vid].size}')
    text='\n'.join(header+declarations+mmio_kernels+[f'static inline int {symbol}_run_impl(const void *const *inputs,void *const *outputs,{symbol}_workspace *workspace,const tiny3tpu_qgemm_backend *backend,const void **output_views) {{',
            f'{symbol}_word *w=workspace?workspace->values:0;(void)w;(void)backend;(void)inputs;']+body+['return 0;}',
            f'static inline int {symbol}_run(const void *const *inputs,void *const *outputs,{symbol}_workspace *workspace,const tiny3tpu_qgemm_backend *backend) {{return {symbol}_run_impl(inputs,outputs,workspace,backend,0);}}',
            '/* Borrowed outputs remain valid only while inputs and workspace stay alive and unchanged. Use separate workspaces for subsequent calls that consume these views. Noncontiguous outputs use caller-provided fallback buffers. */',
            f'static inline int {symbol}_run_borrowed(const void *const *inputs,void *const *fallback_outputs,const void **output_views,{symbol}_workspace *workspace,const tiny3tpu_qgemm_backend *backend) {{if(!output_views)return -1;return {symbol}_run_impl(inputs,fallback_outputs,workspace,backend,output_views);}}',
            '#endif',''])
    # Internal tables must also be namespaced so multiple programs share a translation unit.
    text=re.sub(r'\b(k[0-9]+|map[0-9]+|packed[0-9]+|tpu_weights_[0-9]+_[0-9]+)\b',lambda m:symbol+'_'+m[0],text)
    memory={'workspace_bytes':high*4+((max_packed+3)//4)*4+max_accum*4+loop_bytes+4*(stream_x_words+stream_scale_words+stream_y_words),
            'constant_bytes':sum(len(k[1]) for k in constants)+sum(r['constant_bytes'] for r in nested_reports),
            'map_bytes':sum(len(k)*4 for k in map_cache)+sum(r['map_bytes'] for r in nested_reports),
            'tpu_weight_bytes':sum(len(g['weights'])*len(g['weights'][0]) for n in nodes if n.op=='tpu_affine' for g in n.params['groups'])+sum(r['tpu_weight_bytes'] for r in nested_reports),
            'packed_constant_bytes':packed_constant_bytes+sum(r['packed_constant_bytes'] for r in nested_reports),
            'packed_matmuls':packed_matmuls+sum(r['packed_matmuls'] for r in nested_reports),
            'source_bytes':len(text)}
    if target.workspace_limit_bytes is not None and memory['workspace_bytes']>target.workspace_limit_bytes:
        raise ProgramError(f'{target.name}: workspace requires {memory["workspace_bytes"]} bytes, limit is {target.workspace_limit_bytes}')
    report={**memory,'output_views':borrowed_outputs,'borrow_inputs':borrow_inputs,'input_prepacking':input_prepacking,
        'borrowed_input_bytes':sum(p.values[i].size*np.dtype(p.values[i].dtype).itemsize for i in borrowed),
        'specialized_matmuls':specialized_matmuls,'specialized_kernel_count':len(mmio_kernels),
        'stream_projections':stream_projections,
        'stream_float_matmuls':stream_float_matmuls,
        'stream_vectors':stream_vectors,'stream_copies':stream_copies,'stream_update_rows':stream_update_rows,
        'physical_float_layouts':{str(i):map_spec(mapping) for i,mapping in physical_float_layouts.items()},
        'fusion':{'groups':len(groups),'eliminated_arrays':len(inlined),'index_views':len(views)},
        'placement':placement,'regions':nested_reports,'signature':{
        name:[{'id':i,'dtype':p.values[i].dtype,'shape':p.values[i].shape,'bytes':p.values[i].size*np.dtype(p.values[i].dtype).itemsize} for i in ids]
        for name,ids in (('inputs',p.inputs),('outputs',p.outputs))}}
    if path is None:return text,report
    Path(path).write_text(text)
    return report
