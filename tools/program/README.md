# Compiler reading guide

This compiler translates tensor computations into C for the CPU and accelerator.
Compilation happens on the host. The generated C is built together with the
application firmware and driver into a RISC-V firmware image.

```text
JAX → StableHLO ────────────────┐
                               ↓
                         ExecutionPlan
                               ↑
tinygrad tensors → UOp graph ───┘
       ↑                       ↓
ONNX via OnnxRunner     shared compilation
                               ↓
                  generated C + workspace type
                               ↓
                   application firmware / driver
```

## Start here

1. [compiler.py](compiler.py): compilation options and pass orchestration.
2. [_schedule.py](_schedule.py): `Value`, `Node`, and `ExecutionPlan`; these
   describe arrays, operations, and dependencies.
3. [target.py](target.py): `legalize()` checks supported operations and assigns
   CPU, TPU, or enabled CORDIC execution.
4. [c_backend.py](c_backend.py): emits C and plans intermediate storage.

Placement is decided during compilation. Generated CPU operations execute as C;
selected TPU matrix products call the backend supplied by the firmware.
Runtime loops and inputs still determine which operations execute and how often.

Generic transformer support includes RMSNorm
(`rsqrt`), GELU (`tanh`), ties-to-even rounding, integer remainder and arithmetic
shift, dynamic slices/updates, and identity-initialized add/min/max window
reductions. Constant powers support rotary frequency construction; runtime
powers remain unsupported. One-device sharding meshes are accepted as metadata;
distributed meshes are rejected.

`CompileOptions(borrow_inputs=True)` / `--borrow-inputs` reads caller-owned input
buffers directly. **Every input must stay alive and disjoint from all outputs
and the workspace for the entire call.** This is useful for large DDR-resident
weight arrays. The default still copies inputs into the workspace. Compact
affine address maps represent reshapes, broadcasts, slices and transposes
without an element-sized Python list or C index table. Shared compact views
also avoid materializing multiple copies of a reused weight matrix.

## Then follow one frontend

| File | Responsibility |
| --- | --- |
| [stablehlo.py](stablehlo.py) | Read StableHLO and lower it into the execution plan |
| [tinygrad_frontend.py](tinygrad_frontend.py) | Lower tinygrad UOps, including ONNX graphs loaded through OnnxRunner |

Both feed the same shared compiler. The tinygrad route does not require an
intermediate StableHLO artifact.

## Optimizations and hardware code generation

| File | Responsibility |
| --- | --- |
| [cost.py](cost.py) | Cost estimates used for placement |
| [optimize.py](optimize.py) | Index composition and elementwise fusion grouping |
| [partition.py](partition.py) | Optional approximate affine offload |
| [mmio_codegen.py](mmio_codegen.py) | Fixed-shape TPU kernels; choose core schedules by register traffic and launch overhead |

## Public entry points

- [__init__.py](__init__.py): Python API, including `compile_stablehlo`,
  `compile_tinygrad`, and `compile_onnx_via_tinygrad`.
- [__main__.py](__main__.py): StableHLO CLI, invoked with `python -m tools.program`.

## Tests to read alongside the implementation

- [test_stablehlo_compiler.py](../../tests/test_stablehlo_compiler.py): native generated-C execution and compiler behavior.
- [test_tinygrad_openpilot.py](../../tests/test_tinygrad_openpilot.py): tinygrad and ONNX frontend cases.
- [test_stablehlo_rtl.py](../../tests/test_stablehlo_rtl.py): accelerator RTL integration.
- [test_stablehlo_soc.py](../../tests/test_stablehlo_soc.py): generated firmware running in CPU/TPU simulation.

The full StableHLO contract and numerical policies are documented in
[docs_stablehlo.md](../../docs_stablehlo.md).

Generated TPU kernels use `--matmul-schedule traffic` by default. The previous
`launches` policy remains available for measurement. Scheduling counts packed
operand transfers, result reads and launch overhead across the five supported
eight-core layouts. Keeping partial sums on the TPU can save costly mailbox
reads and CPU merging. The direct-MMIO specialized cost model uses the selected
schedule. Mailbox CPU/TPU placement retains its conservative generic-driver
estimate: counting reduced transfers alone underestimated DDR-backed kernels.

## Persistent weights and exact shared computation

The existing KC705 hardware can consume caller-prepared runtime weights using
the same packed-row format as prepacked constants. These options are opt-in:

