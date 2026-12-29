/* matchedfilter: public API over whichever kernel Highway's runtime dispatch
 * selected.  Nothing here is target-specific, so it compiles at the baseline
 * and is safe to execute before the CPU has been interrogated.
 *
 * Set MF_ISA to a Highway target name -- SSE4, AVX2, AVX3, NEON, EMU128 --
 * to narrow the choice; `matchedfilter.backend()` reports what was picked.
 */
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <time.h>
#include <math.h>
#include <stdint.h>
#include "alloc.h"
#include "matchedfilter.h"
#include "transform.h"
#include "backend.h"
#include "q15.h"
#include "env.h"
#include "threadstore.h"

/* A plan names a transform (its back end, length and kind); the transform itself -- tables and
   working buffers, 40 to 250 KB at the lengths a leaf bank uses -- is the running thread's,
   one per name however many plans ask for it (transform_of). A bank of a million templates is
   ten thousand plans of the same few lengths. Lengths past AP_THREAD_TRANSFORM_MAX keep one of their own:
   few plans have them, and theirs is megabytes that should go when the plan does. */
struct ap_plan {
  const ap_backend *be;
  size_t n;
  int pairbatch;              /* made by create_pairbatch */
  long pbmax;                 /* MF_PBMAX when the plan was made: it chooses the kind of kernel */
  void *h;                    /* its own transform, or the one last found for it ... */
  uint64_t store;             /* ... in the thread store with this id (0: its own) */
};

#define pick() ap_backend_active()

const char *ap_isa(void){ const ap_backend *b=pick(); return b?b->name:"unsupported"; }

int ap_supported(size_t N){
  const ap_backend *b=pick();
  return b && b->supported(N);
}

/* A sub-plan takes its parent's back end, not whatever is selected when it is built
   (lazily, possibly after set_target): a plan keeps one kernel for every call. */
static const ap_backend *be_of(const ap_plan *like){ return like ? like->be : pick(); }

typedef struct { const ap_backend *be; size_t n; int pairbatch; long pbmax; void *h; } transform;
typedef struct { uint64_t id; transform *held; int count, cap; } transform_store;

static void transform_store_release(transform_store *s){
  for(int i=0;i<s->count;i++) s->held[i].be->destroy(s->held[i].h);
  free(s->held);
}
AP_THREAD_STORE(transform_store, transform_store, transform_store_release)

/* The calling thread's transform for plan p, made on its first use here; NULL when it cannot be
   allocated. The plan remembers the last one with its store's id, which no other store ever
   has, so a thread that exited is not mistaken for one made later at the same address. */
static void *transform_find(ap_plan *p){
  static uint64_t last_id;
  transform_store *s=transform_store_get();
  if(!s) return NULL;
  if(!s->id) s->id=__atomic_add_fetch(&last_id,1,__ATOMIC_RELAXED);
  if(p->store==s->id) return p->h;
  void *h=NULL;
  for(int i=0;i<s->count && !h;i++){
    const transform *t=&s->held[i];
    if(t->be==p->be && t->n==p->n && t->pairbatch==p->pairbatch && t->pbmax==p->pbmax) h=t->h;
  }
  if(!h){
    if(s->count==s->cap){
      const int cap=s->cap ? 2*s->cap : 8;
      transform *held=realloc(s->held,(size_t)cap*sizeof(*held));
      if(!held) return NULL;
      s->held=held; s->cap=cap;
    }
    h=p->pairbatch ? p->be->create_pairbatch(p->n) : p->be->create(p->n);
    if(!h) return NULL;
    s->held[s->count++]=(transform){p->be,p->n,p->pairbatch,p->pbmax,h};
  }
  p->h=h; p->store=s->id;
  return h;
}

/* The transform plan p runs on this thread. A plan is made on the thread that finds out
   whether its transform can be: only a later thread's first use of it can fail here, for want
   of memory, where a transform has no result to report that with. */
static inline void *transform_of(const ap_plan *p){
  if(!p->store) return p->h;
  void *h=transform_find((ap_plan *)p);
  if(!h){ fprintf(stderr,"matchedfilter: out of memory for a %zu-point transform\n",p->n); abort(); }
  return h;
}

const void *ap_plan_backend(const ap_plan *p){ return p ? p->be : NULL; }

