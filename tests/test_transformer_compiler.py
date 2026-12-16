#!/usr/bin/env python3
"""JAX conformance for generic transformer math and cache operations."""
from pathlib import Path
import sys
import unittest
try:
    import numpy as np
    import jax
    import jax.numpy as jnp
except ImportError:
    print('SKIP: install the StableHLO/JAX test dependencies')
    raise SystemExit(77)
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from test_stablehlo_compiler import Compiled
from tools.jax_stablehlo import export_function
from tools.program import CompileOptions,KC705
from tools.program import compile_stablehlo,ProgramError
import tempfile

class TransformerCompilerTests(unittest.TestCase):
    def compile(self,fn,*args):
        compiled=Compiled(export_function(fn,*args),CompileOptions(
            target=KC705,math_mode='freestanding',allow_approximation=True))
        self.addCleanup(compiled.close)
        return compiled

    def check(self,compiled,fn,*args,rtol=2e-6,atol=2e-7):
        status,actual=compiled.run(*args);self.assertEqual(status,0)
        for a,b in zip(actual,jax.tree.leaves(jax.jit(fn)(*args))):
            if a.dtype==np.float32:np.testing.assert_allclose(a,b,rtol=rtol,atol=atol)
            else:np.testing.assert_array_equal(a,b)
        return actual

    def test_rmsnorm_gelu_softmax(self):
        def fn(x,scale):
            rms=x*jax.lax.rsqrt(jnp.mean(x*x,axis=-1,keepdims=True)+1e-6)*(1+scale)
            y=jax.nn.gelu(rms)
            return rms,y,jax.nn.softmax(y,axis=-1)
        rng=np.random.default_rng(705);x=rng.normal(size=(3,17)).astype(np.float32)
        scale=rng.normal(size=(17,)).astype(np.float32)
        compiled=self.compile(fn,x,scale)
        for factor in (0,1e-5,1,100):self.check(compiled,fn,x*factor,scale)

    def test_tanh_boundaries(self):
        fn=jnp.tanh
        x=np.concatenate([np.linspace(-15,15,2001,dtype=np.float32),
                          np.array([-np.inf,np.inf,-0.,0.,np.nan,1e-30,-1e-30],np.float32)])
        actual=self.check(self.compile(fn,x),fn,x)[0]
        self.assertTrue(np.signbit(actual[-5]));self.assertFalse(np.signbit(actual[-4]))

    def test_round_and_quantization(self):
        x=np.array([-np.inf,-8388608,-3.5,-2.5,-1.5,-.5,-0.,0.,.5,1.5,2.5,3.5,8388608,np.inf,np.nan],np.float32)
        fn=lambda x:jax.lax.round(x,jax.lax.RoundingMethod.TO_NEAREST_EVEN)
        actual=self.check(self.compile(fn,x),fn,x)[0]
        np.testing.assert_array_equal(actual.view(np.uint32),np.asarray(jax.jit(fn)(x)).view(np.uint32))
        quant=lambda a:jnp.clip(jnp.round(a*127/jnp.maximum(jnp.max(jnp.abs(a)),1e-6)),-127,127).astype(jnp.int8)
        values=np.linspace(-3,3,65,dtype=np.float32)
        compiled=self.compile(quant,values)
        for a in (values,np.zeros_like(values)):self.check(compiled,quant,a)

    def test_remainder_edges(self):
        for dtype in (np.int32,np.uint32):
            a=np.array([np.iinfo(dtype).min,np.iinfo(dtype).max,0,13,7],dtype)
            b=np.array([-1 if dtype==np.int32 else 1,7,0,4,0],dtype)
            fn=lambda a,b:jax.lax.rem(a,b)
            self.check(self.compile(fn,a,b),fn,a,b)

    def test_arithmetic_shift_boundaries(self):
        x=np.array([-2147483648,-257,-128,-1,0,1,127,2147483647],np.int32)[:,None]
        shifts=np.array([-1,0,1,7,8,16,31,32,40],np.int32)[None,:]
        fn=lambda x,s:jax.lax.shift_right_arithmetic(x,s)
        self.check(self.compile(fn,x,shifts),fn,x,shifts)

    def test_activation_digits_and_shared_weight_views(self):
        from sidequests.gemma.quantization import quantized_einsum
        rng=np.random.default_rng(270)
        x=rng.normal(size=(3,640)).astype(np.float32)
        w=rng.integers(-127,128,(17,640),dtype=np.int8)
        scale=np.full((17,1),.03,np.float32)
        def fn(a,b,s):return quantized_einsum('...D,VD->...V',a,b,s)
        from test_mmio_codegen import HARNESS
        compiled=Compiled(export_function(fn,x,w,scale),CompileOptions(target=KC705,
            math_mode='freestanding',allow_approximation=True,gemm_policy='tpu',borrow_inputs=True),
            harness=HARNESS,extra_sources=[ROOT/'src/mmio_backend.c'])
        self.addCleanup(compiled.close)
        for a in (x,np.zeros_like(x),x*1e-9,x*1e6):
            compiled.library.configure(3,0)
            status,out=compiled.run(a,w,scale,mode=5);self.assertEqual(status,0)
            expected=np.asarray(jax.jit(fn)(a,w,scale))
            np.testing.assert_allclose(out[0],expected,rtol=1e-4,atol=max(1e-12,float(abs(a).max())*1e-5))
            np.testing.assert_allclose(out[0],a@w.astype(np.float32).T*scale.T,
                                       rtol=2e-4,atol=max(1e-12,float(abs(a).max())*1e-5))
            self.assertEqual(compiled.library.specialized_calls(),3)

    def test_dynamic_cache_update_and_slice(self):
        def fn(cache,update,position):
            cache=jax.lax.dynamic_update_slice(cache,update,(0,position%8,0))
            return cache,jax.lax.dynamic_slice(cache,(0,position%8,0),(1,1,5))
        cache=np.zeros((1,8,5),np.float32);update=np.arange(5,dtype=np.float32).reshape(1,1,5)
        compiled=self.compile(fn,cache,update,np.int32(0))
        for position in (0,1,7,8,15,16,-1):
            cache=self.check(compiled,fn,cache,update+position,np.int32(position))[0]
        direct=lambda a,b,i:jax.lax.dynamic_update_slice(a,b,(0,i,0))
        compiled=self.compile(direct,cache,update,np.int32(0))
        for position in (-20,-1,0,7,20):self.check(compiled,direct,cache,update,np.int32(position))

    def test_compact_views_and_borrowed_storage(self):
        def fn(x):
            a=x.transpose(2,0,1)[:,1:3,:]
            return a.reshape(4,6)+jnp.arange(6,dtype=jnp.float32),x.reshape(-1)[:7]
        x=np.arange(36,dtype=np.float32).reshape(3,3,4)
        compiled=Compiled(export_function(fn,x),CompileOptions(target=KC705,borrow_inputs=True))
        self.addCleanup(compiled.close);self.check(compiled,fn,x)
        self.assertEqual(compiled.report['borrowed_input_bytes'],x.nbytes)
        identity=lambda x:x.reshape(-1)
        compiled=Compiled(export_function(identity,x),CompileOptions(target=KC705,borrow_inputs=True))
        self.addCleanup(compiled.close);self.check(compiled,identity,x)
        self.assertLess(compiled.report['workspace_bytes'],32)

    def test_embedding_size_does_not_expand_index_maps(self):
        def fn(weights,token):return weights[token].reshape(1,640)
        artifact=export_function(fn,jax.ShapeDtypeStruct((262144,640),jnp.float32),np.int32(7))
        with tempfile.TemporaryDirectory() as directory:
            report=compile_stablehlo(artifact,Path(directory)/'embedding.h',
                                    CompileOptions(target=KC705,borrow_inputs=True))
        self.assertLess(report['source_bytes'],20000)
        self.assertLess(report['workspace_bytes'],10000)
        self.assertEqual(report['borrowed_input_bytes'],262144*640*4+4)

    def test_borrowed_mmio_operands(self):
        from test_mmio_codegen import HARNESS
        rng=np.random.default_rng(17)
        a=rng.integers(-127,128,(5,9),dtype=np.int8)
        b=rng.integers(-127,128,(7,9),dtype=np.int8)
        def fn(a,b):return jax.lax.dot_general(a,b,(((1,),(1,)),((),())),preferred_element_type=jnp.int32)
        compiled=Compiled(export_function(fn,a,b),CompileOptions(target=KC705,gemm_policy='tpu',borrow_inputs=True),
                          harness=HARNESS,extra_sources=[ROOT/'src/mmio_backend.c'])
        self.addCleanup(compiled.close);compiled.library.configure(3,0)
        status,outputs=compiled.run(a,b,mode=5);self.assertEqual(status,0)
        np.testing.assert_array_equal(outputs[0],np.asarray(jax.jit(fn)(a,b)))
        self.assertEqual(compiled.library.specialized_calls(),1)

    def test_window_reductions_and_positions(self):
        def fn(x):
            summed=jax.lax.reduce_window(x,jnp.float32(0),jax.lax.add,(2,3),(1,2),((1,0),(2,1)),
                                         base_dilation=(2,1),window_dilation=(1,2))
            maximum=jax.lax.reduce_window(x,-jnp.inf,jax.lax.max,(2,2),(1,1),'SAME')
            return summed,maximum,jnp.cumsum(x.astype(jnp.int32),axis=-1)
        x=np.arange(15,dtype=np.float32).reshape(3,5)-7
        self.check(self.compile(fn,x),fn,x)
        nonidentity=lambda x:jax.lax.reduce_window(x,jnp.float32(2),jax.lax.add,(2,2),(1,1),'SAME')
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ProgramError,'identity initializer'):
                compile_stablehlo(export_function(nonidentity,x),Path(directory)/'bad.h')

    def test_single_device_sharding_metadata(self):
        def source(size):return f'''module {{
          sdy.mesh @mesh = <["devices"={size}]>
          func.func @main(%x: tensor<2xf32>) -> tensor<2xf32> {{return %x : tensor<2xf32>}}
        }}'''
        native=Compiled(source(1));self.addCleanup(native.close)
        status,out=native.run(np.array([1,2],np.float32));self.assertEqual(status,0)
        np.testing.assert_array_equal(out[0],[1,2])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ProgramError,'distributed device meshes'):
                compile_stablehlo(source(2),Path(directory)/'bad.h')

if __name__=='__main__':unittest.main()
