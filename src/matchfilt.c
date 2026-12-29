/* matchedfilter: batched matched filter.
 *
 * D data segments x T templates, reporting the binned maximum of each pair's
 * correlation.  See docs/design.md for where the time goes and which
 * reuse opportunities are real.
 *
 * Segments arrive already transformed.  Ingest only rearranges - conjugate the
 * templates, and store both sides group-major so every pair transform reads
 * sequentially - which keeps the D*T loop free of anything single-sided.
 */
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <limits.h>
#include <stdint.h>
#include "alloc.h"
#include "env.h"
#include "matchedfilter.h"
#include "transform.h"
#include "q15.h"
#include "threadstore.h"

/* Unfused product, for a plan whose geometry the fused stage-A loader cannot take
   (p->gmajor 0: see where it is set). It had hand-written AVX-512 and AVX2 variants;
   the compiler vectorises this loop. The MF_GMAJOR switch that also forced it was
   removed on 2026-10-22: the fused path won at every length on Zen 3, Zen 5 and the M2. */
static void mulspec(const float *ar,const float *ai,const float *br,const float *bi,
                    float *or_,float *oi,size_t n){
  for(size_t k=0;k<n;k++){
    float x=ar[k],y=ai[k],u=br[k],v=bi[k];
    or_[k]=x*u-y*v; oi[k]=-(x*v+y*u);
  }
}

/* A series whose block spectra a correlation plan keeps (ap_mf_keep_series): the spectra of
   the blocks its correlations have transformed so far, by block start (ascending), each the
   split pair (dr, di) of n floats the cached correlation reads. */
typedef struct {
  const float *series;
  size_t nseries;
  int real;                   /* a float32 series, transformed at half size */
  int nblk, cap;
  size_t *starts;             /* [nblk] ascending */
  float **spec;               /* [nblk] 2n floats: dr, then di (slices of slabs) */
  float **slabs;              /* [nslab] ap_alloc64 slabs backing spec[] */
  int nslab, slab_cap;
} mf_kept_series;

/* What a plan runs on besides its templates: the data rows, in each layout a kernel reads, and
   scratch. Everything past the shape is made on first use except dre, dim, pr, pi and scratch
   (and a pair-batched plan's lane buffers). A plan used by itself owns one, and its data rows
   last from one call to the next. The plans inside a hierarchical plan borrow the running
   thread's for one call at a time (ap_mf_bind_rows): their rows are written afresh by nearly
   every call, and at a leaf bank's sizes they are several times the size of its templates. */
typedef struct {
  size_t n;                   /* the shape: what decides every size below */
  int nd, pb, slot;
  const void *be;             /* the back end (ap_plan_backend) */
  uint64_t user;              /* the plan whose data the rows hold (its serial) */
  float *dre,*dim;            /* [nd][n] */
  float *pr,*pi;              /* scratch for one product, split */
  float *scratch;             /* interleaved staging for ingest */
  float *ebr,*ebi;            /* fallback lane-expanded data */
  float *tsr,*tsi;            /* [n][pb] gathered template group, when needed  */
  float *dsr,*dsi;            /* [n][pb] gathered data group, for pooled pairs */
  float *corrbuf;             /* [pb][n] full-output staging for pair batches */
  ap_peak *pkbuf;             /* [pb][nb] dense results, before placement      */
  size_t pkcap;
  float *qds;                 /* [nd] data scale of the Q15 copies */
  void *qscr;                 /* Q15 kernel scratch */
  int16_t *qd;                /* [nd][n][3] quantised data, (dr, di, -di) */
  unsigned char *qdok;        /* [nd] qd's row is current */
  int16_t *qdm;               /* [nd][2*n+32] contiguous padded rows for gather */
  unsigned char *qdmok;       /* [nd] qdm's row is current */
  ap_mf_q15_band band;        /* a hierarchical plan's own band-sliced rows */
  float *gre,*gim;            /* [ngst][n] template rows for a plan that holds none (guests) */
  int ngst;
} mf_rows;

struct ap_mf_plan {
  size_t n;
  int nd, nt;
  /* Each data row's bin phase during an ap_mf_run_series call ([nd], the call's bin_phase
     for the blocks in the rows), NULL otherwise: the scans number row d's bins from
     start - bph[d] (backend.h, binmax). */
  const unsigned *bph;
  int tile;            /* pair-loop tile; read once, not per run */
  ap_plan *fft;        /* shared transform plan: forward at ingest, backward per pair */
  int n1,n2,w;         /* the transform's split and lane count, for group-major storage */
  int gmajor;          /* 0 when the back end cannot take group-major input     */
  /* Spectra are stored SPLIT (re and im in separate arrays), which is what the
     transform wants.  Preprocessing is free here - every segment is ingested once
     and used D or T times - so it is done in the layout the hot loop prefers, and
     the product becomes four FMAs with no permutes and no deinterleave. */
  float *tre,*tim;     /* [nt][n], already conjugated */
  mf_rows *rows;       /* the data rows and scratch it runs on: its own, or while a borrower is
                          bound (ap_mf_bind_rows) the thread's; NULL otherwise */
  int borrows;         /* 1 when rows is the thread's */
  int guests;          /* 1 while tre, tim (or tmre, tmim) are the rows' (ap_mf_guest_templates) */
  uint64_t serial;     /* names the plan in rows->user; no two plans ever share one */
  /* run_series staging, allocated on first use so a plan that never
     filters a series does not carry 4n floats it will not touch.
     ONE buffer pair serves a whole group: ap_mf_set_data split_stores
     immediately rather than retaining the pointer, which is what lets
     the flat path skip the per-slot spectrum array the hierarchical
     one needs. */
  float *sfwd,*sspec;         /* [2n] each */
  /* Real series (ap_mf_correlate_series_continuous_real): blocks of real samples transformed
     at half size and split into their full spectrum (ap_real_split_on). */
  int real_series;
  ap_plan *half_fft;
  ap_plan *fwd_cplx_batch, *fwd_real_batch;
  float *bspec;               /* [w][2n] batched forward spectra */
  float *rtw;                 /* [2(n/2+1)] cos, sin of 2 pi k/n */
  /* Pair-batched small-N path.  Below AP_W^2 the transform has no balanced
     split, so the back end puts AP_W independent PAIRS in a vector instead of
     AP_W frequencies of one transform -- see create_small() in
     balanced-inl.h.  What that costs here is a different template bank
     layout, and it has to be decided before ingest. */
  int pb;                     /* lanes per batch, 0 when not this path */
  int sparse_only;            /* pair-batched tier holding only template-major tmre/tmim */
  int ntpad;                  /* template rows, rounded up to a multiple of pb */
  float *tmre,*tmim;          /* [ntpad][n] template-major copy for stride-1 survivor gathers */
  /* Optional second layout, created only when an actual call can use it.
     The balanced plan remains available for small sub-ranges and selections. */
  struct ap_mf_plan *pair_alt;
  unsigned char *alt_dready, *alt_tready;
  int allow_pair_alt;
  /* DIF series filtering fields */
  float *twiddles;
  float *sspec_tw;
  ap_peak *dif_pkbuf;
  size_t dif_pkcap;
  ap_plan *fft_fwd;
  float *sfwd_2n, *sspec_2n;
  ap_plan *fft_fwd_n;
  float *sfwd_n, *sspec_n;
  /* Q15 coarse screen (ap_mf_q15_screen): int16 copies of the inputs, made on
     first use and invalidated by the setters. */
  int qw;                     /* int16 lanes per screen call; 0 until first use */
  int qtail;                  /* retained backend has tail tiles at this n */
  int qfull;                  /* tile full template groups across 2 blocks to fit L1D */
  int qnomargin;              /* decide on the int16 maximum itself (ap_mf_set_q15_margin) */
  int16_t *qtr,*qti;          /* [group][n][qw] quantised templates, conjugated */
  float *qts;                 /* [nt] template scale: t_q = t * qts */
  unsigned char *qtok;        /* [nt] quantised copy current */
  int16_t *qtm;               /* [nt][2*n+32] contiguous padded rows for gather */
  unsigned char *qtmok;
  /* Series whose block spectra the correlation keeps across calls (ap_mf_keep_series), so
     that calls over other templates of the same series do not transform its blocks again;
     none unless a caller asks. */
  mf_kept_series *kept;
  int nkept, kept_cap;
  const float **bptr;         /* [bptr_cap] per-block spectrum pointers of a cached correlation */
  size_t bptr_cap;
};

/* Set the rows' bin phases for the calls that follow ([nd], or NULL): for a plan another
   one drives (the hierarchical refine's full plan), which owns the array meanwhile. */
void ap_mf_set_bin_phase(ap_mf_plan *p, const unsigned *bph){ if(p) p->bph = bph; }

/* Row d's bin phase, and the forms the scans take: one value, or a lane array of it for a
   pair batch whose lanes are templates over that one row. */
static inline unsigned row_phase(const ap_mf_plan *p, int d){ return p->bph ? p->bph[d] : 0u; }
static inline const unsigned *one_phase(const ap_mf_plan *p, int d){
  return p->bph ? p->bph + d : NULL;
}
static inline const unsigned *lane_phases(const ap_mf_plan *p, int d, unsigned *buf){
  if(!p->bph) return NULL;
  for(int l=0;l<AP_MAX_LANES;l++) buf[l]=p->bph[d];
  return buf;
}

/* Two scratch buffers of `bytes` each, allocated together: both or neither. A guard on the
   first alone took a half-allocated pair as ready after one failed allocation, and the next
   call dereferenced the missing one. */
static int alloc_pair(float **a,float **b,size_t bytes){
  if(*a && *b) return 0;
  ap_free(*a); ap_free(*b);
  *a=ap_alloc64(bytes); *b=ap_alloc64(bytes);
  if(*a && *b) return 0;
  ap_free(*a); ap_free(*b); *a=*b=NULL;
  return -1;
}

static uint64_t last_serial;

/* The blocks rows r own, and r itself last. */
enum { ROWS_BLOCKS = 25 };
static void rows_blocks(mf_rows *r,void *out[ROWS_BLOCKS]){
  void *blocks[ROWS_BLOCKS]={
    r->dre,r->dim,r->pr,r->pi,r->scratch,r->ebr,r->ebi,r->tsr,r->tsi,r->dsr,r->dsi,
    r->corrbuf,r->pkbuf,r->qds,r->qscr,r->qd,r->qdok,r->qdm,r->qdmok,
    r->band.rows,r->band.scale,r->band.scratch,r->gre,r->gim,r};
  memcpy(out,blocks,sizeof(blocks));
}
static void rows_destroy(mf_rows *r){
  if(!r) return;
  void *blocks[ROWS_BLOCKS];
  rows_blocks(r,blocks);
  for(int i=0;i<ROWS_BLOCKS;i++) ap_free(blocks[i]);
}
static size_t rows_nbytes(mf_rows *r){
  if(!r) return 0;
  void *blocks[ROWS_BLOCKS];
  rows_blocks(r,blocks);
  size_t total=0;
  for(int i=0;i<ROWS_BLOCKS;i++) total+=ap_block_bytes(blocks[i]);
  return total;
}

/* Rows of plan p's shape, holding no plan's data. */
static mf_rows *rows_create(const ap_mf_plan *p,int slot){
  mf_rows *r=calloc(1,sizeof(*r));
  if(!r) return NULL;
  const size_t n=p->n, data=(size_t)p->nd*n*sizeof(float), lanes=n*(size_t)p->pb*sizeof(float);
  r->n=n; r->nd=p->nd; r->pb=p->pb; r->be=ap_plan_backend(p->fft); r->slot=slot;
  r->dre=ap_alloc64(data); r->dim=ap_alloc64(data);
  r->pr=ap_alloc64(n*sizeof(float)); r->pi=ap_alloc64(n*sizeof(float));
  r->scratch=ap_alloc64(2*n*sizeof(float));
  int ok = r->dre && r->dim && r->pr && r->pi && r->scratch;
  if(ok && p->pb){
    r->tsr=ap_alloc64(lanes); r->tsi=ap_alloc64(lanes);
    r->dsr=ap_alloc64(lanes); r->dsi=ap_alloc64(lanes);
    ok = r->tsr && r->tsi && r->dsr && r->dsi;
    if(ok && !ap_plan_broadcast_data(p->fft)){
      r->ebr=ap_alloc64(lanes); r->ebi=ap_alloc64(lanes);
      ok = r->ebr && r->ebi;
    }
  }
  if(!ok){ rows_destroy(r); return NULL; }
  return r;
}

/* The rows this thread lends, one per shape and slot. */
typedef struct { mf_rows **held; int count, cap; } rows_store;
static void rows_store_release(rows_store *s){
  for(int i=0;i<s->count;i++) rows_destroy(s->held[i]);
  free(s->held);
  memset(s,0,sizeof(*s));
}
AP_THREAD_STORE(rows_store, rows_store, rows_store_release)

int ap_mf_bind_rows(ap_mf_plan *p,int slot){
  if(!p || !p->borrows || p->rows) return 0;
  rows_store *s=rows_store_get();
  if(!s) return -1;
  /* of one back end: two of one float width may differ in int16 lanes, which size its scratch */
  const void *be=ap_plan_backend(p->fft);
  mf_rows *r=NULL;
  for(int i=0;i<s->count && !r;i++){
    mf_rows *h=s->held[i];
    if(h->n==p->n && h->nd==p->nd && h->pb==p->pb && h->be==be && h->slot==slot) r=h;
  }
  if(!r){
    if(s->count==s->cap){
      const int cap=s->cap ? 2*s->cap : 8;
      mf_rows **held=realloc(s->held,(size_t)cap*sizeof(*held));
      if(!held) return -1;
      s->held=held; s->cap=cap;
    }
    r=rows_create(p,slot);
    if(!r) return -1;
    s->held[s->count++]=r;
  }
  p->rows=r;
  if(r->user==p->serial) return 0;
  r->user=p->serial;
  if(r->qdok) memset(r->qdok,0,(size_t)r->nd);
  if(r->qdmok) memset(r->qdmok,0,(size_t)r->nd);
  return 1;
}


static void end_guests(ap_mf_plan *p){
  if(!p->guests) return;
  if(p->sparse_only) p->tmre=p->tmim=NULL; else p->tre=p->tim=NULL;
  p->guests=0;
}

void ap_mf_unbind_rows(ap_mf_plan *p){
  if(!p || !p->borrows) return;
  end_guests(p);
  p->rows=NULL;
}

int ap_mf_holds_templates(const ap_mf_plan *p){ return p && !p->guests && (p->tre || p->tmre); }

/* Lanes of every width divide the 32 rows, so a pair-batched plan's groups are whole. */
int ap_mf_guest_templates(ap_mf_plan *p){
  enum { GUESTS = 32 };
  if(!p || !p->rows || ap_mf_holds_templates(p)) return 0;
  mf_rows *r=p->rows;
  if(!r->ngst){
    const size_t bytes=(size_t)GUESTS*p->n*sizeof(float);
    r->gre=ap_zalloc64(bytes); r->gim=ap_zalloc64(bytes);
    if(!r->gre || !r->gim){ ap_free(r->gre); ap_free(r->gim); r->gre=r->gim=NULL; return 0; }
    r->ngst=GUESTS;
  }
  if(p->sparse_only){ p->tmre=r->gre; p->tmim=r->gim; } else { p->tre=r->gre; p->tim=r->gim; }
  p->guests=1;
  return r->ngst<p->nt ? r->ngst : p->nt;
}

/* like: the plan whose back end a sub-plan uses (NULL: the active target). borrows: the plan
   runs on the thread's rows, bound for each call. */
static ap_mf_plan *create_mf(size_t n, int ndata, int ntmpl, int pair, int sparse_only,
                             int borrows, const ap_plan *like){
  if(ndata<1||ntmpl<1||(size_t)ndata>(size_t)INT_MAX/(size_t)ntmpl) return NULL;
  ap_mf_plan *p = calloc(1,sizeof(*p));
  if(!p) return NULL;
  p->n=n; p->nd=ndata; p->nt=ntmpl;
  p->fft = pair ? ap_create_pairbatch_like(like,n) : ap_create_like(like,n);
  if(!p->fft){ ap_free(p); return NULL; }
  /* Ask the plan for its split rather than recomputing it.  Deriving it
     independently means the two disagree the moment the heuristic changes, and
     group-major storage is only correct if they agree - forcing a different
     split through MF_N1 used to produce silently wrong answers. */
  { p->n1=p->n2=0;
    if(!ap_plan_split(p->fft,&p->n1,&p->n2)){ p->n1=p->n2=0; }
    p->w = ap_plan_lanes(p->fft);
    /* Group-major storage is only correct if the fused loader consumes it, so
        ask the plan rather than assuming.  The AVX-512 1024 kernel has no fused
        variant, but AVX2 at 1024 runs on the generic back end, which does - and
        hard-coding n!=1024 silently cost the AVX2 path its fused product. */
    p->gmajor = (p->w>0 && p->n1>0 && p->n1%p->w==0
                 && (size_t)p->n1*p->n2==n && ap_has_fused_prod(p->fft)) ? 1 : 0;
  }
  /* Read once here, not inside ap_mf_run.  The hierarchical filter calls
     ap_mf_run once per pair rather than once per batch, which turned a
     per-batch getenv into a per-pair one. */
  p->tile = 8;
  p->pb = ap_plan_pairbatch(p->fft);
  p->sparse_only = (p->pb && sparse_only) ? 1 : 0;
  /* The pair-batched alternate (run_pairs), where it was measured: every x86 target, up to
     n = 1024 at 16 lanes and 512 at 8 or 4. Zen 5, 8 x 64 pairs, one bin, alternate/base:
     16 lanes (AVX3) 0.35 0.58 0.74 at n = 256 512 1024; 8 lanes 0.62 0.74 (AVX2), 0.73 0.81
     (AVX); 4 lanes (SSE4) 0.84 0.93. Past the cap it lost or tied in places (AVX 1.08 at 1024,
     SSE4 1.01) and won in others (AVX3 0.72 at 2048), which a rule cannot follow: a measured
     choice per size would. NEON is unmeasured, so it keeps the base path. MF_PBMAX remains a
     way to force either implementation in one build, without changing process state here. */
#if defined(__x86_64__) || defined(_M_X64) || defined(__i386__)
  const size_t alt_max_n = ap_plan_lanes(p->fft) >= 16 ? 1024u : 512u;
  p->allow_pair_alt = !pair && !p->pb && n>=256 && n<=alt_max_n && p->w>0 && ntmpl>=(size_t)p->w
    && ap_env_int("MF_PBMAX",-1) < 0;
#else
  p->allow_pair_alt = 0;
#endif
  p->ntpad = p->pb ? ((ntmpl + p->pb - 1)/p->pb)*p->pb : ntmpl;
  p->serial=__atomic_add_fetch(&last_serial,1,__ATOMIC_RELAXED);
  /* Long rows are megabytes and few plans have them: a plan keeps its own, and they go when it
     does, as its transform does. */
  p->borrows=borrows && n<=AP_THREAD_TRANSFORM_MAX;
  if(!p->borrows) p->rows=rows_create(p,0);
  if(p->sparse_only){
    p->tmre=ap_zalloc64((size_t)p->ntpad*n*sizeof(float));
    p->tmim=ap_zalloc64((size_t)p->ntpad*n*sizeof(float));
  } else {
    p->tre=ap_alloc64((size_t)p->ntpad*n*sizeof(float));
    p->tim=ap_alloc64((size_t)p->ntpad*n*sizeof(float));
  }
  if((!p->borrows && !p->rows) || (p->sparse_only ? (!p->tmre||!p->tmim) : (!p->tre||!p->tim))){
    ap_mf_destroy(p); return NULL; }
  if(p->pb){
    /* The padding rows are transformed like any other lane and their results
       discarded, so they must be finite -- zero, not whatever malloc left. */
    if(p->tre){
      memset(p->tre,0,(size_t)p->ntpad*n*sizeof(float));
      memset(p->tim,0,(size_t)p->ntpad*n*sizeof(float));
    }
    /* tmre/tmim ([ntpad][n]) are materialized lazily on first sparse pair run (mf_ensure_tm)
       unless sparse_only allocated them as the primary template store. */
  }
  return p;
}

