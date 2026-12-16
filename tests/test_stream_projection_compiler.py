#!/usr/bin/env python3
"""Versioned JAX projection lowering and persistent output-major preparation."""
from dataclasses import replace
import unittest
import numpy as np
from test_stablehlo_compiler import Compiled,ROOT
import jax
import jax.numpy as jnp
from tools.jax_stablehlo import export_function
from tools.program import CPU,KC705_STREAM,CompileOptions,ProgramError,prepare_inputs
from tools.program.jax_ops import w8a24_projection
from sidequests.gemma.quantization import quantized_einsum


class StreamProjectionCompilerTests(unittest.TestCase):
    def compile(self,function,inputs,**kwargs):
        options=CompileOptions(target=KC705_STREAM,borrow_inputs=True,prepack_inputs=(1,),**kwargs)
        compiled=Compiled(export_function(function,*inputs),options,
                          extra_sources=[ROOT/'tests/stream_projection_reference.c'])
        self.addCleanup(compiled.close)
        return compiled

    def test_layouts_rows_scales_and_changed_activations(self):
        rng=np.random.default_rng(270)
        for m,k,n in ((1,64,17),(3,640,32),(2,2048,5)):
            for transpose in (False,True):
                x=rng.normal(size=(m,k)).astype(np.float32)
                w=rng.integers(-128,128,(k,n) if transpose else (n,k),dtype=np.int8)
                s=rng.uniform(.001,.1,n).astype(np.float32)
                def function(x,w,s):return w8a24_projection(x,w.T if transpose else w,s)
                c=self.compile(function,(x,w,s),common_subexpressions=True)
                portable=Compiled(export_function(function,x,w,s),CompileOptions(target=CPU,borrow_inputs=True))
                self.addCleanup(portable.close)
                self.assertEqual(len(c.report['stream_projections']),1)
                self.assertEqual(c.report['input_prepacking']['version'],2)
                packed=prepare_inputs(c.report,[x,w,s],chunk_words=7)
                np.testing.assert_array_equal(packed[-1].view(np.int8).reshape(n,k),w.T if transpose else w)
                for change in (False,True):
                    if change:x[:]=rng.normal(size=x.shape)
                    status,out=c.run(*packed)
                    self.assertEqual(status,0)
                    portable_status,portable_out=portable.run(x,w,s)
                    self.assertEqual(portable_status,0)
                    np.testing.assert_array_equal(out[0],portable_out[0])
                    expected=np.asarray(function(x,w,s));error=out[0]-expected
                    # JAX/XLA may optimize constant division and fused float
                    # operations. Cancellation makes per-element relative error
                    # misleading; preserve an independent normalized error bound.
                    self.assertLess(np.linalg.norm(error)/max(np.linalg.norm(expected),1.),1e-6)
                    self.assertLess(float(np.max(np.abs(error))),3e-4)

    def test_noncontiguous_activation_and_scale_views(self):
        rng=np.random.default_rng(19)
        x=rng.normal(size=(64,3)).astype(np.float32);w=rng.integers(-128,128,(17,64),dtype=np.int8)
        s=rng.uniform(.001,.1,(17,2)).astype(np.float32)
        f=lambda x,w,s:w8a24_projection(x.T,w,s[:,1])
        c=self.compile(f,(x,w,s));r=c.report['stream_projections'][0]
        self.assertTrue(r['copied_activation']);self.assertTrue(r['copied_scales'])
        status,out=c.run(*prepare_inputs(c.report,[x,w,s]));self.assertEqual(status,0)
        np.testing.assert_allclose(out[0],f(x,w,s),rtol=2e-6,atol=2e-5)

    def test_identity_preparation_shares_weights_but_transpose_does_not(self):
        rng=np.random.default_rng(66)
        x=rng.normal(size=(1,64)).astype(np.float32)
        weight=rng.integers(-127,128,(32,64),dtype=np.int8)
        scale=np.full(32,.01,np.float32)
        for transpose in (False,True):
            source=weight.T.copy() if transpose else weight
            def function(x,w,s):return w8a24_projection(x,w.T if transpose else w,s)
            compiled=self.compile(function,(x,source,scale))
            inputs=prepare_inputs(compiled.report,[x,source,scale],alias_identity=True)
            self.assertEqual(np.shares_memory(inputs[-1],source),not transpose)
            np.testing.assert_array_equal(inputs[-1].view(np.int8).reshape(32,64),weight)
            status,outputs=compiled.run(*inputs)
            self.assertEqual(status,0)
            np.testing.assert_allclose(outputs[0],function(x,source,scale),rtol=2e-5,atol=2e-5)

    def test_portable_and_unknown_version_decomposition(self):
        x=np.arange(128,dtype=np.float32).reshape(2,64)/13;w=np.ones((3,64),np.int8);s=np.ones(3,np.float32)
        future=jax.lax.composite(w8a24_projection.__wrapped__,name='tiny3tpu.w8a24_projection',version=2)
        for function,target in ((w8a24_projection,CPU),(future,replace(CPU,stream_projection=True))):
            c=Compiled(export_function(function,x,w,s),CompileOptions(target=target))
            self.addCleanup(c.close);self.assertFalse(c.report['stream_projections'])
            status,out=c.run(x,w,s);self.assertEqual(status,0)
            np.testing.assert_allclose(out[0],w8a24_projection(x,w,s),rtol=2e-6,atol=2e-5)

    def test_no_silent_runtime_weight_copy_and_nonfinite_error(self):
        x=np.zeros((1,64),np.float32);w=np.ones((3,64),np.int8);s=np.ones(3,np.float32)
        with self.assertRaisesRegex(ProgramError,'prepack_inputs'):
            Compiled(export_function(w8a24_projection,x,w,s),CompileOptions(target=KC705_STREAM),
                     extra_sources=[ROOT/'tests/stream_projection_reference.c'])
        c=self.compile(w8a24_projection,(x,w,s));inputs=prepare_inputs(c.report,[x,w,s])
        x[0,5]=np.inf;status,_=c.run(*inputs);self.assertEqual(status,-7)

    def test_einsum_canonicalization_preserves_all_projection_roles(self):
        rng=np.random.default_rng(41)
        cases=[('btd,ndh->btnh',(1,2,64),(4,64,16),(1,)),
               ('btd,cndh->cbtnh',(1,2,64),(2,1,64,16),(2,)),
               ('btnh,nhd->btd',(1,2,4,16),(4,16,32),(0,1)),
               ('btd,cmd->cbtm',(1,2,64),(2,32,64),(2,)),
               ('btm,md->btd',(1,2,64),(64,32),(0,))]
        for equation,xshape,wshape,axes in cases:
            x=rng.normal(size=xshape).astype(np.float32);w=rng.integers(-128,128,wshape,dtype=np.int8)
            scales=np.ones(tuple(1 if i in axes else d for i,d in enumerate(wshape)),np.float32)*.037
            a=quantized_einsum(equation,jnp.asarray(x),jnp.asarray(w),jnp.asarray(scales))
            b=quantized_einsum(equation,jnp.asarray(x),jnp.asarray(w),jnp.asarray(scales),projection_composite=True)
            np.testing.assert_allclose(a,b,rtol=2e-6,atol=2e-5)

if __name__=='__main__':unittest.main()
