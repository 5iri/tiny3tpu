"""StableHLO and tinygrad compiler for the tiny3tpu CPU/accelerator system."""
from ._schedule import ProgramError
from .compiler import CompileOptions
from .target import Target, CPU, KC705, KC705_ROCKET, KC705_CORDIC, KC705_DIRECT, KC705_DIRECT_CORDIC, KC705_STREAM, KC705_STREAM_FLOAT, KC705_STREAM_VECTOR
from .cost import AffineCostModel, GemmCostModel, SpecializedGemmCostModel
from .prepack import prepare_inputs,PreparedInputCache
from .stablehlo import compile_stablehlo
from .tinygrad_frontend import compile_tinygrad, compile_onnx_via_tinygrad
