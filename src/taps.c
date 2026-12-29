/* A bank's FIR taps: see taps.h. */
#include <stdlib.h>
#include <string.h>
#include "alloc.h"
#include "taps.h"
#include "transform.h"

ap_taps *ap_taps_create(const float *taps, size_t stride, const int64_t *counts, int nt, int cplx){
  if(!taps || !counts || nt<1) return NULL;
  size_t total=0;
  for(int t=0;t<nt;t++){
    if(counts[t]<0 || (size_t)counts[t]>stride || counts[t]>INT32_MAX-16) return NULL;
    total += ap_taps_lane((int)counts[t])*(cplx?2u:1u);
  }
  ap_taps *s=calloc(1,sizeof(*s));
  if(!s) return NULL;
  s->refs=1; s->nt=nt; s->cplx=cplx?1:0;
  s->len=malloc((size_t)nt*sizeof(*s->len));
  s->off=malloc((size_t)nt*sizeof(*s->off));
  s->slab=ap_zalloc64((total?total:16u)*sizeof(float));
  if(!s->len || !s->off || !s->slab){ ap_taps_release(s); return NULL; }
  size_t pos=0;
  for(int t=0;t<nt;t++){
    const int L=(int)counts[t];
    const size_t lane=ap_taps_lane(L);
    float *tr=s->slab+pos;
    s->len[t]=L; s->off[t]=pos;
    if(cplx){
      const float *src=taps+2*(size_t)t*stride;
      float *ti=tr+lane;
      for(int k=0;k<L;k++){ tr[k]=src[2*k]; ti[k]=-src[2*k+1]; }
      pos += 2*lane;
    } else {
      memcpy(tr,taps+(size_t)t*stride,(size_t)L*sizeof(float));
      pos += lane;
    }
  }
  return s;
}

ap_taps *ap_taps_retain(ap_taps *t){
  if(t) __atomic_add_fetch(&t->refs,1,__ATOMIC_RELAXED);
  return t;
}

void ap_taps_release(ap_taps *t){
  if(!t || __atomic_sub_fetch(&t->refs,1,__ATOMIC_ACQ_REL)>0) return;
  free(t->len); free(t->off); ap_free(t->slab); free(t);
}

size_t ap_taps_nbytes(const ap_taps *t){
  return t ? ap_block_bytes(t)+ap_block_bytes(t->len)+ap_block_bytes(t->off)+ap_block_bytes(t->slab)
           : 0;
}

void ap_taps_block_over(const float *tr, const float *ti, int len, size_t n, float *block,
                        int *held){
  const size_t cnt=(size_t)len<n ? (size_t)len : n, half=cnt/2, was=(size_t)*held, wh=was/2;
  /* the taps from the centre on lie at 0.., those before it at the block's end */
  float * restrict on=block, * restrict before=block+2*(n-half);
  if(was-wh>cnt-half) memset(on+2*(cnt-half),0,2*((was-wh)-(cnt-half))*sizeof(float));
  if(wh>half) memset(block+2*(n-wh),0,2*(wh-half)*sizeof(float));
  if(ti){
    for(size_t i=0;i<cnt-half;i++){ on[2*i]=tr[half+i]; on[2*i+1]=-ti[half+i]; }
    for(size_t i=0;i<half;i++){ before[2*i]=tr[i]; before[2*i+1]=-ti[i]; }
  } else {
    for(size_t i=0;i<cnt-half;i++) on[2*i]=tr[half+i];
    for(size_t i=0;i<half;i++) before[2*i]=tr[i];
  }
  *held=(int)cnt;
}

void ap_taps_block(const float *tr, const float *ti, int len, size_t n, float *block){
  int held=0;
  memset(block,0,2*n*sizeof(float));
  ap_taps_block_over(tr,ti,len,n,block,&held);
}

void ap_taps_rows(const ap_taps *t, const int64_t *rows, int count, size_t stride, float *out){
  const size_t row=stride*(t->cplx?2u:1u);
  memset(out,0,(size_t)count*row*sizeof(float));
  for(int j=0;j<count;j++){
    const int i=rows ? (int)rows[j] : j;
    const size_t L=(size_t)t->len[i]<stride ? (size_t)t->len[i] : stride;
    const float *tr=ap_taps_re(t,i), *ti=ap_taps_im(t,i);
    float *o=out+(size_t)j*row;
    if(!ti){ memcpy(o,tr,L*sizeof(float)); continue; }
    for(size_t k=0;k<L;k++){ o[2*k]=tr[k]; o[2*k+1]=-ti[k]; }
  }
}

int ap_taps_spectra(const ap_taps *t, const int64_t *rows, int count, size_t n, ap_plan *with,
                    float *out){
  ap_plan *fft=with ? with : ap_create(n);
  float *block=ap_scratch64(2*n*sizeof(float));
  const int ok = fft && block;
  int held=0;
  if(ok) memset(block,0,2*n*sizeof(float));
  for(int j=0;ok && j<count;j++){
    const int i=rows ? (int)rows[j] : j;
    ap_taps_block_over(ap_taps_re(t,i),ap_taps_im(t,i),t->len[i],n,block,&held);
    ap_fft(fft,block,out+(size_t)j*2*n,AP_FORWARD);
  }
  ap_free(block);
  if(!with) ap_destroy(fft);
  return ok ? 0 : -1;
}
