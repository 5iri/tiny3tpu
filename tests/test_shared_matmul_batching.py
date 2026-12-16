#!/usr/bin/env python3
"""Exact, hardware-unchanged fusion of independent INT8 matrix products."""
import ctypes
from pathlib import Path
import sys
import unittest
import numpy as np
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from test_stablehlo_compiler import Compiled
from test_mmio_codegen import HARNESS
from tools.program import CompileOptions,KC705,prepare_inputs
from tools.program._schedule import ExecutionPlan
from tools.program.optimize import batch_shared_integer_matmuls


class SharedMatmulBatchingTests(unittest.TestCase):
    def test_partial_tiles_extremes_and_prepared_weights(self):
        rng=np.random.default_rng(907)
        for k,n in ((1,1),(9,7),(64,32),(17,4)):
            for prepack in (False,True):
                with self.subTest(k=k,n=n,prepack=prepack):
                    xs=[rng.integers(-128,128,(1,k),dtype=np.int8) for _ in range(3)]
                    xs[0].fill(-128)
                    weight=rng.integers(-128,128,(k,n),dtype=np.int8)
                    p=ExecutionPlan();aids=[p.value((1,k),'int8') for _ in xs];wid=p.value((k,n),'int8')
                    p.inputs=[*aids,wid];p.outputs=[p.operation('matmul',[a,wid],(1,n),'int32') for a in aids]
                    report=batch_shared_integer_matmuls(p)
                    self.assertEqual(report['eliminated_matmuls'],2)
                    c=Compiled(None,CompileOptions(target=KC705,gemm_policy='tpu',borrow_inputs=True,
                        prepack_inputs=(3,) if prepack else ()),harness=HARNESS,plan=p,extra_sources=[ROOT/'src/mmio_backend.c'])
                    self.addCleanup(c.close);c.library.configure.argtypes=[ctypes.c_uint,ctypes.c_uint]
                    inputs=prepare_inputs(c.report,[*xs,weight]);c.library.configure(3|8,0)
                    status,actual=c.run(*inputs,mode=5);self.assertEqual(status,0)
                    for x,y in zip(xs,actual):np.testing.assert_array_equal(y,x.astype(np.int64)@weight.astype(np.int64))
                    self.assertEqual(c.library.specialized_calls(),1)
                    self.assertEqual(c.library.accesses(),c.report['specialized_matmuls'][0]['register_transactions_min'])

    def test_dependent_products_are_not_combined(self):
        p=ExecutionPlan();a=p.value((1,4),'int8');w=p.value((4,4),'int8');p.inputs=[a,w]
        first=p.operation('matmul',[a,w],(1,4),'int32')
        next_a=p.operation('convert_element_type',[first],(1,4),'int8')
        second=p.operation('matmul',[next_a,w],(1,4),'int32');p.outputs=[first,second]
        self.assertEqual(batch_shared_integer_matmuls(p)['eliminated_matmuls'],0);p.validate()

    def test_shared_left_operand_uses_columns_and_strided_outputs(self):
        rng=np.random.default_rng(402)
        w=rng.integers(-128,128,(17,9),dtype=np.int8)
        xs=[rng.integers(-128,128,(9,n),dtype=np.int8) for n in (1,2,1)]
        p=ExecutionPlan();wid=p.value(w.shape,'int8');xids=[p.value(x.shape,'int8') for x in xs]
        p.inputs=[wid,*xids];p.outputs=[p.operation('matmul',[wid,x],(17,v.shape[1]),'int32') for x,v in zip(xids,xs)]
        report=batch_shared_integer_matmuls(p);self.assertEqual(report['eliminated_matmuls'],2)
        self.assertEqual(report['groups'][0]['shared_operand'],'lhs')
        c=Compiled(None,CompileOptions(target=KC705,gemm_policy='tpu',borrow_inputs=True,prepack_inputs=(0,)),
                   harness=HARNESS,plan=p,extra_sources=[ROOT/'src/mmio_backend.c'])
        self.addCleanup(c.close);c.library.configure.argtypes=[ctypes.c_uint,ctypes.c_uint]
        inputs=prepare_inputs(c.report,[w,*xs]);c.library.configure(3|8,0)
        status,actual=c.run(*inputs,mode=5);self.assertEqual(status,0)
        for x,y in zip(xs,actual):np.testing.assert_array_equal(y,w.astype(np.int64)@x.astype(np.int64))
        self.assertEqual(c.library.specialized_calls(),1)

    def test_capacity_limit_and_float_products_are_preserved(self):
        for rows,dtype in ((3,'int8'),(1,'float32')):
            p=ExecutionPlan();a=p.value((rows,4),dtype);b=p.value((rows,4),dtype);w=p.value((4,4),dtype)
            p.inputs=[a,b,w];out='int32' if dtype=='int8' else 'float32'
            p.outputs=[p.operation('matmul',[i,w],(rows,4),out) for i in (a,b)]
            self.assertEqual(batch_shared_integer_matmuls(p)['eliminated_matmuls'],0)

    def test_deep_dependency_graph_uses_iterative_walk(self):
        p=ExecutionPlan();x=p.value((1,4),'int8');w=p.value((4,4),'int8');p.inputs=[x,w]
        for _ in range(1500):x=p.operation('index',[x],(1,4),'int8',map=range(4))
        p.outputs=[p.operation('matmul',[x,w],(1,4),'int32') for _ in range(3)]
        self.assertEqual(batch_shared_integer_matmuls(p)['eliminated_matmuls'],2);p.validate()

if __name__=='__main__':unittest.main()