ap_mf_plan *ap_mf_create(size_t n, int ndata, int ntmpl){
  return create_mf(n,ndata,ntmpl,0,0,0,NULL);
}

ap_mf_plan *ap_mf_create_pairbatch(size_t n, int ndata, int ntmpl){
  return create_mf(n,ndata,ntmpl,1,0,0,NULL);
}

ap_mf_plan *ap_mf_create_borrowing(size_t n, int ndata, int ntmpl, int kind){
  return create_mf(n,ndata,ntmpl,kind!=AP_MF_PLAIN,kind==AP_MF_PAIRBATCH_SPARSE,1,NULL);
}

static void corr_fwd_invalidate_plan(const ap_mf_plan *p);

void ap_mf_destroy(ap_mf_plan *p){
  if(!p) return;
  corr_fwd_invalidate_plan(p);
  ap_mf_release_series(p);
  ap_free((void *)p->bptr);
  if(p->fft) ap_destroy(p->fft);
  ap_mf_destroy(p->pair_alt);
  ap_free(p->alt_dready); ap_free(p->alt_tready);
  if(!p->borrows) rows_destroy(p->rows);
  ap_free(p->tre);ap_free(p->tim);
  ap_free(p->sfwd);ap_free(p->sspec);
  if(p->half_fft) ap_destroy(p->half_fft);
  if(p->fwd_cplx_batch) ap_destroy(p->fwd_cplx_batch);
  if(p->fwd_real_batch) ap_destroy(p->fwd_real_batch);
  ap_free(p->bspec);
  ap_free(p->rtw);
  ap_free(p->tmre);ap_free(p->tmim);
  if(p->fft_fwd) ap_destroy(p->fft_fwd);
  if(p->fft_fwd_n) ap_destroy(p->fft_fwd_n);
  ap_free(p->twiddles);ap_free(p->sspec_tw);ap_free(p->dif_pkbuf);
  ap_free(p->sfwd_2n);ap_free(p->sspec_2n);
  ap_free(p->sfwd_n);ap_free(p->sspec_n);
  ap_free(p->qtr);ap_free(p->qti);ap_free(p->qts);ap_free(p->qtok);
  ap_free(p->qtm);ap_free(p->qtmok);
  ap_free(p);
}

/* The heap bytes plan p holds now: every block ap_mf_destroy frees, as the allocator sizes
   it, with its transform plans and its pair-batched alternate. */
size_t ap_mf_nbytes(const ap_mf_plan *p){
  if(!p) return 0;
  const void *blocks[]={
    p,p->alt_dready,p->alt_tready,p->tre,p->tim,
    p->sfwd,p->sspec,p->bspec,p->rtw,
    p->tmre,p->tmim,p->twiddles,p->sspec_tw,p->dif_pkbuf,p->sfwd_2n,p->sspec_2n,
    p->sfwd_n,p->sspec_n,p->qtr,p->qti,p->qts,p->qtok,
    p->qtm,p->qtmok};
  size_t total=p->borrows ? 0 : rows_nbytes(p->rows);
  for(size_t i=0;i<sizeof(blocks)/sizeof(blocks[0]);i++) total+=ap_block_bytes(blocks[i]);
  const ap_plan *plans[]={p->fft,p->half_fft,p->fwd_cplx_batch,p->fwd_real_batch,p->fft_fwd,
                          p->fft_fwd_n};
  for(size_t i=0;i<sizeof(plans)/sizeof(plans[0]);i++) total+=ap_plan_nbytes(plans[i]);
  /* the block spectra of the series it keeps (ap_mf_keep_series) */
  return total+ap_mf_kept_bytes(p)+ap_mf_nbytes(p->pair_alt);
}

/* Free the quantised copies of the templates (the Q15 screen's): they are made again from the
   float copies on first use. */
static void q15_forget(ap_mf_plan *p){
  ap_free(p->qtr);ap_free(p->qti);ap_free(p->qts);ap_free(p->qtok);
  ap_free(p->qtm);ap_free(p->qtmok);
  p->qtr=p->qti=NULL; p->qts=NULL; p->qtok=NULL; p->qtm=NULL; p->qtmok=NULL;
  p->qw=0;
}

/* Free every copy of the templates the plan holds -- the float rows, their template-major
   copy, the pair-batched alternate (which holds both sides again) and the quantised copies --
   for a caller that holds the templates elsewhere and loads them again before this plan runs
   (the hierarchical plan's tiers, ap_hmf_release_unused). The data rows stay. Until
   ap_mf_hold_templates, every call that reads templates fails. */
void ap_mf_drop_templates(ap_mf_plan *p){
  if(!p) return;
  end_guests(p);
  ap_free(p->tre); ap_free(p->tim); ap_free(p->tmre); ap_free(p->tmim);
  p->tre=p->tim=p->tmre=p->tmim=NULL;
  ap_mf_destroy(p->pair_alt); p->pair_alt=NULL;
  ap_free(p->alt_dready); ap_free(p->alt_tready); p->alt_dready=p->alt_tready=NULL;
  q15_forget(p);
}

/* Template rows again after ap_mf_drop_templates, zeroed (the caller sets each one): 0, or -1
   when they cannot be allocated. */
int ap_mf_hold_templates(ap_mf_plan *p){
  if(!p) return -1;
  if(p->sparse_only){
    if(p->tmre) return 0;
    const size_t bytes=(size_t)p->ntpad*p->n*sizeof(float);
    p->tmre=ap_zalloc64(bytes); p->tmim=ap_zalloc64(bytes);
    if(!p->tmre || !p->tmim){ ap_free(p->tmre); ap_free(p->tmim); p->tmre=p->tmim=NULL; return -1; }
    return 0;
  }
  if(p->tre) return 0;
  const size_t bytes=(size_t)p->ntpad*p->n*sizeof(float);
  p->tre=ap_alloc64(bytes); p->tim=ap_alloc64(bytes);
  if(!p->tre || !p->tim){ ap_free(p->tre); ap_free(p->tim); p->tre=p->tim=NULL; return -1; }
  memset(p->tre,0,bytes); memset(p->tim,0,bytes);
  return 0;
}

/* Template t as it was set (n interleaved complex floats into spec): the stored row with its
   layout and conjugation undone, which gives back the same floats. 0, or -1. */
int ap_mf_get_template(const ap_mf_plan *p, int t, float *spec){
  if(!p||t<0||t>=p->nt||!(p->tre||p->tmre)||!spec) return -1;
  const size_t n=p->n;
  if(p->pb && !p->tre){
    const float *re=p->tmre+(size_t)t*n, *im=p->tmim+(size_t)t*n;
    for(size_t k=0;k<n;k++){
      spec[2*k]=re[k];
      spec[2*k+1]=-im[k];
    }
    return 0;
  }
  if(p->pb){
    const int W=p->pb;
    const size_t base=(size_t)(t/W)*n*W+(size_t)(t%W);
    for(size_t k=0;k<n;k++){
      spec[2*k]=p->tre[base+k*W];
      spec[2*k+1]=-p->tim[base+k*W];
    }
    return 0;
  }
  const float *re=p->tre+(size_t)t*n, *im=p->tim+(size_t)t*n;
  for(size_t k=0;k<n;k++){
    size_t j=k;
    if(p->gmajor){
      const size_t a=k%(size_t)p->n1, b=k/(size_t)p->n1;
      j=(a/p->w)*p->n2*p->w+b*p->w+a%p->w;
    }
    spec[2*k]=re[j];
    spec[2*k+1]=-im[j];
  }
  return 0;
}

size_t ap_mf_nbins(const ap_mf_plan *p, size_t binsize, size_t start, size_t end){
  if(!p||!binsize) return 0;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  return (end-start+binsize-1)/binsize;
}

/* The same with the bins numbered from start - ph (ap_bin_count). */
static size_t ap_mf_nbins_phased(const ap_mf_plan *p, size_t binsize, size_t start,
                                 size_t end, unsigned ph){
  if(!p||!binsize) return 0;
  if(end>p->n) end=p->n;
  return ap_bin_count(binsize,start,end,ph);
}

/* Store a spectrum split AND group-major: [n1 block][n2][lane], n1 = g*W + l,
   from the natural x[n2*N1 + n1].  This is a transpose, paid once per segment at
   ingest, so that every one of the D*T pair transforms reads sequentially.  It is
   the whole reason preprocessing being free matters. The copy is the backend's
   (ap_split_store_on), vectorised at the plan's own width. */

int ap_mf_set_data(ap_mf_plan *p, int d, const float *spec){
  if(!p||d<0||d>=p->nd) return -1;
  if(p->rows->qdok) p->rows->qdok[d]=0;
  if(p->rows->qdmok) p->rows->qdmok[d]=0;
  ap_split_store_on(p->fft, spec, p->rows->dre+(size_t)d*p->n, p->rows->dim+(size_t)d*p->n, p->n, 0,
                    p->gmajor?p->n1:0, p->n2, p->w);
  if(p->pair_alt){
    ap_mf_set_data(p->pair_alt,d,spec);
    p->alt_dready[d]=1;
  }
  return 0;
}

int ap_mf_set_template(ap_mf_plan *p, int t, const float *spec){
  if(!p||t<0||t>=p->nt||!(p->tre||p->tmre)) return -1;
  if(p->qtok) p->qtok[t]=0;
  if(p->qtmok) p->qtmok[t]=0;
  if(p->pb){
    /* Bank stored [group][element][lane], lane = t % pb (or template-major when sparse_only). */
    const size_t n=p->n; const int W=p->pb;
    const size_t base=(size_t)(t/W)*n*W + (size_t)(t%W);
    float *re=p->tre ? p->tre+base : NULL, *im=p->tim ? p->tim+base : NULL;
    float *mre=p->tmre ? p->tmre+(size_t)t*n : NULL;
    float *mim=p->tmim ? p->tmim+(size_t)t*n : NULL;
    for(size_t k=0;k<n;k++){
      const float r=spec[2*k];
      const float i=-spec[2*k+1];          /* conjugated at ingest, as below */
      if(re){ re[k*W]=r; im[k*W]=i; }
      if(mre){ mre[k]=r; mim[k]=i; }
    }
    return 0;
  }
  /* conjugate at ingest, not per pair: this runs T times, the pair loop D*T */
  ap_split_store_on(p->fft, spec, p->tre+(size_t)t*p->n, p->tim+(size_t)t*p->n, p->n, 1,
                    p->gmajor?p->n1:0, p->n2, p->w);
  if(p->pair_alt){
    ap_mf_set_template(p->pair_alt,t,spec);
    p->alt_tready[t]=1;
  }
  return 0;
}

/* Undo the primary layout once when a row first reaches the alternate plan.
   Subsequent setters populate both layouts directly, outside the pair loop. */
static void restore_spectrum(ap_mf_plan *p,const float *re,const float *im,int conj){
  for(size_t k=0;k<p->n;k++){
    size_t j=k;
    if(p->gmajor){
      size_t a=k%(size_t)p->n1, b=k/(size_t)p->n1;
      j=(a/p->w)*p->n2*p->w+b*p->w+a%p->w;
    }
    p->rows->scratch[2*k]=re[j];
    p->rows->scratch[2*k+1]=conj ? -im[j] : im[j];
  }
}

static ap_mf_plan *pair_alternate(ap_mf_plan *p,int d0,int nd,int t0,int nt){
  if(!p->pair_alt){
    ap_mf_plan *q=create_mf(p->n,p->nd,p->nt,1,0,0,p->fft);  /* on the plan's own kernel */
    unsigned char *dr=calloc((size_t)p->nd,1), *tr=calloc((size_t)p->nt,1);
    if(!q || !dr || !tr){ ap_mf_destroy(q); ap_free(dr); ap_free(tr); return NULL; }
    p->pair_alt=q; p->alt_dready=dr; p->alt_tready=tr;
  }
  for(int d=d0;d<d0+nd;d++) if(!p->alt_dready[d]){
    restore_spectrum(p,p->rows->dre+(size_t)d*p->n,p->rows->dim+(size_t)d*p->n,0);
    ap_mf_set_data(p->pair_alt,d,p->rows->scratch); p->alt_dready[d]=1;
  }
  for(int t=t0;t<t0+nt;t++) if(!p->alt_tready[t]){
    restore_spectrum(p,p->tre+(size_t)t*p->n,p->tim+(size_t)t*p->n,1);
    ap_mf_set_template(p->pair_alt,t,p->rows->scratch); p->alt_tready[t]=1;
  }
  return p->pair_alt;
}


/* ---- interpolated coarse maximum -------------------------------------
 *
 * The coarse pass samples the correlation on a stride-R lag grid.  The peak
 * between samples is what the second (odd) transform exists to find, and that
 * costs as much as the first.  Interpolating instead cannot replace it -- the
 * kernel for a critically sampled band needs length -- but it BRACKETS it:
 * a statistic S with measured bounds lo <= S/true <= hi settles every pair
 * whose bracket does not straddle the coarse threshold, and only the rest pay the
 * transform.  See docs/hierarchical.md.
 *
 * Candidates are the largest few even samples.  Measured on captured searches,
 * the rank of the true peak's best even neighbour is 0 at the median and 26 at
 * worst, so a handful suffices; an earlier attempt stopped at 16 and wrongly
 * concluded the route was closed.
 */


/* The pair loop.  `tsel` selects which templates to run: NULL means the
   contiguous range [0,nt), and otherwise tsel[0..nsel) holds local indices into
   that range.  A scattered selection is what the hierarchical filter's second
   stage has - the templates that fired are wherever they fell - and running
   them one call at a time costs 4.65 us/pair against 2.76 us in a batch,
   because every call re-reads the data spectrum for a single template.

   Output rows are indexed by the LOCAL template index either way, so a
   selected run writes into the same layout a full run would, leaving the rows
   it skipped untouched. */
/* The pair loop for the small sizes.
 *
 * Lanes are PAIRS here, so the loop nest inverts: a group of pb templates is
 * one call, and the tiling that exists to keep spectra resident is pointless
 * at lengths where the whole bank fits L1.  The data spectrum is the same in
 * every lane, so it is broadcast into [element][lane] once per segment and
 * reused across every template group -- the one expansion this path pays, and
 * it amortises over pb pairs.
 *
 * Results come back dense [lane][nbins] and are placed by the caller's row
 * index, because a scattered template selection has no single stride. */
static inline void gather_template_batch(float * restrict tsr, float * restrict tsi,
                                         const ap_mf_plan *p,
                                         int t0, const int *tsel, int tt, int cnt){
  const size_t n = p->n;
  const int W = p->pb;
  const float *srp[32];
  const float *sip[32];
  const int stride1 = (p->tmre != NULL);

  for(int l=0; l<cnt; l++){
    const int t = t0 + (tsel ? tsel[tt+l] : (tt+l));
    if(stride1){
      srp[l] = p->tmre + (size_t)t * n;
      sip[l] = p->tmim + (size_t)t * n;
    } else {
      srp[l] = p->tre + (size_t)(t/W)*n*W + (size_t)(t%W);
      sip[l] = p->tim + (size_t)(t/W)*n*W + (size_t)(t%W);
    }
  }

  if(stride1){
    ap_lanes_transpose_on(p->fft, tsr, srp, cnt, n, W);
    ap_lanes_transpose_on(p->fft, tsi, sip, cnt, n, W);
  } else {
    if(cnt == W){
      if(W == 8){
        for(size_t k=0; k<n; k++){
          float * restrict dr = tsr + k * 8;
          float * restrict di = tsi + k * 8;
          const size_t kw = k * 8;
          dr[0] = srp[0][kw]; di[0] = sip[0][kw];
          dr[1] = srp[1][kw]; di[1] = sip[1][kw];
          dr[2] = srp[2][kw]; di[2] = sip[2][kw];
          dr[3] = srp[3][kw]; di[3] = sip[3][kw];
          dr[4] = srp[4][kw]; di[4] = sip[4][kw];
          dr[5] = srp[5][kw]; di[5] = sip[5][kw];
          dr[6] = srp[6][kw]; di[6] = sip[6][kw];
          dr[7] = srp[7][kw]; di[7] = sip[7][kw];
        }
      } else if(W == 16){
        for(size_t k=0; k<n; k++){
          float * restrict dr = tsr + k * 16;
          float * restrict di = tsi + k * 16;
          const size_t kw = k * 16;
          for(int l=0; l<16; l++){
            dr[l] = srp[l][kw];
            di[l] = sip[l][kw];
          }
        }
      } else {
        for(size_t k=0; k<n; k++){
          float * restrict dr = tsr + k * W;
          float * restrict di = tsi + k * W;
          const size_t kw = k * W;
          for(int l=0; l<W; l++){
            dr[l] = srp[l][kw];
            di[l] = sip[l][kw];
          }
        }
      }
    } else {
      for(size_t k=0; k<n; k++){
        float * restrict dr = tsr + k * W;
        float * restrict di = tsi + k * W;
        const size_t kw = k * W;
        for(int l=0; l<cnt; l++){
          dr[l] = srp[l][kw];
          di[l] = sip[l][kw];
        }
        for(int l=cnt; l<W; l++){
          dr[l] = 0.0f;
          di[l] = 0.0f;
        }
      }
    }
  }
}

static inline void gather_data_batch(float * restrict dsr, float * restrict dsi,
                                     const ap_mf_plan *p,
                                     int d0, const int *dsel, int tt, int cnt){
  const size_t n = p->n;
  const int W = p->pb;
  const float *drp[32];
  const float *dip[32];

  for(int l=0; l<cnt; l++){
    const int d = d0 + dsel[tt+l];
    drp[l] = p->rows->dre + (size_t)d * n;
    dip[l] = p->rows->dim + (size_t)d * n;
  }

  ap_lanes_transpose_on(p->fft, dsr, drp, cnt, n, W);
  ap_lanes_transpose_on(p->fft, dsi, dip, cnt, n, W);
}

int ap_binmax_prod_gather_lanes_peaks(ap_plan *p, const float *const *drp, const float *const *dip,
                                      const float *const *trp, const float *const *tip, int nlane,
                                      size_t binsize, float threshold, ap_peak *peaks,
                                      int sign, size_t start, size_t end, const unsigned *ph);

