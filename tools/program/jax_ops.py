"""Optional JAX composites with portable decompositions and versioned contracts.

The streaming projection accepts finite F32 activations [M,K], output-major
INT8 weights [N,K], and F32 output scales [N]. Other targets compile the ordinary
StableHLO decomposition. No Gemma module names enter compiler lowering.
"""
from functools import partial
import jax
import jax.numpy as jnp


@partial(jax.lax.composite, name='tiny3tpu.w8a24_projection', version=1)
def w8a24_projection(x, weight, weight_scale, /):
    if x.ndim!=2 or weight.ndim!=2 or weight_scale.shape!=(weight.shape[0],) or x.shape[1]!=weight.shape[1]:
        raise ValueError('w8a24_projection requires [M,K], [N,K], [N]')
    if x.dtype!=jnp.float32 or weight.dtype!=jnp.int8 or weight_scale.dtype!=jnp.float32:
        raise ValueError('w8a24_projection requires float32, int8, float32')
    bound=jnp.max(jnp.abs(x),axis=1,keepdims=True)
    scale=jnp.where(bound>0,bound/jnp.float32(8355711),jnp.float32(1))
    remaining=jnp.clip(jnp.round(x/scale),-8355711,8355711).astype(jnp.int32)
    result=None
    for digit in range(3):
        low=((remaining+jnp.int32(128))&jnp.int32(255))-jnp.int32(128)
        remaining=jax.lax.shift_right_arithmetic(remaining-low,jnp.int32(8))
        part=jnp.einsum('mk,nk->mn',low.astype(jnp.int8),weight,
                        preferred_element_type=jnp.int32).astype(jnp.float32)*jnp.float32(256**digit)
        result=part if result is None else result+part
    return result*scale*weight_scale[None,:]


@partial(jax.lax.composite, name='tiny3tpu.gelu_gate', version=1)
def gelu_gate(x, gate, /):
    """Portable approximate GELU(x)*gate, with versioned F32 semantics."""
    if x.shape!=gate.shape or x.dtype!=jnp.float32 or gate.dtype!=jnp.float32:
        raise ValueError('gelu_gate requires equal F32 tensors')
    return jax.nn.gelu(x,approximate=True)*gate


@partial(jax.lax.composite, name='tiny3tpu.silu_gate', version=1)
def silu_gate(x, gate, /):
    """Portable SiLU(x)*gate, with versioned F32 semantics."""
    if x.shape!=gate.shape or x.dtype!=jnp.float32 or gate.dtype!=jnp.float32:
        raise ValueError('silu_gate requires equal F32 tensors')
    return (x/(jnp.float32(1)+jnp.exp(-x)))*gate


@partial(jax.lax.composite, name='tiny3tpu.rms_norm', version=1)
def rms_norm(x, scale, /):
    """RMSNorm with Gemma's unit-offset learned scale and epsilon=1e-6."""
    if x.ndim!=2 or scale.shape!=(x.shape[1],) or x.dtype!=jnp.float32 or scale.dtype!=jnp.float32:
        raise ValueError('rms_norm requires F32 [M,K] and [K]')
    variance=jnp.mean(jnp.square(x),axis=-1,keepdims=True)
    return (x*jax.lax.rsqrt(variance+jnp.float32(1e-6)))*(jnp.float32(1)+scale[None,:])


@partial(jax.lax.composite, name='tiny3tpu.rms_norm_direct', version=1)
def rms_norm_direct(x, scale, /):
    """RMSNorm with direct learned scale (Qwen/Llama style) and epsilon=1e-6."""
    if x.ndim!=2 or scale.shape!=(x.shape[1],) or x.dtype!=jnp.float32 or scale.dtype!=jnp.float32:
        raise ValueError('rms_norm_direct requires F32 [M,K] and [K]')
    variance=jnp.mean(jnp.square(x),axis=-1,keepdims=True)
    return (x*jax.lax.rsqrt(variance+jnp.float32(1e-6)))*scale[None,:]


@partial(jax.lax.composite, name='tiny3tpu.softmax_rows', version=1)
def softmax_rows(x, /):
    if x.ndim!=2 or x.dtype!=jnp.float32:raise ValueError('softmax_rows requires F32 [M,K]')
    return jax.nn.softmax(x,axis=-1)


@partial(jax.lax.composite, name='tiny3tpu.rotary_pairs', version=1)
def rotary_pairs(x, angles, /):
    if x.ndim!=2 or x.shape!=angles.shape or x.shape[1]%2 or x.dtype!=jnp.float32 or angles.dtype!=jnp.float32:
        raise ValueError('rotary_pairs requires equal F32 [M,2H] tensors')
    a,b=jnp.split(x,2,axis=-1);s,c=jnp.split(angles,2,axis=-1)
    return jnp.concatenate((a*c-b*s,b*c+a*s),axis=-1)


@partial(jax.lax.composite, name='tiny3tpu.lookup_linear', version=1)
def lookup_linear(coordinate, table, /):
    """F32 linear interpolation of a 1D table at clamped index coordinates.

    Preserve the stated subtract/multiply/add order. This is a CPU fusion
    contract with a portable JAX decomposition; it requires no new hardware.
    """
    if coordinate.dtype!=jnp.float32 or table.dtype!=jnp.float32 or table.ndim!=1 or not 2<=table.size<=2**24:
        raise ValueError('lookup_linear requires F32 coordinates and a 1D table of 2..2^24 entries')
    position=jnp.clip(coordinate,jnp.float32(0),jnp.float32(table.size-1))
    lower=jnp.minimum(position.astype(jnp.int32),jnp.int32(table.size-2))
    fraction=position-lower.astype(jnp.float32)
    left=table[lower]
    return left+(table[lower+1]-left)*fraction
