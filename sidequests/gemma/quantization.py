"""Explicit JAX INT8 projections with balanced base-256 activation digits."""
import jax
import jax.numpy as jnp
import math


def _equation(equation,x_ndim,w_ndim):
    operands,output=equation.split('->');left,right=operands.split(',')
    ellipsis=max(x_ndim-len(left.replace('...','')),w_ndim-len(right.replace('...','')))
    names=''.join(c for c in 'abcdefghijklmnopqrstuvwxyz' if c not in equation)[:ellipsis]
    def expand(text,rank):
        if '...' not in text:return text
        count=rank-len(text.replace('...',''))
        return text.replace('...',names[-count:] if count else '')
    left=expand(left,x_ndim);right=expand(right,w_ndim);output=output.replace('...',names)
    if len(set(left))!=len(left) or len(set(right))!=len(right):raise ValueError('diagonal quantized einsum unsupported')
    contracted=set(left)&set(right)-set(output)
    return left,right,output,contracted


def quantized_einsum(equation,x,weight,weight_scale,*,activation_digits=3,projection_composite=False):
    left,right,output,contracted=_equation(equation,x.ndim,weight.ndim)
    if projection_composite and activation_digits==3:
        free_x=''.join(c for c in left if c not in contracted)
        free_w=''.join(c for c in right if c not in contracted)
        contracted_order=''.join(c for c in left if c in contracted)
        canonical=free_x+free_w
        if len(set(canonical))==len(canonical) and set(canonical)==set(output):
            from tools.program.jax_ops import w8a24_projection
            k=math.prod(x.shape[left.index(c)] for c in contracted_order)
            m=math.prod(x.shape[left.index(c)] for c in free_x)
            n=math.prod(weight.shape[right.index(c)] for c in free_w)
            xm=jnp.transpose(x,tuple(left.index(c) for c in free_x+contracted_order)).reshape(m,k)
            wm=jnp.transpose(weight,tuple(right.index(c) for c in free_w+contracted_order)).reshape(n,k)
            scales=jnp.squeeze(weight_scale,axis=tuple(right.index(c) for c in contracted_order)).reshape(n)
            result=w8a24_projection(xm,wm,scales)
            shape=tuple(x.shape[left.index(c)] for c in free_x)+tuple(weight.shape[right.index(c)] for c in free_w)
            return jnp.transpose(result.reshape(shape),tuple(canonical.index(c) for c in output))
    axes=tuple(i for i,c in enumerate(left) if c in contracted)
    bound=jnp.max(jnp.abs(x),axis=axes,keepdims=True)
    # Balanced base-256 digits retain activation precision while every physical
    # multiply remains INT8 x INT8 -> INT32. Three digits avoid amplification of
    # tiny float differences at an 8-bit rounding boundary across 18 layers.
    maximum=127*(256**activation_digits-1)//255
    activation_scale=jnp.where(bound>0,bound/jnp.float32(maximum),jnp.float32(1))
    remaining=jnp.clip(jnp.round(x/activation_scale),-maximum,maximum).astype(jnp.int32)
    product=None
    for digit in range(activation_digits):
        low=((remaining+jnp.int32(128))&jnp.int32(255))-jnp.int32(128)
        remaining=jax.lax.shift_right_arithmetic(remaining-low,jnp.int32(8))
        partial=jnp.einsum(equation,low.astype(jnp.int8),weight,preferred_element_type=jnp.int32).astype(jnp.float32)
        term=partial*jnp.float32(256**digit)
        product=term if product is None else product+term
    def align(scale,labels):
        remaining=''.join(c for c in labels if c not in contracted)
        scale=jnp.squeeze(scale,axis=tuple(i for i,c in enumerate(labels) if c in contracted))
        order=sorted(range(len(remaining)),key=lambda i:output.index(remaining[i]))
        if order!=list(range(len(order))):scale=jnp.transpose(scale,order)
        dimensions={c:scale.shape[i] for i,c in enumerate(''.join(remaining[i] for i in order))}
        return scale.reshape(tuple(dimensions.get(c,1) for c in output))
    return product*align(activation_scale,left)*align(weight_scale,right)