static int run_pairs_pb(ap_mf_plan *p, int d0, int nd, int t0, int nt,
                        size_t binsize, float threshold,
                        ap_peak *peaks, int *counts, size_t start, size_t end){
  const size_t n=p->n, nb=ap_bin_count(binsize,start,end,row_phase(p,d0));
  const int W=p->pb;
  unsigned lph[AP_MAX_LANES];
  if(p->rows->pkcap < (size_t)2*W*nb){
    ap_free(p->rows->pkbuf);
    p->rows->pkbuf=ap_alloc64((size_t)2*W*nb*sizeof(ap_peak));
    if(!p->rows->pkbuf){ p->rows->pkcap=0; return -1; }
    p->rows->pkcap=(size_t)2*W*nb;
  }
  int total=0;
  /* Template-outer when the data needs no per-lane expansion: each template
     batch is reused across all nd blocks while it is still in cache, instead of
     re-streaming the whole template set once per block.  The peaks written are
     the same either way; only the order of the calls changes.  Measured on the
     hierarchical coarse pass (2026-10): the gain grows once a group's coarse
     templates outgrow L2. */
  if(!p->rows->ebr && nd>1){
    for(int tt=0; tt<nt; tt+=W){
      const int cnt=(nt-tt<W)?nt-tt:W;
      const int base=t0+tt;
      const float *Tr,*Ti;
      if((base%W)==0){
        Tr=p->tre+(size_t)(base/W)*n*W;
        Ti=p->tim+(size_t)(base/W)*n*W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, NULL, tt, cnt);
        Tr=p->rows->tsr; Ti=p->rows->tsi;
      }
      for(int d=0;d<nd;d++){
        const float *Dr=p->rows->dre+(size_t)(d0+d)*n, *Di=p->rows->dim+(size_t)(d0+d)*n;
        if(ap_binmax_prod_batch_peaks(p->fft,Dr,Di,Tr,Ti,cnt,binsize,threshold,
                                p->rows->pkbuf,AP_BACKWARD,start,end,lane_phases(p,d0+d,lph))<0)
          return -1;
        for(int l=0;l<cnt;l++){
          const int t = tt+l;
          const size_t row=(size_t)d*nt+t;
          int c=0;
          for(size_t j=0;j<nb;j++){
            const ap_peak pk=p->rows->pkbuf[(size_t)l*nb+j];
            peaks[row*nb+j]=pk;
            if(pk.index>=0) c++;
          }
          if(counts) counts[row]=c;
          total+=c;
        }
      }
    }
    return total;
  }
  for(int d=0;d<nd;d++){
    const float *Dr=p->rows->dre+(size_t)(d0+d)*n, *Di=p->rows->dim+(size_t)(d0+d)*n;
    if(p->rows->ebr){
      for(size_t k=0;k<n;k++){
        const float a=Dr[k], b=Di[k];
        float *er=p->rows->ebr+k*W, *ei=p->rows->ebi+k*W;
        for(int l=0;l<W;l++){ er[l]=a; ei[l]=b; }
      }
      Dr=p->rows->ebr; Di=p->rows->ebi;
    }
    int tt=0;
    for(; tt+2*W<=nt; tt+=2*W){
      const int base0=t0+tt;
      const int base1=base0+W;
      const float *Tr0, *Ti0, *Tr1, *Ti1;
      if((base0%W)==0){
        Tr0=p->tre+(size_t)(base0/W)*n*W;
        Ti0=p->tim+(size_t)(base0/W)*n*W;
        Tr1=p->tre+(size_t)(base1/W)*n*W;
        Ti1=p->tim+(size_t)(base1/W)*n*W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, NULL, tt, W);
        Tr0=p->rows->tsr; Ti0=p->rows->tsi;
        if(ap_binmax_prod_batch_peaks(p->fft,Dr,Di,Tr0,Ti0,W,binsize,threshold,
                                p->rows->pkbuf,AP_BACKWARD,start,end,lane_phases(p,d0+d,lph))<0)
          return -1;
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, NULL, tt+W, W);
        Tr1=p->rows->tsr; Ti1=p->rows->tsi;
        if(ap_binmax_prod_batch_peaks(p->fft,Dr,Di,Tr1,Ti1,W,binsize,threshold,
                                p->rows->pkbuf+(size_t)W*nb,AP_BACKWARD,start,end,
                                lane_phases(p,d0+d,lph))<0) return -1;
        goto place_peaks;
      }
      if(ap_binmax_prod_batch_peaks(p->fft,Dr,Di,Tr0,Ti0,W,binsize,threshold,
                              p->rows->pkbuf,AP_BACKWARD,start,end,lane_phases(p,d0+d,lph))<0)
        return -1;
      if(ap_binmax_prod_batch_peaks(p->fft,Dr,Di,Tr1,Ti1,W,binsize,threshold,
                              p->rows->pkbuf+(size_t)W*nb,AP_BACKWARD,start,end,
                              lane_phases(p,d0+d,lph))<0) return -1;
place_peaks:
      for(int l=0;l<2*W;l++){
        const int t = tt+l;
        const size_t row=(size_t)d*nt+t;
        int c=0;
        for(size_t j=0;j<nb;j++){
          const ap_peak pk=p->rows->pkbuf[(size_t)l*nb+j];
          peaks[row*nb+j]=pk;
          if(pk.index>=0) c++;
        }
        if(counts) counts[row]=c;
        total+=c;
      }
    }
    for(; tt<nt; tt+=W){
      const int cnt=(nt-tt<W)?nt-tt:W;
      const int base=t0+tt;
      const float *Tr,*Ti;
      if((base%W)==0){
        Tr=p->tre+(size_t)(base/W)*n*W;
        Ti=p->tim+(size_t)(base/W)*n*W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, NULL, tt, cnt);
        Tr=p->rows->tsr; Ti=p->rows->tsi;
      }
      if(ap_binmax_prod_batch_peaks(p->fft,Dr,Di,Tr,Ti,cnt,binsize,threshold,
                              p->rows->pkbuf,AP_BACKWARD,start,end,lane_phases(p,d0+d,lph))<0)
        return -1;
      for(int l=0;l<cnt;l++){
        const int t = tt+l;
        const size_t row=(size_t)d*nt+t;
        int c=0;
        for(size_t j=0;j<nb;j++){
          const ap_peak pk=p->rows->pkbuf[(size_t)l*nb+j];
          peaks[row*nb+j]=pk;
          if(pk.index>=0) c++;
        }
        if(counts) counts[row]=c;
        total+=c;
      }
    }
  }
  return total;
}

static int run_pairs(ap_mf_plan *p, int d0, int nd, int t0, int nt,
                     size_t binsize, float threshold,
                     ap_peak *peaks, int *counts, size_t start, size_t end){
  if(p->pb) return run_pairs_pb(p,d0,nd,t0,nt,binsize,threshold,
                                peaks,counts,start,end);
  /* Lanes span templates, not D*T: 32x1 cannot fill one vector. Require
     >=75% occupancy, aligned contiguous templates, and a broad single bin.
     Unmeasured sparse/multi-bin/narrow-window cases keep the original path. */
  const size_t n=p->n, nb=ap_bin_count(binsize,start,end,row_phase(p,d0));
  if(p->allow_pair_alt && nd>=4 && p->w>0 && nt>=p->w && t0%p->w==0
     && 4*(size_t)nt>=3*((nt+p->w-1)/p->w)*(size_t)p->w
     && end-start>=p->n/2 && nb==1){
    ap_mf_plan *q=pair_alternate(p,d0,nd,t0,nt);
    if(q){
      q->bph=p->bph;
      int r=run_pairs_pb(q,d0,nd,t0,nt,binsize,threshold,peaks,counts,start,end);
      q->bph=NULL;
      return r;
    }
  }
  /* Tile the pair loop.  Running d outer already keeps one data spectrum resident
     across the t loop, but every template then streams once per d: D*(1+T)
     spectrum reads.  A tile of nd x nt reads nd+nt spectra and does nd*nt pairs,
     so the count falls to (D/nd)(T/nt)(nd+nt).  Tile size is bounded by how many
     spectra fit - each is 2n floats - and there is no point tiling at all once
     two of them fill the cache.

     Measured at 16x16: 2^12 3.40 -> 2.98 (tile 8), 2^14 12.96 -> 12.34, 2^16
     within noise once two spectra fill L2.  8 is never worse, so take it. */
  const ap_prod_kernel prod=ap_plan_prod_kernel(p->fft,threshold);
  const int tile = p->tile;
  int total=0;

  if(p->gmajor && prod.run && nb == 1){
    for(int dt=0;dt<nd;dt+=tile) for(int tt=0;tt<nt;tt+=tile){
      const int dend=(nd-dt<tile)?nd:dt+tile, tend=(nt-tt<tile)?nt:tt+tile;
      for(int d=dt;d<dend;d++){
        const float *Dr=p->rows->dre+(size_t)(d0+d)*n, *Di=p->rows->dim+(size_t)(d0+d)*n;
        ap_peak *pk_row = peaks + (size_t)d * nt + tt;
        int *cnt_row = counts ? (counts + (size_t)d * nt + tt) : NULL;
        for(int j=tt;j<tend;j++, pk_row++){
          const float *Hr=p->tre+(size_t)(t0+j)*n, *Hi=p->tim+(size_t)(t0+j)*n;
          int r = prod.run(prod.context,Dr,Di,Hr,Hi,binsize,threshold,pk_row,1,start,end,
                           one_phase(p,d0+d));
          if(__builtin_expect(r<0, 0)) return -1;
          int c = (pk_row->index >= 0);
          if(cnt_row) *cnt_row++ = c;
          total += c;
        }
      }
    }
    return total;
  }

  for(int dt=0;dt<nd;dt+=tile) for(int tt=0;tt<nt;tt+=tile){
   const int dend=(nd-dt<tile)?nd:dt+tile, tend=(nt-tt<tile)?nt:tt+tile;
   for(int d=dt;d<dend;d++){
    const float *Dr=p->rows->dre+(size_t)(d0+d)*n, *Di=p->rows->dim+(size_t)(d0+d)*n;
    for(int j=tt;j<tend;j++){
      const int t = j;
      const float *Hr=p->tre+(size_t)(t0+t)*n, *Hi=p->tim+(size_t)(t0+t)*n;
      size_t row=(size_t)d*nt+t;
      int c=0;
      /* Fuse the product into the transform where supported; otherwise use
         the materialized-product path. The bank selects its consumer once. */
      int r = p->gmajor && prod.run
          ? prod.run(prod.context,Dr,Di,Hr,Hi,binsize,threshold,
                     peaks+row*nb,1,start,end,one_phase(p,d0+d)) : -1;
      if(r>=0) for(size_t b=0;b<nb;b++) if(peaks[row*nb+b].index>=0) c++;
      if(r<0){
        mulspec(Dr,Di,Hr,Hi,p->rows->pr,p->rows->pi,n);
        r = ap_binmax_split(p->fft,p->rows->pr,p->rows->pi,binsize,threshold,
                            peaks+row*nb,&c,AP_BACKWARD,start,end,one_phase(p,d0+d));
      }
      if(r<0) return -1;
      /* The interpolation block that stood here was unreachable: p->ihlo is
         set only by ap_mf_set_interp, and interpolation is not exposed to
         Python at all, so it was permanently NULL. It was a remnant of the
         U / oversample design, removed at the Python and hmf.c level and
         left behind in the innermost pair loop. */
      if(counts) counts[row]=c;
      total += c;
    }
   }
  }
  return total;
}

int ap_mf_run(ap_mf_plan *p, int d0, int nd, int t0, int nt,
              size_t binsize, float threshold,
              ap_peak *peaks, int *counts, size_t start, size_t end){
  if(!p||nd<1||nt<1||!binsize) return 0;
  if(!ap_range_ok(d0,nd,p->nd)||!ap_range_ok(t0,nt,p->nt)||!p->tre) return -1;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  return run_pairs(p,d0,nd,t0,nt,binsize,threshold,
                   peaks,counts,start,end);
}

int ap_mf_correlate(ap_mf_plan *p,int d0,int nd,int t0,int nt,float *out){
  if(!p||!out||nd<1||!ap_range_ok(d0,nd,p->nd)||nt<1||!ap_range_ok(t0,nt,p->nt)||!(p->tre||p->tmre))
    return -1;
  if(p->pb){
    const size_t n=p->n; const int W=p->pb;
    for(int d=0;d<nd;d++){
      const float *Dr=p->rows->dre+(size_t)(d0+d)*n, *Di=p->rows->dim+(size_t)(d0+d)*n;
      if(p->rows->ebr){
        for(size_t k=0;k<n;k++){
          const float a=Dr[k],b=Di[k];
          for(int l=0;l<W;l++){
            p->rows->ebr[k*W+l]=a; p->rows->ebi[k*W+l]=b;
          }
        }
        Dr=p->rows->ebr; Di=p->rows->ebi;
      }
      for(int tt=0;tt<nt;tt+=W){
        const int cnt=nt-tt<W?nt-tt:W;
        const int base=t0+tt;
        const float *Tr,*Ti;
        if(p->tre && base%W==0){
          Tr=p->tre+(size_t)(base/W)*n*W;
          Ti=p->tim+(size_t)(base/W)*n*W;
        } else {
          gather_template_batch(p->rows->tsr, p->rows->tsi, p, base, NULL, 0, cnt);
          Tr=p->rows->tsr; Ti=p->rows->tsi;
        }
        float *dst=out+2*((size_t)d*nt+tt)*n;
        if(ap_corr_prod_batch(p->fft,Dr,Di,Tr,Ti,cnt,dst)) return -1;
      }
    }
    return 0;
  }
  const size_t n=p->n;
  const int tile=p->tile;
  for(int dt=0;dt<nd;dt+=tile) for(int tt=0;tt<nt;tt+=tile){
    const int dend=(nd-dt<tile)?nd:dt+tile;
    const int tend=(nt-tt<tile)?nt:tt+tile;
    for(int d=dt;d<dend;d++){
      const float *dr=p->rows->dre+(size_t)(d0+d)*n;
      const float *di=p->rows->dim+(size_t)(d0+d)*n;
      for(int t=tt;t<tend;t++){
        const float *tr=p->tre+(size_t)(t0+t)*n;
        const float *ti=p->tim+(size_t)(t0+t)*n;
        float *dst=out+2*((size_t)d*nt+t)*n;
        if(p->gmajor){
          if(ap_corr_prod(p->fft,dr,di,tr,ti,dst)) return -1;
        } else {
          mulspec(dr,di,tr,ti,p->rows->pr,p->rows->pi,n);
          if(ap_corr_split(p->fft,p->rows->pr,p->rows->pi,dst)) return -1;
        }
      }
    }
  }
  return 0;
}

/* What correlating a real series reads besides the complex path's: the half-length
   transform, its twiddles and the forward scratch pair. 0, or -1. */
static int mf_real_setup(ap_mf_plan *p){
  if(!p->half_fft){
    const size_t h=p->n/2;
    if(!ap_supported(h)) return -1;
    p->half_fft=ap_create_like(p->fft,h);
    p->rtw=malloc(2*(h+1)*sizeof(float));
    if(!p->half_fft||!p->rtw){
      if(p->half_fft) ap_destroy(p->half_fft);
      ap_free(p->rtw); p->half_fft=NULL; p->rtw=NULL; return -1;
    }
    for(size_t k=0;k<=h;k++){
      const double a=2.0*3.14159265358979323846*(double)k/(double)p->n;
      p->rtw[2*k]=(float)cos(a); p->rtw[2*k+1]=(float)sin(a);
    }
  }
  return alloc_pair(&p->sfwd,&p->sspec,2*p->n*sizeof(float));
}

static ap_plan *ensure_fwd_batch(ap_mf_plan *p,int real){
  const size_t m=real?p->n/2:p->n;
  const size_t lim=ap_plan_lanes(p->fft)>=16 ? 2048u : 512u;
  if(m<64||m>lim) return NULL;
  ap_plan **slot=real?&p->fwd_real_batch:&p->fwd_cplx_batch;
  if(!*slot) *slot=ap_create_pairbatch_like(p->fft,m);
  if(!*slot) return NULL;
  const int W=ap_plan_lanes(*slot);
  if(W<=0) return NULL;
  if(!p->bspec){
    p->bspec=ap_alloc64((size_t)W*2*p->n*sizeof(float));
    if(!p->bspec) return NULL;
  }
  return *slot;
}

static int forward_series_batch(ap_mf_plan *p,ap_plan *fb,const float *series,
                                size_t nseries,const size_t *starts,int cnt){
  const size_t n=p->n;
  const float inv=1.0f/(float)n;
  const float *srcs[AP_MAX_LANES];
  size_t haves[AP_MAX_LANES];
  float *outs[AP_MAX_LANES];
  for(int l=0;l<cnt;l++){
    const size_t s0=starts[l];
    size_t have=s0<nseries?nseries-s0:0;
    if(have>n) have=n;
    srcs[l]=have?series+(p->real_series?s0:2*s0):series;
    haves[l]=have;
    outs[l]=p->bspec+(size_t)l*2*n;
  }
  if(p->real_series)
    return ap_fft_real_batch(fb,srcs,haves,1,cnt,inv,p->rtw,1,outs);
  return ap_fft_forward_batch(fb,srcs,haves,cnt,inv,outs);
}

static int series_spectra(ap_mf_plan *p,const float *series,size_t nseries,
                          const size_t *starts,int count){
  const size_t n=p->n;
  ap_plan *fb=ensure_fwd_batch(p,p->real_series);
  if(fb){
    const int W=ap_plan_lanes(fb);
    for(int j=0;j<count;j+=W){
      const int cnt=count-j<W?count-j:W;
      if(forward_series_batch(p,fb,series,nseries,starts+j,cnt)<0) return -1;
      for(int l=0;l<cnt;l++)
        if(ap_mf_set_data(p,j+l,p->bspec+(size_t)l*2*n)) return -1;
    }
    return 0;
  }
  const float inv=1.0f/(float)n;
  if(p->real_series){
    if(alloc_pair(&p->sfwd,&p->sspec,2*n*sizeof(float))) return -1;
    for(int j=0;j<count;j++){
      size_t start=starts[j];
      size_t have=start<nseries?nseries-start:0;
      if(have>n) have=n;
      ap_fft_forward_scaled(p->half_fft,have ? series+start : series,have,1,inv,p->sfwd);
      ap_real_split_on(p->fft,p->sfwd,p->rtw,n,p->sspec);
      if(ap_mf_set_data(p,j,p->sspec)) return -1;
    }
    return 0;
  }
  for(int j=0;j<count;j++){
    size_t start=starts[j];
    size_t have=start<nseries?nseries-start:0;
    if(have>n) have=n;
    if(p->gmajor && !p->pair_alt){
      if(p->rows->qdok) p->rows->qdok[j]=0;
      ap_fft_forward_scaled_gm(p->fft,have ? series+2*start : series,2*have,1,inv,
                               p->rows->dre+(size_t)j*n,p->rows->dim+(size_t)j*n,p->rows->scratch);
    }else{
      ap_fft_forward_scaled(p->fft,have ? series+2*start : series,2*have,1,inv,p->rows->scratch);
      if(ap_mf_set_data(p,j,p->rows->scratch)) return -1;
    }
  }
  return 0;
}

int ap_mf_correlate_series(ap_mf_plan *p,const float *series,size_t nseries,
                           const size_t *starts,int nblocks,int t0,int nt,float *out){
  if(!p||!series||!starts||!out||nblocks<1||nt<1||!ap_range_ok(t0,nt,p->nt))
    return -1;
  const size_t n=p->n;
  for(int b0=0;b0<nblocks;){
    const int g=nblocks-b0<p->nd?nblocks-b0:p->nd;
    if(series_spectra(p,series,nseries,starts+b0,g)) return -1;
    if(ap_mf_correlate(p,0,g,t0,nt,out+2*(size_t)b0*nt*n)) return -1;
    b0+=g;
  }
  return 0;
}

/* Copy a correlation row into the caller's output, with streaming (non-temporal) stores
   when the call's whole output cannot stay in the last-level cache anyway.  The middle stage
   writes nt x S complex values per call -- ~216 MB a detector in the ladder -- and an
   ordinary store first reads each line it writes (read-for-ownership), doubling the DRAM
   traffic of the stage's one unavoidable output.  A non-temporal store writes the line
   without reading it: the 16k/32k correlate pair 18%/30% faster on Zen 5, 12%/10% on
   Haswell.  But an output that fits the LLC is better left there for the fine stage that
   reads it next: with a 21 MB output on a 32 MB-L3 Zen 3 streaming was 15% SLOWER.  So the
   rule is the footprint against the LLC, the same on every machine, not a per-CPU switch. */
#if defined(__x86_64__) || defined(__i386__)
#include <immintrin.h>
#endif
#include <unistd.h>
/* The last-level cache of this CPU, from the OS: sysconf (glibc reads cpuid), else Linux
   sysfs (index3, then index2), else macOS sysctl. 0 when the OS does not say: then nothing
   streams (no size is assumed). */
