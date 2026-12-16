#!/usr/bin/env python3
"""Bulk F32 matmul lowering, proven physical views, and exact accumulation."""
import unittest
import numpy as np
import jax.numpy as jnp
from test_stablehlo_compiler import Compiled,ROOT
from tools.jax_stablehlo import export_function
from tools.program import CompileOptions,CPU,KC705_STREAM_FLOAT

class StreamFloatCompilerTests(unittest.TestCase):
    def check(self,function,inputs,copies=None):
        source=export_function(function,*inputs)
        portable=Compiled(source,CompileOptions(target=CPU,borrow_inputs=True))
        stream=Compiled(source,CompileOptions(target=KC705_STREAM_FLOAT,borrow_inputs=True),
                        extra_sources=[ROOT/'tests/stream_projection_reference.c'])
        self.addCleanup(portable.close);self.addCleanup(stream.close)
        ps,want=portable.run(*inputs);ss,got=stream.run(*inputs)
        self.assertEqual(ps,0);self.assertEqual(ss,0)
        for a,b in zip(got,want):np.testing.assert_array_equal(a,b)
        records=stream.report['stream_float_matmuls'];self.assertTrue(records)
        if copies is not None:
            self.assertEqual([(r['copied_activation'],r['copied_weights']) for r in records],copies)
        return stream

    def test_orientation_cost_with_both_layouts_available(self):
        rng=np.random.default_rng(47)
        # Swapping reduces dispatches in both cases, but 17 columns need two tiles.
        for m,n,swap in ((32,4,True),(17,16,False)):
            with self.subTest(m=m,n=n):
                a=rng.normal(size=(m,64)).astype(np.float32)
                b=rng.normal(size=(n,64)).astype(np.float32)
                stream=self.check(lambda a,b:a@b.T,(a,b))
                record=stream.report['stream_float_matmuls'][0]
                self.assertEqual(record['transposed_output'],swap)
                self.assertEqual(record['physical_shape_mkn'],[n,64,m] if swap else [m,64,n])

    def test_matrix_layouts_batches_and_tails(self):
        rng=np.random.default_rng(99)
        for transpose in (False,True):
            for shape in ((1,3,5),(3,64,17),(2,256,32)):
                m,k,n=shape;a=rng.normal(size=(m,k)).astype(np.float32)
                b=rng.normal(size=(n,k) if transpose else (k,n)).astype(np.float32)
                f=lambda a,b:a@(b.T if transpose else b)
                r=self.check(f,(a,b),[(False,False)]).report['stream_float_matmuls'][0]
                self.assertEqual(r['weight_transposed'],transpose)
        a=rng.normal(size=(2,3,64)).astype(np.float32);b=rng.normal(size=(2,64,17)).astype(np.float32)
        self.check(lambda a,b:a@b,(a,b),[(False,False)])

    def test_grouped_query_attention_layouts_avoid_runtime_copies(self):
        rng=np.random.default_rng(53)
        q=rng.normal(size=(1,1,4,256)).astype(np.float32)
        cache=rng.normal(size=(1,32,1,256)).astype(np.float32)
        scores=rng.normal(size=(1,4,1,32)).astype(np.float32)
        self.check(lambda q,k:jnp.einsum('btqh,bsnh->bqts',q,k),(q,cache),[(False,False)])
        self.check(lambda p,v:jnp.einsum('bqts,bsnh->btqh',p,v),(scores,cache),[(False,False)])

    def test_transposed_result_reuse_and_offset_alignment(self):
        rng=np.random.default_rng(311)
        p=rng.normal(size=(4,32)).astype(np.float32)
        v=rng.normal(size=(32,256)).astype(np.float32)
        # AV is emitted as a transposed physical output; exercise its later
        # logical elementwise, reduction and both matmul interpretations.
        def f(p,v):
            a=jnp.einsum('qk,kh->hq',p,v)
            return a,a+1,jnp.sum(a,axis=0),a.T@v.T,a.T@a
        result=self.check(f,(p,v))
        self.assertTrue(result.report['physical_float_layouts'])
        a=rng.normal(size=(3,65)).astype(np.float32)
        b=rng.normal(size=(64,17)).astype(np.float32)
        r=self.check(lambda a,b:a[:,1:]@b,(a,b),[(True,False)])
        self.assertTrue(r.report['stream_float_matmuls'][0]['copied_output'])

    def test_nonaffine_and_noncontiguous_inputs_are_explicit_copies(self):
        rng=np.random.default_rng(17)
        a=rng.normal(size=(64,3)).astype(np.float32);b=rng.normal(size=(64,18)).astype(np.float32)
        self.check(lambda a,b:a.T@b[:,::2],(a,b),[(True,True)])
        indices=jnp.array([4,1,9,3,8,0,6,2,7],jnp.int32)
        self.check(lambda a,b:a.T@b[:,indices],(a,b))

if __name__=='__main__':unittest.main()
