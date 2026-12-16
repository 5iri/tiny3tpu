"""Persistent runtime operand layouts for the existing packed-row TPU ABI.

The logical inputs remain available for non-matmul consumers and legacy
backends. Extra uint32 inputs contain immutable, caller-owned packed views.
Preparing them is a model-loading operation, outside token inference.
"""
import json
import math
import hashlib
import numpy as np
from ._schedule import ProgramError
from .indexing import AffineMap, ComposedMap, compose_maps, strides


class PreparedInputCache:
    """Share identical prepared buffers across programs, e.g. prefill/decode.

    Source contents are hashed at preparation time, so changed weights cannot
    accidentally reuse stale buffers. No hashing occurs in generated inference.
    Clear the cache when unloading a model to release its packed storage.
    """
    def __init__(self):self.buffers={};self.hits=0;self.misses=0
    @property
    def bytes(self):return sum(a.nbytes for a in self.buffers.values())
    def clear(self):self.buffers.clear();self.hits=0;self.misses=0


def map_spec(mapping):
    if isinstance(mapping,range):
        return dict(kind='range',start=mapping.start,stop=mapping.stop,step=mapping.step)
    if isinstance(mapping,AffineMap):
        return dict(kind='affine',shape=list(mapping.shape),steps=list(mapping.steps),offset=mapping.offset)
    if isinstance(mapping,ComposedMap):
        return dict(kind='composed',outer=map_spec(mapping.outer),inner=map_spec(mapping.inner))
    return dict(kind='table',indices=list(map(int,mapping)))


