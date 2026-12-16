"""Compile StableHLO text/portable bytecode: python -m tools.program."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
from . import ProgramError, CPU, KC705, KC705_ROCKET, KC705_CORDIC, KC705_DIRECT, KC705_DIRECT_CORDIC, KC705_STREAM, KC705_STREAM_FLOAT, KC705_STREAM_VECTOR, CompileOptions, compile_stablehlo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('-o', '--output', type=Path, required=True)
    parser.add_argument('--target', choices=('cpu', 'kc705', 'kc705-rocket','kc705-cordic','kc705-direct','kc705-direct-cordic','kc705-stream','kc705-stream-float','kc705-stream-vector'), default='cpu')
    parser.add_argument('--symbol', default='t3p')
    parser.add_argument('--entry', default='main')
    parser.add_argument('--math-mode', choices=('libm', 'freestanding'), default='libm')
    parser.add_argument('--allow-approximation', action='store_true')
    parser.add_argument('--affine-offload', action='store_true')
    parser.add_argument('--affine-policy',choices=('auto','force'),default='auto')
    parser.add_argument('--no-fusion',action='store_true')
    parser.add_argument('--gemm-policy',choices=('auto','cpu','tpu'),default='auto',
                        help='exact int8 GEMM placement; auto uses the target cost model')
    parser.add_argument('--no-prepack-constants',action='store_true',
                        help='keep constant TPU matmul operands in the raw fallback layout')
    parser.add_argument('--no-specialize-matmuls',action='store_true',
                        help='disable fixed-shape MMIO kernels for generic-driver comparisons')
    parser.add_argument('--matmul-schedule',choices=('traffic','launches'),default='traffic',
                        help='reduce MMIO traffic including launch overhead (default), or prioritize fewer launches')
    parser.add_argument('--input-fraction-bits', type=int, default=20)
    parser.add_argument('--digits', type=int, default=3)
    parser.add_argument('--coefficient-tolerance', type=float, default=0.)
    parser.add_argument('--workspace-limit', type=int)
    parser.add_argument('--borrow-inputs',action='store_true',
                        help='read inputs in place; caller must keep inputs disjoint from outputs and workspace')
    parser.add_argument('--prepack-input',type=int,action='append',default=[],
                        help='immutable INT8 logical input index; append prepared TPU-layout buffers to the generated ABI')
    parser.add_argument('--common-subexpressions',action='store_true',
                        help='reuse identical pure expressions without floating-point reassociation')
    parser.add_argument('--batch-shared-matmuls',action='store_true',
                        help='combine independent INT8 matmuls sharing weights into unused TPU rows')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    target = {'cpu':CPU,'kc705':KC705,'kc705-rocket':KC705_ROCKET,'kc705-cordic':KC705_CORDIC,
              'kc705-direct':KC705_DIRECT,'kc705-direct-cordic':KC705_DIRECT_CORDIC,'kc705-stream':KC705_STREAM,'kc705-stream-float':KC705_STREAM_FLOAT,'kc705-stream-vector':KC705_STREAM_VECTOR}[args.target]
    target = replace(target, mmio_schedule=args.matmul_schedule)
    if args.workspace_limit is not None:
        target = replace(target, workspace_limit_bytes=args.workspace_limit)
    try:
        report = compile_stablehlo(args.input, args.output, CompileOptions(
            target=target, symbol=args.symbol, math_mode=args.math_mode,
            allow_approximation=args.allow_approximation, affine_offload=args.affine_offload,
            input_fraction_bits=args.input_fraction_bits, digits=args.digits,
            coefficient_tolerance=args.coefficient_tolerance,affine_policy=args.affine_policy,
            fusion=not args.no_fusion,prepack_constants=not args.no_prepack_constants,
            specialize_matmuls=not args.no_specialize_matmuls,
            gemm_policy=args.gemm_policy,borrow_inputs=args.borrow_inputs,
            prepack_inputs=tuple(args.prepack_input),common_subexpressions=args.common_subexpressions,
            batch_shared_matmuls=args.batch_shared_matmuls), entry=args.entry)
    except ProgramError as exc:
        parser.exit(1, f'compile error: {exc}\n')
    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