#include <stdio.h>
#if defined(__APPLE__)
#include <sys/sysctl.h>
#endif
static size_t llc_bytes(void){
  static size_t v=(size_t)-1;
  if(v==(size_t)-1){
    long r=-1;
#ifdef _SC_LEVEL3_CACHE_SIZE
    r=sysconf(_SC_LEVEL3_CACHE_SIZE);
#endif
    for(int idx=3; r<=0 && idx>=2; idx--){
      char path[96]; snprintf(path,sizeof path,"/sys/devices/system/cpu/cpu0/cache/index%d/size",idx);
      FILE *f=fopen(path,"r");
      if(f){ unsigned long kb=0; char unit=0;
             if(fscanf(f,"%lu%c",&kb,&unit)>=1) r=(long)kb*(unit=='M'?1024L*1024:1024L);
             fclose(f); }
    }
#if defined(__APPLE__)
    if(r<=0){ unsigned long long b=0; size_t len=sizeof b;
              if(!sysctlbyname("hw.l3cachesize",&b,&len,NULL,0) && b) r=(long)b;
              else if(!sysctlbyname("hw.l2cachesize",&b,&len,NULL,0) && b) r=(long)b; }
#endif
    v = r>0 ? (size_t)r : 0;
  }
  return v;
}
static size_t l2_bytes(void){
  const size_t v = ap_l2_bytes();
  return v ? v : (256u<<10);
}
static void out_copy(float *dst,const float *src,size_t bytes,int stream){
#if defined(__x86_64__) || defined(__i386__)
  if(stream){
    size_t nf=bytes/sizeof(float);
    while(nf && ((uintptr_t)dst&63u)){
      if((((uintptr_t)dst&15u)==0) && nf>=4){
        _mm_stream_ps(dst,_mm_loadu_ps(src));
        dst+=4; src+=4; nf-=4;
      }else{
        *dst++=*src++; nf--;
      }
    }
    for(;nf>=16;nf-=16,dst+=16,src+=16){
      const __m128 v0=_mm_loadu_ps(src), v1=_mm_loadu_ps(src+4);
      const __m128 v2=_mm_loadu_ps(src+8), v3=_mm_loadu_ps(src+12);
      _mm_stream_ps(dst,v0); _mm_stream_ps(dst+4,v1);
      _mm_stream_ps(dst+8,v2); _mm_stream_ps(dst+12,v3);
    }
    for(;nf>=4;nf-=4,dst+=4,src+=4) _mm_stream_ps(dst,_mm_loadu_ps(src));
    for(size_t i=0;i<nf;i++) dst[i]=src[i];
    return;
  }
#endif
  (void)stream;
  memcpy(dst,src,bytes);
}

typedef struct {
  const ap_mf_plan *p;
  const float *series;
  float *cdr, *cdi;
  size_t cap, n, nseries, s_first, s_last;
  uint64_t sig;
  int nblocks, real_series, use_fb, last_t0, busy;
} corr_fwd_entry;

static pthread_mutex_t corr_fwd_mu = PTHREAD_MUTEX_INITIALIZER;
static corr_fwd_entry corr_fwd_tab[16];
static unsigned corr_fwd_hand;

static void corr_fwd_invalidate_plan(const ap_mf_plan *p){
  void *to_free[32];
  int nfree = 0;
  pthread_mutex_lock(&corr_fwd_mu);
  for(int i = 0; i < 16; i++){
    corr_fwd_entry *e = &corr_fwd_tab[i];
    if(e->p == p){
      e->p = NULL;
      if(e->busy == 0){
        if(e->cdr) to_free[nfree++] = e->cdr;
        if(e->cdi) to_free[nfree++] = e->cdi;
        e->cdr = NULL;
        e->cdi = NULL;
        e->cap = 0;
      }
    }
  }
  pthread_mutex_unlock(&corr_fwd_mu);
  for(int i = 0; i < nfree; i++) ap_free(to_free[i]);
}

void ap_mf_trim_caches(void){
  void *to_free[32];
  int nfree = 0;
  pthread_mutex_lock(&corr_fwd_mu);
  for(int i = 0; i < 16; i++){
    corr_fwd_entry *e = &corr_fwd_tab[i];
    if(e->busy == 0){
      if(e->cdr) to_free[nfree++] = e->cdr;
      if(e->cdi) to_free[nfree++] = e->cdi;
      memset(e, 0, sizeof(*e));
    }
  }
  pthread_mutex_unlock(&corr_fwd_mu);
  for(int i = 0; i < nfree; i++) ap_free(to_free[i]);
}

#if defined(__x86_64__) && defined(__GNUC__)
__attribute__((target("avx512f")))
static void nt_stream_avx512(float *dst, const float *src, size_t bytes){
  size_t nf = bytes / sizeof(float);
  while(nf && ((uintptr_t)dst & 63u)){
    if((((uintptr_t)dst & 15u) == 0) && nf >= 4){
      _mm_stream_ps(dst, _mm_loadu_ps(src));
      dst += 4; src += 4; nf -= 4;
    }else{
      *dst++ = *src++; nf--;
    }
  }
  for(; nf >= 64; nf -= 64, dst += 64, src += 64){
    const __m512 v0 = _mm512_loadu_ps(src), v1 = _mm512_loadu_ps(src + 16);
    const __m512 v2 = _mm512_loadu_ps(src + 32), v3 = _mm512_loadu_ps(src + 48);
    _mm512_stream_ps(dst, v0); _mm512_stream_ps(dst + 16, v1);
    _mm512_stream_ps(dst + 32, v2); _mm512_stream_ps(dst + 48, v3);
  }
  for(; nf >= 16; nf -= 16, dst += 16, src += 16)
    _mm512_stream_ps(dst, _mm512_loadu_ps(src));
  for(size_t i = 0; i < nf; i++) dst[i] = src[i];
}
#endif

#if (defined(__x86_64__) || defined(__i386__)) && defined(__GNUC__)
__attribute__((target("avx")))
static void nt_stream_avx(float *dst, const float *src, size_t bytes){
  size_t nf = bytes / sizeof(float);
  while(nf && ((uintptr_t)dst & 63u)){
    if((((uintptr_t)dst & 15u) == 0) && nf >= 4){
      _mm_stream_ps(dst, _mm_loadu_ps(src));
      dst += 4; src += 4; nf -= 4;
    }else{
      *dst++ = *src++; nf--;
    }
  }
  for(; nf >= 32; nf -= 32, dst += 32, src += 32){
    const __m256 v0 = _mm256_loadu_ps(src), v1 = _mm256_loadu_ps(src + 8);
    const __m256 v2 = _mm256_loadu_ps(src + 16), v3 = _mm256_loadu_ps(src + 24);
    _mm256_stream_ps(dst, v0); _mm256_stream_ps(dst + 8, v1);
    _mm256_stream_ps(dst + 16, v2); _mm256_stream_ps(dst + 24, v3);
  }
  for(; nf >= 8; nf -= 8, dst += 8, src += 8)
    _mm256_stream_ps(dst, _mm256_loadu_ps(src));
  for(size_t i = 0; i < nf; i++) dst[i] = src[i];
}
#endif

static void fast_nt_copy(float *dst, const float *src, size_t bytes){
#if defined(__x86_64__) && defined(__GNUC__)
  static int simd_lvl = -1;
  if(simd_lvl < 0){
    if(__builtin_cpu_supports("avx512f")) simd_lvl = 2;
    else if(__builtin_cpu_supports("avx")) simd_lvl = 1;
    else simd_lvl = 0;
  }
  if(simd_lvl == 2){ nt_stream_avx512(dst, src, bytes); return; }
  if(simd_lvl == 1){ nt_stream_avx(dst, src, bytes); return; }
#elif defined(__i386__) && defined(__GNUC__)
  static int has_avx = -1;
  if(has_avx < 0) has_avx = __builtin_cpu_supports("avx") ? 1 : 0;
  if(has_avx){ nt_stream_avx(dst, src, bytes); return; }
#endif
  out_copy(dst, src, bytes, 1);
}

void ap_mf_stream_copy(float *dst, const float *src, size_t bytes){
  fast_nt_copy(dst, src, bytes);
}

void ap_mf_stream_fence(void){
#if defined(__x86_64__) || defined(__i386__)
  _mm_sfence();
#endif
}

static uint64_t corr_quick_sig(const float *series, size_t nseries, int real_series,
                               size_t s0, size_t s1, size_t n){
  const uint32_t *u = (const uint32_t *)series;
  const size_t len = (real_series ? 1u : 2u) * nseries;
  if(!len) return 0;
  size_t a = (real_series ? 1u : 2u) * (s0 < nseries ? s0 : 0u);
  size_t b_end = s1 + n < nseries ? s1 + n : nseries;
  size_t b = (real_series ? 1u : 2u) * b_end;
  if(b <= a || b > len) b = len;
  uint64_t h = (uint64_t)len ^ ((uint64_t)a << 17) ^ ((uint64_t)b << 33);
  const size_t span = b - a;
  for(unsigned k = 0; k < 8; k++){
    const size_t idx = a + ((span - 1u) * k) / 7u;
    h = (h ^ u[idx]) * 0x9e3779b97f4a7c15ULL;
  }
  return h;
}

static void kept_clear(mf_kept_series *k){
  for(int s=0;s<k->nslab;s++) ap_free(k->slabs[s]);
  k->nslab=0;
  k->nblk=0;
}

/* Keep the block spectra of a series that correlations on plan p compute, from the next call
   on, for every later call on the same series (the same pointer, length and kind) until
   ap_mf_release_series: a caller that correlates one series in several calls over different
   templates -- a search under a memory budget, one call per block of middles -- transforms
   each of its blocks once. The caller keeps a series after writing it and does not write it
   again while it is kept. A pointer is not an identity: keeping a series already kept drops
   the spectra kept for it, which may be of contents since rewritten. Each kept block holds
   2n floats. 0; -1 when out of memory; -2 for a plan kind that cannot keep spectra. */
int ap_mf_keep_series(ap_mf_plan *p,const float *series,size_t nseries,int real){
  if(!p||!series) return -1;
  /* The cached correlation reads spectra stored for pair batches (pb) or group-major (gmajor);
     a plan with neither cannot keep them, and says so (-2) rather than keeping nothing. No
     shipped target makes such a plan: gmajor needs the transform's split n = n1 * n2 with
     n1 a multiple of its lanes and a fused product (ap_has_fused_prod), which the balanced
     back end has at every length it splits, on x86 (AVX3_DL, AVX3, AVX2, AVX, SSE4, traced
     for n = 128 to 131072) and NEON alike, and the lengths it does not split run as pair
     batches. */
  if(!p->pb && !p->gmajor) return -2;
  for(int i=0;i<p->nkept;i++)
    if(p->kept[i].series==series && p->kept[i].nseries==nseries && p->kept[i].real==!!real){
      kept_clear(&p->kept[i]);
      return 0;
    }
  if(p->nkept==p->kept_cap){
    const int cap=p->kept_cap ? 2*p->kept_cap : 8;
    mf_kept_series *k=realloc(p->kept,(size_t)cap*sizeof(*k));
    if(!k) return -1;
    p->kept=k; p->kept_cap=cap;
  }
  p->kept[p->nkept++]=(mf_kept_series){series,nseries,!!real,0,0,NULL,NULL,NULL,0,0};
  return 0;
}

/* Forget every kept series and free their spectra. */
void ap_mf_release_series(ap_mf_plan *p){
  if(!p) return;
  for(int i=0;i<p->nkept;i++){
    kept_clear(&p->kept[i]);
    ap_free(p->kept[i].slabs);
    ap_free(p->kept[i].spec); ap_free(p->kept[i].starts);
  }
  ap_free(p->kept);
  p->kept=NULL; p->nkept=p->kept_cap=0;
}

/* Forget one kept series and free its spectra. */
void ap_mf_drop_series(ap_mf_plan *p,const float *series){
  if(!p||!series) return;
  int w=0;
  for(int i=0;i<p->nkept;i++){
    if(p->kept[i].series==series){
      kept_clear(&p->kept[i]);
      ap_free(p->kept[i].slabs);
      ap_free(p->kept[i].spec);
      ap_free(p->kept[i].starts);
    }else{
      p->kept[w++]=p->kept[i];
    }
  }
  p->nkept=w;
}

/* The bytes the kept spectra hold. */
size_t ap_mf_kept_bytes(const ap_mf_plan *p){
  size_t total=0;
  if(!p) return 0;
  for(int i=0;i<p->nkept;i++) total+=(size_t)p->kept[i].nblk*2*p->n*sizeof(float);
  return total;
}

/* qsort order of size_t values. */
static int cmp_size_t(const void *a,const void *b){
  const size_t x=*(const size_t *)a, y=*(const size_t *)b;
  return x<y ? -1 : x>y;
}

/* The kept spectrum of block start in k, or NULL. */
static float *kept_block(const mf_kept_series *k,size_t start){
  int a=0,b=k->nblk;
  while(a<b){
    const int m=(a+b)/2;
    if(k->starts[m]<start) a=m+1; else b=m;
  }
  return a<k->nblk && k->starts[a]==start ? k->spec[a] : NULL;
}

/* Add block start's spectrum (2n floats, owned from here on) to k, keeping starts ascending. */
static int kept_add(mf_kept_series *k,size_t start,float *spec){
  if(k->nblk==k->cap){
    const int cap=k->cap ? 2*k->cap : 64;
    size_t *ns=realloc(k->starts,(size_t)cap*sizeof(*ns));
    if(!ns) return -1;
    k->starts=ns;
    float **sp=realloc(k->spec,(size_t)cap*sizeof(*sp));
    if(!sp) return -1;
    k->spec=sp; k->cap=cap;
  }
  int a=k->nblk;
  while(a>0 && k->starts[a-1]>start){ k->starts[a]=k->starts[a-1]; k->spec[a]=k->spec[a-1]; a--; }
  k->starts[a]=start; k->spec[a]=spec; k->nblk++;
  return 0;
}

