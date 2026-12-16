"""Backend capabilities and legalization, independent of the source frontend."""
from dataclasses import dataclass, asdict, replace
import numpy as np
from ._schedule import ProgramError
from .cost import AffineCostModel, GemmCostModel, SpecializedGemmCostModel
from .indexing import valid_map


CPU_OPS = frozenset(('add', 'add_any', 'sub', 'mul', 'div', 'neg', 'abs', 'sqrt',
    'acos', 'atan2', 'sin', 'cos', 'exp', 'floor', 'min', 'max', 'lt', 'le', 'gt', 'ge', 'eq', 'ne', 'select_n', 'sign',
    'convert_element_type', 'bitcast_convert', 'integer_pow', 'index', 'reduce_sum', 'scatter-add',
    'concatenate', 'stack', 'matmul', 'while', 'gather', 'scatter', 'reduce', 'and', 'or', 'xor', 'not',
    'rsqrt','tanh','round_nearest_even','remainder','dynamic_slice','dynamic_update_slice','reduce_window','shift_right_arithmetic'))


@dataclass(frozen=True)
class Target:
    name: str
    cpu_ops: frozenset = CPU_OPS
    qgemm: bool = False
    cordic_exp: bool = False
    # Worst-case signed int8 dot product must fit the backend's int32 output.
    qgemm_max_k: int = 131071
    libm: bool = True
    workspace_limit_bytes: int | None = None
    affine_cost_model: AffineCostModel | None = None
    gemm_cost_model: GemmCostModel | None = None
    mmio_kernels: bool = False
    specialized_gemm_cost_model: GemmCostModel | None = None
    mmio_schedule: str = 'traffic'
    stream_projection: bool = False
    stream_float_matmul: bool = False
    stream_vector: bool = False

    def __post_init__(self):
        if self.mmio_schedule not in ('traffic', 'launches'):
            raise ValueError('MMIO schedule policy must be traffic or launches')

    def describe(self):
        result = asdict(self)
        result['cpu_ops'] = sorted(self.cpu_ops)
        return result


CPU = Target('portable-c')
KC705 = Target('kc705-cpu-tpu', qgemm=True, libm=False, affine_cost_model=AffineCostModel(), gemm_cost_model=GemmCostModel(), mmio_kernels=True)
# A separate target keeps the RV32 soft-float cost estimates off Rocket's FPU.
# Approximate affine placement stays on the CPU until its transport is measured;
# exact int8 GEMM still uses the existing hardware backend.
KC705_ROCKET = Target('kc705-rocket-tpu', qgemm=True, libm=False)
KC705_CORDIC = replace(KC705, name='kc705-cordic-tpu', cordic_exp=True)
# Requires the matching DIRECT_TPU hardware ABI. Coefficients include measured
# driver work, not just bus latency; the mailbox target stays conservative.
# Approximate affine placement retains its conservative existing cost model.
KC705_DIRECT = replace(KC705, name='kc705-direct-tpu', gemm_cost_model=GemmCostModel(
    name='vexriscv-direct-retained-v1', register_cycles=200., tile_packing_cycles=2000.),
    specialized_gemm_cost_model=SpecializedGemmCostModel())
KC705_DIRECT_CORDIC = replace(KC705_DIRECT, name='kc705-direct-cordic-tpu', cordic_exp=True)
KC705_STREAM = replace(KC705_DIRECT, name='kc705-stream-projection', stream_projection=True)
KC705_STREAM_FLOAT = replace(KC705_STREAM, name='kc705-stream-float',stream_float_matmul=True)
KC705_STREAM_VECTOR = replace(KC705_STREAM_FLOAT,name='kc705-stream-vector',stream_vector=True)


