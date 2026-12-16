/* Independent host reference for testing the external projection ABI. No RTL
 * or FPGA performance is represented by this implementation. */
#include "tiny3tpu_projection_backend.h"
#include <math.h>
#include <stdlib.h>
int tiny3tpu_stream_f32_gemv(void *user,const float *x,const float *weights,
    float *output,uint32_t k,uint32_t n,uint32_t weight_transposed) {
    (void)user;
    for(uint32_t col=0;col<n;col++) {
        volatile float sum=0;
        for(uint32_t i=0;i<k;i++) {
            volatile float product=x[i]*weights[weight_transposed?(size_t)col*k+i:(size_t)i*n+col];
            sum=sum+product;
        }
        output[col]=sum;
    }
    return 0;
}
int tiny3tpu_stream_projection(void *user,const float *x,const int8_t *weights,
    const float *scales,float *output,uint32_t m,uint32_t k,uint32_t n) {
    (void)user;
    int8_t *digits=(int8_t*)malloc((size_t)k*3);
    if(!digits)return -1;
    for(uint32_t row=0;row<m;row++) {
        float bound=0;
        for(uint32_t i=0;i<k;i++) {
            float v=x[(size_t)row*k+i];
            if(!isfinite(v)){free(digits);return -2;}
            if(fabsf(v)>bound)bound=fabsf(v);
        }
        volatile float scale=bound>0?bound/8355711.0f:1.0f;
        for(uint32_t i=0;i<k;i++) {
            volatile float ratio=x[(size_t)row*k+i]/scale;
            float rounded=nearbyintf(ratio);
            // Match the saturating JAX F32->I32 conversion before clamping.
            int32_t q=isnan(rounded)?0:rounded>=8355711.0f?8355711:rounded<=-8355711.0f?-8355711:(int32_t)rounded;
            for(unsigned p=0;p<3;p++) {
                int32_t digit=(int32_t)(((uint32_t)q+128)&255)-128;
                digits[i*3+p]=(int8_t)digit;q=(q-digit)/256;
            }
        }
        for(uint32_t col=0;col<n;col++) {
            int32_t sums[3]={0,0,0};
            for(uint32_t i=0;i<k;i++)for(unsigned p=0;p<3;p++)sums[p]+=(int32_t)weights[(size_t)col*k+i]*digits[i*3+p];
            volatile float a=(float)sums[0],b=(float)sums[1]*256.0f,c=(float)sums[2]*65536.0f;
            volatile float ab=a+b,abc=ab+c,scaled=abc*scale,result=scaled*scales[col];
            output[(size_t)row*n+col]=result;
        }
    }
    free(digits);return 0;
}


#include <string.h>
#include "tiny3tpu_program_math.h"
int tiny3tpu_stream_vector(void *user,const float *x,const float *gate,float *out,uint32_t n,uint32_t op) {
    (void)user;if(op>10)return -1;
    if(op==9){
        for(uint32_t i=0;i<n;i++){
            volatile float a=x[i],neg_a=-a,e=t3p_exp(neg_a),denom=1.f+e,s=a/denom,result=s*gate[i];out[i]=result;
        }return 0;
    }
    if(op>=5&&op<=8){
        for(uint32_t i=0;i<n;i++){
            volatile float a=x[i],b=gate[op>=7?0:i],y=(op==5||op==7)?a+b:a*b;out[i]=y;
        }return 0;
    }
    if(op==3){
        float maximum=-INFINITY;
        for(uint32_t i=0;i<n;i++)maximum=t3p_max(maximum,x[i]);
        volatile float sum=0;
        for(uint32_t i=0;i<n;i++){volatile float diff=x[i]-maximum;out[i]=t3p_exp(diff);sum=sum+out[i];}
        for(uint32_t i=0;i<n;i++){volatile float result=out[i]/sum;out[i]=result;}return 0;
    }
    if(op==4){
        for(uint32_t i=0;i<n/2;i++){
            volatile float ac=x[i]*gate[i+n/2],bs=x[i+n/2]*gate[i],bc=x[i+n/2]*gate[i+n/2],as=x[i]*gate[i];
            volatile float a=ac-bs,b=bc+as;out[i]=a;out[i+n/2]=b;
        }return 0;
    }
    if(op==2||op==10){
        volatile float sum=0;
        for(uint32_t i=0;i<n;i++){volatile float square=x[i]*x[i];sum=sum+square;}
        volatile float mean=sum/(float)n,var=mean+1e-6f,root=t3p_sqrt(var),factor=1.f/root;
        for(uint32_t i=0;i<n;i++){volatile float a=x[i]*factor,b=(op==10)?gate[i]:(1.f+gate[i]),y=a*b;out[i]=y;}
        return 0;
    }
    for(uint32_t i=0;i<n;i++) {
        if(op==1){memcpy(out+i,x+i,4);continue;}
        volatile float a=x[i],x2=a*a,x3=x2*a,cube=.044715f*x3,sum=a+cube,z=.7978845608028654f*sum;
        volatile float t=t3p_tanh(z),plus=1.f+t,half=.5f*plus,g=a*half,result=g*gate[i];out[i]=result;
    }
    return 0;
}