int ap_mf_correlate_series_continuous(ap_mf_plan *p,const float *series,
                                      size_t nseries,const size_t *starts,
                                      int nblocks,size_t lo,size_t hi,
                                      int t0,int nt,float *out,const size_t *bounds){
  if(!p||!series||!starts||!out||nblocks<1||nt<1||!ap_range_ok(t0,nt,p->nt)
     ||!(p->tre||p->tmre)||lo>=hi||hi>p->n) return -1;
  if(bounds)
    for(int b=0;b<nblocks;b++)
      if(bounds[2*b]<lo||bounds[2*b]>=bounds[2*b+1]||bounds[2*b+1]>hi) return -1;
  const size_t n=p->n;
  const int W=p->pb;
  /* this call's output footprint: nt rows over the blocks' written spans */
  size_t span_sum=0;
  for(int b=0;b<nblocks;b++){
    const size_t start=starts[b];
    const size_t blo=bounds?bounds[2*b]:lo, bhi=bounds?bounds[2*b+1]:hi;
    if(start>=nseries||blo>=nseries-start) continue;
    const size_t end=bhi<nseries-start?bhi:nseries-start;
    span_sum+=end-blo;
  }
  const size_t llc = llc_bytes();
  const size_t cache_lim = llc >= (16u<<20) ? llc/2 : (12u<<20);
  const int stream = llc && (size_t)nt*span_sum*8u > (llc/2);
  if(W && !p->rows->corrbuf){
    p->rows->corrbuf=ap_alloc64(2*(size_t)W*n*sizeof(float));
    if(!p->rows->corrbuf) return -1;
  }
  ap_plan *fb=ensure_fwd_batch(p,p->real_series);
  const int W_fb=fb?ap_plan_lanes(fb):0;
  const int use_fb=fb && W_fb>p->nd;
  /* a series whose block spectra the plan keeps (ap_mf_keep_series): its kept blocks are read,
     the others transformed and kept, whatever the templates and the size */
  mf_kept_series *kept = NULL;
  if((W || p->gmajor) && nblocks >= 1)
    for(int i = 0; i < p->nkept && !kept; i++)
      if(p->kept[i].series == series && p->kept[i].nseries == nseries
         && p->kept[i].real == p->real_series)
        kept = &p->kept[i];
  if(kept || ((W || p->gmajor) && nt < p->nt && nblocks >= 1
     && (size_t)nblocks * (2 * n * sizeof(float)) <= cache_lim)){
    const size_t spec_bytes = 2 * n * sizeof(float);
    const size_t l2 = l2_bytes();
    const size_t l2_fit = (l2 * 7) / 8;
    const int kt_step = (spec_bytes >= 16384u && spec_bytes <= 32768u && p->w >= 16
                         && 9u * spec_bytes <= l2_fit) ? 4 : 1;
    const float inv = 1.0f / (float)n;
    const int gm_n1 = p->gmajor ? p->n1 : 0;
    if(!use_fb && p->real_series && alloc_pair(&p->sfwd, &p->sspec, spec_bytes))
      return -1;
    const size_t need_fl = (size_t)nblocks * n;
    const size_t s_first = starts[0], s_last = starts[nblocks - 1];
    const uint64_t qsig = corr_quick_sig(series, nseries, p->real_series, s_first, s_last, n);
    int slot = -1, hit = 0;
    float *cdr = NULL, *cdi = NULL;
    /* each block's spectrum, in the transient cache's rows or kept: pointers in the plan's
       own array, grown when a call has more blocks (no allocation per call) */
    if(p->bptr_cap < 2 * (size_t)nblocks){
      const float **np_ = realloc(p->bptr, 2 * (size_t)nblocks * sizeof(*np_));
      if(!np_) return -1;
      p->bptr = np_; p->bptr_cap = 2 * (size_t)nblocks;
    }
    const float **bdr = p->bptr;
    const float **bdi = bdr + nblocks;
    if(!kept){
    pthread_mutex_lock(&corr_fwd_mu);
    if(t0 > 0){
      for(int i = 0; i < 16; i++){
        corr_fwd_entry *e = &corr_fwd_tab[i];
        if(e->p == p && e->series == series && e->s_first == s_first
           && e->s_last == s_last && e->sig == qsig && e->n == n
           && e->nseries == nseries && e->nblocks == nblocks
           && e->real_series == p->real_series && e->use_fb == use_fb
           && e->last_t0 >= 0 && t0 > e->last_t0
           && e->cdr && e->cdi && e->cap >= need_fl){
          e->last_t0 = (t0 + nt < p->nt) ? (t0 + nt - 1) : p->nt;
          e->busy++;
          slot = i; cdr = e->cdr; cdi = e->cdi;
          hit = 1; break;
        }
      }
    }
    if(!hit){
      for(int i = 0; i < 16; i++){
        if(corr_fwd_tab[i].busy == 0 && corr_fwd_tab[i].p == p
           && corr_fwd_tab[i].series == series
           && corr_fwd_tab[i].s_first == s_first
           && corr_fwd_tab[i].nblocks == nblocks){
          slot = i; break;
        }
      }
      for(int tries = 0; slot < 0 && tries < 16; tries++){
        int cand = (int)(corr_fwd_hand++ & 15u);
        if(corr_fwd_tab[cand].busy == 0) slot = cand;
      }
      if(slot >= 0){
        corr_fwd_entry *e = &corr_fwd_tab[slot];
        if(e->cap < need_fl || !e->cdr || !e->cdi){
          float *ndr = ap_alloc64(need_fl * sizeof(float));
          float *ndi = ap_alloc64(need_fl * sizeof(float));
          if(!ndr || !ndi){
            ap_free(ndr); ap_free(ndi);
            slot = -1;
          }else{
            ap_free(e->cdr); ap_free(e->cdi);
            e->cdr = ndr; e->cdi = ndi; e->cap = need_fl;
          }
        }
        if(slot >= 0){
          e->p = NULL;
          e->busy = 1;
          cdr = e->cdr; cdi = e->cdi;
        }
      }
    }
    pthread_mutex_unlock(&corr_fwd_mu);
    }
    if(kept || (slot >= 0 && cdr && cdi)){
      int err = 0;
      if(kept){
        /* transform the blocks not kept yet, as the transient cache does, and keep them */
        /* the starts not kept, each once: a layout's starts come ascending, so a repeat is
           the one before; any other order is sorted and made unique */
        size_t *miss = ap_scratch64((size_t)nblocks * sizeof(*miss));
        int nmiss = 0, ascending = 1;
        if(!miss) err = -1;
        for(int b = 0; b < nblocks && !err; b++)
          if(starts[b] < nseries && !kept_block(kept, starts[b])
             && (nmiss == 0 || miss[nmiss - 1] != starts[b])){
            if(nmiss && miss[nmiss - 1] > starts[b]) ascending = 0;
            miss[nmiss++] = starts[b];
          }
        if(!err && !ascending){
          qsort(miss, (size_t)nmiss, sizeof(*miss), cmp_size_t);
          int u = 0;
          for(int m = 0; m < nmiss; m++)
            if(u == 0 || miss[u - 1] != miss[m]) miss[u++] = miss[m];
          nmiss = u;
        }
        const size_t stride_bytes = (spec_bytes + 63u) & ~(size_t)63u;
        const size_t stride_fl = stride_bytes / sizeof(float);
        float *slab = NULL;
        if(!err && nmiss > 0){
          if(kept->nslab == kept->slab_cap){
            const int scap = kept->slab_cap ? 2 * kept->slab_cap : 8;
            float **ns = realloc(kept->slabs, (size_t)scap * sizeof(*ns));
            if(!ns) err = -1;
            else { kept->slabs = ns; kept->slab_cap = scap; }
          }
          if(!err){
            slab = ap_alloc64((size_t)nmiss * stride_bytes);
            if(!slab) err = -1;
            else kept->slabs[kept->nslab++] = slab;
          }
        }
        const int step = use_fb ? W_fb : 1;
        for(int j = 0; j < nmiss && !err; j += step){
          const int g = nmiss - j < step ? nmiss - j : step;
          if(use_fb && forward_series_batch(p, fb, series, nseries, miss + j, g) < 0){
            err = -1; break;
          }
          for(int d = 0; d < g && !err; d++){
            float *spec = slab + (size_t)(j + d) * stride_fl;
            float *dr_b = spec, *di_b = spec + n;
            const size_t start = miss[j + d];
            size_t have = nseries - start; if(have > n) have = n;
            if(use_fb){
              ap_split_store_on(p->fft, p->bspec + (size_t)d * 2 * n, dr_b, di_b, n, 0, gm_n1,
                                p->n2, p->w);
            }else if(p->real_series){
              ap_fft_forward_scaled(p->half_fft, series + start, have, 1, inv, p->sfwd);
              ap_real_split_on(p->fft, p->sfwd, p->rtw, n, p->sspec);
              ap_split_store_on(p->fft, p->sspec, dr_b, di_b, n, 0, gm_n1, p->n2, p->w);
            }else if(p->gmajor){
              ap_fft_forward_scaled_gm(p->fft, series + 2 * start, 2 * have, 1, inv,
                                       dr_b, di_b, p->rows->scratch);
            }else{
              ap_fft_forward_scaled(p->fft, series + 2 * start, 2 * have, 1, inv, p->rows->scratch);
              ap_split_store_on(p->fft, p->rows->scratch, dr_b, di_b, n, 0, 0, p->n2, p->w);
            }
            if(kept_add(kept, start, spec)) err = -1;
          }
        }
        ap_free(miss);
        for(int b = 0; b < nblocks; b++){
          const float *sp = starts[b] < nseries ? kept_block(kept, starts[b]) : NULL;
          bdr[b] = sp; bdi[b] = sp ? sp + n : NULL;
        }
      }else if(!hit){
        if(use_fb){
          for(int b0 = 0; b0 < nblocks; b0 += W_fb){
            const int g = nblocks - b0 < W_fb ? nblocks - b0 : W_fb;
            if(forward_series_batch(p, fb, series, nseries, starts + b0, g) < 0){
              err = -1; break;
            }
            for(int d = 0; d < g; d++)
              ap_split_store_on(p->fft, p->bspec + (size_t)d * 2 * n,
                                cdr + (size_t)(b0 + d) * n, cdi + (size_t)(b0 + d) * n,
                                n, 0, gm_n1, p->n2, p->w);
          }
        }else{
          for(int b = 0; b < nblocks; b++){
            const size_t start = starts[b];
            if(start >= nseries) continue;
            size_t have = nseries - start; if(have > n) have = n;
            float *dr_b = cdr + (size_t)b * n, *di_b = cdi + (size_t)b * n;
            if(p->real_series){
              ap_fft_forward_scaled(p->half_fft, series + start, have, 1, inv, p->sfwd);
              ap_real_split_on(p->fft, p->sfwd, p->rtw, n, p->sspec);
              ap_split_store_on(p->fft, p->sspec, dr_b, di_b, n, 0, gm_n1, p->n2, p->w);
            }else if(p->gmajor){
              ap_fft_forward_scaled_gm(p->fft, series + 2 * start, 2 * have, 1, inv,
                                       dr_b, di_b, p->rows->scratch);
            }else{
              ap_fft_forward_scaled(p->fft, series + 2 * start, 2 * have, 1, inv, p->rows->scratch);
              ap_split_store_on(p->fft, p->rows->scratch, dr_b, di_b, n, 0, 0, p->n2, p->w);
            }
          }
        }
        pthread_mutex_lock(&corr_fwd_mu);
        corr_fwd_entry *e = &corr_fwd_tab[slot];
        if(!err){
          e->p = p; e->series = series; e->n = n; e->nseries = nseries;
          e->s_first = s_first; e->s_last = s_last; e->sig = qsig;
          e->nblocks = nblocks; e->real_series = p->real_series; e->use_fb = use_fb;
          e->last_t0 = (t0 + nt < p->nt) ? (t0 + nt - 1) : p->nt;
        }
        pthread_mutex_unlock(&corr_fwd_mu);
      }
      if(!kept)
        for(int b = 0; b < nblocks; b++){
          bdr[b] = cdr + (size_t)b * n; bdi[b] = cdi + (size_t)b * n;
        }
      if(!err){
        /* Tile blocks in the cached-forward loop whenever templates outgrow L2 or
           a single pair's working set overflows L2, reusing each template in L2. */
        int cb_tile = 1;
        if(!W && nt > kt_step && nblocks > 1){
          if(3u * spec_bytes > l2){
            size_t fit = (cache_lim / 2) / spec_bytes;
            if(fit > 16) fit = 16;
            if((int)fit > nblocks) fit = (size_t)nblocks;
            if(fit >= 2) cb_tile = (int)fit;
          }else if(((size_t)nt + 2u) * spec_bytes > l2
                   && (size_t)(2 * kt_step + 2) * spec_bytes <= (l2 / 2)){
            size_t fit = ((l2 / 2) - (size_t)(2 * kt_step) * spec_bytes) / spec_bytes;
            if(fit > 4) fit = 4;
            if((int)fit > nblocks) fit = (size_t)nblocks;
            if(fit >= 2) cb_tile = (int)fit;
          }
        }
        if(!W && cb_tile > 1){
          for(int b0 = 0; b0 < nblocks && !err; b0 += cb_tile){
            const int g = nblocks - b0 < cb_tile ? nblocks - b0 : cb_tile;
            for(int t = 0; t < nt && !err;){
              int kt = nt - t;
              if(kt > kt_step) kt = kt_step;
              for(int d = 0; d < g; d++){
                const int b = b0 + d;
                const size_t start = starts[b];
                const size_t blo = bounds ? bounds[2 * b] : lo, bhi = bounds ? bounds[2 * b + 1] : hi;
                if(start >= nseries || blo >= nseries - start) continue;
                const size_t end = bhi < nseries - start ? bhi : nseries - start;
                if(ap_corr_prod_window_multi(p->fft, bdr[b], bdi[b],
                                             p->tre + (size_t)(t0 + t) * n, p->tim + (size_t)(t0 + t) * n,
                                             n, kt, blo, end,
                                             out + 2 * ((size_t)t * nseries + start + blo),
                                             2 * nseries, p->rows->scratch, stream)){
                  err = -1; break;
                }
              }
              t += kt;
            }
          }
        }else{
          for(int b = 0; b < nblocks; b++){
            const size_t start = starts[b];
            const size_t blo = bounds ? bounds[2 * b] : lo, bhi = bounds ? bounds[2 * b + 1] : hi;
            if(start >= nseries || blo >= nseries - start) continue;
            const size_t end = bhi < nseries - start ? bhi : nseries - start;
            if(W){
              const size_t bytes = 2 * (end - blo) * sizeof(float);
              const float *Dr = bdr[b], *Di = bdi[b];
              if(p->rows->ebr){
                for(size_t k = 0; k < n; k++){
                  const float a = Dr[k], bv = Di[k];
                  for(int l = 0; l < W; l++){ p->rows->ebr[k * W + l] = a; p->rows->ebi[k * W + l] = bv; }
                }
                Dr = p->rows->ebr; Di = p->rows->ebi;
              }
              for(int tt = 0; tt < nt; tt += W){
                const int cnt = nt - tt < W ? nt - tt : W;
                const int base = t0 + tt;
                const float *Tr, *Ti;
                if(p->tre && base % W == 0){
                  Tr = p->tre + (size_t)(base / W) * n * W;
                  Ti = p->tim + (size_t)(base / W) * n * W;
                }else{
                  gather_template_batch(p->rows->tsr, p->rows->tsi, p, base, NULL, 0, cnt);
                  Tr = p->rows->tsr; Ti = p->rows->tsi;
                }
                if(ap_corr_prod_batch(p->fft, Dr, Di, Tr, Ti, cnt, p->rows->corrbuf)){
                  err = -1; break;
                }
                for(int t = 0; t < cnt; t++){
                  const float *csrc = p->rows->corrbuf + 2 * ((size_t)t * n + blo);
                  out_copy(out + 2 * ((size_t)(tt + t) * nseries + start + blo), csrc, bytes, stream);
                }
              }
            }else{
              for(int t = 0; t < nt;){
                int kt = nt - t;
                if(kt > kt_step) kt = kt_step;
                if(ap_corr_prod_window_multi(p->fft, bdr[b], bdi[b],
                                             p->tre + (size_t)(t0 + t) * n, p->tim + (size_t)(t0 + t) * n,
                                             n, kt, blo, end,
                                             out + 2 * ((size_t)t * nseries + start + blo),
                                             2 * nseries, p->rows->scratch, stream)){
                  err = -1; break;
                }
                t += kt;
              }
            }
            if(err) break;
          }
        }
      }
#if defined(__x86_64__) || defined(__i386__)
      if(!err && stream) _mm_sfence();
#endif
      if(slot >= 0){
        pthread_mutex_lock(&corr_fwd_mu);
        corr_fwd_tab[slot].busy--;
        pthread_mutex_unlock(&corr_fwd_mu);
      }
      return err;
    }
  }
  if(!W && p->gmajor){
    const size_t spec_bytes=2*n*sizeof(float);
    const size_t l2=l2_bytes();
    const size_t l2_fit=(l2*7)/8;
    /* Multi-template Stage A (kt_step=4) helps 16-lane AVX-512 at N<=4096 where 4 intermediates
       plus a data tile stay well within L1D/L2; at N>=8192 or narrower SIMD, kt_step=1 avoids
       L1D group spills and extra intermediate write/read traffic. */
    const int kt_step=(spec_bytes>=16384u && spec_bytes<=32768u && p->w>=16
                       && 9u*spec_bytes<=l2_fit) ? 4 : 1;
    const size_t out_per_blk=(nblocks>0 ? (span_sum/(size_t)nblocks)*8u : spec_bytes);
    int b_tile=1;
    if(!use_fb && nt>kt_step && nblocks>1){
      if(3u*spec_bytes>l2){
        /* Regime B: a single (Dr, Di) + (tr, ti) + (ire, iim) exceeds L2, so block-outer
           evicts (Dr, Di) from L2 on every template anyway. Tile blocks within half of LLC
           so each template spectrum is reused across b_tile blocks in L2/LLC. */
        const size_t per_blk=spec_bytes+(stream ? 0u : out_per_blk);
        size_t fit=(cache_lim/2)/(per_blk ? per_blk : spec_bytes);
        const size_t cap=stream ? 16u : 8u;
        if(fit>cap) fit=cap;
        if((int)fit>nblocks) fit=(size_t)nblocks;
        if(fit>=2) b_tile=(int)fit;
      }else{
        /* Regime A: keep b_tile data spectra plus the active template and intermediate
           comfortably inside half of L2 when the full template bank outgrows L2. */
        const size_t untiled=((size_t)nt+1u+(size_t)kt_step)*spec_bytes
                             + (stream ? 0u : (size_t)nt*out_per_blk);
        const size_t l2_half=l2/2;
        const size_t used=(size_t)(2*kt_step)*spec_bytes;
        const size_t per_blk=spec_bytes+(stream ? 0u : (size_t)kt_step*out_per_blk);
        if(untiled>l2 && l2_half>=used+2u*per_blk){
          size_t fit=(l2_half-used)/per_blk;
          if(fit>4) fit=4;
          if((int)fit>nblocks) fit=(size_t)nblocks;
          if(fit>=2) b_tile=(int)fit;
        }
      }
    }
    float *tdr=NULL,*tdi=NULL;
    const int cap_slots=(!use_fb && b_tile>1) ? ap_corr_tile_slots(p->fft,b_tile,&tdr,&tdi) : 0;
    const int step_g=use_fb ? W_fb : (cap_slots>=2 ? (cap_slots<b_tile ? cap_slots : b_tile) : 1);
    const float inv=1.0f/(float)n;
    if(!use_fb && p->real_series && alloc_pair(&p->sfwd,&p->sspec,2*n*sizeof(float)))
      return -1;
    for(int b0=0;b0<nblocks;){
      const int g=nblocks-b0<step_g ? nblocks-b0 : step_g;
      if(use_fb && forward_series_batch(p,fb,series,nseries,starts+b0,g)<0) return -1;
      size_t d_start[32],d_blo[32],d_end[32];
      int scnt=0;
      const int use_tile=(!use_fb && cap_slots>=g && g>1);
      for(int d=0;d<g;d++){
        const size_t start=starts[b0+d];
        const size_t blo=bounds?bounds[2*(b0+d)]:lo, bhi=bounds?bounds[2*(b0+d)+1]:hi;
        if(start>=nseries||blo>=nseries-start) continue;
        float *dr_s=use_tile ? (tdr+(size_t)scnt*n) : p->rows->dre;
        float *di_s=use_tile ? (tdi+(size_t)scnt*n) : p->rows->dim;
        if(!use_tile){
          if(p->rows->qdok) p->rows->qdok[0]=0;
          if(p->alt_dready) p->alt_dready[0]=0;
        }
        if(use_fb){
          ap_split_store_on(p->fft,p->bspec+(size_t)d*2*n,dr_s,di_s,n,0,p->n1,p->n2,p->w);
        }else if(p->real_series){
          size_t have=nseries-start; if(have>n) have=n;
          ap_fft_forward_scaled(p->half_fft,series+start,have,1,inv,p->sfwd);
          ap_real_split_on(p->fft,p->sfwd,p->rtw,n,p->sspec);
          ap_split_store_on(p->fft,p->sspec,dr_s,di_s,n,0,p->n1,p->n2,p->w);
        }else{
          size_t have=nseries-start; if(have>n) have=n;
          ap_fft_forward_scaled_gm(p->fft,series+2*start,2*have,1,inv,dr_s,di_s,p->rows->scratch);
        }
        if(!use_tile){
          const size_t end=bhi<nseries-start?bhi:nseries-start;
          for(int t=0;t<nt;){
            int kt=nt-t;
            if(kt>kt_step) kt=kt_step;
            if(ap_corr_prod_window_multi(p->fft,dr_s,di_s,
                                         p->tre+(size_t)(t0+t)*n,p->tim+(size_t)(t0+t)*n,
                                         n,kt,blo,end,
                                         out+2*((size_t)t*nseries+start+blo),
                                         2*nseries,p->rows->scratch,stream))
              return -1;
            t+=kt;
          }
        }else{
          d_start[scnt]=start;
          d_blo[scnt]=blo;
          d_end[scnt]=bhi<nseries-start?bhi:nseries-start;
          scnt++;
        }
      }
      if(use_tile && scnt>0){
        for(int t=0;t<nt;){
          int kt=nt-t;
          if(kt>kt_step) kt=kt_step;
          for(int s=0;s<scnt;s++){
            if(ap_corr_prod_window_multi(p->fft,tdr+(size_t)s*n,tdi+(size_t)s*n,
                                         p->tre+(size_t)(t0+t)*n,p->tim+(size_t)(t0+t)*n,
                                         n,kt,d_blo[s],d_end[s],
                                         out+2*((size_t)t*nseries+d_start[s]+d_blo[s]),
                                         2*nseries,p->rows->scratch,stream))
              return -1;
          }
          t+=kt;
        }
      }
      b0+=g;
    }
#if defined(__x86_64__) || defined(__i386__)
    if(stream) _mm_sfence();
#endif
    return 0;
  }
  /* Keep each large block's spectrum (Dr, Di) in L2 across t = 0..nt-1 rather than
     transforming p->nd blocks upfront and evicting earlier slots before correlation. */
  const int max_g=use_fb ? W_fb : ((!W && 2*n*sizeof(float)>=65536) ? 1 : p->nd);
  for(int b0=0;b0<nblocks;){
    const int g=nblocks-b0<max_g ? nblocks-b0 : max_g;
    if(use_fb){
      if(forward_series_batch(p,fb,series,nseries,starts+b0,g)<0) return -1;
    }else{
      if(series_spectra(p,series,nseries,starts+b0,g)) return -1;
    }
    for(int d=0;d<g;d++){
      const size_t start=starts[b0+d];
      const size_t blo=bounds?bounds[2*(b0+d)]:lo, bhi=bounds?bounds[2*(b0+d)+1]:hi;
      if(start>=nseries||blo>=nseries-start) continue;
      if(use_fb && ap_mf_set_data(p,0,p->bspec+(size_t)d*2*n)) return -1;
      const int slot=use_fb?0:d;
      const size_t end=bhi<nseries-start?bhi:nseries-start;
      const size_t bytes=2*(end-blo)*sizeof(float);
      const float *Dr=p->rows->dre+(size_t)slot*n, *Di=p->rows->dim+(size_t)slot*n;
      if(W){
        if(p->rows->ebr){
          for(size_t k=0;k<n;k++){
            const float a=Dr[k],b=Di[k];
            for(int l=0;l<W;l++){p->rows->ebr[k*W+l]=a;p->rows->ebi[k*W+l]=b;}
          }
          Dr=p->rows->ebr; Di=p->rows->ebi;
        }
        for(int tt=0;tt<nt;tt+=W){
          const int cnt=nt-tt<W?nt-tt:W;
          const int base=t0+tt;
          const float *Tr,*Ti;
          if(p->tre && base%W==0){
            Tr=p->tre+(size_t)(base/W)*n*W;
            Ti=p->tim+(size_t)(base/W)*n*W;
          }else{
            gather_template_batch(p->rows->tsr, p->rows->tsi, p, base, NULL, 0, cnt);
            Tr=p->rows->tsr; Ti=p->rows->tsi;
          }
          if(ap_corr_prod_batch(p->fft,Dr,Di,Tr,Ti,cnt,p->rows->corrbuf)) return -1;
          for(int t=0;t<cnt;t++)
            out_copy(out+2*((size_t)(tt+t)*nseries+start+blo),
                     p->rows->corrbuf+2*((size_t)t*n+blo),bytes,stream);
        }
      }else{
        for(int t=0;t<nt;t++){
          const float *tr=p->tre+(size_t)(t0+t)*n;
          const float *ti=p->tim+(size_t)(t0+t)*n;
          float *tdst=out+2*((size_t)t*nseries+start+blo);
          if(p->gmajor){
            if(ap_corr_prod_window(p->fft,Dr,Di,tr,ti,blo,end,tdst,p->rows->scratch,stream)) return -1;
          }else{
            mulspec(Dr,Di,tr,ti,p->rows->pr,p->rows->pi,n);
            if(ap_corr_split(p->fft,p->rows->pr,p->rows->pi,p->rows->scratch)) return -1;
            out_copy(tdst,p->rows->scratch+2*blo,bytes,stream);
          }
        }
      }
    }
    b0+=g;
  }
#if defined(__x86_64__) || defined(__i386__)
  if(stream) _mm_sfence();
#endif
  return 0;
}

/* The same correlation of a REAL series of nseries samples (float32): each block transformed
   at half size and split into its full spectrum -- the middle stage of a real-real-complex
   hierarchy, filtering the real top output. out is complex, as above. */