static ap_plan *plan_on(const ap_backend *b,size_t N,int pairbatch){
  ap_plan *p=calloc(1,sizeof(*p));
  if(!p) return NULL;
  p->be=b; p->n=N; p->pairbatch=pairbatch; p->pbmax=ap_env_int("MF_PBMAX",-1);
  if(N<=AP_THREAD_TRANSFORM_MAX) p->h=transform_find(p);
  else p->h=pairbatch ? b->create_pairbatch(N) : b->create(N);
  if(!p->h){ free(p); return NULL; }
  return p;
}

static ap_plan *create_on(const ap_backend *b,size_t N){
  return b && b->supported(N) ? plan_on(b,N,0) : NULL;
}

ap_plan *ap_create(size_t N){ return create_on(pick(),N); }
ap_plan *ap_create_like(const ap_plan *like,size_t N){ return create_on(be_of(like),N); }

static ap_plan *create_pairbatch_on(const ap_backend *b,size_t N){
  if(!b || N<64 || N>2048 || !b->supported(N) || !b->create_pairbatch) return NULL;
  return plan_on(b,N,1);
}

ap_plan *ap_create_pairbatch(size_t N){ return create_pairbatch_on(pick(),N); }
ap_plan *ap_create_pairbatch_like(const ap_plan *like,size_t N){
  return create_pairbatch_on(be_of(like),N);
}

void ap_destroy(ap_plan *p){
  if(!p) return;
  if(!p->store) p->be->destroy(p->h);
  free(p);
}

/* The transforms the plan holds alone: the thread's shared ones are no plan's. */
size_t ap_plan_nbytes(const ap_plan *p){
  if(!p) return 0;
  return ap_block_bytes(p) + (!p->store && p->be->nbytes ? p->be->nbytes(p->h) : 0);
}

size_t ap_transforms_nbytes(void){
  const transform_store *s=transform_store_peek();
  size_t total=0;
  for(int i=0;s && i<s->count;i++)
    if(s->held[i].be->nbytes) total+=s->held[i].be->nbytes(s->held[i].h);
  return total;
}

void ap_fft(ap_plan *p,const float *in,float *out,int sign){
  p->be->fft(transform_of(p),in,out,sign==AP_BACKWARD);
}
void ap_fft_forward_scaled(ap_plan *p,const float *in,size_t have_floats,size_t stride,
                           float scale,float *out){
  p->be->fft_forward_scaled(transform_of(p),in,have_floats,stride,scale,out);
}
void ap_fft_forward_scaled_gm(ap_plan *p,const float *in,size_t have_floats,size_t stride,
                              float scale,float *re,float *im,float *scratch){
  if(p->be->fft_forward_scaled_gm){
    p->be->fft_forward_scaled_gm(transform_of(p),in,have_floats,stride,scale,re,im,scratch);
    return;
  }
  p->be->fft_forward_scaled(transform_of(p),in,have_floats,stride,scale,scratch);
  int n1=0,n2=0;
  const int gm=ap_plan_split(p,&n1,&n2) && ap_has_fused_prod(p);
  p->be->split_store(scratch,re,im,p->n,0,gm?n1:0,n2,p->be->lanes);
}
int ap_fft_forward_batch(ap_plan *p,const float *const *srcs,const size_t *haves,int cnt,
                         float scale,float *const *outs){
  if(!p || !p->be->fft_forward_batch) return -1;
  return p->be->fft_forward_batch(transform_of(p),srcs,haves,cnt,scale,outs);
}
int ap_fft_forward_batch_prefix(ap_plan *p,const float *const *srcs,const size_t *haves,int cnt,
                                float scale,size_t out_bins,float *const *outs){
  if(!p) return -1;
  if(p->be->fft_forward_batch_prefix)
    return p->be->fft_forward_batch_prefix(transform_of(p),srcs,haves,cnt,scale,out_bins,outs);
  if(!p->be->fft_forward_batch) return -1;
  return p->be->fft_forward_batch(transform_of(p),srcs,haves,cnt,scale,outs);
}
int ap_fft_real_batch(ap_plan *p,const float *const *srcs,const size_t *haves,size_t stride,
                      int cnt,float scale,const float *rtw,int mirror,float *const *outs){
  if(!p || !p->be->fft_real_batch) return -1;
  return p->be->fft_real_batch(transform_of(p),srcs,haves,stride,cnt,scale,rtw,mirror,outs);
}
int ap_fft_quad_pair_batch(ap_plan *p,const float *const *zsrcs,const size_t *haves,int cnt,
                           float scale,const float *rtw,float *const *out_re,float *const *out_im){
  if(!p || !p->be->fft_quad_pair_batch) return -1;
  return p->be->fft_quad_pair_batch(transform_of(p),zsrcs,haves,cnt,scale,rtw,out_re,out_im);
}
int ap_fft_backward_batch(ap_plan *p,const float *const *srcs,size_t have_bins,int cnt,
                          float *const *outs){
  if(!p || !p->be->fft_backward_batch) return -1;
  return p->be->fft_backward_batch(transform_of(p),srcs,have_bins,cnt,outs);
}
void ap_fft_backward_padded(ap_plan *p,const float *in,size_t have_bins,float *out){
  if(p->be->fft_backward_padded) p->be->fft_backward_padded(transform_of(p),in,have_bins,out);
  else p->be->fft(transform_of(p),in,out,1);
}