```python
from tools.program import CompileOptions, KC705, compile_stablehlo
from tools.program import prepare_inputs, PreparedInputCache

options = CompileOptions(
    target=KC705, gemm_policy="tpu", borrow_inputs=True,
    prepack_inputs=(1,),          # immutable INT8 logical input indices
    common_subexpressions=True,  # exact expression sharing; no reassociation
    batch_shared_matmuls=True,   # independent INT8 dots, <=4 rows or columns
)
report = compile_stablehlo(artifact, "program.h", options)
cache = PreparedInputCache()
physical_inputs = prepare_inputs(report, logical_inputs, cache=cache)
```

`input_prepacking` in the report describes extra uint32 buffers appended to the
logical input array. Generated `*_run` keeps its four-argument C signature, but
`*_INPUT_COUNT` includes these extra physical inputs. Keep original inputs for
non-matmul consumers and fallback. Packed buffers are borrowed regardless of
`borrow_inputs`; they must stay alive, disjoint from outputs/workspace, and
match the selected logical weights. Re-prepare after changing weights. Reuse
the prepared tail of the pointer array when replacing token/cache inputs.
`PreparedInputCache` hashes sources during preparation to safely share equal
representations between programs. It performs no per-token work; clear it when
unloading a model.

The batching pass shares either matrix operand and preserves every INT32 dot
result. Its report lists grouped values, copy sizes and estimated transaction
savings. Exact CSE preserves operand ordering and signed-zero/NaN bits. Both
passes leave numerical precision policy unchanged. Input preparation currently
handles top-level matmul operands reached through static index/reshape paths;
it does not prepare arbitrary computed values or loop-captured weights.

CLI equivalents are `--prepack-input INDEX` (repeatable),
`--common-subexpressions`, and `--batch-shared-matmuls`.

### Experimental bulk-memory targets

`KC705_STREAM`, `KC705_STREAM_FLOAT`, and `KC705_STREAM_VECTOR` (CLI
`kc705-stream`, `kc705-stream-float`, `kc705-stream-vector`) add successive optional
backends: three-digit INT8 projection, exact ordered F32 matrix products, and
bulk vector operations. They require matching hardware and implementations of
`tiny3tpu_projection_backend.h`; ordinary legacy targets remain available.
JAX helpers in `tools.program.jax_ops` expose versioned composites with portable
decompositions for projection, GELU, RMSNorm, rotary pairs and softmax. Unknown
versions/attributes or unsupported composite shapes retain their decomposition.
The vector target also selects eligible generic F32 add/multiply and cache copies.

`tiny3tpu.lookup_linear` version 1 is a software interpolation contract. Its JAX
decomposition clamps F32 index coordinates to a 1D table, then evaluates the
adjacent-entry subtract/multiply/add sequence. CPU lowering fuses this sequence
and surrounding pointwise operations, preserving evaluation order and keeping
externally shared values materialized. It introduces no hardware operation and
does not automatically approximate ordinary exponential expressions.

Equal-shape StableHLO bitcasts among F32, I32, and U32 preserve the 32 raw bits,
including signed zero and NaN payloads. They do not perform numeric conversion.
Other widths and reshape-style bitcasts are rejected.

For eligible F32 matrix products the compiler compares the cost of computing
`A @ B` and `B.T @ A.T`. The estimate includes per-row dispatch overhead,
16-lane padding and weight transfers. A swapped product keeps its physical
layout for later consumers. Inspect `stream_float_matmuls` in the report for
`physical_shape_mkn`, `transposed_output` and any staging copies.
Device buffers require 64-byte alignment. The backend must validate addresses.

Generated `*_run` still copies results into caller buffers. The additional
`*_run_borrowed(inputs, fallback_outputs, output_views, workspace, backend)`
returns read-only contiguous result pointers and materializes other results into
fallback buffers. Its `output_views` report identifies which outputs can be
borrowed. Keep inputs and workspace alive and unchanged; alternate workspaces
when subsequent calls consume previous output views. Callers must not assume
that a borrowed result belongs to the output buffer they supplied.

CSE also shares structurally identical runtime loops when both regions contain
only whitelisted pure CPU operations. It compares all carried outputs, input
bindings, constant bits and ordered arithmetic. Nested loops and backend
operations remain excluded. Broadcast-aware vector lowering recognizes proven
scalar views and splat constants and sends one scalar line instead of expanding
an entire operand in DDR.
