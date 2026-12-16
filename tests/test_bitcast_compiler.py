"""StableHLO bitcasts preserve raw bits, including NaN payloads and signed zero."""
from pathlib import Path
import sys
import unittest

import jax
import jax.numpy as jnp
import numpy as np

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from tools.jax_stablehlo import export_function
from tools.program import CompileOptions,KC705_STREAM_VECTOR
from test_stablehlo_compiler import Compiled


class BitcastTests(unittest.TestCase):
    def test_all_32_bit_types_and_special_payloads(self):
        rng=np.random.default_rng(902)
        bits=rng.integers(0,2**32,1024,dtype=np.uint32)
        bits[:8]=[0,0x80000000,0x7f800000,0xff800000,0x7fc01234,0x7f801234,1,0x007fffff]
        types=(np.float32,np.int32,np.uint32)
        for source in types:
            for destination in types:
                with self.subTest(source=source,destination=destination):
                    x=bits.view(source).reshape(32,32)
                    fn=lambda a:jax.lax.bitcast_convert_type(a.T,destination)
                    c=Compiled(export_function(fn,x),CompileOptions(target=KC705_STREAM_VECTOR,
                        math_mode='freestanding',allow_approximation=True,borrow_inputs=True))
                    try:
                        status,outputs=c.run(x)
                        self.assertEqual(status,0)
                        np.testing.assert_array_equal(outputs[0].view(np.uint32),bits.reshape(32,32).T)
                    finally:c.close()

    def test_integer_arithmetic_between_bitcasts(self):
        x=np.linspace(.001,2,1024,dtype=np.float32)
        def fn(x):
            bits=jax.lax.bitcast_convert_type(x,jnp.uint32)
            return jax.lax.bitcast_convert_type(jnp.uint32(0x7ef311c3)-bits,jnp.float32)
        c=Compiled(export_function(fn,x),CompileOptions(math_mode='freestanding',allow_approximation=True))
        try:
            status,outputs=c.run(x)
            self.assertEqual(status,0)
            np.testing.assert_array_equal(outputs[0].view(np.uint32),np.asarray(jax.jit(fn)(x)).view(np.uint32))
        finally:c.close()


if __name__=='__main__':unittest.main()