void ap_td_corr(const float *x,const float *taps,int L,int nlag,float *out){
  pick()->td_corr(x,taps,L,nlag,out);
}
void ap_td_corr_ex(const float *x,int x_real,const float *tr,const float *ti,int L,int nlag,
                   float *out){
  pick()->td_corr_ex(x,x_real,tr,ti,L,nlag,out);
}
void ap_td_corr_ex_on(const ap_plan *p,const float *x,int x_real,const float *tr,const float *ti,
                      int L,int nlag,float *out){
  be_of(p)->td_corr_ex(x,x_real,tr,ti,L,nlag,out);
}

void ap_split_store_on(const ap_plan *p,const float *x,float *re,float *im,size_t n,int conj,
                       int n1,int n2,int w){
  be_of(p)->split_store(x,re,im,n,conj,n1,n2,w);
}
void ap_scale_load_on(const ap_plan *p,float *dst,const float *src,size_t have,size_t n,
                      size_t stride,float scale){
  be_of(p)->scale_load(dst,src,have,n,stride,scale);
}
void ap_lanes_transpose_on(const ap_plan *p,float *dst,const float *const *src,int cnt,size_t n,
                           int w){
  be_of(p)->lanes_transpose(dst,src,cnt,n,w);
}
void ap_real_split_on(const ap_plan *p,const float *Z,const float *tw,size_t n,float *X){
  be_of(p)->real_split(Z,tw,n,X);
}
void ap_real_split_pos_on(const ap_plan *p,const float *Z,const float *tw,size_t n,float *X){
  be_of(p)->real_split_pos(Z,tw,n,X);
}
void ap_real_split_mirror_on(const ap_plan *p,float *X,size_t n){
  be_of(p)->real_split_mirror(X,n);
}

void ap_root_merge_on(const ap_plan *p,const float *D,const float *T,size_t k0,size_t k1,
                      float scale,const float *tw,size_t n,float *Z){
  be_of(p)->root_merge(D,T,k0,k1,scale,tw,n,Z);
}

/* split-input binned max, for callers that already hold re/im apart */
int ap_binmax_split(ap_plan *p,const float *re,const float *im,
                    size_t binsize,float threshold,ap_peak *peaks,int *count,
                    int sign,size_t start,size_t end,const unsigned *ph){
  if(!p||!binsize) return -1;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  if(!p->be->binmax_split) return -1;
  const size_t nb=ap_bin_count(binsize,start,end,ph?ph[0]:0u);
  if(p->be->binmax_split(transform_of(p),re,im,binsize,threshold,peaks,sign==AP_BACKWARD,start,end,ph)<0)
    return -1;
  int c=0; for(size_t j=0;j<nb;j++) if(peaks[j].index>=0) c++;
  if(count) *count=c;
  return c;
}

/* matched-filter product fused into the transform's load; -1 if unavailable */
int ap_plan_split(const ap_plan *p,int *n1,int *n2){
  if(!p||!p->be->split) return 0;
  return p->be->split(transform_of(p),n1,n2);
}

int ap_has_fused_prod(const ap_plan *p){
  if(!p||!p->be->has_prod||!p->be->binmax_prod) return 0;
  return p->be->has_prod(transform_of(p));
}

