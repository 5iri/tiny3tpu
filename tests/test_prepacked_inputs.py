#!/usr/bin/env python3
"""Persistent operand layout correctness through the independent MMIO model."""
import ctypes
from dataclasses import replace
import json
from pathlib import Path
import sys
import unittest
import numpy as np
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from test_stablehlo_compiler import Compiled
from test_mmio_codegen import HARNESS
from tools.program import CompileOptions,KC705,CPU,prepare_inputs,PreparedInputCache,ProgramError
from tools.program._schedule import ExecutionPlan
from tools.program.indexing import AffineMap


class PrepackedInputTests(unittest.TestCase):
    def compile(self,plan,selected,borrow=True,**kwargs):
        options=CompileOptions(target=KC705,gemm_policy='tpu',borrow_inputs=borrow,prepack_inputs=selected,**kwargs)
        c=Compiled(None,options,harness=HARNESS,plan=plan,extra_sources=[ROOT/'src/mmio_backend.c'])
        self.addCleanup(c.close);c.library.configure.argtypes=[ctypes.c_uint,ctypes.c_uint]
        return c

    def test_operand_roles_batches_tails_and_backends(self):
        rng=np.random.default_rng(794)
        for batch in (None,2):
            for m,k,n in ((1,1,1),(5,9,7),(4,32,4),(8,9,17)):
                for selected in ((0,),(1,),(0,1)):
                    with self.subTest(batch=batch,shape=(m,k,n),selected=selected):
                        prefix=() if batch is None else (batch,)
                        a=rng.integers(-128,128,(*prefix,m,k),dtype=np.int8)
                        b=rng.integers(-128,128,(*prefix,k,n),dtype=np.int8)
                        p=ExecutionPlan();aid=p.value(a.shape,'int8');bid=p.value(b.shape,'int8');p.inputs=[aid,bid]
                        p.outputs=[p.operation('matmul',[aid,bid],(*prefix,m,n),'int32')]
                        c=self.compile(p,selected,borrow=(m!=5))
                        report=json.loads(json.dumps(c.report)) # persisted manifest must round-trip
                        inputs=prepare_inputs(report,[a,b],chunk_words=3)
                        self.assertEqual(len(p.inputs),2) # codegen must not mutate caller plan
                        self.assertEqual(len(inputs),2+len(selected))
                        self.assertEqual(c.report['packed_matmuls'],1)
                        for mode,flags in ((5,3),(5,0),(3,3),(0,3)):
                            c.library.configure(flags,0);status,actual=c.run(*inputs,mode=mode)
                            self.assertEqual(status,0)
                            np.testing.assert_array_equal(actual[0],a.astype(np.int64)@b.astype(np.int64))
                        if 0 not in selected:
                            a[:]=np.bitwise_not(a)
                            c.library.configure(3,0);status,actual=c.run(*inputs,mode=5)
                            self.assertEqual(status,0)
                            np.testing.assert_array_equal(actual[0],a.astype(np.int64)@b.astype(np.int64))

    def test_transposed_view_shared_by_three_consumers(self):
        rng=np.random.default_rng(12);a=rng.integers(-128,128,(2,9),dtype=np.int8)
        w=rng.integers(-128,128,(7,9),dtype=np.int8)
        p=ExecutionPlan();aid=p.value(a.shape,'int8');wid=p.value(w.shape,'int8');p.inputs=[aid,wid]
        p.outputs=[]
        for _ in range(3):
            view=p.operation('index',[wid],(9,7),'int8',map=AffineMap((9,7),(1,9)))
            p.outputs.append(p.operation('matmul',[aid,view],(2,7),'int32'))
        p.outputs.append(wid) # non-matmul consumer retains original representation
        c=self.compile(p,(1,));inputs=prepare_inputs(c.report,[a,w],chunk_words=5)
        self.assertEqual(len(c.report['input_prepacking']['buffers']),1)
        self.assertEqual(len(c.report['input_prepacking']['buffers'][0]['consumers']),3)
        self.assertEqual(c.report['packed_matmuls'],3)
        c.library.configure(3,0);status,actual=c.run(*inputs,mode=5)
        self.assertEqual(status,0)
        for out in actual[:3]:np.testing.assert_array_equal(out,a.astype(np.int64)@w.T.astype(np.int64))
        np.testing.assert_array_equal(actual[3],w)

    def test_composed_slice_map_and_distinct_representations(self):
        a=np.arange(10,dtype=np.int8).reshape(2,5)-5
        w=np.arange(35,dtype=np.int8).reshape(7,5)-17
        p=ExecutionPlan();aid=p.value(a.shape,'int8');wid=p.value(w.shape,'int8');p.inputs=[aid,wid]
        trans=p.operation('index',[wid],(5,7),'int8',map=AffineMap((5,7),(1,5)))
        sliced=p.operation('index',[trans],(5,3),'int8',map=AffineMap((5,3),(7,1),2))
        p.outputs=[p.operation('matmul',[aid,trans],(2,7),'int32'),p.operation('matmul',[aid,sliced],(2,3),'int32')]
        c=self.compile(p,(1,),borrow=False);inputs=prepare_inputs(c.report,[a,w],chunk_words=2)
        self.assertEqual(len(c.report['input_prepacking']['buffers']),2)
        c.library.configure(3,0);status,out=c.run(*inputs,mode=5)
        self.assertEqual(status,0)
        np.testing.assert_array_equal(out[0],a.astype(np.int64)@w.T.astype(np.int64))
        np.testing.assert_array_equal(out[1],a.astype(np.int64)@w[2:5].T.astype(np.int64))

    def test_preparation_contract_errors(self):
        p=ExecutionPlan();a=p.value((1,4),'int8');b=p.value((4,4),'int8');p.inputs=[a,b]
        p.outputs=[p.operation('matmul',[a,b],(1,4),'int32')]
        for bad in ((2,),(-1,),(1,1),(True,)):
            with self.assertRaises(ProgramError):self.compile(p,bad)
        c=self.compile(p,(1,));arrays=[np.zeros((1,4),np.int8),np.zeros((4,4),np.int8)]
        for bad in (arrays[:1],[arrays[0],arrays[1].astype(np.int32)],[arrays[0],arrays[1].ravel()]):
            with self.assertRaises(ProgramError):prepare_inputs(c.report,bad)
        with self.assertRaises(ProgramError):prepare_inputs(c.report,arrays,chunk_words=0)

    def test_cross_program_cache_reuse_and_changed_weights(self):
        cache=PreparedInputCache();w=np.arange(35,dtype=np.int8).reshape(5,7)
        packed=[]
        for rows in (1,3):
            p=ExecutionPlan();a=p.value((rows,5),'int8');b=p.value(w.shape,'int8');p.inputs=[a,b]
            p.outputs=[p.operation('matmul',[a,b],(rows,7),'int32')]
            c=self.compile(p,(1,));inputs=prepare_inputs(c.report,[np.ones((rows,5),np.int8),w],cache=cache)
            packed.append(inputs[-1])
        self.assertIs(packed[0],packed[1]);self.assertEqual((cache.hits,cache.misses),(1,1))
        self.assertEqual(cache.bytes,packed[0].nbytes)
        w[0,0]+=1
        changed=prepare_inputs(c.report,[np.ones((3,5),np.int8),w],cache=cache)
        self.assertIsNot(changed[-1],packed[-1]);self.assertEqual(cache.misses,2)
        c.library.configure(3,0);status,out=c.run(*changed,mode=5);self.assertEqual(status,0)
        np.testing.assert_array_equal(out[0],np.ones((3,5),np.int64)@w.astype(np.int64))
        cache.clear();self.assertEqual(cache.bytes,0)

if __name__=='__main__':unittest.main()