int ap_mf_correlate_series_continuous_real(ap_mf_plan *p,const float *series,
                                           size_t nseries,const size_t *starts,
                                           int nblocks,size_t lo,size_t hi,
                                           int t0,int nt,float *out,const size_t *bounds){
  if(!p||p->n<4) return -1;
  if(mf_real_setup(p)) return -1;
  p->real_series=1;
  const int r=ap_mf_correlate_series_continuous(p,series,nseries,starts,nblocks,lo,hi,t0,nt,out,
                                                bounds);
  p->real_series=0;
  return r;
}

/* Filter a time series over a caller-supplied block layout.
 *
 * The flat twin of ap_hmf_run_series, and it exists for the same reason: one
 * call per segment rather than one per block removes the per-block round trip
 * -- no separately planned forward transform, no spectrum handed back and
 * forth. Until now only the hierarchical filter could express this, which made
 * the wide interface unavailable to exactly the callers most likely to want
 * it: flat needs no reference spectrum and no (n, snr, fd) tables, so it is
 * what a non-gravitational-wave domain reaches for.
 *
 * Blocks sharing a window are filtered together, up to the plan's own nd.
 * That is the grouping knob and there is no other: a flat plan's ndata is
 * already how many segments it can hold, so inventing a second control would
 * let the two disagree.
 */
int ap_mf_run_series(ap_mf_plan *p,
                     const float *series,size_t nseries,
                     const size_t *start,const size_t *win_start,
                     const size_t *win_end,const unsigned *bin_phase,int nblocks,
                     int t0,int nt,size_t binsize,float threshold,
                     ap_peak *peaks,int *counts){
  if(!p||nblocks<1||nt<1||!binsize) return 0;
  if(!series||!start||!win_start||!win_end) return -1;
  if(!ap_range_ok(t0,nt,p->nt)) return -1;
  const size_t n=p->n;
  if(alloc_pair(&p->sfwd,&p->sspec,2*n*sizeof(float))) return -1;
  const size_t nb0=ap_mf_nbins_phased(p,binsize,win_start[0],win_end[0],
                                      bin_phase?bin_phase[0]:0u);
  int total=0;
  for(int b0=0;b0<nblocks;){
    int g=1;
    while(g<p->nd && b0+g<nblocks
          && win_start[b0+g]==win_start[b0] && win_end[b0+g]==win_end[b0]) g++;
    if(series_spectra(p,series,nseries,start+b0,g)) return -1;
    /* peaks is addressed at a single stride, so every window must produce the
       same bin count. A shorter one at a segment's edge does not: it writes
       where the next block's row begins and runs off the end of the caller's
       buffer -- heap corruption from ordinary overlap-save input, since edge
       blocks are exactly the ragged ones this call exists to accept.
       Refusing is the honest answer; the shape the API returns has one nbins
       in it and cannot express two. */
    for(int j=0;j<g;j++)
      if(ap_mf_nbins_phased(p,binsize,win_start[b0+j],win_end[b0+j],
                            bin_phase?bin_phase[b0+j]:0u)!=nb0) return -1;
    p->bph = bin_phase ? bin_phase+b0 : NULL;    /* rows 0..g-1 are blocks b0..b0+g-1 */
    int r=ap_mf_run(p,0,g,t0,nt,binsize,threshold,
                    peaks+(size_t)b0*nt*nb0,counts?counts+(size_t)b0*nt:NULL,
                    win_start[b0],win_end[b0]);
    p->bph = NULL;
    if(r<0) return -1;
    total+=r;
    b0+=g;
  }
  return total;
}

/* The half-size transforms contain even and odd full-rate lags in separate
   data rows. Even bin widths have regular half-size bins. Odd widths alternate
   their parity boundaries, so retain individual reduced lags and place each
   on the caller's full-rate grid. Bound their staging to one template tile. */
int ap_mf_run_dif(ap_mf_plan *p,int d0,int t0,int nt,size_t binsize,float threshold,
                  ap_peak *peaks,int *counts,size_t start,size_t end,unsigned ph){
  if(!p || !binsize || nt<1 || d0<0 || d0>p->nd-2 || t0<0 || t0>p->nt-nt) return -1;
  if(end>2*p->n) end=2*p->n;
  if(start>=end) return 0;
  const size_t org=start-ph;            /* bins numbered from here (ap_bin_count) */
  const size_t nb=ap_bin_count(binsize,start,end,ph);
  /* Odd widths, and bins not numbered from start, keep each reduced lag and place it on
     the full-rate grid; the regular reduced bins below align only from start. */
  const int samples=((binsize&1) || ph) && nb>1;
  const size_t reduced_bs=samples ? 1 : (nb==1 ? p->n : binsize/2);
  const size_t lo[2]={(start+1)/2,start/2};
  const size_t hi[2]={(end+1)/2,end/2};
  const size_t nr[2]={ap_mf_nbins(p,reduced_bs,lo[0],hi[0]),
                      ap_mf_nbins(p,reduced_bs,lo[1],hi[1])};
  const int tile=samples && nt>p->tile ? p->tile : nt;
  const size_t need=samples ? (size_t)tile*(nr[0]>nr[1]?nr[0]:nr[1])
                            : (size_t)nt*(nr[0]+nr[1]);
  if(need>p->dif_pkcap){
    ap_peak *next=malloc(need*sizeof(ap_peak));
    if(!next) return -1;
    ap_free(p->dif_pkbuf); p->dif_pkbuf=next; p->dif_pkcap=need;
  }
  if(!samples){
    /* Regular reduced bins already align with output bins. Merge directly,
       without clearing/scattering/rescanning the output or dividing per peak. */
    const size_t odd_offset=(size_t)nt*nr[0];
    if(lo[0]==lo[1] && hi[0]==hi[1]){
      /* Preserve template-batch reuse across both parity rows. */
      if(ap_mf_run(p,d0,2,t0,nt,reduced_bs,threshold,p->dif_pkbuf,NULL,lo[0],hi[0])<0)
        return -1;
    }else{
      for(int parity=0;parity<2;parity++){
        if(nr[parity] && ap_mf_run(p,d0+parity,1,t0,nt,reduced_bs,threshold,
                                   p->dif_pkbuf+(parity?odd_offset:0),NULL,
                                   lo[parity],hi[parity])<0) return -1;
      }
    }
    int total=0;
    const ap_peak empty={-1,0.f,0.f,0.f};
    for(int t=0;t<nt;t++){
      int count=0;
      for(size_t b=0;b<nb;b++){
        ap_peak even=b<nr[0]?p->dif_pkbuf[(size_t)t*nr[0]+b]:empty;
        ap_peak odd=b<nr[1]?p->dif_pkbuf[odd_offset+(size_t)t*nr[1]+b]:empty;
        if(even.index>=0) even.index*=2;
        if(odd.index>=0) odd.index=2*odd.index+1;
        ap_peak best=even;
        if(odd.index>=0 && (even.index<0 || odd.magnitude>even.magnitude
             || (odd.magnitude==even.magnitude && odd.index<even.index))) best=odd;
        peaks[(size_t)t*nb+b]=best;
        count+=best.index>=0;
      }
      if(counts) counts[t]=count;
      total+=count;
    }
    return total;
  }
  for(size_t j=0;j<(size_t)nt*nb;j++) peaks[j]=(ap_peak){-1,0.f,0.f,0.f};
  for(int parity=0;parity<2;parity++){
    if(!nr[parity]) continue;
    for(int tt=0;tt<nt;tt+=tile){
      const int count=nt-tt<tile?nt-tt:tile;
      if(ap_mf_run(p,d0+parity,1,t0+tt,count,reduced_bs,threshold,
                   p->dif_pkbuf,NULL,lo[parity],hi[parity])<0) return -1;
      for(int t=0;t<count;t++) for(size_t b=0;b<nr[parity];b++){
        ap_peak pk=p->dif_pkbuf[(size_t)t*nr[parity]+b];
        if(pk.index<0) continue;
        pk.index=2*pk.index+parity;
        const size_t bin=((size_t)pk.index-org)/binsize;
        ap_peak *dst=peaks+(size_t)(tt+t)*nb+bin;
        if(dst->index<0 || pk.magnitude>dst->magnitude
           || (pk.magnitude==dst->magnitude && pk.index<dst->index)) *dst=pk;
      }
    }
  }
  int total=0;
  for(int t=0;t<nt;t++){
    int count=0;
    for(size_t b=0;b<nb;b++) count+=peaks[(size_t)t*nb+b].index>=0;
    if(counts) counts[t]=count;
    total+=count;
  }
  return total;
}

int ap_mf_run_series_dif(ap_mf_plan *p,
                         const float *series, size_t nseries,
                         const size_t *start, const size_t *win_start,
                         const size_t *win_end, const unsigned *bin_phase, int nblocks,
                         int t0, int nt, size_t binsize, float threshold,
                         int decimated,
                         ap_peak *peaks, int *counts){
  if(!p || nblocks < 1 || nt < 1 || !binsize) return 0;
  if(!series || !start || !win_start || !win_end || !peaks) return -1;
  if(!ap_range_ok(t0,nt,p->nt)) return -1;
  if(p->nd < 2) return -1;

  const size_t n = p->n;

  if(!p->sspec_tw){
    p->sspec_tw = ap_alloc64(2 * n * sizeof(float));
    p->twiddles = ap_alloc64(2 * n * sizeof(float));
    if(!p->sspec_tw || !p->twiddles) return -1;
    const size_t N_tw = 2 * n;
    for(size_t k = 0; k < n; k++){
      double angle = 2.0 * M_PI * (double)k / (double)N_tw;
      p->twiddles[2 * k]     = (float)cos(angle);
      p->twiddles[2 * k + 1] = (float)sin(angle);
    }
  }

  const size_t input_n=decimated?n:2*n;
  const size_t first_end=win_end[0]<input_n?win_end[0]:input_n;
  if(win_start[0]>=first_end) return -1;
  const size_t nb0=ap_bin_count(binsize,win_start[0],first_end,bin_phase?bin_phase[0]:0u);
  if(decimated){
    if(!(p->fft_fwd_n && p->sfwd_n && p->sspec_n)){   /* all three, or none */
      ap_destroy(p->fft_fwd_n); p->fft_fwd_n = ap_create_like(p->fft,n);
      if(!p->fft_fwd_n || alloc_pair(&p->sfwd_n,&p->sspec_n,2 * n * sizeof(float))){
        ap_destroy(p->fft_fwd_n); p->fft_fwd_n = NULL; return -1;
      }
    }
  } else {
    if(!(p->fft_fwd && p->sfwd_2n && p->sspec_2n)){   /* all three, or none */
      ap_destroy(p->fft_fwd); p->fft_fwd = ap_create_like(p->fft,input_n);
      if(!p->fft_fwd || alloc_pair(&p->sfwd_2n,&p->sspec_2n,2 * input_n * sizeof(float))){
        ap_destroy(p->fft_fwd); p->fft_fwd = NULL; return -1;
      }
    }
  }

  int total = 0;

  for(int b = 0; b < nblocks; b++){
    const size_t s0 = start[b];
    const size_t ws = win_start[b];
    const size_t we = win_end[b]<input_n?win_end[b]:input_n;
    if(ws>=we) return -1;
    const unsigned ph=bin_phase?bin_phase[b]:0u;
    const size_t nb=ap_bin_count(binsize,ws,we,ph);
    if(nb!=nb0) return -1;
    const float * restrict d0_ptr;

    if(decimated){
      size_t have = s0 < nseries ? nseries - s0 : 0;
      if(have > n) have = n;
      const float inv = 1.0f / (float)n;
      ap_fft_forward_scaled(p->fft_fwd_n, have ? series + 2 * s0 : series, 2 * have, 1, inv,
                            p->sspec_n);
      d0_ptr = p->sspec_n;
    } else {
      const size_t N = 2 * n;
      size_t have = s0 < nseries ? nseries - s0 : 0;
      if(have > N) have = N;
      const float inv = 1.0f / (float)N;
      ap_fft_forward_scaled(p->fft_fwd, have ? series + 2 * s0 : series, 2 * have, 1, inv,
                            p->sspec_2n);
      d0_ptr = p->sspec_2n;
    }

    const float * restrict tw = p->twiddles;
    float * restrict d1_ptr = p->sspec_tw;
    for(size_t k = 0; k < n; k++){
      float dr = d0_ptr[2 * k];
      float di = d0_ptr[2 * k + 1];
      float wr = tw[2 * k];
      float wi = tw[2 * k + 1];
      d1_ptr[2 * k]     = dr * wr - di * wi;
      d1_ptr[2 * k + 1] = dr * wi + di * wr;
    }

    if(ap_mf_set_data(p, 0, d0_ptr)) return -1;
    if(ap_mf_set_data(p, 1, d1_ptr)) return -1;

    const size_t full_ws = decimated ? 2 * ws : ws;
    const size_t full_we = decimated ? 2 * we : we;
    /* In decimated mode binsize is measured in input samples; indices still
       describe the reconstructed full-rate output. */
    const size_t full_bs = decimated ? (binsize>=n?2*n:2*binsize) : binsize;
    int r=ap_mf_run_dif(p,0,t0,nt,full_bs,threshold,
                        peaks+(size_t)b*nt*nb,counts?counts+(size_t)b*nt:NULL,
                        full_ws,full_we,decimated?2*ph:ph);
    if(r<0) return -1;
    total+=r;
  }
  return total;
}

static void mf_ensure_tm(ap_mf_plan *p){
  if(!p->pb || p->tmre) return;
  const size_t n = p->n, sz = (size_t)p->ntpad * n * sizeof(float);
  float *mre = ap_alloc64(sz), *mim = ap_alloc64(sz);
  if(!mre || !mim){ ap_free(mre); ap_free(mim); return; }
  memset(mre, 0, sz);
  memset(mim, 0, sz);
  const int W = p->pb;
  for(int t = 0; t < p->nt; t++){
    const size_t base = (size_t)(t / W) * n * W + (size_t)(t % W);
    const float *re = p->tre + base, *im = p->tim + base;
    float *dr = mre + (size_t)t * n, *di = mim + (size_t)t * n;
    for(size_t k = 0; k < n; k++){ dr[k] = re[k * W]; di[k] = im[k * W]; }
  }
  p->tmre = mre;
  p->tmim = mim;
}

static int run_pairs_pooled_pb(ap_mf_plan *p, int d0,
                               const int *dsel, const int *tsel, int npairs,
                               int t0, size_t binsize, float threshold,
                               ap_peak *peaks, int *counts, size_t start, size_t end,
                               int nt){
  mf_ensure_tm(p);
  const size_t n = p->n, nb = ap_bin_count(binsize, start, end, row_phase(p, d0 + dsel[0]));
  const int W = p->pb;
  unsigned lph[AP_MAX_LANES];
  if(p->rows->pkcap < (size_t)W * nb){
    ap_free(p->rows->pkbuf);
    p->rows->pkbuf = ap_alloc64((size_t)W * nb * sizeof(ap_peak));
    if(!p->rows->pkbuf){ p->rows->pkcap = 0; return -1; }
    p->rows->pkcap = (size_t)W * nb;
  }
  int total = 0;
  for(int tt = 0; tt < npairs; tt += W){
    const int cnt = (npairs - tt < W) ? npairs - tt : W;
    int same_data = !p->rows->ebr;
    const int base = t0 + tsel[tt];
    int packed_templates = (p->tre != NULL) && base % W == 0;
    for(int l = 1; l < cnt; l++){
      same_data &= dsel[tt+l] == dsel[tt];
      packed_templates &= tsel[tt+l] == tsel[tt]+l;
    }
    /* Survivors retain their data-major order. A batch from one block with packed
       templates reads both inputs directly; scattered pairs fuse gather + multiply. */
    if(same_data && (packed_templates || n <= 64 || !p->tmre)){
      const float *Tr, *Ti;
      if(packed_templates){
        Tr = p->tre + (size_t)(base/W)*n*W;
        Ti = p->tim + (size_t)(base/W)*n*W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, tsel, tt, cnt);
        Tr = p->rows->tsr; Ti = p->rows->tsi;
      }
      const size_t off = (size_t)(d0+dsel[tt])*n;
      if(ap_binmax_prod_batch_peaks(p->fft, p->rows->dre+off, p->rows->dim+off, Tr, Ti, cnt,
                                    binsize, threshold, p->rows->pkbuf, AP_BACKWARD, start, end,
                                    lane_phases(p, d0+dsel[tt], lph))<0)
        return -1;
    } else if(p->tmre && (!packed_templates || n >= 128)){
      const float *drp[AP_MAX_LANES], *dip[AP_MAX_LANES];
      const float *trp[AP_MAX_LANES], *tip[AP_MAX_LANES];
      for(int l = 0; l < cnt; l++){
        const size_t doff = (size_t)(d0 + dsel[tt + l]) * n;
        const size_t toff = (size_t)(t0 + tsel[tt + l]) * n;
        drp[l] = p->rows->dre + doff; dip[l] = p->rows->dim + doff;
        trp[l] = p->tmre + toff; tip[l] = p->tmim + toff;
      }
      const unsigned *ph = NULL;          /* lanes are pairs: each its own row's phase */
      if(p->bph){
        for(int l = 0; l < AP_MAX_LANES; l++) lph[l] = l < cnt ? p->bph[d0+dsel[tt+l]] : 0u;
        ph = lph;
      }
      if(ap_binmax_prod_gather_lanes_peaks(p->fft, drp, dip, trp, tip, cnt,
                                           binsize, threshold, p->rows->pkbuf, AP_BACKWARD, start, end,
                                           ph)<0)
        return -1;
    } else {
      const float *Tr, *Ti;
      if(packed_templates){
        Tr = p->tre + (size_t)(base/W)*n*W;
        Ti = p->tim + (size_t)(base/W)*n*W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, tsel, tt, cnt);
        Tr = p->rows->tsr; Ti = p->rows->tsi;
      }
      gather_data_batch(p->rows->dsr, p->rows->dsi, p, d0, dsel, tt, cnt);
      const unsigned *ph = NULL;          /* lanes are pairs: each its own row's phase */
      if(p->bph){
        for(int l = 0; l < AP_MAX_LANES; l++) lph[l] = l < cnt ? p->bph[d0+dsel[tt+l]] : 0u;
        ph = lph;
      }
      if(ap_binmax_prod_batch_lanes_peaks(p->fft, p->rows->dsr, p->rows->dsi, Tr, Ti, cnt,
                                          binsize, threshold, p->rows->pkbuf, AP_BACKWARD, start, end,
                                          ph)<0)
        return -1;
    }
    for(int l = 0; l < cnt; l++){
      const int d = dsel[tt + l];
      const int t = tsel[tt + l];
      const size_t row = (size_t)d * nt + t;
      int c = 0;
      for(size_t j = 0; j < nb; j++){
        const ap_peak pk = p->rows->pkbuf[(size_t)l * nb + j];
        peaks[row * nb + j] = pk;
        if(pk.index >= 0) c++;
      }
      if(counts) counts[row] = c;
      total += c;
    }
  }
  return total;
}

int ap_mf_run_pairs_pooled(ap_mf_plan *p, int d0,
                           const int *dsel, const int *tsel, int npairs,
                           int t0, size_t binsize, float threshold,
                           ap_peak *peaks, int *counts, size_t start, size_t end,
                           int nt){
  if(!p || npairs < 1 || !binsize) return 0;
  if(d0 < 0 || d0 >= p->nd || !ap_range_ok(t0,nt,p->nt) || !(p->tre||p->tmre)) return -1;
  for(int j = 0; j < npairs; j++){
    if(dsel[j] < 0 || d0 + dsel[j] >= p->nd) return -1;
    if(tsel[j] < 0 || tsel[j] >= nt) return -1;
  }
  if(end > p->n) end = p->n;
  if(start >= end) return 0;
  if(p->pb && p->rows->dsr && p->rows->tsr){
    return run_pairs_pooled_pb(p, d0, dsel, tsel, npairs, t0, binsize, threshold,
                               peaks, counts, start, end, nt);
  }
  const size_t nb = ap_bin_count(binsize, start, end, row_phase(p, d0 + dsel[0]));
  int total = 0;
  for(int i = 0; i < npairs; i++){
    int d = dsel[i];
    int t = tsel[i];
    const size_t row = (size_t)d * nt + t;
    int r = ap_mf_run(p, d0 + d, 1, t0 + t, 1, binsize, threshold,
                      peaks + row * nb, counts ? counts + row : NULL,
                      start, end);
    if(r < 0) return -1;
    total += r;
  }
  return total;
}