int ap_plan_pairbatch(const ap_plan *p){
  if(!p||!p->be->pairbatch||!p->be->binmax_prod_batch) return 0;
  return p->be->pairbatch(transform_of(p));
}

int ap_plan_broadcast_data(const ap_plan *p){
  return p && p->be->broadcast_data && p->be->broadcast_data(transform_of(p));
}

int ap_binmax_prod_batch_peaks(ap_plan *p,const float *dr,const float *di,
                         const float *tr,const float *ti,int nlane,
                         size_t binsize,float threshold,ap_peak *peaks,
                         int sign,size_t start,size_t end,const unsigned *ph){
  if(!p||!binsize||nlane<1) return -1;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  if(!p->be->binmax_prod_batch) return -1;
  /* The bank counts while scattering these peaks; do not scan them twice. */
  return p->be->binmax_prod_batch(transform_of(p),dr,di,tr,ti,nlane,binsize,threshold,
                                 peaks,sign==AP_BACKWARD,start,end,ph);
}

int ap_binmax_prod_batch_lanes_peaks(ap_plan *p,const float *dr,const float *di,
                                     const float *tr,const float *ti,int nlane,
                                     size_t binsize,float threshold,ap_peak *peaks,
                                     int sign,size_t start,size_t end,const unsigned *ph){
  if(!p||!binsize||nlane<1) return -1;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  if(!p->be->binmax_prod_batch_lanes) return -1;
  return p->be->binmax_prod_batch_lanes(transform_of(p),dr,di,tr,ti,nlane,binsize,threshold,
                                       peaks,sign==AP_BACKWARD,start,end,ph);
}

int ap_binmax_prod_gather_lanes_peaks(ap_plan *p,const float *const *drp,const float *const *dip,
                                      const float *const *trp,const float *const *tip,int nlane,
                                      size_t binsize,float threshold,ap_peak *peaks,
                                      int sign,size_t start,size_t end,const unsigned *ph);
int ap_binmax_prod_gather_lanes_peaks(ap_plan *p,const float *const *drp,const float *const *dip,
                                      const float *const *trp,const float *const *tip,int nlane,
                                      size_t binsize,float threshold,ap_peak *peaks,
                                      int sign,size_t start,size_t end,const unsigned *ph){
  if(!p||!binsize||nlane<1) return -1;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  if(!p->be->binmax_prod_gather_lanes) return -1;
  return p->be->binmax_prod_gather_lanes(transform_of(p),drp,dip,trp,tip,nlane,binsize,threshold,
                                         peaks,sign==AP_BACKWARD,start,end,ph);
}

ap_prod_kernel ap_plan_prod_kernel(const ap_plan *p,float threshold){
  ap_prod_kernel k={NULL,NULL};
  if(p){
    k.context=transform_of(p);
    k.run=threshold>0.f && p->be->binmax_prod_threshold
        ? p->be->binmax_prod_threshold : p->be->binmax_prod;
  }
  return k;
}

int ap_corr_prod(ap_plan *p,const float *dr,const float *di,
                 const float *tr,const float *ti,float *out){
  if(!p||!p->be->corr_prod) return -1;
  return p->be->corr_prod(transform_of(p),dr,di,tr,ti,out);
}
int ap_corr_prod_window(ap_plan *p,const float *dr,const float *di,
                        const float *tr,const float *ti,size_t blo,size_t end,float *dst,
                        float *scratch,int stream){
  if(!p||!p->be->corr_prod_window) return -1;
  return p->be->corr_prod_window(transform_of(p),dr,di,tr,ti,blo,end,dst,scratch,stream);
}
int ap_corr_prod_window_multi(ap_plan *p,const float *dr,const float *di,
                              const float *tr,const float *ti,size_t t_stride,int nt,
                              size_t blo,size_t end,float *dst,size_t dst_stride,
                              float *scratch,int stream){
  if(!p||nt<1) return -1;
  if(nt>1 && p->be->corr_prod_window_multi)
    return p->be->corr_prod_window_multi(transform_of(p),dr,di,tr,ti,t_stride,nt,blo,end,
                                         dst,dst_stride,scratch,stream);
  if(!p->be->corr_prod_window) return -1;
  for(int k=0;k<nt;k++){
    if(p->be->corr_prod_window(transform_of(p),dr,di,tr+(size_t)k*t_stride,ti+(size_t)k*t_stride,
                               blo,end,dst+(size_t)k*dst_stride,scratch,stream))
      return -1;
  }
  return 0;
}
int ap_corr_tile_slots(ap_plan *p,int want,float **dr_out,float **di_out){
  if(!p||!p->be->corr_tile_slots||want<1) return 0;
  return p->be->corr_tile_slots(transform_of(p),want,dr_out,di_out);
}
int ap_corr_split(ap_plan *p,const float *re,const float *im,float *out){
  if(!p||!p->be->corr_split) return -1;
  return p->be->corr_split(transform_of(p),re,im,out);
}
int ap_corr_prod_batch(ap_plan *p,const float *dr,const float *di,
                       const float *tr,const float *ti,int nlane,float *out){
  if(!p||!p->be->corr_prod_batch) return -1;
  return p->be->corr_prod_batch(transform_of(p),dr,di,tr,ti,nlane,out);
}

