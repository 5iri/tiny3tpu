#!/usr/bin/env python3
import unittest
import ctypes
import numpy as np
import jax
import jax.numpy as jnp
from test_stablehlo_compiler import Compiled,ROOT,HARNESS
from tools.jax_stablehlo import export_function
from tools.program import CompileOptions,CPU,KC705_STREAM_VECTOR
from tools.program.jax_ops import gelu_gate,silu_gate,rms_norm,rms_norm_direct,softmax_rows,rotary_pairs

class VectorCompilerTests(unittest.TestCase):
    def test_composite_and_cache_copy(self):
        rng=np.random.default_rng(512)
        for shape in ((17,),(2,2048)):
            x=rng.normal(size=shape).astype(np.float32);g=rng.normal(size=shape).astype(np.float32)
            source=export_function(gelu_gate,x,g)
            cpu=Compiled(source,CompileOptions(target=CPU,math_mode='freestanding',allow_approximation=True,borrow_inputs=True))
            stream=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,math_mode='freestanding',allow_approximation=True,borrow_inputs=True),
                extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(cpu.close);self.addCleanup(stream.close)
            a,expected=cpu.run(x,g);b,actual=stream.run(x,g);self.assertEqual((a,b),(0,0))
            np.testing.assert_array_equal(actual[0],expected[0]);self.assertEqual(len(stream.report['stream_vectors']),1)
        x=rng.normal(size=(32,256)).astype(np.float32);v=rng.normal(size=(1,256)).astype(np.float32);i=np.int32(7)
        def update(x,v,i):return jax.lax.dynamic_update_slice(x,v,(i,0))
        stream=Compiled(export_function(update,x,v,i),CompileOptions(target=KC705_STREAM_VECTOR,borrow_inputs=True),
            extra_sources=[ROOT/'tests/stream_projection_reference.c']);self.addCleanup(stream.close)
        status,got=stream.run(x,v,i);self.assertEqual(status,0);np.testing.assert_array_equal(got[0],update(x,v,i))
        self.assertEqual(len(stream.report['stream_copies']),1)

    def test_rms_norm_rows_tails_and_offsets(self):
        rng=np.random.default_rng(709)
        for shape in ((1,3),(3,17),(4,256),(2,640)):
            x=rng.normal(size=shape).astype(np.float32);s=rng.normal(size=(shape[1],)).astype(np.float32)
            source=export_function(rms_norm,x,s)
            options=dict(math_mode='freestanding',allow_approximation=True,borrow_inputs=True)
            cpu=Compiled(source,CompileOptions(target=CPU,**options))
            device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,**options),extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(cpu.close);self.addCleanup(device.close)
            a,want=cpu.run(x,s);b,got=device.run(x,s);self.assertEqual((a,b),(0,0))
            np.testing.assert_array_equal(got[0],want[0])
            self.assertEqual(device.report['stream_vectors'][0]['operation'],'rms_norm')

    def test_large_cache_copy_uses_bounded_dma_chunks(self):
        rng=np.random.default_rng(601)
        x=rng.normal(size=(8,129,128)).astype(np.float32)
        update=rng.normal(size=(8,1,128)).astype(np.float32)
        def function(x,y,i):return jax.lax.dynamic_update_slice(x,y,(0,i,0))
        source=export_function(function,x,update,np.int32(0))
        device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,borrow_inputs=True),
                        extra_sources=[ROOT/'tests/stream_projection_reference.c'])
        self.addCleanup(device.close)
        self.assertEqual(device.report['stream_copies'][0]['elements'],x.size)
        self.assertEqual(device.report['stream_update_rows'][0]['rows'],8)
        self.assertEqual(device.report['stream_update_rows'][0]['row_elements'],128)
        for position in (0,63,128):
            status,got=device.run(x,update,np.int32(position))
            self.assertEqual(status,0)
            np.testing.assert_array_equal(got[0],function(x,update,np.int32(position)))

    def test_update_rows_alignment_clamping_and_large_chunks(self):
        rng=np.random.default_rng(610)
        for shape,window,starts in (
                ((3,5,128),(2,1,64),((0,0,0),(1,4,16),(1,3,3),(-4,99,200))),
                ((3,31),(3,16),((0,0),(0,15))),
                ((2,131088),(1,131088),((0,0),(1,0))),
                ((2,7,31),(1,2,17),((0,0,0),(1,4,5)))):
            x=rng.normal(size=shape).astype(np.float32);y=rng.normal(size=window).astype(np.float32)
            def function(x,y,p):return jax.lax.dynamic_update_slice(x,y,tuple(p[i] for i in range(len(shape))))
            device=Compiled(export_function(function,x,y,np.array(starts[0],np.int32)),
                CompileOptions(target=KC705_STREAM_VECTOR,borrow_inputs=True),
                extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(device.close)
            self.assertEqual(bool(device.report['stream_update_rows']),window[-1]%16==0)
            for start in starts:
                p=np.array(start,np.int32);status,got=device.run(x,y,p)
                self.assertEqual(status,0)
                np.testing.assert_array_equal(got[0],function(x,y,p))

    def test_softmax_and_rotary_rows(self):
        rng=np.random.default_rng(711)
        for function in (softmax_rows,rotary_pairs):
            for shape in ((1,2),(3,18),(4,256)):
                x=rng.normal(size=shape).astype(np.float32)
                inputs=(x,) if function==softmax_rows else (x,rng.normal(size=shape).astype(np.float32))
                source=export_function(function,*inputs)
                options=dict(math_mode='freestanding',allow_approximation=True,borrow_inputs=True)
                cpu=Compiled(source,CompileOptions(target=CPU,**options))
                device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,**options),extra_sources=[ROOT/'tests/stream_projection_reference.c'])
                self.addCleanup(cpu.close);self.addCleanup(device.close)
                a,want=cpu.run(*inputs);b,got=device.run(*inputs);self.assertEqual((a,b),(0,0))
                np.testing.assert_array_equal(got[0],want[0])
        x=rng.normal(size=(4,256)).astype(np.float32);trig=rng.normal(size=(1,256)).astype(np.float32)
        source=export_function(lambda x,t:rotary_pairs(x,jnp.broadcast_to(t,x.shape)),x,trig)
        device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,math_mode='freestanding',allow_approximation=True,borrow_inputs=True),
            extra_sources=[ROOT/'tests/stream_projection_reference.c']);self.addCleanup(device.close)
        self.assertFalse(device.report['stream_vectors'][0]['copied_inputs'][1])
        status,got=device.run(x,trig);self.assertEqual(status,0)
        np.testing.assert_allclose(got[0],rotary_pairs(x,jnp.broadcast_to(trig,x.shape)),rtol=1e-6,atol=1e-6)

    def test_binary_vectors_scalars_and_views(self):
        rng=np.random.default_rng(1902)
        x=rng.normal(size=(2,32)).astype(np.float32);y=rng.normal(size=(2,32)).astype(np.float32)
        scalar=np.float32(-.125)
        for function,inputs in ((lambda x,y:x+y,(x,y)),(lambda x,y:x*y,(x,y)),
                (lambda x,s:s*x,(x,scalar)),(lambda x,s:x+s,(x,scalar)),
                (lambda x,y:x[:,::2]*y[:,::2],(x,y))):
            source=export_function(function,*inputs)
            cpu=Compiled(source,CompileOptions(target=CPU,borrow_inputs=True))
            device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,borrow_inputs=True),extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(cpu.close);self.addCleanup(device.close)
            a,want=cpu.run(*inputs);b,got=device.run(*inputs);self.assertEqual((a,b),(0,0))
            np.testing.assert_array_equal(got[0],want[0]);self.assertTrue(device.report['stream_vectors'])

    def test_borrowed_outputs_and_fallback(self):
        x=np.arange(24,dtype=np.float32).reshape(3,8);i=np.arange(8,dtype=np.int32)
        def function(x,i):return x+2,x.T,i+1,x>4,jnp.float32(-0.),jnp.ones((7,),jnp.float32)
        harness=HARNESS+'''
static const void *views[T3P_OUTPUT_COUNT];
int run_views(const void *const *inputs,void *const *outputs){return t3p_run_borrowed(inputs,outputs,views,&workspace,0);}
const void *view_address(unsigned i){return views[i];}
'''
        compiled=Compiled(export_function(function,x,i),CompileOptions(target=CPU,borrow_inputs=True),harness=harness)
        self.addCleanup(compiled.close)
        lib=compiled.library;lib.run_views.argtypes=[ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(ctypes.c_void_p)]
        lib.view_address.argtypes=[ctypes.c_uint];lib.view_address.restype=ctypes.c_void_p
        outputs=[np.full(s['shape'],17,dtype=s['dtype']) for s in compiled.report['signature']['outputs']]
        ips=(ctypes.c_void_p*2)(x.ctypes.data,i.ctypes.data);ops=(ctypes.c_void_p*len(outputs))(*(o.ctypes.data for o in outputs))
        self.assertEqual(lib.run_views(ips,ops),0)
        expected=function(x,i)
        for j,(spec,want) in enumerate(zip(compiled.report['signature']['outputs'],expected)):
            raw=ctypes.string_at(lib.view_address(j),spec['bytes']);got=np.frombuffer(raw,dtype=spec['dtype']).reshape(spec['shape'])
            np.testing.assert_array_equal(got,want)
            if compiled.report['output_views'][j]['contiguous']:
                self.assertNotEqual(lib.view_address(j),outputs[j].ctypes.data)
                np.testing.assert_array_equal(outputs[j],np.full(spec['shape'],17,dtype=spec['dtype']))
            else:self.assertEqual(lib.view_address(j),outputs[j].ctypes.data)

    def test_broadcast_scalar_dma_and_splats(self):
        x=np.linspace(-1,1,64,dtype=np.float32).reshape(2,32)
        values=np.arange(32,dtype=np.float32)
        cases=[(lambda x,s:x*jnp.broadcast_to(s[3],x.shape),True),
               (lambda x,s:jnp.broadcast_to(s[0],x.shape)+x,True),
               (lambda x,s:x*jnp.full(x.shape,-.125,jnp.float32),True),
               (lambda x,s:x+jnp.broadcast_to(s,x.shape),False)]
        for function,scalar in cases:
            source=export_function(function,x,values)
            device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,borrow_inputs=True),
                extra_sources=[ROOT/'tests/stream_projection_reference.c']);self.addCleanup(device.close)
            status,got=device.run(x,values);self.assertEqual(status,0)
            np.testing.assert_array_equal(got[0],function(x,values))
            self.assertEqual(device.report['stream_vectors'][0]['scalar_rhs'],scalar)

    def test_gelu_strided_batches_use_contiguous_rows(self):
        rng=np.random.default_rng(144)
        for shape,rows,width in (((6,2,2048),6,2048),((2,3,2,32),6,32),((3,2,17),1,51)):
            x=rng.normal(size=shape).astype(np.float32)
            def function(x):return gelu_gate(x[...,0,:],x[...,1,:])
            source=export_function(function,x)
            options=dict(math_mode='freestanding',allow_approximation=True,borrow_inputs=True)
            base=Compiled(source,CompileOptions(target=CPU,**options))
            device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,**options),
                extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(base.close);self.addCleanup(device.close)
            a,want=base.run(x);b,got=device.run(x);self.assertEqual((a,b),(0,0))
            np.testing.assert_array_equal(got[0],want[0])
            record=device.report['stream_vectors'][0]
            self.assertEqual((record['rows'],record['elements']),(rows,width))
            self.assertEqual(record['copied_inputs'],[rows==1,rows==1])

    def test_silu_gate_composite(self):
        rng=np.random.default_rng(915)
        for shape in ((17,),(2,2048)):
            x=rng.normal(size=shape).astype(np.float32);g=rng.normal(size=shape).astype(np.float32)
            source=export_function(silu_gate,x,g)
            options=dict(math_mode='freestanding',allow_approximation=True,borrow_inputs=True)
            cpu=Compiled(source,CompileOptions(target=CPU,**options))
            device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,**options),
                extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(cpu.close);self.addCleanup(device.close)
            a,want=cpu.run(x,g);b,got=device.run(x,g);self.assertEqual((a,b),(0,0))
            np.testing.assert_array_equal(got[0],want[0])
            self.assertEqual(device.report['stream_vectors'][0]['operation'],'silu_gate')

    def test_rms_norm_direct_composite(self):
        rng=np.random.default_rng(1010)
        for rows,width in ((1,17),(4,128)):
            x=rng.normal(size=(rows,width)).astype(np.float32)
            s=rng.normal(size=(width,)).astype(np.float32)
            s[0]=np.float32(1e-9)
            source=export_function(rms_norm_direct,x,s)
            options=dict(math_mode='freestanding',allow_approximation=True,borrow_inputs=True)
            cpu=Compiled(source,CompileOptions(target=CPU,**options))
            device=Compiled(source,CompileOptions(target=KC705_STREAM_VECTOR,**options),
                extra_sources=[ROOT/'tests/stream_projection_reference.c'])
            self.addCleanup(cpu.close);self.addCleanup(device.close)
            a,want=cpu.run(x,s);b,got=device.run(x,s);self.assertEqual((a,b),(0,0))
            np.testing.assert_allclose(got[0],want[0],rtol=1e-6,atol=1e-6)
            self.assertEqual(device.report['stream_vectors'][0]['operation'],'rms_norm_direct')

if __name__=='__main__':unittest.main()
