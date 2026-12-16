#!/usr/bin/env python3
"""Check exact common-expression sharing and arithmetic-order boundaries."""
from pathlib import Path
import sys
import unittest
import numpy as np
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from tools.program._schedule import ExecutionPlan
from tools.program.optimize import eliminate_common_subexpressions
from tools.program import CompileOptions
from test_stablehlo_compiler import Compiled


class CommonSubexpressionTests(unittest.TestCase):
    def test_matching_expressions_and_distinct_output_aliases(self):
        p=ExecutionPlan();x=p.value((4,),'float32');p.inputs=[x]
        a=p.const(np.full(4,2,np.float32));b=p.const(np.full(4,2,np.float32))
        y=p.operation('mul',[x,a],(4,),'float32',source={'location':'first'})
        z=p.operation('mul',[x,b],(4,),'float32',source={'location':'second'})
        p.outputs=[y,z]
        report=eliminate_common_subexpressions(p)
        self.assertEqual(report['eliminated_nodes'],1)
        self.assertEqual(report['deduplicated_constants'],1)
        self.assertEqual(p.outputs,[y,y]);self.assertEqual(len(p.nodes),1)

    def test_float_operand_order_and_signed_zero_are_distinct(self):
        p=ExecutionPlan();x=p.value((),'float32');y=p.value((),'float32');p.inputs=[x,y]
        positive=p.const(np.float32(0));negative=p.const(np.float32(-0.))
        p.outputs=[p.operation('add',args,(),'float32') for args in ([x,y],[y,x],[x,positive],[x,negative])]
        report=eliminate_common_subexpressions(p)
        self.assertEqual(report['eliminated_nodes'],0);self.assertEqual(report['deduplicated_constants'],0)

    def test_semantic_parameters_are_distinct(self):
        p=ExecutionPlan();x=p.value((4,),'float32');p.inputs=[x]
        p.outputs=[p.operation('integer_pow',[x],(4,),'float32',exponent=e) for e in (2,3)]
        self.assertEqual(eliminate_common_subexpressions(p)['eliminated_nodes'],0)

    def test_compiled_stablehlo_matches_without_reassociation(self):
        source='''module {func.func @main(%x:tensor<4xf32>,%y:tensor<4xf32>) -> (tensor<4xf32>,tensor<4xf32>) {
          %a=stablehlo.multiply %x,%y:tensor<4xf32>
          %b=stablehlo.multiply %x,%y:tensor<4xf32>
          %c=stablehlo.add %a,%x:tensor<4xf32>
          %d=stablehlo.add %b,%x:tensor<4xf32>
          return %c,%d:tensor<4xf32>,tensor<4xf32>}}'''
        baseline=Compiled(source,CompileOptions());optimized=Compiled(source,CompileOptions(common_subexpressions=True))
        self.addCleanup(baseline.close);self.addCleanup(optimized.close)
        x=np.array([1e20,-1e20,-0.,np.nextafter(np.float32(1),np.float32(2))],np.float32)
        y=np.array([1e-20,1e-20,2.,3.],np.float32)
        sa,a=baseline.run(x,y);sb,b=optimized.run(x,y);self.assertEqual((sa,sb),(0,0))
        for left,right in zip(a,b):np.testing.assert_array_equal(left.view(np.uint32),right.view(np.uint32))
        self.assertEqual(optimized.report['common_subexpressions']['eliminated_nodes'],2)
        self.assertFalse(optimized.report['common_subexpressions']['float_reassociation'])

    def test_pure_loop_sharing_preserves_all_carry_values(self):
        import jax
        import jax.numpy as jnp
        from tools.jax_stablehlo import export_function
        def loop(x,limit,increment):
            return jax.lax.while_loop(lambda s:s[0]<limit,
                lambda s:(s[0]+np.int32(1),s[1]+increment),(np.int32(0),x))
        def function(x,limit):return loop(x,limit,1.),loop(x,limit,1.),loop(x,limit,2.)
        x=np.array([-0.,1.,-3.,np.nan],np.float32);limit=np.int32(3)
        source=export_function(function,x,limit)
        base=Compiled(source,CompileOptions());opt=Compiled(source,CompileOptions(common_subexpressions=True))
        self.addCleanup(base.close);self.addCleanup(opt.close)
        self.assertEqual(opt.report['common_subexpressions']['operations'].get('while'),1)
        for limit in (np.int32(0),np.int32(3),np.int32(9)):
            a,want=base.run(x,limit);b,got=opt.run(x,limit);self.assertEqual((a,b),(0,0))
            for v,w in zip(got,want):np.testing.assert_array_equal(v.view(np.uint32),w.view(np.uint32))

    def test_backend_loops_remain_separate(self):
        import jax
        from tools.jax_stablehlo import export_function
        def function(x,n):
            def loop():return jax.lax.while_loop(lambda s:s[0]<n,
                lambda s:(s[0]+np.int32(1),s[1]@x),(np.int32(0),x))[1]
            return loop(),loop()
        x=np.eye(2,dtype=np.float32)
        opt=Compiled(export_function(function,x,np.int32(1)),CompileOptions(common_subexpressions=True))
        self.addCleanup(opt.close)
        self.assertEqual(opt.report['common_subexpressions']['operations'].get('while',0),0)

    def test_deep_shared_region_dag_is_not_expanded_to_a_tree(self):
        import jax
        from tools.jax_stablehlo import export_function
        def function(x,n):
            def body(state):
                value=state[1]
                for _ in range(50):value=value*value
                return state[0]+np.int32(1),value
            def loop():return jax.lax.while_loop(lambda s:s[0]<n,body,(np.int32(0),x))[1]
            return loop(),loop()
        x=np.ones(2,dtype=np.float32)
        opt=Compiled(export_function(function,x,np.int32(1)),CompileOptions(common_subexpressions=True))
        self.addCleanup(opt.close)
        self.assertEqual(opt.report['common_subexpressions']['operations'].get('while'),1)
        status,values=opt.run(x,np.int32(1));self.assertEqual(status,0)
        for value in values:np.testing.assert_array_equal(value,x)

if __name__=='__main__':unittest.main()
