"""Portable interpolation contract and CPU fusion through StableHLO."""
from functools import partial
from pathlib import Path
import sys
import unittest

import jax
import jax.numpy as jnp
import numpy as np

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from tools.jax_stablehlo import export_function
from tools.program import CompileOptions,CPU,KC705_STREAM_VECTOR
from tools.program.jax_ops import lookup_linear
from test_stablehlo_compiler import Compiled


class LookupTests(unittest.TestCase):
    def test_computed_table_with_same_shape_remains_materialized(self):
        x=np.arange(64,dtype=np.float32)[::-1].copy()+np.float32(.25)
        t=np.sin(np.arange(64,dtype=np.float32))
        fn=lambda x,t:lookup_linear(x,t*jnp.float32(2))+x
        compiled=Compiled(export_function(fn,x,t),CompileOptions(target=KC705_STREAM_VECTOR,
            borrow_inputs=True,math_mode='freestanding',allow_approximation=True),
            extra_sources=[ROOT/'tests/stream_projection_reference.c'])
        try:
            status,outputs=compiled.run(x,t)
            self.assertEqual(status,0)
            np.testing.assert_allclose(outputs[0],jax.jit(fn)(x,t),rtol=3e-7,atol=2e-7)
        finally:compiled.close()

    def test_fused_dag_and_externally_shared_intermediate(self):
        x=np.linspace(-8,8,257,dtype=np.float32)
        table=np.sin(np.arange(33,dtype=np.float32)/8)
        def fn(x,t):
            magnitude=jnp.abs(x)
            correction=lookup_linear(jnp.minimum(magnitude,4)*8,t)
            answer=(jnp.maximum(x,0)+jnp.where(magnitude<4,correction,0))*jnp.float32(.7)
            return answer,magnitude
        expected=jax.jit(fn)(x,table)
        for fusion in (False,True):
            compiled=Compiled(export_function(fn,x,table),CompileOptions(target=KC705_STREAM_VECTOR,
                fusion=fusion,borrow_inputs=True,math_mode='freestanding',allow_approximation=True),
                extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            try:
                status,outputs=compiled.run(x,table)
                self.assertEqual(status,0)
                for got,want in zip(outputs,expected):
                    np.testing.assert_allclose(got,want,rtol=4e-7,atol=3e-7)
                if fusion:self.assertTrue(any('fusion_reason' in p for p in compiled.report['placement']))
            finally:compiled.close()

    def test_boundaries_nan_and_views(self):
        rng=np.random.default_rng(17)
        coordinates=rng.uniform(-5,140,(32,16)).astype(np.float32)
        coordinates.flat[:10]=[-np.inf,-1,-0.,0.,.5,127.,128.,129.,np.inf,np.nan]
        table=rng.uniform(-2,2,258).astype(np.float32)
        fn=lambda x,t:lookup_linear(x.T,t[::2])
        expected=np.asarray(jax.jit(fn)(coordinates,table))
        for target in (CPU,KC705_STREAM_VECTOR):
            with self.subTest(target=target.name):
                compiled=Compiled(export_function(fn,coordinates,table),CompileOptions(
                    target=target,math_mode='freestanding',allow_approximation=True,borrow_inputs=True))
                try:
                    status,outputs=compiled.run(coordinates,table)
                    self.assertEqual(status,0)
                    np.testing.assert_allclose(outputs[0],expected,rtol=4e-7,atol=3e-7,equal_nan=True)
                    self.assertEqual(sum(x['op']=='lookup_linear' for x in compiled.report['placement']),1)
                finally:compiled.close()

    def test_unknown_version_keeps_decomposition(self):
        @partial(jax.lax.composite,name='tiny3tpu.lookup_linear',version=2)
        def future(x,t):return lookup_linear.__wrapped__(x,t)
        x=np.array([-2,.25,2,3],np.float32);t=np.array([2,5,3],np.float32)
        compiled=Compiled(export_function(future,x,t),CompileOptions(math_mode='freestanding',allow_approximation=True))
        try:
            status,outputs=compiled.run(x,t)
            self.assertEqual(status,0)
            np.testing.assert_allclose(outputs[0],jax.jit(future)(x,t))
            self.assertFalse(any(v['op']=='lookup_linear' for v in compiled.report['placement']))
        finally:compiled.close()


if __name__=='__main__':unittest.main()