int ap_binmax(ap_plan *p,const float *in,size_t dist,int B,
              size_t binsize,float threshold,ap_peak *peaks,int *counts,
              int sign,size_t start,size_t end,const unsigned *ph){
  if(B<1||!binsize) return 0;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  if(!p->be->binmax) return -1;
  const size_t nb=ap_bin_count(binsize,start,end,ph?ph[0]:0u);
  const int conj = sign==AP_BACKWARD;
  int total=0;
  for(int b=0;b<B;b++){
    ap_peak *o=peaks+(size_t)b*nb;
    if(ap_bin_count(binsize,start,end,ph?ph[b]:0u)!=nb) return -1;   /* one stride */
    if(p->be->binmax(transform_of(p),in+2*(size_t)b*dist,binsize,threshold,o,conj,start,end,
                     ph?ph+b:NULL)<0)
      return -1;
    int c=0;
    for(size_t j=0;j<nb;j++) if(o[j].index>=0) c++;
    if(counts) counts[b]=c;
    total+=c;
  }
  return total;
}


/* SIMD lane width of the active back end, so callers that want to store data
   in the layout stage A walks can compute it.  0 if unsupported.

   This used to be a chain of pointer comparisons against the named back ends,
   and got it wrong once: written as "bal8 ? 8 : 16" it told the portable back
   end it had 16 lanes, the matched filter stored every spectrum group-major
   for the wrong width, the transforms still agreed, and only the correlation
   came out wrong. */
int ap_lane_width(void){
  const ap_backend *b=pick();
  return b?b->lanes:0;
}
int ap_plan_lanes(const ap_plan *p){
  const ap_backend *b=be_of(p);
  return b?b->lanes:0;
}

int ap_q15_lanes(const ap_plan *p){
  const ap_backend *b=p ? p->be : NULL;
  return (b && b->q15_lanes && b->q15_screen) ? b->q15_lanes() : 0;
}

int ap_q15_screen(const ap_plan *p, const int16_t *dq, const int16_t *tr, const int16_t *ti,
                  size_t start, size_t end, const int16_t *lanethr, uint64_t *bits,
                  int16_t *lanemax, void *scratch){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_screen || !dq || !tr || !ti || !lanethr || !bits || !scratch) return -1;
  return b->q15_screen(p->n,dq,tr,ti,start,end,lanethr,bits,lanemax,scratch);
}

int ap_q15_has_tile(const ap_plan *p){
  int M1, M2;
  return p && p->be && p->be->q15_screen_tile && !ap_q15_factor(p->n, &M1, &M2);
}

int ap_q15_screen_tile(const ap_plan *p, int T, const int16_t *dq,
                       const int16_t *tr, const int16_t *ti, size_t start, size_t end,
                       const int16_t *lanethr, uint64_t *bits, int16_t *lanemax, void *scratch){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_screen_tile || (T!=2 && T!=4 && T!=8 && T!=16) ||
     !dq || !tr || !ti || !lanethr || !bits || !scratch) return -1;
  return b->q15_screen_tile(p->n,T,dq,tr,ti,start,end,lanethr,bits,lanemax,scratch);
}

int ap_q15_sumsq(const ap_plan *p, const float *re, const float *im, double *ss_out){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_sumsq || !re || !im || !ss_out) return -1;
  *ss_out=b->q15_sumsq(p->n,re,im);
  return 0;
}

