#ifndef TINY3TPU_PROJECTION_BACKEND_H
#define TINY3TPU_PROJECTION_BACKEND_H
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Experimental target-specific external operation, version 1. The generated
 * four-argument entry ABI and legacy qgemm backend structure stay unchanged.
 * Implement this symbol when linking a stream-projection program. `user` is
 * backend->user (or null). Inputs/outputs are contiguous and remain alive until
 * synchronous completion. W is N x K, scales N, X M x K, Y M x N.
 * Returns zero on success. Nonfinite X must return an error. This interface
 * does not itself guarantee DMA alignment/location: the device implementation
 * must validate those constraints or stage explicitly into suitable storage.
 */
int tiny3tpu_stream_projection(void *user,const float *x,const int8_t *weights,
    const float *scales,float *output,uint32_t m,uint32_t k,uint32_t n);
/* Ordered F32 dot products; weight_transposed selects NxK versus KxN storage.
 * Each result starts at +0 and applies a rounded multiply then rounded add in
 * ascending K order. No FMA or reassociation is permitted. */
int tiny3tpu_stream_f32_gemv(void *user,const float *x,const float *weights,
    float *output,uint32_t k,uint32_t n,uint32_t weight_transposed);
/* operation=0: existing freestanding approximate GELU(x)*gate; operation=1:
 * bitwise copy (gate unused); operation=2: RMSNorm with unit-offset gate scale,
 * epsilon=1e-6, N<=4096; 3: softmax, N<=4096 (gate unused); 4: rotary
 * half pairs, gate=[sin,cos], even N<=4096; 5/6: vector add/multiply; 7/8:
 * add/multiply a scalar gate. Otherwise length 1..65536, no input/output overlap. */
int tiny3tpu_stream_vector(void *user,const float *x,const float *gate,float *output,
    uint32_t n,uint32_t operation);
#ifdef __cplusplus
}
#endif
#endif