int ap_mf_run_pairs_packed(ap_mf_plan *p, int d0,
                           const int *dsel, const int *tsel, int npairs,
                           int t0, size_t binsize, float threshold,
                           ap_peak *peaks, size_t start, size_t end){
  if(!p || npairs < 1 || !binsize) return 0;
  if(d0 < 0 || d0 >= p->nd || !(p->tre||p->tmre)) return -1;
  for(int j = 0; j < npairs; j++){
    if(dsel[j] < 0 || d0 + dsel[j] >= p->nd) return -1;
    if(tsel[j] < 0 || t0 + tsel[j] < 0 || t0 + tsel[j] >= p->nt) return -1;
  }
  if(end > p->n) end = p->n;
  if(start >= end) return 0;
  const size_t n = p->n, nb = ap_bin_count(binsize, start, end, 0u);
  if(!(p->pb && p->rows->dsr && p->rows->tsr)){
    const unsigned *saved = p->bph;
    p->bph = NULL;
    for(int j = 0; j < npairs; j++){
      if(ap_mf_run(p, d0 + dsel[j], 1, t0 + tsel[j], 1, binsize, threshold,
                   peaks + (size_t)j * nb, NULL, start, end) < 0){
        p->bph = saved;
        return -1;
      }
    }
    p->bph = saved;
    return 1;
  }
  const int W = p->pb;
  mf_ensure_tm(p);
  if(p->rows->pkcap < (size_t)W * nb){
    ap_free(p->rows->pkbuf);
    p->rows->pkbuf = ap_alloc64((size_t)W * nb * sizeof(ap_peak));
    if(!p->rows->pkbuf){ p->rows->pkcap = 0; return -1; }
    p->rows->pkcap = (size_t)W * nb;
  }
  for(int tt = 0; tt < npairs; tt += W){
    const int cnt = (npairs - tt < W) ? npairs - tt : W;
    int same_data = !p->rows->ebr;
    const int base = t0 + tsel[tt];
    int packed_templates = (p->tre != NULL) && base % W == 0;
    for(int l = 1; l < cnt; l++){
      same_data &= dsel[tt + l] == dsel[tt];
      packed_templates &= tsel[tt + l] == tsel[tt] + l;
    }
    if(same_data && (packed_templates || n <= 64 || !p->tmre)){
      const float *Tr, *Ti;
      if(packed_templates){
        Tr = p->tre + (size_t)(base / W) * n * W;
        Ti = p->tim + (size_t)(base / W) * n * W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, tsel, tt, cnt);
        Tr = p->rows->tsr; Ti = p->rows->tsi;
      }
      const size_t off = (size_t)(d0 + dsel[tt]) * n;
      if(ap_binmax_prod_batch_peaks(p->fft, p->rows->dre + off, p->rows->dim + off, Tr, Ti, cnt,
                                    binsize, threshold, p->rows->pkbuf, AP_BACKWARD, start, end,
                                    NULL) < 0)
        return -1;
    } else if(p->tmre && (!packed_templates || n >= 128)){
      const float *drp[AP_MAX_LANES], *dip[AP_MAX_LANES];
      const float *trp[AP_MAX_LANES], *tip[AP_MAX_LANES];
      for(int l = 0; l < cnt; l++){
        const size_t doff = (size_t)(d0 + dsel[tt + l]) * n;
        const size_t toff = (size_t)(t0 + tsel[tt + l]) * n;
        drp[l] = p->rows->dre + doff; dip[l] = p->rows->dim + doff;
        trp[l] = p->tmre + toff; tip[l] = p->tmim + toff;
      }
      if(ap_binmax_prod_gather_lanes_peaks(p->fft, drp, dip, trp, tip, cnt,
                                           binsize, threshold, p->rows->pkbuf, AP_BACKWARD, start, end,
                                           NULL) < 0)
        return -1;
    } else {
      const float *Tr, *Ti;
      if(packed_templates){
        Tr = p->tre + (size_t)(base / W) * n * W;
        Ti = p->tim + (size_t)(base / W) * n * W;
      } else {
        gather_template_batch(p->rows->tsr, p->rows->tsi, p, t0, tsel, tt, cnt);
        Tr = p->rows->tsr; Ti = p->rows->tsi;
      }
      gather_data_batch(p->rows->dsr, p->rows->dsi, p, d0, dsel, tt, cnt);
      if(ap_binmax_prod_batch_lanes_peaks(p->fft, p->rows->dsr, p->rows->dsi, Tr, Ti, cnt,
                                          binsize, threshold, p->rows->pkbuf, AP_BACKWARD, start, end,
                                          NULL) < 0)
        return -1;
    }
    memcpy(peaks + (size_t)tt * nb, p->rows->pkbuf, (size_t)cnt * nb * sizeof(ap_peak));
  }
  return 1;
}

/* ---- Q15 coarse screen ---------------------------------------------------
 *
 * The coarse tier's question is only "can this pair's maximum reach the
 * threshold".  The screen answers it for 2*AP_W pairs per call in int16 fixed
 * point (q15-inl.h) and says "maybe" whenever the int16 maximum, plus the
 * transform's error margin, reaches the threshold.  The caller then runs the
 * float tier on exactly those pairs, so its decisions -- and every peak -- are
 * the float tier's own; the screen only removes pairs the float tier would
 * have rejected anyway.  See docs/cpu-q15-gate.md for the error model and the
 * measurement behind ap_q15_margin.
 *
 * Inputs are quantised per template (once) and per data slot (on first use
 * after set_data), from the plan's own float copies. */
static size_t q15_nat(const ap_mf_plan *p,size_t k){
  if(!p->gmajor) return k;
  const size_t a=k%(size_t)p->n1, b=k/(size_t)p->n1;
  return (a/(size_t)p->w)*(size_t)p->n2*(size_t)p->w+b*(size_t)p->w+a%(size_t)p->w;
}

int ap_mf_q15_lanes(const ap_mf_plan *p){
  if(!p) return 0;
  int M1,M2;
  if(ap_q15_factor(p->n,&M1,&M2)) return 0;
  return ap_q15_lanes(p->fft);
}

static void q15_template(ap_mf_plan *p,int t);
static int q15_prepare_common(ap_mf_plan *p){
  if(p->qw) return 0;
  const int qw=ap_mf_q15_lanes(p);
  if(qw<=0) return -1;
  const size_t n=p->n;
  p->qts=calloc((size_t)p->nt,sizeof(float));
  if(!p->qts) return -1;
  p->qw=qw;
  p->qtail=ap_q15_has_tile(p->fft);
  {
    const size_t l1d=ap_l1d_bytes();
    p->qfull=p->qtail && qw>=32 && n>=512 && (!l1d || ap_q15_batch_bytes(n,qw)>2*l1d);
  }
  return 0;
}

/* The data side of the Q15 kernels in plan p's rows, where it has them now (a borrower outside
   a call has none): the scales and scratch, and the interleaved or the padded copies. */
static int q15_prepare_rows(const ap_mf_plan *p,int gather){
  mf_rows *r=p->rows;
  if(!r) return 0;
  const size_t n=p->n;
  if(!r->qds) r->qds=calloc((size_t)p->nd,sizeof(float));
  if(!r->qscr) r->qscr=ap_alloc64((size_t)ap_q15_block_tile(n,p->qw)*ap_q15_scratch_bytes(n,p->qw));
  if(!r->qds||!r->qscr) return -1;
  if(gather){
    if(!r->qdm) r->qdm=ap_alloc64((size_t)p->nd*(2*n+32)*sizeof(int16_t));
    if(!r->qdmok) r->qdmok=calloc((size_t)p->nd,1);
    return r->qdm && r->qdmok ? 0 : -1;
  }
  if(!r->qd) r->qd=ap_alloc64((size_t)p->nd*n*3*sizeof(int16_t));
  if(!r->qdok) r->qdok=calloc((size_t)p->nd,1);
  return r->qd && r->qdok ? 0 : -1;
}

static int q15_prepare(ap_mf_plan *p){
  if(q15_prepare_common(p) || q15_prepare_rows(p,0)) return -1;
  if(p->qtr) return 0;
  const size_t n=p->n, qw=(size_t)p->qw, ng=((size_t)p->nt+qw-1)/qw;
  p->qtr=ap_alloc64(ng*n*qw*sizeof(int16_t));
  p->qti=ap_alloc64(ng*n*qw*sizeof(int16_t));
  p->qtok=calloc((size_t)p->nt,1);
  if(!p->qtr||!p->qti||!p->qtok){
    ap_free(p->qtr);ap_free(p->qti);ap_free(p->qtok);
    p->qtr=p->qti=NULL;p->qtok=NULL;
    return -1;
  }
  /* padding lanes of the last group stay zero */
  memset(p->qtr,0,ng*n*qw*sizeof(int16_t));
  memset(p->qti,0,ng*n*qw*sizeof(int16_t));
  return 0;
}

static int q15_prepare_gather(ap_mf_plan *p){
  if(q15_prepare_common(p) || q15_prepare_rows(p,1)) return -1;
  if(p->qtm) return 0;
  /* +32 int16 (64 B) row padding makes every row stride an odd multiple of 64 B,
     preventing 4 KB L1D/L2 set-conflict aliasing across gathered rows at n = 1024. */
  p->qtm=ap_alloc64((size_t)p->nt*(2*p->n+32)*sizeof(int16_t));
  p->qtmok=calloc((size_t)p->nt,1);
  if(!p->qtm||!p->qtmok){
    ap_free(p->qtm);ap_free(p->qtmok);
    p->qtm=NULL;p->qtmok=NULL;
    return -1;
  }
  return 0;
}

int ap_mf_keep_q15_only(ap_mf_plan *p){
  if(!p || !p->tre || p->guests || q15_prepare(p)) return -1;
  for(int t=0;t<p->nt;t++) if(!p->qtok[t]) q15_template(p,t);
  ap_free(p->tre); ap_free(p->tim); ap_free(p->tmre); ap_free(p->tmim);
  p->tre=p->tim=p->tmre=p->tmim=NULL;
  return 0;
}

/* The rows made for the plans this thread ran last, by plan: banks of one block run in turns
   (paired lanes, detectors), each on many slabs of blocks, and each makes its rows once. */
enum { MADE_PLANS = 12 };
typedef struct {
  struct { ap_mf_q15_made m; size_t cap; uint64_t user, used; } plan[MADE_PLANS];
  uint64_t clock;
} made_store;
static void made_store_release(made_store *s){
  for(int i=0;i<MADE_PLANS;i++){
    ap_free(s->plan[i].m.rows); ap_free(s->plan[i].m.scale); ap_free(s->plan[i].m.made);
  }
  memset(s,0,sizeof(*s));
}
AP_THREAD_STORE(made_store, made_store, made_store_release)

ap_mf_q15_made *ap_mf_q15_made_rows(ap_mf_plan *p){
  made_store *s=made_store_get();
  if(!s) return NULL;
  int k=0;
  for(int i=0;i<MADE_PLANS;i++){
    if(s->plan[i].user==p->serial){ k=i; break; }
    if(s->plan[i].used<s->plan[k].used) k=i;
  }
  ap_mf_q15_made *m=&s->plan[k].m;
  s->plan[k].used=++s->clock;
  if(s->plan[k].user==p->serial) return m;
  const size_t want=(size_t)p->nt*(2*p->n+32);
  s->plan[k].user=0;
  if(s->plan[k].cap<want || m->nt<p->nt){
    ap_free(m->rows); ap_free(m->scale); ap_free(m->made);
    m->rows=ap_alloc64(want*sizeof(int16_t));
    m->scale=ap_alloc64((size_t)p->nt*sizeof(float));
    m->made=ap_alloc64((size_t)p->nt);
    s->plan[k].cap=want; m->nt=p->nt;
    if(!m->rows || !m->scale || !m->made){
      ap_free(m->rows); ap_free(m->scale); ap_free(m->made);
      memset(&s->plan[k],0,sizeof(s->plan[k]));
      return NULL;
    }
  }
  memset(m->made,0,(size_t)p->nt);
  s->plan[k].user=p->serial;
  return m;
}

void ap_mf_trim_rows(void){
  rows_store *s=rows_store_peek();
  if(s) rows_store_release(s);
  made_store *m=made_store_peek();
  if(m) made_store_release(m);
}

/* A new name: rows that hold what was made under the old one are another plan's. */
void ap_mf_forget_made(ap_mf_plan *p){
  if(p && p->borrows) p->serial=__atomic_add_fetch(&last_serial,1,__ATOMIC_RELAXED);
}

ap_mf_q15_band *ap_mf_q15_band_rows(ap_mf_plan *p,int lanes){
  mf_rows *r=p->rows;
  if(!r) return NULL;
  const size_t bytes=(size_t)p->nd*(2*p->n+32)*sizeof(int16_t);
  if(!r->band.rows){ r->band.rows=ap_alloc64(bytes); if(r->band.rows) memset(r->band.rows,0,bytes); }
  if(!r->band.scale) r->band.scale=calloc((size_t)p->nd,sizeof(float));
  if(!r->band.scratch) r->band.scratch=ap_alloc64(ap_q15_scratch_bytes(p->n,lanes));
  return r->band.rows && r->band.scale && r->band.scratch ? &r->band : NULL;
}

/* Allocate now what this plan's runs of the given kinds (AP_MF_RESERVE_*) allocate on first
   use, by the functions those runs call: their copies are filled as the runs fill them (a
   template or data row on first use after it is set), so the results are unchanged and a run
   then allocates only buffers sized by its call (its peak table, the block pointers of a
   series call, the transforms' bin and tile buffers). A kind the plan cannot run (no Q15
   lanes at its size, no pair-batched layout, no half-length transform) allocates nothing,
   as its run would not; so does one whose templates are dropped (ap_mf_drop_templates),
   whose runs fail.
   0, or -1 when an allocation fails. */
int ap_mf_reserve(ap_mf_plan *p,unsigned kinds){
  if(!p) return -1;
  if((kinds & AP_MF_RESERVE_PAIRS) && p->tre){
    mf_ensure_tm(p);
    if(p->pb && !p->tmre) return -1;
  }
  if(kinds & (AP_MF_RESERVE_SERIES|AP_MF_RESERVE_SERIES_REAL)){
    const int real=(kinds & AP_MF_RESERVE_SERIES_REAL)!=0;
    if(real && p->n>=4 && ap_supported(p->n/2) && mf_real_setup(p)) return -1;
    if(p->pb && p->rows && !p->rows->corrbuf){
      p->rows->corrbuf=ap_alloc64(2*(size_t)p->pb*p->n*sizeof(float));
      if(!p->rows->corrbuf) return -1;
    }
    ensure_fwd_batch(p,real);           /* NULL where the size has none, as on a run */
  }
  if((kinds & (AP_MF_RESERVE_Q15|AP_MF_RESERVE_Q15_PAIRS)) && ap_mf_q15_lanes(p)>0){
    if((kinds & AP_MF_RESERVE_Q15) && p->tre && q15_prepare(p)) return -1;
    if((kinds & AP_MF_RESERVE_Q15_PAIRS) && (p->tre||p->tmre) && q15_prepare_gather(p))
      return -1;
  }
  return 0;
}

static inline int16_t q15_q(float v,double s){
  double r=nearbyint((double)v*s);
  if(r>32767.0) r=32767.0;
  if(r<-32767.0) r=-32767.0;
  return (int16_t)r;
}

/* Templates are stored conjugated already; quantise as stored. |t_q|_2 is
   AP_Q15_TNORM unless that would put a component past int16. */
static void q15_template(ap_mf_plan *p,int t){
  const size_t n=p->n; const int qw=p->qw, pb=p->pb;
  const float *re,*im; int nat=0, step=1;
  if(pb && p->tmre){ re=p->tmre+(size_t)t*n; im=p->tmim+(size_t)t*n; }
  else if(pb){
    const size_t base=(size_t)(t/pb)*n*pb+(size_t)(t%pb);
    re=p->tre+base; im=p->tim+base; step=pb;
  } else { re=p->tre+(size_t)t*n; im=p->tim+(size_t)t*n; nat=1; }
  double ss=0, amax=0;
  for(size_t k=0;k<n;k++){
    const size_t j=nat?q15_nat(p,k):k*(size_t)step;
    const double r=re[j], i=im[j];
    ss+=r*r+i*i;
    if(fabs(r)>amax) amax=fabs(r);
    if(fabs(i)>amax) amax=fabs(i);
  }
  double sc = !isfinite(ss) ? -1.0 : 0.0;
  if(sc==0.0 && ss>0){
    sc=AP_Q15_TNORM(n)/sqrt(ss);
    if(sc*amax>32767.0) sc=32767.0/amax;
  }
  int16_t *qr=p->qtr+(size_t)(t/qw)*n*qw+(t%qw), *qi=p->qti+(size_t)(t/qw)*n*qw+(t%qw);
  for(size_t k=0;k<n;k++){
    const size_t j=nat?q15_nat(p,k):k*(size_t)step;
    qr[k*qw]=sc>0?q15_q(re[j],sc):0;
    qi[k*qw]=sc>0?q15_q(im[j],sc):0;
  }
  p->qts[t]=(float)sc;
  p->qtok[t]=1;
}

/* |d_q|_2 is set so that |d_q|_2 * AP_Q15_TNORM / 2^15 + 1.5 n <= AP_Q15_L1:
   every template's |t_q|_2 is at most AP_Q15_TNORM, so this holds for every
   pair (the sqrt(n) is the rounding's worst growth of the norm). */
/* Keep preparation in its consumer's loop even with the separate tail caller;
   outlining it changed the cost of ordinary series calls on narrow targets. */
static inline int q15_popcnt64(uint64_t v){
#if defined(__GNUC__) || defined(__clang__)
  return __builtin_popcountll(v);
#else
  int c=0;
  while(v){ v&=v-1; c++; }
  return c;
#endif
}

/* Block d's quantisation scale: |d_q|_2 = D (below), from the plan's float copy. */
static inline __attribute__((always_inline)) double q15_data_scale(const ap_mf_plan *p,int d){
  const size_t n=p->n;
  const float *re=p->rows->dre+(size_t)d*n, *im=p->rows->dim+(size_t)d*n;
  double ss=0;
  if(ap_q15_sumsq(p->fft,re,im,&ss)){
    /* Sum of squares is invariant to group-major element permutation. */
    float s4[4]={0,0,0,0};
    size_t k=0;
    for(;k+4<=n;k+=4) for(int u=0;u<4;u++) s4[u]+=re[k+u]*re[k+u]+im[k+u]*im[k+u];
    for(;k<n;k++) s4[0]+=re[k]*re[k]+im[k]*im[k];
    ss=(double)s4[0]+s4[1]+s4[2]+s4[3];
  }
  const double D=(AP_Q15_L1-1.5*(double)n)*32768.0/AP_Q15_TNORM(n)-sqrt((double)n);
  /* float rounding of the sum can overstate or understate it by ~1e-7
     relative; the 0.999 keeps the bound on the side that matters. */
  return !isfinite(ss) ? -1.0 : ss>0 ? 0.999*D/sqrt(ss) : 0.0;
}