int ap_q15_data(const ap_plan *p, const float *re, const float *im, int n1, int n2, int w,
                int16_t *qd, float *scale_out){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_data || !re || !im || !qd || !scale_out) return -1;
  b->q15_data(p->n,re,im,n1,n2,w,qd,scale_out);
  return 0;
}

int ap_q15_lanethr(const ap_plan *p, float threshold, const float *qds, int qds_stride,
                   const float *qts, float margin, int nomargin, int16_t *out){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_lanethr || !qds || !qts || !out) return -1;
  b->q15_lanethr(threshold,qds,qds_stride,qts,margin,nomargin,out);
  return 0;
}

int ap_q15_data_contig(const ap_plan *p, const float *re, const float *im, int n1, int n2, int w,
                       int16_t *qdr, int16_t *qdi, float *scale_out){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_data_contig || !re || !im || !qdr || !qdi || !scale_out) return -1;
  b->q15_data_contig(p->n,re,im,n1,n2,w,qdr,qdi,scale_out);
  return 0;
}

int ap_q15_screen_gather(const ap_plan *p, const int16_t *const *drp, const int16_t *const *dip,
                         const int16_t *const *trp, const int16_t *const *tip, int cnt,
                         size_t start, size_t end, const int16_t *lanethr, uint64_t *bits,
                         int16_t *lanemax, int16_t *laneidx, void *scratch){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_screen_gather || !drp || !dip || !trp || !tip || cnt<1 ||
     !lanethr || !bits || !scratch) return -1;
  return b->q15_screen_gather(p->n,drp,dip,trp,tip,cnt,start,end,lanethr,bits,lanemax,laneidx,
                              scratch);
}

int ap_q15_data_band_on(const ap_plan *p, size_t n, const float *spec, size_t k0, size_t khi,
                        int16_t *qdr, int16_t *qdi, float *scale_out){
  const ap_backend *b=be_of(p);
  if(!b || !b->q15_data_band || !spec || !qdr || !qdi || !scale_out) return -1;
  return b->q15_data_band(n,spec,k0,khi,qdr,qdi,scale_out);
}

int ap_q15_template_band_on(const ap_plan *p, size_t n, const float *spec, size_t k0, size_t khi,
                            int16_t *qtr, int16_t *qti, float *scale_out){
  const ap_backend *b=be_of(p);
  if(!b || !b->q15_template_band || !spec || !qtr || !qti || !scale_out) return -1;
  return b->q15_template_band(n,spec,k0,khi,qtr,qti,scale_out);
}

int ap_q15_pairs_batch_on(const ap_plan *p, size_t n, const int16_t *qdm, const float *qds,
                          const int16_t *qtm, const float *qts, int d0, int t0,
                          const int *dsel, const int *tsel, int npairs,
                          float threshold, int nomargin, size_t start, size_t end,
                          int *dst_d, int *dst_t, unsigned char *pass_out,
                          int16_t *lag_out, void *scratch){
  const ap_backend *b=be_of(p);
  if(!b || !b->q15_pairs_batch || !qdm || !qds || !qtm || !qts || !scratch) return -1;
  if(npairs>0 && (!dsel || !tsel || (!dst_d && !pass_out))) return -1;
  return b->q15_pairs_batch(n,qdm,qds,qtm,qts,d0,t0,dsel,tsel,npairs,threshold,nomargin,
                            start,end,dst_d,dst_t,pass_out,lag_out,scratch);
}

int ap_q15_screen_blocks(const ap_plan *p, const int16_t *dq, const float *qds, int nd,
                         const int16_t *tr, const int16_t *ti, const float *qts,
                         int l0, int nlanes, float threshold, float margin, int nomargin,
                         size_t start, size_t end, unsigned char *pass, size_t pass_stride,
                         void *scratch){
  const ap_backend *b=p ? p->be : NULL;
  if(!b || !b->q15_screen_blocks || !dq || !qds || nd<1 || !tr || !ti || !qts ||
     nlanes<1 || !pass || !scratch) return -1;
  return b->q15_screen_blocks(p->n,dq,qds,nd,tr,ti,qts,l0,nlanes,threshold,margin,nomargin,
                              start,end,pass,pass_stride,scratch);
}