def legalize(program, target, *, math_mode='libm', allow_approximation=False, gemm_policy='auto', specialize_matmuls=True):
    """Verify every operation and return its target placement. Never silently fall back."""
    program.validate()
    if gemm_policy not in ('auto', 'cpu', 'tpu'):
        raise ProgramError('gemm_policy must be auto, cpu or tpu')
    assignments = []
    for number, n in enumerate(program.nodes):
        out = program.values[n.output]
        args = [program.values[i] for i in n.inputs]
        prefix = f'{target.name}: node {number} ({n.op}, value {n.output}, {out.dtype}{out.shape})'

        def require(condition, message):
            if not condition:
                raise ProgramError(f'{prefix}: {message}')

        device = 'cpu'
        decision = {}
        if n.op == 'while':
            require('while' in target.cpu_ops, 'target has no runtime control-flow lowering')
            count=n.params['carry_count']
            require(count==len(n.outputs) and count<=len(args), 'invalid loop carry signature')
            cond,body=n.params['regions']
            require(len(cond.outputs)==1 and cond.values[cond.outputs[0]].dtype=='bool' and
                    cond.values[cond.outputs[0]].shape==(), 'loop condition must return a scalar bool')
            require(len(body.outputs)==count, 'loop body carry count mismatch')
            for i,vid in enumerate(n.outputs):
                result=program.values[vid];bv=body.values[body.outputs[i]]
                require((result.shape,result.dtype)==(args[i].shape,args[i].dtype)==(bv.shape,bv.dtype),
                        'loop carry type mismatch')
            for region in (cond,body):
                legalize(region,target,math_mode=math_mode,allow_approximation=allow_approximation,
                         gemm_policy=gemm_policy,specialize_matmuls=specialize_matmuls)
        elif n.op == 'lookup_linear':
            require(len(args)==2 and len(args[1].shape)==1 and
                    args[0].shape==out.shape and all(a.dtype==out.dtype=='float32' for a in args),
                    'lookup_linear requires F32 coordinates and a 1D table')
            require(2<=args[1].size<=2**24,'lookup_linear table size limit')
        elif n.op in ('softmax_rows','rotary_pairs'):
            require(target.stream_vector,'requires the experimental vector engine')
            require(math_mode=='freestanding' and allow_approximation,'vector math requires explicit freestanding math')
            require(len(args)==(1 if n.op=='softmax_rows' else 2) and len(args[0].shape)==2 and
                    all(a.shape==out.shape and a.dtype==out.dtype=='float32' for a in args),'invalid vector signature')
            require(0<out.shape[1]<=4096 and (n.op!='rotary_pairs' or out.shape[1]%2==0),'invalid vector dimensions')
            device='stream_vector'
        elif n.op in ('rms_norm','rms_norm_direct'):
            require(target.stream_vector,'requires the experimental vector engine')
            require(math_mode=='freestanding' and allow_approximation,'RMSNorm requires explicit freestanding math')
            require(len(args)==2 and len(args[0].shape)==2 and args[1].shape==(args[0].shape[-1],) and
                    out.shape==args[0].shape and all(a.dtype==out.dtype=='float32' for a in args),'invalid RMSNorm signature')
            require(0<args[0].shape[1]<=4096,'RMSNorm vector dimension limit')
            device='stream_vector'
        elif n.op in ('gelu_gate','silu_gate'):
            require(target.stream_vector,'requires the experimental vector engine')
            require(math_mode=='freestanding' and allow_approximation,'activation hardware requires explicit freestanding math')
            require(len(args)==2 and all(a.shape==out.shape and a.dtype==out.dtype=='float32' for a in args),
                    f'{n.op} requires equal F32 tensors')
            require(0<out.size<=65536,f'{n.op} vector dimension limit')
            device='stream_vector'
        elif n.op == 'w8a24_projection':
            require(target.stream_projection, 'requires the experimental streaming projection backend')
            require(len(args)==3, 'projection requires activations, weights, and scales')
            x,w,s=args
            require(x.dtype==s.dtype==out.dtype=='float32' and w.dtype=='int8', 'invalid projection types')
            require(len(x.shape)==len(w.shape)==2 and len(s.shape)==1, 'invalid projection ranks')
            require(x.shape[1]==w.shape[1] and s.shape==(w.shape[0],) and out.shape==(x.shape[0],w.shape[0]),
                    'invalid projection dimensions')
            require(64<=x.shape[1]<=4096 and x.shape[1]%64==0 and 0<w.shape[0]<2**24,
                    'streaming projection dimension limit')
            device='stream'
        elif n.op == 'tpu_affine':
            require(target.qgemm, 'requires an int8 QGEMM backend')
            require(allow_approximation, 'fixed-point affine lowering requires allow_approximation')
            require(out.dtype == 'float32' and len(out.shape) == 2, 'invalid affine result')
            require(0 < len(args) <= target.qgemm_max_k, 'affine K exceeds backend capacity')
            require(all(a.dtype == 'float32' and a.size == out.shape[0] for a in args), 'invalid affine operands')
            require(n.params.get('digits') in (2, 3) and 0 <= n.params.get('fraction_bits', -1) <= 30,
                    'invalid fixed-point encoding')
            rows = []
            for group in n.params.get('groups', []):
                weights = np.asarray(group['weights'])
                require(weights.shape == (len(args), out.shape[1]) and
                        np.all(weights == np.rint(weights)) and np.all(abs(weights) <= 127),
                        'invalid signed int8 coefficients')
                rows.extend(group['rows'])
            require(sorted(rows) == list(range(out.shape[0])), 'affine row groups must cover each row exactly once')
            device = 'tpu'
        else:
            if n.op == 'exp' and target.cordic_exp:
                device = 'cordic'
                require(math_mode == 'freestanding', 'CORDIC requires explicit freestanding math policy')
            if (target.stream_vector and n.op in ('add','mul') and out.dtype=='float32' and
                    16<=out.size<=65536 and all(a.dtype=='float32' and (a.shape==out.shape or a.size==1) for a in args)):
                device='stream_elementwise'
            if n.op == 'matmul':
                require(len(args)==2 and len(args[0].shape) in (2,3) and len(args[1].shape)==len(args[0].shape),
                        'requires two rank-2 or rank-3 operands')
                require(args[0].shape[:-2]==args[1].shape[:-2] and args[0].shape[-1]==args[1].shape[-2] and
                        out.shape==(*args[0].shape[:-2],args[0].shape[-2],args[1].shape[-1]),'incompatible matrix shapes')
                integer = all(a.dtype == 'int8' for a in args) and out.dtype == 'int32'
                floating = all(a.dtype == 'float32' for a in args) and out.dtype == 'float32'
                require(integer or floating, 'supports f32×f32→f32 or i8×i8→i32')
                if floating and target.stream_float_matmul and 0<args[0].shape[-1]<=4096 and 0<args[1].shape[-1]<=4096 and args[1].shape[-2]*args[1].shape[-1]<=65536:
                    device='stream_float'
                    decision=dict(reason='exact sequential F32 accumulation in bulk memory engine')
                if integer:
                    require(args[0].shape[-1] <= target.qgemm_max_k, 'K can overflow int32 accumulation')
                    require(gemm_policy != 'tpu' or target.qgemm, 'forced TPU GEMM requires a QGEMM backend')
                    specialized = specialize_matmuls and target.mmio_kernels and args[0].shape[-1]<=131071
                    specialized_model = specialized and target.specialized_gemm_cost_model is not None
                    model = target.specialized_gemm_cost_model if specialized_model else target.gemm_cost_model
                    # The generic mailbox estimate was calibrated for its
                    # launch-first driver. Repricing it with fewer transfers
                    # can select slower DDR-backed kernels (8x784x60). Keep
                    # that placement baseline until specialization has its own
                    # calibrated model; explicit specialized models follow
                    # the actual generated schedule.
                    schedule_policy = target.mmio_schedule if specialized_model else 'launches'
                    model_options = ({'schedule_policy': schedule_policy}
                                     if isinstance(model, GemmCostModel) else {})
                    estimate = (model.estimate(args[0].shape[-2], args[0].shape[-1], args[1].shape[-1], **model_options)
                                if target.qgemm and model is not None else None)
                    if estimate is not None:
                        batch_count=args[0].shape[0] if len(args[0].shape)==3 else 1
                        estimate=dict(estimate,batch_count=batch_count)
                        for field in ('cpu_cycles','tpu_cycles','launches','operand_word_writes','result_reads','register_transactions_min'):
                            if field in estimate:estimate[field]*=batch_count
                    if target.qgemm and gemm_policy != 'cpu' and (
                            gemm_policy == 'tpu' or 'matmul' not in target.cpu_ops or
                            estimate is None or estimate['profitable']):
                        device = 'tpu'
                    decision = dict(policy=gemm_policy, estimate=estimate,
                                    reason='forced '+gemm_policy if gemm_policy != 'auto' else
                                    'target has no TPU' if not target.qgemm else
                                    'target has no CPU matmul' if 'matmul' not in target.cpu_ops else
                                    'target has no calibrated cost model' if estimate is None else
                                    'estimated complete GEMM cost')
            require(device in ('tpu','cordic') or n.op in target.cpu_ops,
                    'no backend implementation or registered legalization')
            if n.op=='bitcast_convert':
                require(len(args)==1 and args[0].shape==out.shape and
                        args[0].dtype in ('float32','int32','uint32') and out.dtype in ('float32','int32','uint32'),
                        'bitcast_convert currently requires equal-shape 32-bit element types')
            if n.op in ('dynamic_slice','dynamic_update_slice'):
                update=n.op=='dynamic_update_slice';start=2 if update else 1
                require(len(args)==start+len(args[0].shape),'one dynamic slice start per dimension required')
                require(all(a.shape==() and a.dtype in ('int32','uint32') for a in args[start:]),
                        'dynamic slice starts must be scalar 32-bit integers')
                window=args[1].shape if update else tuple(n.params['slice_sizes'])
                require(len(window)==len(args[0].shape) and all(0<a<=b for a,b in zip(window,args[0].shape)),
                        'invalid dynamic slice window')
                require(out.shape==(args[0].shape if update else window) and out.dtype==args[0].dtype,
                        'dynamic slice result shape/type mismatch')
                if update:require(args[1].dtype==out.dtype,'dynamic slice update type mismatch')
            if n.op=='reduce_window':
                require(len(args)==2 and args[1].shape==() and args[0].dtype==args[1].dtype==out.dtype,
                        'invalid reduce_window operands')
                rank=len(args[0].shape);par=n.params
                for key in ('window_dimensions','window_strides','base_dilations','window_dilations'):
                    require(len(par[key])==rank and all(v>0 for v in par[key]),'invalid window dimensions')
                require(len(par['padding'])==rank and all(len(v)==2 for v in par['padding']),'invalid window padding')
                expected=tuple(max(0,(1+(dim-1)*base+sum(pad)-(1+(window-1)*dilation))//step+1)
                               for dim,base,pad,window,dilation,step in zip(args[0].shape,par['base_dilations'],
                               par['padding'],par['window_dimensions'],par['window_dilations'],par['window_strides']))
                require(out.shape==expected,'reduce_window result shape mismatch')
            if n.op in ('gather','scatter'):
                require(len(args)==(2 if n.op=='gather' else 3), 'invalid indexing operands')
                require(args[1].dtype in ('int32','uint32','int8','uint8'), 'indices must be integers')
                require(args[0].dtype==out.dtype, 'indexing result dtype mismatch')
                if n.op=='scatter':
                    require(args[0].shape==out.shape and args[2].dtype==out.dtype,'scatter shape/type mismatch')
            if n.op=='reduce':
                require(len(args)==2 and args[1].shape==() and all(a.dtype==out.dtype for a in args),
                        'reducer requires equal element types and a scalar initializer')
                mapping=n.params['map']
                require(len(mapping)==args[0].size and all(0<=i<out.size for i in mapping),'invalid reduction map')
            if n.op in ('reduce','scatter'):
                reducer=n.params['reducer']
                require(reducer in ('add','mul','min','max','and','or','xor','set','keep'),'unsupported reducer')
                if reducer in ('and','or','xor'):require(out.dtype!='float32','bitwise reducer requires integer or boolean type')
            if n.op in ('sqrt', 'acos', 'atan2', 'sin', 'cos', 'exp','rsqrt','tanh'):
                require(len(args) == (2 if n.op == 'atan2' else 1) and all(a.dtype == out.dtype == 'float32' for a in args), 'requires float32')
                require(math_mode != 'libm' or target.libm, 'target has no libm; explicitly select freestanding math')
                require(math_mode != 'freestanding' or allow_approximation,
                        'freestanding math requires allow_approximation')
            binary = ('add', 'add_any', 'sub', 'mul', 'div', 'atan2', 'min', 'max', 'lt', 'le', 'gt', 'ge', 'eq', 'ne','and','or','xor','remainder','shift_right_arithmetic')
            unary = ('neg', 'abs', 'sqrt', 'acos', 'sin', 'cos', 'exp', 'floor', 'sign', 'convert_element_type', 'integer_pow','not',
                     'rsqrt','tanh','round_nearest_even')
            if n.op in binary + unary + ('select_n',):
                require(len(args) == (2 if n.op in binary else 3 if n.op == 'select_n' else 1), 'wrong operand count')
                require(np.broadcast_shapes(*(a.shape for a in args)) == out.shape, 'invalid elementwise broadcast')
                if n.op in ('lt', 'le', 'gt', 'ge', 'eq', 'ne'):
                    require(out.dtype == 'bool' and args[0].dtype == args[1].dtype, 'invalid comparison types')
                elif n.op == 'select_n':
                    require(args[0].dtype in ('bool', 'int32') and args[1].dtype == args[2].dtype == out.dtype,
                            'select requires a predicate and two equal-typed alternatives')
                elif n.op != 'convert_element_type':
                    require(all(a.dtype == out.dtype for a in args), 'operand/result dtype mismatch')
                    require(out.dtype != 'bool' or n.op in ('and','or','xor','not'), 'boolean arithmetic has no lowering')
                if n.op in ('and','or','xor','not'):require(out.dtype!='float32','bitwise operation requires integer/boolean type')
                if n.op == 'div':
                    require(out.dtype == 'float32', 'integer division semantics have no lowering')
                if n.op == 'floor':require(out.dtype=='float32','floor requires float32')
                if n.op == 'round_nearest_even':require(out.dtype=='float32','round requires float32')
                if n.op == 'remainder':require(out.dtype in ('int32','uint32'),'remainder requires 32-bit integers')
                if n.op == 'shift_right_arithmetic':require(out.dtype=='int32','arithmetic shift requires int32')
                if n.op == 'integer_pow':
                    require(n.params.get('exponent') == 2, 'only exponent 2 is currently legalized')
            if n.op in ('index', 'reduce_sum', 'scatter-add'):
                require(len(args) == (2 if n.op == 'scatter-add' else 1), 'wrong operand count')
                require(all(a.dtype == out.dtype for a in args), 'index/reduction dtype mismatch')
                mapping = n.params.get('map', [])
                count = out.size if n.op == 'index' else args[-1].size
                limit = args[0].size if n.op == 'index' else out.size
                minimum = -1 if n.op == 'scatter-add' else 0
                require(valid_map(mapping,count,limit,minimum),
                        'invalid static index map')
                if n.op == 'scatter-add':
                    require(args[0].shape == out.shape, 'scatter result must match base shape')
                if n.op != 'index':
                    require(out.dtype != 'bool', 'boolean reduction has no lowering')
            if n.op in ('concatenate', 'stack'):
                require(bool(args) and all(a.dtype == out.dtype for a in args), 'incompatible concatenation types')
                try:
                    expected = (np.concatenate if n.op == 'concatenate' else np.stack)(
                        [np.empty(a.shape, dtype=np.uint8) for a in args], axis=n.params['axis']).shape
                except (ValueError, KeyError) as exc:
                    raise ProgramError(f'{prefix}: invalid concatenation shape/axis') from exc
                require(expected == out.shape, 'concatenation result shape mismatch')
        assignments.append({'node': number, 'value': n.output, 'op': n.op, 'device': device, **decision})
    return assignments