static inline __attribute__((always_inline)) void q15_data(ap_mf_plan *p,int d){
  const size_t n=p->n;
  const float *re=p->rows->dre+(size_t)d*n, *im=p->rows->dim+(size_t)d*n;
  int16_t *q=p->rows->qd+(size_t)d*n*3;
  if(!ap_q15_data(p->fft,re,im,p->gmajor?p->n1:0,p->n2,p->w,q,&p->rows->qds[d])){
    p->rows->qdok[d]=1;
    return;
  }
  const double sc=q15_data_scale(p,d);
  const float scf=(float)sc;
  if(!(sc>0)){ memset(q,0,n*3*sizeof(int16_t)); }
  else if(p->gmajor){
    for(size_t k=0;k<n;k++){
      const size_t j=q15_nat(p,k);
      const int r=(int)lrintf(re[j]*scf), i=(int)lrintf(im[j]*scf);
      q[3*k]=(int16_t)r; q[3*k+1]=(int16_t)i; q[3*k+2]=(int16_t)-i;
    }
  } else {
    /* |x*scf| <= |d_q|_2 < 32767 by construction, so no clamp is needed */
    for(size_t k=0;k<n;k++){
      const int r=(int)lrintf(re[k]*scf), i=(int)lrintf(im[k]*scf);
      q[3*k]=(int16_t)r; q[3*k+1]=(int16_t)i; q[3*k+2]=(int16_t)-i;
    }
  }
  p->rows->qds[d]=(float)sc;
  p->rows->qdok[d]=1;
}

/* One lane's int16 threshold from its data and template scales.  Without the margin
   (p->qnomargin) the screen gates on its own statistic when quantisation rounding is small
   against one SNR unit; when an out-of-window glitch crushes qds*qts/2^15 below 2*margin,
   the deterministic bound margin is restored so an in-window signal cannot be rounded below
   threshold.  Non-finite inputs (scale < 0) fail open; exact-zero inputs (scale == 0) have
   exact correlation 0 and pass only when threshold <= 0. */
static inline int16_t q15_lanethr(float threshold,float qds,float qts,float margin,int nomargin){
  if(qds<0.f || qts<0.f) return (int16_t)-32768;
  if(qds==0.f || qts==0.f) return !(threshold>0.f) ? (int16_t)-32768 : (int16_t)32767;
  const float ds=qds*(float)(1.0/32768.0);
  const float eq=(!nomargin || ds*qts<2.0f*margin) ? margin : 0.0f;
  const float q=threshold*ds*(1.0f-1e-4f)*qts-eq;
  const float T=q*q*(float)(1.0/32768.0)-1.0f;
  return !(q>0.f) ? (int16_t)-32768 : T>=32767.f ? (int16_t)32767 : (int16_t)ceilf(T);
}

static inline float q15_stat_val(float qds,float qts,int16_t lanemax){
  if(qds<0.f || qts<0.f) return -1.0f;
  const double sdt=(double)qds*qts/32768.0;
  return sdt>0 ? (float)(sqrt((double)lanemax*32768.0)/sdt) : 0.0f;
}

/* Keep tail scheduling separate so it does not expand the ordinary screen's
   register allocation or data-quantization call sites on other backends. */
static __attribute__((noinline)) int q15_tail_group(ap_mf_plan *p, int d0, int first,
                      int t0, int nt, int g, int l1, int max_width, float threshold,
                      size_t start, size_t end, const float *bl,
                      const int16_t *tr, const int16_t *ti,
                      unsigned char *pass, float *stat){
  const size_t n=p->n;
  const int qw=p->qw;                      /* 32 on AVX-512, 16 on AVX2 */
  const float margin=(float)ap_q15_margin(n);
  float qds_lane[64], qts_lane[64];
  int16_t lanethr[64], lanemax[64];
  int total=0;
  for(int d=d0;d<first;d++) if(!p->rows->qdok[d]) q15_data(p,d);
  for(int off=0;off<l1;){
    /* tiles of qw/4 or qw/2 templates, repeated for 4 or 2 blocks */
    const int width=(l1-off<=qw/4 || max_width<=qw/4) ? qw/4 : qw/2;
    const int blocks=qw/width, active=l1-off<width ? l1-off : width;
    for(int l=0;l<width;l++){
      const float ts=bl[off+l];
      for(int b=0;b<blocks;b++) qts_lane[b*width+l]=ts;
    }
    const uint64_t act_mask=((uint64_t)1<<active)-1u;
    for(int d=d0;d<first;d+=blocks){
      for(int b=0;b<blocks;b++){
        const float ds=p->rows->qds[d+b];
        for(int l=0;l<width;l++) qds_lane[b*width+l]=ds;
      }
      if(ap_q15_lanethr(p->fft,threshold,qds_lane,1,qts_lane,margin,p->qnomargin,lanethr)){
        for(int l=0;l<qw;l++)
          lanethr[l]=q15_lanethr(threshold,qds_lane[l],qts_lane[l],margin,p->qnomargin);
      }
      uint64_t bits=0;
      if(ap_q15_screen_tile(p->fft,width,p->rows->qd+(size_t)d*n*3,tr+off,ti+off,
                            start,end,lanethr,&bits,stat?lanemax:NULL,p->rows->qscr)) return -1;
      if(!bits && !stat){
        for(int b=0;b<blocks;b++)
          memset(pass+(size_t)(d+b-d0)*nt+(size_t)(g*qw+off-t0),0,(size_t)active);
        continue;
      }
      for(int b=0;b<blocks;b++){
        const size_t row=(size_t)(d+b-d0)*nt+(size_t)(g*qw+off-t0);
        const uint64_t mbits=(bits>>(b*width))&act_mask;
        if(!mbits){
          memset(pass+row,0,(size_t)active);
        } else {
          for(int l=0;l<active;l++) pass[row+l]=(unsigned char)((mbits>>l)&1u);
          total+=q15_popcnt64(mbits);
        }
        if(stat){
          for(int l=0;l<active;l++)
            stat[row+l]=q15_stat_val(p->rows->qds[d+b],bl[off+l],lanemax[b*width+l]);
        }
      }
    }
    off+=width;
  }
  return total;
}

int ap_mf_q15_screen(ap_mf_plan *p,int d0,int nd,int t0,int nt,float threshold,
                     size_t start,size_t end,unsigned char *pass,float *stat){
  if(!p||nd<1||nt<1) return 0;
  if(!ap_range_ok(d0,nd,p->nd)||!ap_range_ok(t0,nt,p->nt)) return -1;
  if(!p->tre && !p->qtr) return -1;     /* templates dropped (ap_mf_drop_templates) */
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  if(q15_prepare(p)) return -1;
  const size_t n=p->n; const int qw=p->qw;
  const float margin=(float)ap_q15_margin(n);
  float bl[64];
  int16_t lanethr[64], lanemax[64];
  int total=0;
  for(int g=t0/qw; g*qw<t0+nt; g++){
    const int l0 = g*qw<t0 ? t0-g*qw : 0;
    const int l1 = (g+1)*qw>t0+nt ? t0+nt-g*qw : qw;
    for(int l=0;l<qw;l++){
      const int t=g*qw+l;
      bl[l]=0.f;
      if(l<l0 || l>=l1) continue;
      if(!p->qtok[t]) q15_template(p,t);
      bl[l]=p->qts[t];
    }
    const int16_t *tr=p->qtr+(size_t)g*n*qw, *ti=p->qti+(size_t)g*n*qw;
    int first=d0;
    /* Tile full template groups across pairs of blocks when a full batch spills well
       past L1D on 512-bit targets (b >= 512); aligned partial tails up to 3/4 of a
       group tile across 4 blocks at any size. */
    if(p->qfull && l0==0 && l1==qw && nd>=2){
      first=d0+(nd/2)*2;
      const int r=q15_tail_group(p,d0,first,t0,nt,g,l1,qw/2,threshold,
                                 start,end,bl,tr,ti,pass,stat);
      if(r<0) return -1;
      total+=r;
    } else if(p->qtail && l0==0 && l1<=3*qw/4 && nd>=4){
      first=d0+(nd/4)*4;
      const int r=q15_tail_group(p,d0,first,t0,nt,g,l1,qw/2,threshold,start,end,bl,tr,ti,pass,stat);
      if(r<0) return -1;
      total+=r;
    }
    const int nlanes=l1-l0;
    if(!stat && first<d0+nd){
      for(int d=first;d<d0+nd;d++) if(!p->rows->qdok[d]) q15_data(p,d);
      const int rb=ap_q15_screen_blocks(
          p->fft, p->rows->qd+(size_t)first*n*3, p->rows->qds+first, d0+nd-first,
          tr, ti, bl, l0, nlanes, threshold, margin, p->qnomargin,
          start, end, pass+(size_t)(first-d0)*nt+(size_t)(g*qw+l0-t0),
          (size_t)nt, p->rows->qscr);
      if(rb>=0){ total+=rb; continue; }
    }
    const uint64_t act_mask=((uint64_t)1<<nlanes)-1u;
    for(int d=first;d<d0+nd;d++){
      if(!p->rows->qdok[d]) q15_data(p,d);
      /* Lane l's int16 maximum m satisfies m >= |z_q|^2/2^15 - 1, and
         z_q = z * sd*st/2^15 to within EQ (ap_q15_margin).  So the float
         maximum can reach `threshold` only if m >= q^2/2^15 - 1 with
         q = threshold*sd*st/2^15 - EQ.  A lane with q <= 0, or with a
         non-finite scale, always passes.  The 1e-4 covers the float
         tier's own rounding (~1e-6 relative). */
      if(ap_q15_lanethr(p->fft,threshold,&p->rows->qds[d],0,bl,margin,p->qnomargin,lanethr)){
        for(int l=0;l<qw;l++)
          lanethr[l] = q15_lanethr(threshold,p->rows->qds[d],bl[l],margin,p->qnomargin);
      }
      uint64_t bits=0;
      if(ap_q15_screen(p->fft,p->rows->qd+(size_t)d*n*3,tr,ti,start,end,lanethr,&bits,
                       stat?lanemax:NULL,p->rows->qscr)) return -1;
      /* lanes l0..l1 are templates g*qw+l0-t0 .. in the caller's rows */
      unsigned char *row=pass+(size_t)(d-d0)*nt+(size_t)(g*qw+l0-t0);
      if(!bits){
        memset(row,0,(size_t)nlanes);
        if(!stat) continue;
      } else {
        const uint64_t mbits=(bits>>l0)&act_mask;
        if(!mbits){
          memset(row,0,(size_t)nlanes);
        } else {
          for(int l=0;l<nlanes;l++) row[l]=(unsigned char)((mbits>>l)&1u);
          total+=q15_popcnt64(mbits);
        }
      }
      if(stat){
        float *srow=stat+(size_t)(d-d0)*nt+(size_t)(g*qw+l0-t0);
        for(int l=l0;l<l1;l++) srow[l-l0]=q15_stat_val(p->rows->qds[d],bl[l],lanemax[l]);
      }
    }
  }
  return total;
}

/* With the margin (the default) a pair the screen rejects cannot reach `threshold` in the
   float tier: the screen stands in for that tier.  Without it the screen decides on its own
   int16 maximum, as a gate in its own right whose threshold the chain's model sets. */
int ap_mf_set_q15_margin(ap_mf_plan *p,int on){
  if(!p) return -1;
  p->qnomargin=!on;
  return 0;
}

/* The screen over an arbitrary list of pairs: pair j is data d0+dsel[j] against template
   t0+tsel[j].  pass[j] is set when its int16 maximum over [start, end) can reach `threshold`
   (with the margin, as ap_mf_q15_screen decides; without it, on the maximum itself); stat,
   when not NULL, gets the maximum in the float tier's units; lag_idx, when not NULL, gets the
   window's argmax lag index (ties broken to earliest lag).  Returns the passes, or -1.
   Only touched data blocks and templates are quantised into contiguous padded rows (qdm, qtm),
   and pairs are pooled directly in QW-lane gather batches at 100% SIMD occupancy without slab
   or template-group bucketing. */
static void q15_template_contig(ap_mf_plan *p,int t){
  const size_t n=p->n, stride=2*n+32;
  const int pb=p->pb;
  const float *re,*im; int nat=0, step=1;
  if(pb && p->tmre){ re=p->tmre+(size_t)t*n; im=p->tmim+(size_t)t*n; }
  else if(pb){
    const size_t base=(size_t)(t/pb)*n*pb+(size_t)(t%pb);
    re=p->tre+base; im=p->tim+base; step=pb;
  } else { re=p->tre+(size_t)t*n; im=p->tim+(size_t)t*n; nat=1; }
  double ss=0, amax=0;
  for(size_t k=0;k<n;k++){
    const size_t j=nat?q15_nat(p,k):k*(size_t)step;
    const double r=re[j], i=im[j];
    ss+=r*r+i*i;
    if(fabs(r)>amax) amax=fabs(r);
    if(fabs(i)>amax) amax=fabs(i);
  }
  double sc = !isfinite(ss) ? -1.0 : 0.0;
  if(sc==0.0 && ss>0){
    sc=AP_Q15_TNORM(n)/sqrt(ss);
    if(sc*amax>32767.0) sc=32767.0/amax;
  }
  int16_t *qr=p->qtm+(size_t)t*stride, *qi=qr+n;
  if(!(sc>0)){
    memset(qr,0,2*n*sizeof(int16_t));
  } else {
    for(size_t k=0;k<n;k++){
      const size_t j=nat?q15_nat(p,k):k*(size_t)step;
      qr[k]=q15_q(re[j],sc);
      qi[k]=q15_q(im[j],sc);
    }
  }
  p->qts[t]=(float)sc;
  p->qtmok[t]=1;
}

static void q15_data_row(ap_mf_plan *p,int d){
  const size_t n=p->n, stride=2*n+32;
  const float *re=p->rows->dre+(size_t)d*n, *im=p->rows->dim+(size_t)d*n;
  int16_t *qdr=p->rows->qdm+(size_t)d*stride, *qdi=qdr+n;
  if(!ap_q15_data_contig(p->fft,re,im,p->gmajor?p->n1:0,p->n2,p->w,qdr,qdi,&p->rows->qds[d])){
    p->rows->qdmok[d]=1;
    return;
  }
  const double sc=q15_data_scale(p,d);
  const float scf=(float)sc;
  if(!(sc>0)){
    memset(qdr,0,2*n*sizeof(int16_t));
  } else if(p->gmajor){
    for(size_t k=0;k<n;k++){
      const size_t j=q15_nat(p,k);
      qdr[k]=(int16_t)lrintf(re[j]*scf);
      qdi[k]=(int16_t)lrintf(im[j]*scf);
    }
  } else {
    for(size_t k=0;k<n;k++){
      qdr[k]=(int16_t)lrintf(re[k]*scf);
      qdi[k]=(int16_t)lrintf(im[k]*scf);
    }
  }
  p->rows->qds[d]=(float)sc;
  p->rows->qdmok[d]=1;
}

int ap_mf_q15_pairs_lag(ap_mf_plan *p,int d0,const int *dsel,const int *tsel,int npairs,int t0,
                        float threshold,size_t start,size_t end,unsigned char *pass,float *stat,
                        int16_t *lag_idx){
  if(!p||npairs<1) return 0;
  if(!pass||!(p->tre||p->tmre)) return -1;
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  for(int j=0;j<npairs;j++)
    if(d0+dsel[j]<0||d0+dsel[j]>=p->nd||t0+tsel[j]<0||t0+tsel[j]>=p->nt) return -1;
  if(q15_prepare_gather(p)) return -1;
  const size_t n=p->n, stride=2*n+32;
  const int qw=p->qw;
  const float margin=(float)ap_q15_margin(n);
  float qds_lane[64], qts_lane[64];
  int16_t lanethr[64], lanemax[64], laneidx[64];
  const int16_t *drp[64], *dip[64], *trp[64], *tip[64];
  int total=0;
  for(int i0=0;i0<npairs;i0+=qw){
    const int cnt=npairs-i0<qw ? npairs-i0 : qw;
    for(int l=0;l<cnt;l++){
      const int d=d0+dsel[i0+l], t=t0+tsel[i0+l];
      if(!p->rows->qdmok[d]) q15_data_row(p,d);
      if(!p->qtmok[t]) q15_template_contig(p,t);
      const int16_t *dq=p->rows->qdm+(size_t)d*stride;
      const int16_t *tq=p->qtm+(size_t)t*stride;
      drp[l]=dq; dip[l]=dq+n;
      trp[l]=tq; tip[l]=tq+n;
      qds_lane[l]=p->rows->qds[d]; qts_lane[l]=p->qts[t];
    }
    for(int l=cnt;l<qw;l++){
      qds_lane[l]=0.f; qts_lane[l]=0.f;
    }
    if(ap_q15_lanethr(p->fft,threshold,qds_lane,1,qts_lane,margin,p->qnomargin,lanethr)){
      for(int l=0;l<cnt;l++)
        lanethr[l]=q15_lanethr(threshold,qds_lane[l],qts_lane[l],margin,p->qnomargin);
      for(int l=cnt;l<qw;l++)
        lanethr[l]=32767;
    }
    uint64_t bits=0;
    if(ap_q15_screen_gather(p->fft,drp,dip,trp,tip,cnt,start,end,lanethr,&bits,
                            stat?lanemax:NULL,lag_idx?laneidx:NULL,p->rows->qscr)) return -1;
    if(!bits && !stat && !lag_idx){
      memset(pass+i0,0,(size_t)cnt);
      continue;
    }
    for(int l=0;l<cnt;l++){
      const int ok=(int)((bits>>l)&1u);
      pass[i0+l]=(unsigned char)ok;
      total+=ok;
      if(stat) stat[i0+l]=q15_stat_val(qds_lane[l],qts_lane[l],lanemax[l]);
      if(lag_idx) lag_idx[i0+l]=(qds_lane[l]>0.f && qts_lane[l]>0.f) ? laneidx[l] : (int16_t)-1;
    }
  }
  return total;
}

int ap_mf_q15_pairs(ap_mf_plan *p,int d0,const int *dsel,const int *tsel,int npairs,int t0,
                    float threshold,size_t start,size_t end,unsigned char *pass,float *stat){
  return ap_mf_q15_pairs_lag(p,d0,dsel,tsel,npairs,t0,threshold,start,end,pass,stat,NULL);
}

/* Debug accessor: how many data slots the plan actually has. */

/* The root stage of a hierarchical search: one transformed input block against one root
   filter, both one-sided spectra of n/2 + 1 bins, to the real n-point series
   scale * C2R(conj(T) D) over bins [k0, k1). The product, the band and the scale are formed
   in one pass that also merges the spectrum for a half-size backward transform
   (ap_root_merge_on), so the series costs one n/2-point transform and one read of each input. */
struct ap_root { size_t n; ap_plan *half; float *tw; float *Z; };

ap_root *ap_root_create(size_t n){
  if(n<128 || (n&(n-1)) || !ap_supported(n/2)) return NULL;
  ap_root *r=calloc(1,sizeof(*r));
  if(!r) return NULL;
  const size_t h=n/2;
  r->n=n;
  r->half=ap_create(h);
  r->tw=malloc(2*(h+1)*sizeof(float));
  r->Z=ap_alloc64(n*sizeof(float));
  if(!r->half||!r->tw||!r->Z){ ap_root_destroy(r); return NULL; }
  for(size_t k=0;k<=h;k++){
    const double a=2.0*3.14159265358979323846*(double)k/(double)n;
    r->tw[2*k]=(float)cos(a); r->tw[2*k+1]=(float)sin(a);
  }
  return r;
}

void ap_root_destroy(ap_root *r){
  if(!r) return;
  if(r->half) ap_destroy(r->half);
  ap_free(r->tw);
  ap_free(r->Z);
  ap_free(r);
}

size_t ap_root_length(const ap_root *r){ return r ? r->n : 0; }

int ap_root_real(ap_root *r,const float *D,const float *T,size_t nbins,
                 size_t k0,size_t k1,float scale,float *out){
  if(!r||!D||!T||!out) return -1;
  const size_t h=r->n/2;
  if(nbins<h+1 || k0>k1 || k1>h+1) return -1;
  ap_root_merge_on(r->half,D,T,k0,k1,scale,r->tw,r->n,r->Z);
  ap_fft(r->half,r->Z,out,AP_BACKWARD);
  return 0;
}