def evaluate_map(spec,index):
    """Evaluate only the requested chunk, never allocate an entire weight map."""
    kind=spec['kind']
    if kind=='range':return spec['start']+spec['step']*index
    if kind=='affine':
        out=np.full(index.shape,spec['offset'],dtype=np.int64)
        for dim,stride,step in zip(spec['shape'],strides(spec['shape']),spec['steps']):
            if dim>1 and step:out+=(index//stride)%dim*step
        return out
    if kind=='composed':return evaluate_map(spec['outer'],evaluate_map(spec['inner'],index))
    if kind=='table':return np.asarray(spec['indices'],dtype=np.int64)[index]
    raise ProgramError(f'unknown prepared input map {kind}')


def add_prepacked_inputs(plan,placement,selected):
    """Append explicit physical inputs and annotate eligible matrix operands.

    Only index/reshape paths rooted in explicitly selected INT8 inputs qualify.
    Arbitrary computations and runtime-loop captures are deliberately excluded.
    Repeated consumers of the same physical representation share one input.
    """
    original=len(plan.inputs)
    if len(set(selected))!=len(selected):raise ProgramError('duplicate prepack_inputs index')
    if any(type(i) is not int or not 0<=i<original for i in selected):
        raise ProgramError('prepack_inputs must contain valid logical input indices')
    if any(plan.values[plan.inputs[i]].dtype!='int8' for i in selected):
        raise ProgramError('prepack_inputs requires INT8 inputs')
    selected_ids={plan.inputs[i]:i for i in selected}
    producers={n.output:n for n in plan.nodes}
    def source(vid):
        if vid in selected_ids:return selected_ids[vid],range(plan.values[vid].size)
        n=producers.get(vid)
        if n is None or n.op!='index':return None
        parent=source(n.inputs[0])
        return None if parent is None else (parent[0],compose_maps(parent[1],n.params['map']))
    devices={p['value']:p['device'] for p in placement}
    entries=[];deduplicated={}
    for node in plan.nodes:
        if node.op=='w8a24_projection' and devices[node.output]=='stream':operands=[('w',node.inputs[1])]
        elif node.op=='matmul' and devices[node.output]=='tpu':operands=list(zip(('a','b'),node.inputs))
        else:continue
        for role,vid in operands:
            value=plan.values[vid]
            if value.dtype!='int8':continue
            origin=source(vid)
            if origin is None:continue
            index,mapping=origin
            shape=value.shape;batches=shape[0] if len(shape)==3 else 1
            rows,inner=shape[-2:] if role=='a' else (shape[-1],shape[-2])
            per_batch=(math.prod(shape)//4 if role=='w' else ((rows+3)//4)*((inner+3)//4)*4)
            spec=map_spec(mapping)
            key=json.dumps([index,role,shape,spec],sort_keys=True)
            if key not in deduplicated:
                physical_index=len(plan.inputs)
                physical_id=plan.value((batches*per_batch,),'uint32')
                plan.inputs.append(physical_id)
                entry=dict(input_index=physical_index,source_input=index,role=role,
                           logical_shape=list(shape),map=spec,words_per_batch=per_batch,
                           words=batches*per_batch,bytes=batches*per_batch*4,consumers=[])
                entries.append(entry);deduplicated[key]=entry
            entry=deduplicated[key];entry['consumers'].append(node.output)
            node.params['prepacked_'+role]=(entry['input_index'],per_batch)
    streaming=any(e['role']=='w' for e in entries)
    return dict(version=2 if streaming else 1,layout='tiny3tpu-prepared-v2' if streaming else 'tiny3tpu-packed-row-v1',logical_input_count=original,
                selected_inputs=list(selected),buffers=entries,
                total_bytes=sum(e['bytes'] for e in entries),
                contract='Packed buffers must match immutable logical inputs and stay alive for every run.')


def prepare_inputs(report,inputs,*,chunk_words=65536,cache=None,alias_identity=False):
    """Return logical inputs plus their packed representations for this program.

    Call once per weight set. Reuse the returned packed arrays while replacing
    only non-selected logical inputs (tokens, activations and cache) per step.
    Original arrays are retained for embedding lookup and fallback execution.
    With alias_identity=True, already output-major streaming weights share the
    original immutable byte storage through a uint32 view. Other layouts keep
    the existing copy/permutation behavior; this never changes the generated ABI.
    """
    prep=report['input_prepacking']
    if (prep['version'],prep['layout']) not in ((1,'tiny3tpu-packed-row-v1'),(2,'tiny3tpu-prepared-v2')):
        raise ProgramError('unsupported prepared-input ABI')
    if len(inputs)!=prep['logical_input_count']:raise ProgramError('logical input count mismatch')
    if type(chunk_words) is not int or chunk_words<1:raise ProgramError('chunk_words must be positive')
    if cache is not None and not isinstance(cache,PreparedInputCache):raise ProgramError('cache must be PreparedInputCache')
    result=list(inputs);digests={}
    for a,s in zip(result,report['signature']['inputs']):
        if np.shape(a)!=tuple(s['shape']) or str(np.asarray(a).dtype)!=s['dtype']:
            raise ProgramError('logical input shape or dtype mismatch')
    for entry in prep['buffers']:
        if entry['input_index']!=len(result):raise ProgramError('noncontiguous prepared-input manifest')
        original_source=np.asarray(inputs[entry['source_input']])
        source=original_source.ravel()
        spec=entry['map']
        identity=(spec==dict(kind='range',start=0,stop=source.size,step=1) or
                  (spec.get('kind')=='affine' and spec.get('offset')==0 and
                   math.prod(spec['shape'])==source.size and
                   all(dim==1 or actual==expected for dim,actual,expected in
                       zip(spec['shape'],spec['steps'],strides(spec['shape'])))))
        if (alias_identity and entry['role']=='w' and identity and
                original_source.flags.c_contiguous and original_source.dtype==np.int8 and
                source.nbytes==entry['bytes'] and source.nbytes%4==0):
            packed=source.view(np.dtype('<u4'))
            packed.flags.writeable=False
            result.append(packed)
            continue
        cache_key=None
        if cache is not None:
            source_id=entry['source_input']
            if source_id not in digests:
                digests[source_id]=hashlib.sha256(np.ascontiguousarray(source).view(np.uint8)).hexdigest()
            cache_key=(digests[source_id],json.dumps({k:entry[k] for k in ('role','logical_shape','map','words')},sort_keys=True))
            if cache_key in cache.buffers:
                cache.hits+=1;result.append(cache.buffers[cache_key]);continue
            cache.misses+=1
        shape=entry['logical_shape'];rows,inner=shape[-2:] if entry['role']=='a' else (shape[-1],shape[-2])
        kt=(inner+3)//4;per_batch=entry['words_per_batch'];matrix_elements=math.prod(shape[-2:])
        packed=np.empty(entry['words'],dtype=np.dtype('<u4'))
        for start in range(0,len(packed),chunk_words):
            index=np.arange(start,min(start+chunk_words,len(packed)),dtype=np.int64)
            local=index%per_batch;batch=index//per_batch
            row=(local//(kt*4))*4
            k=(local//4)%kt*4
            word=np.zeros(index.shape,dtype=np.uint32)
            for lane in range(4):
                if entry['role']=='w':
                    logical=index*4+lane;valid=np.ones(index.shape,dtype=bool)
                elif entry['role']=='a':
                    r=row+local%4;t=k+lane;logical=batch*matrix_elements+r*inner+t
                    valid=(r<rows)&(t<inner)
                else:
                    r=row+lane;t=k+local%4;logical=batch*matrix_elements+t*rows+r
                    valid=(r<rows)&(t<inner)
                mapped=evaluate_map(entry['map'],logical[valid])
                if np.any(mapped<0) or np.any(mapped>=source.size):raise ProgramError('prepared map exceeds source input')
                word[valid]|=source[mapped].astype(np.uint8).astype(np.uint32)<<(lane*8)
            packed[start:start+len(index)]=word
        packed.flags.writeable=False
        if cache is not None:cache.buffers[cache_key]=packed
        result.append(packed)
    return result
