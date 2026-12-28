/* Hierarchical matched filter: raw coarse maximum, then full refinement.
 * Calibration is supplied by the caller. No statistical model or recovery
 * fallback is compiled into this execution engine.
 */
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdio.h>
#include <limits.h>
#include "ticks.h"
#include "alloc.h"
#include "env.h"
#include "threadstore.h"
#include "taps.h"
#include "matchedfilter.h"
#include "transform.h"
#include "q15.h"

/* The FP16 first gate (gate16.cc): an upper bound on the FP32 tier's peak magnitude per
   pair, on ARM with FP16 vectors; unavailable elsewhere (and with MF_GATE16=0). */
int ap_gate16_available(void);
void *ap_gate16_create(size_t m,int nd,int nt);
void ap_gate16_destroy(void *g);
size_t ap_gate16_nbytes(const void *g);
/* allocate the buffers a run allocates on first use (with pairs, those of runs over listed
   pairs) */
int ap_gate16_reserve(void *g,int pairs);
int ap_gate16_set_template(void *g,int t,const float *spec);
int ap_gate16_set_data(void *g,int d,const float *spec);
int ap_gate16_run(void *g,int d0,int nd,int t0,int nt,size_t ws,size_t we,ap_peak *out);
int ap_gate16_run_pairs(void *g,int d0,int t0,const int *dsel,const int *tsel,int n,int nt_row,
                        size_t ws,size_t we,ap_peak *out);
int ap_gate16_run_pairs_lag(void *g,int d0,int t0,const int *dsel,const int *tsel,int n,int nt_row,
                            size_t ws,size_t we,int elect_lag,float thr,
                            int *dst_d,int *dst_t,ap_peak *out);

#define HMF_MAX_DIRECT_BINS 4
#define HMF_COARSE_SUBBINS 16
#define HMF_PEND_MF  1u
#define HMF_PEND_G16 2u
#define HMF_PEND_Q15 4u

/* One coarse tier of the gate chain. Tier i runs on the survivors of tier i-1
   (tier 0 on every pair); the survivors of the last tier get the full refine.
   Invariant: when shared_tier != NULL (on a child plan with shared_from != NULL),
   this tier has no own mf/qtm/qts and borrows owner's tier via hmf_resolve_tier_exec;
   t_exec->tier_user records which plan owns t_exec's currently ingested data rows;
   dropped == 1 means own template copies were released and will be restored from
   full-resolution templates on demand. */
typedef struct hmf_tier_s {
  size_t m,k0;                    /* band: coarse transform length and starting fine bin */
  ap_mf_plan *mf;
  struct hmf_tier_s *shared_tier; /* owner's tier whose mf/qtm/qts this tier borrows, or NULL */
  const struct ap_hmf_plan *tier_user; /* on owner's tier: whose data rows mf holds */
  float *scratch,*fpow;           /* staging, per-template band fraction */
  float ref_f,thr;                /* reference band fraction; threshold (<0: unconfigured) */
  ap_peak *cebuf;                 /* transient view into thread workspace during ap_hmf_run */
  unsigned char *pending;         /* [nd] owned series spectrum awaits ingestion */
  int npending;
  long passed;                    /* pairs that passed this tier when evaluated */
  long checked;                   /* actual inputs; independent of execution order */
  unsigned long long ticks;       /* time spent in this tier */
  void *g16;                      /* FP16 gate for this tier (tier 0 only), or NULL */
  int lagged;                     /* this call's cebuf index is the pair's largest coarse lag
                                     (not under the FP16 gate, whose index has no reader) */
  int q15;                        /* a later tier gating on the listed Q15 screen
                                     (ap_mf_q15_pairs), with the screen on */
  int last_q15;                   /* this call ran on the listed Q15 screen */
  int16_t *qtm;                   /* [nt][2*m+32] Q15 template rows for tiers i>0 */
  float *qts;                     /* [nt] their scales */
  int qrows;                      /* the tier keeps Q15 template rows (qtm, qts) */
  /* The tier's per-template copies (mf's templates, qtm and qts) are freed
     (ap_hmf_release_unused) and made again from the held templates when read
     (hmf_tier_restore). */
  int dropped;
} hmf_tier;

struct ap_hmf_plan {
  size_t n;
  size_t k;
  /* Each data row's bin phase during an ap_hmf_run_series call ([nd]), NULL otherwise: the
     refine numbers row d's bins from start - bph[d] (ap_mf_run_series). The tiers each take
     one maximum over their window and never see it. */
  const unsigned *bph;
  int is_dif;
  int hermitian;
  int lean;                   /* what it holds of its templates (AP_HMF_HOLD_*): 0 their spectra */
  int rows_slot;              /* the slot whose rows its plans are bound to, -1 outside a call */
  int nd,nt,dgroup;
  int ntiers;
  hmf_tier tier[AP_HMF_MAX_TIERS];
  ap_mf_plan *full;
  ap_plan *full_fft;
  float *spec;
  const float **dspec;
  float *dcopy;               /* [nd][2n]: ap_hmf_set_data's own copy of each data spectrum */
  int sparse;                 /* ap_hmf_set_sparse: rows that do not fire write counts only */
  char *dready,*tready,*dmirrored;
  int nstale;                 /* count of templates marked stale (tready[t] == 2) */
  int ref_on;
  long pairs,trig;
  unsigned long long c_ref;
  unsigned long long c_series;      /* whole ap_hmf_run_series calls: transforms, ingest, tiers, refine */
  int trace;
  FILE *dump;
  float *twiddles,*tw_scratch;
  float *tmpls_half,*prod_scratch;
  /* Template storage shared with another plan of the same templates (ap_hmf_create_chain_shared):
     shared_from is the owner plan (nchildren tracks active children so owner only drops
     when unshared); full_user tracks which plan's data rows owner->full holds (hmf_claim_full);
     DIF plans allocate tmpls_half
     lazily on set_hermitian(1). Owner must outlive shared children, and calls run sequentially. */
  struct ap_hmf_plan *shared_from;
  int nchildren;
  const struct ap_hmf_plan *full_user;
  /* Q15 screen as the first tier's gate (ap_hmf_set_q15) */
  int q15;
  unsigned char *qpass;           /* [nd*nt] transient pointers into thread workspace */
  int *qd,*qt;                    /* the screen's survivors */
  float *qstat;                   /* [nd*nt] the screen's maximum, for MF_HMF_DUMP/TRACE */
  int16_t *qidx;                  /* [nd*nt] coarse argmax lag of listed Q15 screen */
  long qpassed;
  unsigned long long qticks;
  /* Direct refine (ap_hmf_set_taps, ap_hmf_set_direct): a survivor is refined only at the
     lags around its last tier's firing coarse lags, by direct correlation with its real
     taps, where that is priced cheaper than the whole-block transform. */
  ap_taps *taps;                  /* a reference: the bank's taps, held once (taps.h), or NULL */
  int direct, dir_hw;             /* on; half-width of a window, in last-tier coarse samples */
  const float **dtime;            /* [nd] the block's complex samples (run_series only) */
  size_t *dhave;                  /* [nd] samples present (the rest are zero) */
  float *dx, *dout;               /* [2n] a zero-padded block copy; direct output */
  int dx_d;                       /* block row currently cached in dx, or -1 */
  size_t dx_lo, dx_hi;            /* unpacked sample span [dx_lo, dx_hi) in dx */
  double dir_lagtap, dir_fftpair; /* priced: ticks per lag x tap, per whole-block refine */
  long dir_pairs, dir_lags, dir_fft, dir_edge;
  unsigned long long dir_ttd, dir_tfft;  /* ticks: direct, and the pairs it left to transform */
  /* Real series (ap_hmf_set_real_series): ap_hmf_run_series reads real samples and
     transforms each block as n/2 complex ones -- half the transform and half the input --
     then splits that into the block's full (Hermitian) spectrum. */
  int real_series;
  size_t real_stride;             /* floats between samples: 1, or 2 for a lane of a complex series */
  ap_plan *half_fft;              /* n/2-point transform */
  ap_plan *fwd_cplx_batch;        /* lane-batched n-point forward (n <= 2048), or NULL */
  ap_plan *fwd_real_batch;        /* lane-batched n/2-point real forward (n <= 4096), or NULL */
  float *rtw;                     /* [2(n/2+1)] cos, sin of 2 pi k/n */
  /* Tier-0 pair-screener clustering (ap_hmf_set_tier0_clusters): evaluates tier0_nt <= nt
     lag- and phase-aligned coarse screeners at tier 0 on full-bank multi-tier sweeps and
     expands firing screeners to their member template indices for tier 1. */
  int tier0_clustered;
  int tier0_nt;
  int tier0_lag_pad;
  ap_mf_plan *tier0_mf;
  void *tier0_g16;
  int *tier0_off;                 /* [tier0_nt + 1] CSR offsets into tier0_members */
  int *tier0_members;             /* [nt] disjoint member template indices in [0, nt) */
  unsigned char *tier0_uncl_pend; /* [nd] deferred ingest into unclustered tier[0] */
  /* [(nt + 63) / 64] one bit per template (or per Tier-1 screener): the clustered tiers mark
     the members of a data row's firing screeners here and read them back in ascending order,
     clearing each word as they go. */
  uint64_t *cluster_marks;
  /* Tier-1 sub-screener clustering (ap_hmf_set_tier1_clusters): evaluates tier1_nt <= nt
     sub-screeners at tier 1 on survivors of tier 0 and expands firing Tier-1 screeners
     to their member template indices for tier 2 / refine. */
  int tier1_clustered;
  int tier1_nt;
  int tier1_lag_pad;
  ap_mf_plan *tier1_mf;
  void *tier1_g16;
  int16_t *tier1_qtm;             /* [tier1_nt][2*m1+32] Q15 template rows for tier 1 */
  float *tier1_qts;               /* [tier1_nt] Q15 template scales for tier 1 */
  int *tier1_off;                 /* [tier1_nt + 1] CSR offsets into tier1_members */
  int *tier1_members;             /* [nt] disjoint member template indices in [0, nt) */
  int *tier1_map;                 /* [nt] raw template t -> Tier-1 cluster index c1 */
  unsigned char *tier1_uncl_pend; /* [nd] deferred ingest into unclustered tier[1] */
};

int ap_hmf_series_group(const ap_hmf_plan *p){ return p ? p->dgroup : 0; }

/* The series group a plan of size n runs when asked for `requested`: halved until the held
   spectra fit 512 KB (256 KB of active positive-frequency bins under real_series, keeping the
   slab L2-resident per core without thrashing shared L3 under multi-core load, while amortising
   template reloads and sparse pair-batch lanes across 32 blocks at n = 2048). MF_DGROUP
   overrides it for measurement up to the 4 MB safety ceiling. Calibrations key their models by
   this, the group that ran, not the one asked for. */
int ap_hmf_effective_group(size_t n,int requested){
  const long v=ap_env_int("MF_DGROUP",0);
  const size_t cap = v>0 ? (size_t)4*1024*1024 : (size_t)512*1024;
  int grp = v>0 ? (int)v : (requested>0 ? requested : 64);
  while(grp>1 && (size_t)grp*2*n*sizeof(float) > cap) grp>>=1;
  /* Above the 32-block SIMD/pairbatch floor, keep the held spectrum slab
     (grp * 8 * n bytes) within half of per-core L2 so templates stay L2-resident too. */
  if(v<=0 && requested<=0 && grp>32){
    const size_t l2=ap_l2_bytes();
    while(grp>32 && (size_t)grp*8*n > (l2>>1)) grp>>=1;
  }
  return grp;
}

enum { HMF_WORK_FORWARD, HMF_WORK_BLOCK, HMF_WORK_DIRECT, HMF_WORK_TEMPLATE, HMF_WORKS };

/* Thread-local execution workspace: per-call transient buffers (spec staging, coarse peak
   output cebuf, Q15 survivor lists) shared across every plan executed on one thread rather
   than permanently allocated per plan.
   Invariants: p->spec, tier->cebuf, and p->qpass/qd/qt/qidx/qstat bind from hmf_ws on entry
   and are reset to NULL before exit; tiers execute sequentially so cebuf is reused across
   tiers with only the firing entries of the final tier read by hmf_refine; in_use counts
   active call depth so ap_hmf_trim_caches() only frees idle buffers. */
typedef struct {
  float *spec[2];
  size_t spec_cap[2];
  ap_peak *cebuf;
  size_t cebuf_cap;
  unsigned char *qpass;
  int *qd, *qt;
  int16_t *qidx;
  size_t q_cap;
  float *qstat;
  size_t qstat_cap;
  /* Alternating per-tier survivor lists, direct-refine fallback pairs, and coarse sub-bin
     peaks live in TLS instead of per-plan allocations so they do not bloat plan memory. */
  int *fire_d[2], *fire_t[2];
  size_t fire_cap[2];
  int *dfd, *dft;
  size_t df_cap;
  ap_peak *dir_sub;
  size_t dir_sub_cap;
  float *work[HMF_WORKS];         /* a call's scratch by use */
  size_t work_cap[HMF_WORKS];
  const int *last_fire_d, *last_fire_t;
  int in_use;
} hmf_ws;

static void hmf_ws_free_buffers(hmf_ws *ws){
  ap_free(ws->spec[0]); ap_free(ws->spec[1]);
  ap_free(ws->cebuf);
  ap_free(ws->qpass); ap_free(ws->qd); ap_free(ws->qt);
  ap_free(ws->qidx); ap_free(ws->qstat);
  ap_free(ws->fire_d[0]); ap_free(ws->fire_t[0]);
  ap_free(ws->fire_d[1]); ap_free(ws->fire_t[1]);
  ap_free(ws->dfd); ap_free(ws->dft);
  ap_free(ws->dir_sub);
  for(int i=0;i<HMF_WORKS;i++) ap_free(ws->work[i]);
}

AP_THREAD_STORE(hmf_ws, hmf_ws, hmf_ws_free_buffers)

void ap_hmf_trim_caches(void){
  hmf_ws *ws=hmf_ws_peek();
  if(!ws || ws->in_use>0) return;
  hmf_ws_free_buffers(ws);
  memset(ws,0,sizeof(*ws));
  ap_mf_trim_rows();
}

static float *hmf_ws_spec(hmf_ws *ws,int slot,size_t nfloats){
  if(!ws) return NULL;
  if(ws->spec_cap[slot]<nfloats){
    float *buf=ap_alloc64(nfloats*sizeof(float));
    if(!buf) return NULL;
    ap_free(ws->spec[slot]);
    ws->spec[slot]=buf;
    ws->spec_cap[slot]=nfloats;
  }
  return ws->spec[slot];
}

static float *hmf_ws_work(hmf_ws *ws,int use,size_t nfloats){
  if(!ws) return NULL;
  if(ws->work_cap[use]<nfloats){
    float *buf=ap_alloc64(nfloats*sizeof(float));
    if(!buf) return NULL;
    ap_free(ws->work[use]);
    ws->work[use]=buf;
    ws->work_cap[use]=nfloats;
  }
  return ws->work[use];
}

static ap_peak *hmf_ws_cebuf(hmf_ws *ws,size_t npeaks){
  if(!ws) return NULL;
  if(ws->cebuf_cap<npeaks){
    ap_peak *buf=ap_zalloc64(npeaks*sizeof(ap_peak));
    if(!buf) return NULL;
    ap_free(ws->cebuf);
    ws->cebuf=buf;
    ws->cebuf_cap=npeaks;
  }
  return ws->cebuf;
}

static int hmf_ws_bind_q(hmf_ws *ws,ap_hmf_plan *p,int need_stat){
  if(!ws) return -1;
  const size_t np=(size_t)p->nd*(size_t)p->nt;
  if(ws->q_cap<np){
    unsigned char *qp=ap_alloc64(np);
    int *qd=ap_alloc64(np*sizeof(int));
    int *qt=ap_alloc64(np*sizeof(int));
    int16_t *qi=ap_alloc64(np*sizeof(int16_t));
    if(!qp||!qd||!qt||!qi){
      ap_free(qp); ap_free(qd); ap_free(qt); ap_free(qi);
      return -1;
    }
    ap_free(ws->qpass); ap_free(ws->qd); ap_free(ws->qt); ap_free(ws->qidx);
    ws->qpass=qp; ws->qd=qd; ws->qt=qt; ws->qidx=qi;
    ws->q_cap=np;
  }
  if(need_stat && ws->qstat_cap<np){
    float *qs=ap_alloc64(np*sizeof(float));
    if(!qs) return -1;
    ap_free(ws->qstat);
    ws->qstat=qs;
    ws->qstat_cap=np;
  }
  p->qpass=ws->qpass; p->qd=ws->qd; p->qt=ws->qt; p->qidx=ws->qidx;
  p->qstat=need_stat ? ws->qstat : NULL;
  return 0;
}

static inline ap_mf_plan *hmf_tier_mf(const hmf_tier *tr){
  return tr->shared_tier ? tr->shared_tier->mf : tr->mf;
}

/* Pairbatch forward FFT limit: 8-lane/16-lane x86 targets with Q15 lanes and 32-register
   ARM64 NEON run pairbatch small transforms up to h = 2048; 16-register SSE4 stays at 512. */
static inline size_t hmf_fwd_pb_limit(const ap_hmf_plan *p){
  const int w=ap_plan_lanes(p->full_fft);
  if(w>=16) return 2048u;
  if(w>=8 && p->ntiers>0 && ap_mf_q15_lanes(hmf_tier_mf(&p->tier[0]))>0) return 2048u;
#if defined(__aarch64__)
  if(w>=4) return 2048u;
#endif
  return 512u;
}

static inline int hmf_ensure_cebuf(ap_hmf_plan *p,hmf_tier *tr){
  if(tr->cebuf) return 0;
  tr->cebuf=hmf_ws_cebuf(hmf_ws_get(),(size_t)p->nd*(size_t)p->nt);
  return tr->cebuf ? 0 : -1;
}

static inline int hmf_ws_ensure_pair_buf(int **p_d,int **p_t,size_t *p_cap,size_t need){
  if(need<=*p_cap) return 0;
  size_t cap=*p_cap ? (*p_cap)*2u : 256u;
  if(cap<need) cap=need;
  int *fd=realloc(*p_d,cap*sizeof(int));
  if(!fd) return -1;
  *p_d=fd;
  int *ft=realloc(*p_t,cap*sizeof(int));
  if(!ft) return -1;
  *p_t=ft;
  *p_cap=cap;
  return 0;
}

static inline int hmf_ws_ensure_fire(hmf_ws *ws,int slot,size_t need){
  if(!ws) return -1;
  return hmf_ws_ensure_pair_buf(&ws->fire_d[slot],&ws->fire_t[slot],&ws->fire_cap[slot],need);
}

static inline int hmf_ws_ensure_df(hmf_ws *ws,size_t need){
  if(!ws) return -1;
  return hmf_ws_ensure_pair_buf(&ws->dfd,&ws->dft,&ws->df_cap,need);
}

static inline int hmf_ws_ensure_dir_sub(hmf_ws *ws,size_t need){
  if(!ws) return -1;
  if(ws->dir_sub_cap>=need) return 0;
  ap_peak *buf=ap_alloc64(need*sizeof(ap_peak));
  if(!buf) return -1;
  ap_free(ws->dir_sub);
  ws->dir_sub=buf;
  ws->dir_sub_cap=need;
  return 0;
}

/* The full plan's data rows are whichever plan's last wrote them: a plan that finds another's
   there forgets that its own are loaded. */
static inline void hmf_claim_full(ap_hmf_plan *p){
  ap_hmf_plan *o=p->shared_from ? p->shared_from : p;
  if(o->full_user!=p){
    memset(p->dready,0,(size_t)p->nd);
    o->full_user=p;
  }
}

static ap_hmf_plan *hmf_create(size_t n,size_t k,int ndata,int ntmpl,const size_t *bands,
                               int ntiers,int series_group,ap_hmf_plan *owner);

ap_hmf_plan *ap_hmf_create_chain(size_t n,size_t k,int ndata,int ntmpl,
                                 const size_t *bands,int ntiers,int series_group){
  return hmf_create(n,k,ndata,ntmpl,bands,ntiers,series_group,NULL);
}

/* A plan of the same templates as `owner` (same n, k, template count and data rows) with a
   chain of its own: it reads owner's full-resolution templates, half-spectrum templates and
   taps instead of holding copies, so the templates of a bank calibrated for several noise
   profiles exist once. Templates and taps are set on it as on any plan (they are the same
   values); owner must outlive it. NULL where the two cannot share. */
ap_hmf_plan *ap_hmf_create_chain_shared(ap_hmf_plan *owner,size_t n,size_t k,int ndata,int ntmpl,
                                        const size_t *bands,int ntiers,int series_group){
  if(!owner || owner->shared_from) return NULL;
  return hmf_create(n,k,ndata,ntmpl,bands,ntiers,series_group,owner);
}

static int hmf_tier_alloc_own(ap_hmf_plan *p,int i){
  hmf_tier *tr=&p->tier[i];
  const long pbmax=ap_env_int("MF_PBMAX",-1);
  const int lw=ap_lane_width();
  const size_t pblim=pbmax>=0 ? (size_t)pbmax : (lw>=16 ? 1024u : 512u);
  const size_t min_ntmpl=(lw>0) ? (size_t)lw : 16u;
  const size_t pblim_i=(pbmax<0 && i>0 && lw>=8) ? 1024u : pblim;
  if(!tr->mf && (size_t)p->nt>=min_ntmpl && tr->m<=pblim_i)
    tr->mf=ap_mf_create_borrowing(tr->m,p->nd,p->nt,i>0 ? AP_MF_PAIRBATCH_SPARSE : AP_MF_PAIRBATCH);
  if(!tr->mf) tr->mf=ap_mf_create_borrowing(tr->m,p->nd,p->nt,AP_MF_PLAIN);
  if(!tr->g16 && ap_gate16_available()) tr->g16=ap_gate16_create(tr->m,p->nd,p->nt);
  if(!tr->scratch) tr->scratch=ap_alloc64(2*tr->m*sizeof(float));
  if(!tr->fpow) tr->fpow=calloc((size_t)p->nt,sizeof(float));
  if(!tr->pending) tr->pending=calloc((size_t)p->nd,1);
  if(!tr->mf||!tr->scratch||!tr->fpow||!tr->pending) return -1;
  if(i>0 && ap_mf_q15_lanes(tr->mf)>0 && !tr->qtm){
    tr->qtm=ap_alloc64((size_t)p->nt*(2*tr->m+32)*sizeof(int16_t));
    tr->qts=calloc((size_t)p->nt,sizeof(float));
    if(!tr->qtm||!tr->qts) return -1;
    tr->qrows=1;
  }
  tr->tier_user=NULL;
  return 0;
}

static ap_hmf_plan *hmf_create(size_t n,size_t k,int ndata,int ntmpl,const size_t *bands,
                               int ntiers,int series_group,ap_hmf_plan *owner){
  if(series_group<1||series_group>65535||ndata<1||ntmpl<1||!ap_supported(n)
     ||!bands||ntiers<1||ntiers>AP_HMF_MAX_TIERS) return NULL;
  for(int i=0;i<ntiers;i++){
    if(!ap_supported(bands[i])||bands[i]>=n) return NULL;
    if(i>0 && bands[i]<=bands[i-1]) return NULL;       /* strictly increasing */
  }
  if(k>0 && k!=n && k!=n/2) return NULL;
  if(k>0 && k==n/2 && !ap_supported(k)) return NULL;
  ap_hmf_plan *p=calloc(1,sizeof(*p));
  if(!p) return NULL;
  p->n=n;
  p->rows_slot=-1;
  p->k=(k>0) ? k : n;
  p->is_dif=(p->k == n/2);
  p->nt=ntmpl; p->ntiers=ntiers;
  const int grp = ap_hmf_effective_group(n, series_group);
  p->dgroup=grp; p->nd=ndata>grp ? ndata : grp;
  if((size_t)p->nd > (size_t)INT_MAX / (size_t)ntmpl){
    ap_hmf_destroy(p); return NULL;
  }
  if(owner && (owner->n!=p->n || owner->k!=p->k || owner->nt!=ntmpl || owner->nd!=p->nd)){
    ap_hmf_destroy(p); return NULL;
  }
  p->shared_from=owner;
  if(owner) owner->nchildren++;
  p->trace=ap_env_flag("MF_HMF_TRACE",0);
  {
    const char *dump=ap_env_text("MF_HMF_DUMP");
    p->dump=dump ? fopen(dump,"wb") : NULL;
  }
  if(p->is_dif){
    p->full=owner ? owner->full : ap_mf_create_borrowing(p->k,2*p->nd,ntmpl,AP_MF_PLAIN);
    p->twiddles=ap_alloc64(2*p->k*sizeof(float));
    p->tw_scratch=ap_alloc64(2*p->k*sizeof(float));
    /* Non-Hermitian DIF plans read templates from p->full only; tmpls_half is allocated
       lazily if set_hermitian(1) is enabled. */
    p->tmpls_half=(owner && owner->tmpls_half) ? owner->tmpls_half : NULL;
    p->prod_scratch=ap_alloc64(2*p->n*sizeof(float));
    if(!p->twiddles || !p->tw_scratch || !p->prod_scratch){
      ap_hmf_destroy(p); return NULL;
    }
    const size_t N_tw = 2 * p->k;
    for(size_t j = 0; j < p->k; j++){
      double angle = 2.0 * M_PI * (double)j / (double)N_tw;
      p->twiddles[2 * j]     = (float)cos(angle);
      p->twiddles[2 * j + 1] = (float)sin(angle);
    }
  } else {
    p->full=owner ? owner->full : ap_mf_create_borrowing(n,p->nd,ntmpl,AP_MF_PLAIN);
  }
  for(int i=0;i<ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    tr->m=bands[i]; tr->thr=-1;
    if(owner && !p->dump && !p->trace){
      for(int j=0;j<owner->ntiers;j++){
        if((i>0 || j==0) && owner->tier[j].m==tr->m && owner->tier[j].mf && !owner->tier[j].g16){
          tr->shared_tier=&owner->tier[j];
          tr->qrows=owner->tier[j].qrows;
          break;
        }
      }
    }
    if(tr->shared_tier){
      tr->scratch=ap_alloc64(2*tr->m*sizeof(float));
      tr->fpow=calloc((size_t)ntmpl,sizeof(float));
      tr->pending=calloc((size_t)p->nd,1);
      if(!tr->scratch||!tr->fpow||!tr->pending){ ap_hmf_destroy(p); return NULL; }
    } else if(hmf_tier_alloc_own(p,i)){
      ap_hmf_destroy(p); return NULL;
    }
  }
  if(owner){
    p->full_fft=owner->full_fft;
    p->fwd_cplx_batch=owner->fwd_cplx_batch;
  } else {
    p->full_fft=ap_create(n);
    if(p->full_fft && n>=64 && n<=hmf_fwd_pb_limit(p))
      p->fwd_cplx_batch=ap_create_pairbatch_like(p->full_fft,n);
  }
  p->dspec=calloc((size_t)p->nd,sizeof(*p->dspec));
  p->dtime=calloc((size_t)p->nd,sizeof(*p->dtime));
  p->dhave=calloc((size_t)p->nd,sizeof(*p->dhave));
  p->dready=calloc((size_t)p->nd,1);
  p->dmirrored=calloc((size_t)p->nd,1);
  p->tready=calloc((size_t)ntmpl,1);
  if(!p->full||!p->full_fft||!p->dspec||!p->dready||!p->dmirrored||!p->tready
     ||!p->dtime||!p->dhave){
    ap_hmf_destroy(p); return NULL;
  }
  return p;
}

static void hmf_free_tier0_clusters(ap_hmf_plan *p);
static void hmf_free_tier1_clusters(ap_hmf_plan *p);
void ap_hmf_clear_tier1_clusters(ap_hmf_plan *p);

void ap_hmf_destroy(ap_hmf_plan *p){
  if(!p) return;
  hmf_free_tier0_clusters(p);
  hmf_free_tier1_clusters(p);
  if(p->shared_from && p->shared_from->nchildren>0) p->shared_from->nchildren--;
  if(!p->shared_from) ap_mf_destroy(p->full);
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    if(tr->mf) ap_mf_destroy(tr->mf);
    if(tr->g16) ap_gate16_destroy(tr->g16);
    ap_free(tr->scratch); ap_free(tr->fpow); ap_free(tr->pending);
    ap_free(tr->qtm); ap_free(tr->qts);
  }
  if(!p->shared_from){
    ap_destroy(p->full_fft);
    if(p->half_fft) ap_destroy(p->half_fft);
    if(p->fwd_cplx_batch) ap_destroy(p->fwd_cplx_batch);
    if(p->fwd_real_batch) ap_destroy(p->fwd_real_batch);
    ap_free(p->rtw);
  }
  ap_free(p->dspec); ap_free(p->dcopy);
  ap_free(p->dready); ap_free(p->dmirrored); ap_free(p->tready);
  if(p->twiddles) ap_free(p->twiddles);
  if(p->tw_scratch) ap_free(p->tw_scratch);
  if(p->tmpls_half && (!p->shared_from || p->tmpls_half!=p->shared_from->tmpls_half))
    ap_free(p->tmpls_half);
  if(p->prod_scratch) ap_free(p->prod_scratch);
  if(p->dump) fclose(p->dump);
  ap_taps_release(p->taps);
  ap_free(p->dtime); ap_free(p->dhave);
  ap_free(p);
}

size_t ap_hmf_nbytes(const ap_hmf_plan *p){
  if(!p) return 0;
  /* every block ap_hmf_destroy frees, as the allocator sizes it (the dump's FILE, open only
     under MF_HMF_DUMP, is the C library's and not counted) */
  size_t total=0;
  const void *blocks[]={
    p,p->dspec,p->dcopy,p->dready,p->dmirrored,p->tready,p->twiddles,
    p->tw_scratch,p->prod_scratch,p->dtime,
    p->dhave,
    p->tier0_off,p->tier0_members,p->tier0_uncl_pend,p->cluster_marks,
    p->tier1_qtm,p->tier1_qts,p->tier1_off,p->tier1_members,p->tier1_map,p->tier1_uncl_pend};
  for(size_t i=0;i<sizeof(blocks)/sizeof(blocks[0]);i++) total+=ap_block_bytes(blocks[i]);
  if(!p->shared_from){
    total+=ap_block_bytes(p->tmpls_half)+ap_mf_nbytes(p->full)+ap_block_bytes(p->rtw);
    const ap_plan *plans[]={p->full_fft,p->half_fft,p->fwd_cplx_batch,p->fwd_real_batch};
    for(size_t i=0;i<sizeof(plans)/sizeof(plans[0]);i++) total+=ap_plan_nbytes(plans[i]);
  } else if(p->tmpls_half && p->tmpls_half!=p->shared_from->tmpls_half){
    total+=ap_block_bytes(p->tmpls_half);
  }
  for(int i=0;i<p->ntiers;i++){
    const hmf_tier *tr=&p->tier[i];
    const void *tb[]={tr->scratch,tr->fpow,tr->pending,
                      tr->qtm,tr->qts};
    for(size_t j=0;j<sizeof(tb)/sizeof(tb[0]);j++) total+=ap_block_bytes(tb[j]);
    total+=ap_mf_nbytes(tr->mf)+ap_gate16_nbytes(tr->g16);
  }
  total+=ap_mf_nbytes(p->tier0_mf)+ap_gate16_nbytes(p->tier0_g16);
  total+=ap_mf_nbytes(p->tier1_mf)+ap_gate16_nbytes(p->tier1_g16);
  return total;
}

int ap_hmf_set_taps(ap_hmf_plan *p,ap_taps *taps){
  if(!p || !taps || taps->nt!=p->nt) return -1;
  for(int t=0;t<p->nt;t++) if(taps->len[t]<1 || (size_t)taps->len[t]>p->n) return -1;
  ap_taps_retain(taps);
  ap_taps_release(p->taps);
  p->taps=taps;
  p->dx_d=-1;
  p->dir_lagtap=0;
  return 0;
}

/* A direct correlation to time (price_corr): ap_td_corr_ex_on on fft (NULL: the process's
   backend) of these operands. */
typedef struct {
  const ap_plan *fft; const float *x; int x_real; const float *tr, *ti; int L, nl; float *out;
} price_corr_job;

static void price_corr(void *job,unsigned long k){
  const price_corr_job *j=(const price_corr_job *)job;
  (void)k;
  ap_td_corr_ex_on(j->fft,j->x,j->x_real,j->tr,j->ti,j->L,j->nl,j->out);
}

/* Ticks a timed round spans, at least. A direct correlation of 32 lags x 256 taps, or a
   whole-block refine of a small block, takes about a microsecond, the step of macOS's
   monotonic clock (ap_ticks: nanoseconds, in steps of a microsecond on an M2): timed once, the
   correlation read 0, and a price of 0 is a failed price -- the direct refine went unpriced,
   and so unused, on Apple CPUs (2026-11-01) -- and the refine read whole microseconds, a third
   apart. Rounds of 300,000 ticks -- 300 us of that clock, ~100 us of x86 cycles -- put its
   step under 1% of a round. */
#define PRICE_MIN_TICKS 300000ull

/* Ticks per call of run(job, k), k counting the calls: the fastest of 7 rounds, each of as
   many calls as span PRICE_MIN_TICKS. */
static double price_rounds(void (*run)(void *,unsigned long),void *job){
  /* Fault output buffers and warm caches before sizing reps so a minor page fault or single
     preemption does not truncate reps at 1 or read an unboosted idle-core clock. */
  run(job,0);
  unsigned long reps=1;
  for(;;){                                   /* calls per round, doubled until long enough */
    unsigned long long span=~0ull;
    for(int p=0;p<2;p++){
      const unsigned long long a=ap_ticks();
      for(unsigned long k=0;k<reps;k++) run(job,k);
      const unsigned long long d=ap_ticks()-a;
      if(d<span) span=d;
    }
    if(span>=PRICE_MIN_TICKS || reps>=(1ul<<20)) break;
    reps*=2;
  }
  double best=1e30;
  for(int r=0;r<7;r++){
    const unsigned long long a=ap_ticks();
    for(unsigned long k=0;k<reps;k++) run(job,k);
    const unsigned long long b=ap_ticks();
    const double t=(double)(b-a)/(double)reps;
    if(t<best) best=t;
  }
  return best;
}

/* Ticks per lag x tap of the direct correlation on this core (price_rounds): what the
   cost model charges a direct refine (gatechain.CostModel.with_direct). */
double ap_hmf_price_direct_mode(int x_real,int tap_cplx){
  const int L=256, nl=32;
  float *x=ap_scratch64(2*(size_t)(nl+L)*sizeof(float));
  float *tr=ap_scratch64((size_t)L*sizeof(float));
  float *ti=tap_cplx ? ap_scratch64((size_t)L*sizeof(float)) : NULL;
  float *out=ap_scratch64(2*(size_t)nl*sizeof(float));
  double best=-1;
  if(x&&tr&&(!tap_cplx||ti)&&out){
    for(int i=0;i<2*(nl+L);i++) x[i]=(float)((i*7919)%1000)/1000.f-0.5f;
    for(int i=0;i<L;i++) tr[i]=(float)((i*104729)%1000)/1000.f-0.5f;
    if(ti) for(int i=0;i<L;i++) ti[i]=(float)((i*65537)%1000)/1000.f-0.5f;
    const price_corr_job j={NULL,x,x_real?1:0,tr,ti,L,nl,out};
    best=price_rounds(price_corr,(void *)&j)/((double)nl*L);
  }
  ap_free(x); ap_free(tr); ap_free(ti); ap_free(out);
  return best;
}

/* A whole-block refine to time (price_refine): the surviving pair in slot k mod nslot of
   spec, as the plan refines one (price_direct). */
typedef struct {
  const ap_plan *fft; size_t n; int nslot, real_series, gmajor, n1, n2, w;
  ap_prod_kernel pkern;
  float *spec, *dr, *di, *prod; const float *tr_s, *ti_s; ap_peak *pk;
} price_refine_job;

static void price_refine(void *job,unsigned long k){
  const price_refine_job *j=(const price_refine_job *)job;
  const size_t n=j->n, s=(size_t)(k%(unsigned long)j->nslot);
  float *sp=j->spec+s*2*n, *drs=j->dr+s*n, *dis=j->di+s*n;
  const float *trs=j->tr_s+s*n, *tis=j->ti_s+s*n;
  if(j->real_series) ap_real_split_mirror_on(j->fft,sp,n);
  if(j->gmajor && j->pkern.run){
    ap_split_store_on(j->fft,sp,drs,dis,n,0,j->n1,j->n2,j->w);
    j->pkern.run(j->pkern.context,drs,dis,trs,tis,n,1e30f,j->pk,1,0,n,NULL);
  } else {
    float *prod=j->prod;
    for(size_t i=0;i<n;i++){
      const float xr=sp[2*i], xi=sp[2*i+1], hr=trs[i], hi=tis[i];
      prod[2*i]=xr*hr-xi*hi; prod[2*i+1]=xr*hi+xi*hr;
    }
    int c=0;
    ap_binmax(j->fft,prod,n,1,n,1e30f,j->pk,&c,AP_BACKWARD,0,n,NULL);
  }
}

/* Price the direct correlation (ticks per lag x tap) and the whole-block refine (ticks per
   surviving pair: real-series mirror if active, split-layout data ingest, fused frequency
   product, inverse transform, and peak scan across L2-resident slots) on this core, each by
   price_rounds. */
static void price_direct(ap_hmf_plan *p){
  const size_t n=p->n;
  const int L=256, nl=32, nslot=4;
  float *x=ap_scratch64(2*(size_t)(nl+L)*sizeof(float));
  float *tr=ap_scratch64((size_t)L*sizeof(float));
  const int cplx=p->taps && p->taps->cplx;
  float *ti=cplx ? ap_scratch64((size_t)L*sizeof(float)) : NULL;
  float *dout=ap_scratch64(2*(size_t)nl*sizeof(float));
  float *spec=ap_scratch64((size_t)nslot*2*n*sizeof(float));
  float *dr=ap_scratch64((size_t)nslot*n*sizeof(float));
  float *di=ap_scratch64((size_t)nslot*n*sizeof(float));
  float *tr_s=ap_scratch64((size_t)nslot*n*sizeof(float));
  float *ti_s=ap_scratch64((size_t)nslot*n*sizeof(float));
  float *prod=ap_scratch64(2*n*sizeof(float));
  ap_peak pk[4];
  if(!x||!tr||(cplx&&!ti)||!dout||!spec||!dr||!di||!tr_s||!ti_s||!prod){
    ap_free(x); ap_free(tr); ap_free(ti); ap_free(dout); ap_free(spec);
    ap_free(dr); ap_free(di); ap_free(tr_s); ap_free(ti_s); ap_free(prod);
    return;
  }
  for(int i=0;i<2*(nl+L);i++) x[i]=(float)((i*7919)%1000)/1000.f-0.5f;
  for(int i=0;i<L;i++) tr[i]=(float)((i*104729)%1000)/1000.f-0.5f;
  if(ti) for(int i=0;i<L;i++) ti[i]=(float)((i*65537)%1000)/1000.f-0.5f;
  for(size_t i=0;i<(size_t)nslot*2*n;i++) spec[i]=(float)((i*31337)%1000)/1000.f-0.5f;
  int n1=0, n2=0;
  if(!ap_plan_split(p->full_fft,&n1,&n2)) n1=n2=0;
  const int w=ap_plan_lanes(p->full_fft);
  const int gmajor=!p->is_dif && w>0 && n1>0 && n1%w==0
                   && (size_t)n1*n2==n && ap_has_fused_prod(p->full_fft);
  const ap_prod_kernel pkern=gmajor ? ap_plan_prod_kernel(p->full_fft,1e30f)
                                    : (ap_prod_kernel){NULL,NULL};
  for(int s=0;s<nslot;s++)
    ap_split_store_on(p->full_fft,spec+(size_t)s*2*n,
                      tr_s+(size_t)s*n,ti_s+(size_t)s*n,n,1,gmajor?n1:0,n2,w);
  const price_corr_job corr={p->full_fft,x,p->real_series,tr,ti,L,nl,dout};
  const price_refine_job refine={p->full_fft,n,nslot,p->real_series,gmajor,n1,n2,w,pkern,
                                 spec,dr,di,prod,tr_s,ti_s,pk};
  p->dir_lagtap=price_rounds(price_corr,(void *)&corr)/((double)nl*L);
  p->dir_fftpair=price_rounds(price_refine,(void *)&refine);
  ap_free(x); ap_free(tr); ap_free(ti); ap_free(dout); ap_free(spec);
  ap_free(dr); ap_free(di); ap_free(tr_s); ap_free(ti_s); ap_free(prod);
}

int ap_hmf_price_direct_pair(ap_hmf_plan *p,double *lagtap,double *fftpair){
  if(!p) return -1;
  const double lt=p->dir_lagtap, fp=p->dir_fftpair;
  p->dir_lagtap=0;
  price_direct(p);
  const int ok=p->dir_lagtap>0;
  if(lagtap) *lagtap=p->dir_lagtap;
  if(fftpair) *fftpair=p->dir_fftpair;
  p->dir_lagtap=lt; p->dir_fftpair=fp;          /* measuring leaves the plan's own prices */
  return ok ? 0 : -1;
}

int ap_hmf_set_direct_prices(ap_hmf_plan *p,double lagtap,double fftpair){
  if(!p || !(lagtap>0) || !(fftpair>0)) return -1;
  p->dir_lagtap=lagtap; p->dir_fftpair=fftpair;
  return 0;
}

int ap_hmf_set_direct(ap_hmf_plan *p,int on,int halfwidth){
  if(!p) return -1;
  if(!on){ p->direct=0; return 0; }
  if(!p->taps||halfwidth<1) return -1;
  p->direct=1; p->dir_hw=halfwidth;
  if(p->dir_lagtap<=0) price_direct(p);
  return 0;
}

int ap_hmf_direct_stats(const ap_hmf_plan *p,long *pairs,long *lags,long *fft,
                        double *lagtap,double *fftpair){
  if(!p) return -1;
  if(pairs) *pairs=p->dir_pairs;
  if(lags) *lags=p->dir_lags;
  if(fft) *fft=p->dir_fft;
  if(lagtap) *lagtap=p->dir_lagtap;
  if(fftpair) *fftpair=p->dir_fftpair;
  return 0;
}

int ap_hmf_set_q15(ap_hmf_plan *p,int on){
  if(!p) return -1;
  if(!on && p->tier0_mf && !ap_mf_holds_templates(p->tier0_mf)) return -1;  /* Q15 rows only */
  if(!on){
    p->q15=0;
    for(int i=0;i<p->ntiers;i++) p->tier[i].q15=0;
    return 0;
  }
  if(ap_mf_q15_lanes(hmf_tier_mf(&p->tier[0]))<=0) return -1;
  /* The screen decides on its own int16 maximum: no margin (ap_mf_set_q15_margin). Later
     tiers gate the same way on their survivor lists, where their band has a screen; when the
     last tier gates in Q15 for a direct-refine plan, ap_mf_q15_pairs_lag also elects its
     coarse argmax lag. Transient qpass/qd/qt/qidx/qstat buffers bind from hmf_ws on run. */
  if(p->tier[0].mf) ap_mf_set_q15_margin(p->tier[0].mf,0);
  if(p->tier0_mf) ap_mf_set_q15_margin(p->tier0_mf,0);
  if(p->tier1_mf) ap_mf_set_q15_margin(p->tier1_mf,0);
  for(int i=1;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    ap_mf_plan *tmf=hmf_tier_mf(tr);
    tr->q15=ap_mf_q15_lanes(tmf)>0;
    if(tr->q15 && tr->mf) ap_mf_set_q15_margin(tr->mf,0);
  }
  p->q15=1;
  return 0;
}
int ap_hmf_tier_inputs(const ap_hmf_plan *p,long *checked){
  if(!p) return 0;
  if(checked) for(int i=0;i<p->ntiers;i++) checked[i]=p->tier[i].checked;
  return p->ntiers;
}
int ap_hmf_get_q15(const ap_hmf_plan *p){ return p ? p->q15 : 0; }
int ap_hmf_q15_stats(const ap_hmf_plan *p,long *passed,unsigned long long *ticks){
  if(!p) return -1;
  if(passed) *passed=p->qpassed;
  if(ticks) *ticks=p->qticks;
  return 0;
}

void ap_hmf_clear_tier0_clusters(ap_hmf_plan *p);

int ap_hmf_set_hermitian(ap_hmf_plan *p,int hermitian){
  if(!p) return -1;
  const int next=hermitian ? 1 : 0;
  if(p->hermitian == next) return 0;
  ap_hmf_clear_tier0_clusters(p);
  ap_hmf_clear_tier1_clusters(p);
  if(p->is_dif){
    if(next){
      const int have_shared=p->shared_from && p->shared_from->tmpls_half;
      if(have_shared){
        if(p->tmpls_half && p->tmpls_half!=p->shared_from->tmpls_half) ap_free(p->tmpls_half);
        p->tmpls_half=p->shared_from->tmpls_half;
      } else if(!p->tmpls_half){
        p->tmpls_half=ap_alloc64((size_t)p->nt*2*p->k*sizeof(float));
        if(!p->tmpls_half) return -1;
      }
      int any_tready=0;
      for(int t=0;t<p->nt;t++){
        if(p->tready[t]!=1) continue;
        any_tready=1;
        if(!(have_shared && p->shared_from->hermitian==1 && p->shared_from->tready[t]==1)){
          if(ap_mf_get_template(p->full,t,p->tmpls_half+(size_t)t*2*p->k)) return -1;
        }
      }
      if(!p->shared_from && p->nchildren==0 && !any_tready && p->full) ap_mf_drop_templates(p->full);
    } else {
      if(p->full && ap_mf_hold_templates(p->full)) return -1;
    }
  }
  p->hermitian = next;
  /* The packed DC/Nyquist convention changes both the coarse normalization
     and the refine's template layout. Replay rows already ingested. */
  if(p->is_dif){
    for(int t=0;t<p->nt;t++)
      if(p->tready[t]==1 && ap_hmf_set_template(p,t,p->tmpls_half+(size_t)t*2*p->k)) return -1;
  }
  return 0;
}

size_t ap_hmf_nbins(const ap_hmf_plan *p,size_t bs,size_t lo,size_t hi){
  if(!p || !bs) return 0;
  if(hi > p->n) hi = p->n;
  if(lo >= hi) return 0;
  return (hi - lo + bs - 1) / bs;
}
/* The same for bins numbered from lo - ph; and row d's phase. */
static size_t hmf_nbins_phased(const ap_hmf_plan *p,size_t bs,size_t lo,size_t hi,unsigned ph){
  if(!p || !bs) return 0;
  if(hi > p->n) hi = p->n;
  return ap_bin_count(bs,lo,hi,ph);
}
static inline unsigned hmf_row_phase(const ap_hmf_plan *p,int d){ return p->bph ? p->bph[d] : 0u; }
void ap_hmf_stats(const ap_hmf_plan *p,long *pairs,long *refined){
  if(!p) return;
  if(pairs) *pairs=p->pairs;
  if(refined) *refined=p->trig;
}
int ap_hmf_tier_stats(const ap_hmf_plan *p,int tier,long *passed,unsigned long long *ticks){
  if(!p || tier<0 || tier>p->ntiers) return -1;
  if(tier==p->ntiers){                       /* the refine */
    if(passed) *passed=p->trig;
    if(ticks) *ticks=p->c_ref;
  } else {
    if(passed) *passed=p->tier[tier].passed;
    if(ticks) *ticks=p->tier[tier].ticks;
  }
  return 0;
}
int ap_hmf_chain(const ap_hmf_plan *p,size_t *bands){
  if(!p) return 0;
  if(bands) for(int i=0;i<p->ntiers;i++) bands[i]=p->tier[i].m;
  return p->ntiers;
}
static inline size_t tier_khi(const ap_hmf_plan *p,const hmf_tier *tr){
  if(!tr->k0) return tr->m < p->k ? tr->m : p->k;
  const size_t lim = p->n/2 < p->k ? p->n/2 : p->k;
  const size_t hi = tr->k0 + tr->m;
  return hi < lim ? hi : lim;
}
/* Copy data row d's active band [k0, khi) into tier tr, wrapping bin k into cyclic slot
   k & (m - 1) when k0 > 0 so the m-point backward IFFT needs no twiddles. */
static int ingest_tier_data_target(const ap_hmf_plan *p,hmf_tier *tr,ap_mf_plan *mf,void *g16,
                                   int d,const float *spec,int to_mf,int to_g16){
  const float *src = spec;
  if(tr->k0 > 0){
    const size_t khi = tier_khi(p,tr);
    const size_t len = khi > tr->k0 ? khi - tr->k0 : 0;
    if(len < tr->m) memset(tr->scratch,0,2*tr->m*sizeof(float));
    const size_t u0 = tr->k0 & (tr->m - 1);
    const size_t first = len < tr->m - u0 ? len : tr->m - u0;
    if(first) memcpy(tr->scratch + 2*u0, spec + 2*tr->k0, 2*first*sizeof(float));
    if(len > first) memcpy(tr->scratch, spec + 2*(tr->k0 + first), 2*(len - first)*sizeof(float));
    src = tr->scratch;
  }
  if(to_mf && mf && ap_mf_set_data(mf,d,src)) return -1;
  if(to_g16 && g16 && ap_gate16_set_data(g16,d,src)) return -1;
  return 0;
}
static inline void hmf_set_pending(hmf_tier *tr,int d,unsigned char mask){
  if((tr->pending[d]!=0) != (mask!=0)) tr->npending += mask ? 1 : -1;
  tr->pending[d]=mask;
}
static inline int hmf_tier_needs_q15(const ap_hmf_plan *p,int i){
  return p->tier[i].qrows || (i==1 && p->tier1_clustered && p->tier1_qtm!=NULL);
}
static int hmf_tier_can_share(const ap_hmf_plan *p,const hmf_tier *tr){
  const hmf_tier *sh=tr->shared_tier;
  const ap_hmf_plan *own=p->shared_from;
  return own && sh && p->ref_on && own->ref_on && !own->nstale
         && (!p->q15 || own->q15 || (tr != &p->tier[0] && sh->qrows))
         && p->hermitian==own->hermitian
         && tr->m==sh->m && tr->k0==sh->k0
         && tr->ref_f>0.0f && sh->ref_f>0.0f
         && !p->dump && !p->trace && !sh->g16;
}
/* Ensure data slots currently held in p->dspec are marked pending on tr whenever a different
   plan (or uninitialized owner) held t_exec's data rows. */
static void hmf_claim_tier(const ap_hmf_plan *p,hmf_tier *tr,hmf_tier *t_exec){
  if(t_exec->tier_user==p) return;
  const unsigned char bits=(unsigned char)(HMF_PEND_MF | (t_exec->qrows ? HMF_PEND_Q15 : 0u));
  for(int d=0;d<p->nd;d++){
    if(p->dspec[d]) hmf_set_pending(tr,d,(unsigned char)(tr->pending[d] | bits));
  }
  t_exec->tier_user=p;
}
static int ingest_tier_data_target_exec(ap_hmf_plan *p,hmf_tier *tr,hmf_tier *t_exec,
                                        int d,const float *spec,int to_mf,int to_g16){
  hmf_claim_tier(p,tr,t_exec);
  return ingest_tier_data_target(p,tr,t_exec->mf,t_exec->g16,d,spec,to_mf,to_g16);
}
static int ingest_tier_data(ap_hmf_plan *p,hmf_tier *tr,int d,const float *spec,
                            int to_mf,int to_g16){
  if(tr == &p->tier[0] && p->tier0_clustered){
    if(ingest_tier_data_target(p,tr,p->tier0_mf,p->tier0_g16,d,spec,to_mf,to_g16)) return -1;
    if(p->tier0_uncl_pend) p->tier0_uncl_pend[d] = 1;
    return 0;
  }
  if(p->ntiers >= 2 && tr == &p->tier[1] && p->tier1_clustered){
    if(ingest_tier_data_target(p,tr,p->tier1_mf,p->tier1_g16,d,spec,to_mf,to_g16)) return -1;
    if(p->tier1_uncl_pend) p->tier1_uncl_pend[d] = 1;
    return 0;
  }
  hmf_claim_tier(p,tr,tr);
  return ingest_tier_data_target(p,tr,tr->mf,tr->g16,d,spec,to_mf,to_g16);
}
/* The data a plan holds (dspec) is in none of its tiers' rows, nor the refine's: each reads it
   again when next run on it. */
static void hmf_rows_stale(ap_hmf_plan *p){
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    const unsigned char bits=(unsigned char)(HMF_PEND_MF | (tr->g16 ? HMF_PEND_G16 : 0u)
                                             | (hmf_tier_needs_q15(p,i) ? HMF_PEND_Q15 : 0u));
    for(int d=0;d<p->nd;d++) if(p->dspec[d]) hmf_set_pending(tr,d,bits);
  }
  memset(p->dready,0,(size_t)p->nd);
}
static void hmf_unbind_rows(ap_hmf_plan *p){
  ap_mf_unbind_rows(p->full);
  for(int i=0;i<p->ntiers;i++) ap_mf_unbind_rows(hmf_tier_mf(&p->tier[i]));
  ap_mf_unbind_rows(p->tier0_mf);
  ap_mf_unbind_rows(p->tier1_mf);
  p->rows_slot=-1;
}
/* Lend the plan's tiers and refine the thread's rows of slot for one call (ap_mf_bind_rows).
   Data a caller set on the plan (ap_hmf_set_data) outlives a call, but in rows another plan
   has used since only as dcopy: it is then ingested again. Two plans loaded at once take
   different slots; those that share templates share what is bound (hmf_claim_tier and
   hmf_claim_full say whose data it holds). */
static int hmf_bind_rows(ap_hmf_plan *p,int slot){
  ap_hmf_plan *own=p->shared_from ? p->shared_from : p;
  p->rows_slot=slot;
  int lost=ap_mf_bind_rows(p->full,slot);
  if(lost) own->full_user=NULL;
  for(int i=0;lost>=0 && i<p->ntiers;i++){
    hmf_tier *x=p->tier[i].shared_tier ? p->tier[i].shared_tier : &p->tier[i];
    const int r=ap_mf_bind_rows(x->mf,slot);
    if(r) x->tier_user=NULL;
    lost = r<0 ? r : lost|r;
  }
  ap_mf_plan *screeners[]={p->tier0_mf,p->tier1_mf};
  for(int i=0;lost>=0 && i<2;i++){
    const int r=ap_mf_bind_rows(screeners[i],slot);
    lost = r<0 ? r : lost|r;
  }
  if(lost<0){ hmf_unbind_rows(p); return -1; }
  if(lost) hmf_rows_stale(p);
  return 0;
}
int ap_hmf_band_offsets(const ap_hmf_plan *p,size_t *k0s){
  if(!p) return 0;
  if(k0s) for(int i=0;i<p->ntiers;i++) k0s[i]=p->tier[i].k0;
  return p->ntiers;
}
int ap_hmf_set_band_offsets(ap_hmf_plan *p,const size_t *k0s,int ntiers){
  if(!p || !k0s || ntiers!=p->ntiers) return -1;
  const size_t lim = p->n/2 < p->k ? p->n/2 : p->k;
  int same = 1;
  for(int i=0;i<ntiers;i++){
    if(k0s[i]>0 && k0s[i]>=lim) return -1;
    if(p->tier[i].k0 != k0s[i]) same = 0;
  }
  if(same) return 0;
  ap_hmf_clear_tier0_clusters(p);
  ap_hmf_clear_tier1_clusters(p);
  for(int i=0;i<ntiers;i++) p->tier[i].k0 = k0s[i];
  for(int t=0;t<p->nt;t++) if(p->tready[t]==1){ p->tready[t]=2; p->nstale++; }
  hmf_rows_stale(p);
  return 0;
}
int ap_hmf_thresholds(const ap_hmf_plan *p,float *thr){
  if(!p) return 0;
  if(thr) for(int i=0;i<p->ntiers;i++) thr[i]=p->tier[i].thr;
  return p->ntiers;
}
int ap_hmf_set_thresholds(ap_hmf_plan *p,const float *thr,int ntiers){
  if(!p || !thr || ntiers!=p->ntiers) return -1;
  for(int i=0;i<ntiers;i++) if(!isfinite(thr[i])) return -1;
  for(int i=0;i<ntiers;i++) p->tier[i].thr=thr[i];   /* negative marks unconfigured */
  return 0;
}
/* Quantize one conjugated coarse template row spec ([m] interleaved complex) to the Q15
   screen's layout (qrow: [m] real then [m] imaginary int16, scaled to |t_q|_2 = AP_Q15_TNORM
   unless a component would pass int16). Returns the scale t_q = t * scale (0 for an all-zero
   row, negative for a non-finite one; the row is then zeroed). */
static float hmf_q15_template_row(const float *spec,size_t m,int16_t *qrow){
  double ss=0.0, amax=0.0;
  for(size_t k=0;k<m;k++){
    const double r=(double)spec[2*k], im=-(double)spec[2*k+1];
    ss += r*r + im*im;
    if(fabs(r)>amax) amax=fabs(r);
    if(fabs(im)>amax) amax=fabs(im);
  }
  double sc = !isfinite(ss) ? -1.0 : 0.0;
  if(sc==0.0 && ss>0.0){
    sc = AP_Q15_TNORM(m) / sqrt(ss);
    if(sc*amax > 32767.0) sc = 32767.0 / amax;
  }
  int16_t *qr = qrow, *qi = qrow + m;
  if(!(sc > 0.0)){
    memset(qr,0,2*m*sizeof(int16_t));
  } else {
    for(size_t k=0;k<m;k++){
      double vr=nearbyint((double)spec[2*k]*sc), vi=nearbyint(-(double)spec[2*k+1]*sc);
      if(vr>32767.0) vr=32767.0; else if(vr<-32767.0) vr=-32767.0;
      if(vi>32767.0) vi=32767.0; else if(vi<-32767.0) vi=-32767.0;
      qr[k]=(int16_t)vr;
      qi[k]=(int16_t)vi;
    }
  }
  return (float)sc;
}

/* Each tier's template t: the in-band part of spec ([k0, khi), wrapped to cyclic slots
   k & (m - 1) when k0 > 0; for a Hermitian-packed spectrum with k0 == 0 the Nyquist value in
   DC's imaginary part is dropped), scaled to unit expected power in the band -- by the
   reference's band fraction, or the template's own without one. Nothing unscaled is kept: a
   later reference or offset change marks the template stale, and the caller loads it again. */
static int hmf_tier_restore(ap_hmf_plan *p,int i);
/* Tier tr's row of template t, in tr->scratch, from the template's spectrum. */
static void tier_row(const ap_hmf_plan *p,hmf_tier *tr,int t,const float *spec){
  double f=p->ref_on ? tr->ref_f : tr->fpow[t];
  double scale=f>0 ? 1/sqrt(f) : 0;
  if(tr->k0 == 0){
    for(size_t k=0;k<2*tr->m;k++) tr->scratch[k]=(float)(spec[k]*scale);
    if(p->is_dif && p->hermitian) tr->scratch[1]=0.0f;
  } else {
    const size_t khi = tier_khi(p,tr);
    const size_t len = khi > tr->k0 ? khi - tr->k0 : 0;
    if(len < tr->m) memset(tr->scratch,0,2*tr->m*sizeof(float));
    const size_t u0 = tr->k0 & (tr->m - 1);
    const size_t first = len < tr->m - u0 ? len : tr->m - u0;
    for(size_t k=0;k<2*first;k++)
      tr->scratch[2*u0 + k] = (float)(spec[2*tr->k0 + k]*scale);
    for(size_t k=0;k<2*(len - first);k++)
      tr->scratch[k] = (float)(spec[2*(tr->k0 + first) + k]*scale);
  }
}
/* Tier tr's template t from spec, into its plan, its Q15 rows and (with_g16) its FP16 gate. */
static int load_tier(ap_hmf_plan *p,hmf_tier *tr,int t,const float *spec,int with_g16){
  tier_row(p,tr,t,spec);
  if(ap_mf_holds_templates(tr->mf) && ap_mf_set_template(tr->mf,t,tr->scratch)) return -1;
  if(with_g16 && tr->g16 && ap_gate16_set_template(tr->g16,t,tr->scratch)) return -1;
  if(!ap_mf_holds_templates(tr->mf)) ap_mf_forget_made(tr->mf);
  if(tr->qtm)
    tr->qts[t]=hmf_q15_template_row(tr->scratch,tr->m,tr->qtm+(size_t)t*(2*tr->m+32));
  return 0;
}
/* What a plan that holds no spectra keeps of a later tier that screens in Q15: its Q15 rows, or
   (AP_HMF_HOLD_TAPS) nothing, and hmf_make_rows makes those its survivors need. */
static void tier_drop_later(ap_hmf_plan *p,int i){
  hmf_tier *tr=&p->tier[i];
  if(!p->lean || i==0 || !tr->mf || !tr->qrows) return;
  ap_mf_drop_templates(tr->mf);
  if(p->lean==AP_HMF_HOLD_TAPS){ ap_free(tr->qtm); ap_free(tr->qts); tr->qtm=NULL; tr->qts=NULL; }
}
/* Materialize tier i's own mf/g16/qtm/qts when it can no longer borrow owner->tier[j]. */
static int hmf_unshare_tier(ap_hmf_plan *p,int i){
  hmf_tier *tr=&p->tier[i];
  if(!tr->shared_tier) return 0;
  if(hmf_tier_alloc_own(p,i)) return -1;
  if(p->rows_slot>=0 && ap_mf_bind_rows(tr->mf,p->rows_slot)<0) return -1;
  tr->shared_tier=NULL;
  tr->dropped=1;
  tier_drop_later(p,i);
  if(p->q15){
    if(i==0) ap_mf_set_q15_margin(tr->mf,0);
    else {
      tr->q15=ap_mf_q15_lanes(tr->mf)>0;
      if(tr->q15) ap_mf_set_q15_margin(tr->mf,0);
    }
  }
  const unsigned char bits=(unsigned char)(HMF_PEND_MF | (tr->qrows ? HMF_PEND_Q15 : 0u)
                                           | (tr->g16 ? HMF_PEND_G16 : 0u));
  for(int d=0;d<p->nd;d++){
    if(p->dspec[d]) hmf_set_pending(tr,d,(unsigned char)(tr->pending[d] | bits));
  }
  return 0;
}

/* Resolve the tier store t_exec and threshold scale factor for unclustered execution of tier i.
   When sharing from owner, restores owner's tier if released and scales threshold sqrt(ref/own_ref). */
static int hmf_resolve_tier_exec(ap_hmf_plan *p,int i,hmf_tier **out_exec,float *out_scale){
  hmf_tier *tr=&p->tier[i];
  hmf_tier *t_exec=tr;
  float scale=1.0f;
  if(tr->shared_tier){
    if(!hmf_tier_can_share(p,tr)){
      if(hmf_unshare_tier(p,i)) return -1;
    } else {
      t_exec=tr->shared_tier;
      if(t_exec->dropped
         && hmf_tier_restore(p->shared_from,(int)(t_exec - p->shared_from->tier)))
        return -1;
      tr->dropped=0;
      scale=(float)sqrt((double)tr->ref_f/(double)t_exec->ref_f);
    }
  }
  if(t_exec==tr && tr->dropped && hmf_tier_restore(p,i)) return -1;
  hmf_claim_tier(p,tr,t_exec);
  *out_exec=t_exec;
  if(out_scale) *out_scale=scale;
  return 0;
}

/* Release a tier's own template copies and mark it DROPPED (restored lazily via hmf_tier_restore). */
static void hmf_tier_drop_own(hmf_tier *tr){
  if(!tr->shared_tier && tr->mf && !tr->dropped){
    ap_mf_drop_templates(tr->mf);
    ap_free(tr->qtm); ap_free(tr->qts); tr->qtm=NULL; tr->qts=NULL;
  }
  tr->dropped=1;
}

static int load_tiers(ap_hmf_plan *p,int t,const float *spec,int skip_tier0){
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    if(i==0 && skip_tier0 && !tr->g16 && !p->dump){
      hmf_tier_drop_own(tr);
      continue;
    }
    if(tr->shared_tier){
      if(hmf_tier_can_share(p,tr) && p->shared_from->tready[t]==1) continue;
      if(hmf_unshare_tier(p,i)) return -1;
    }
    /* a tier whose copies were freed holds the other templates again first */
    if(tr->dropped && hmf_tier_restore(p,i)) return -1;
    if(load_tier(p,tr,t,spec,1)) return -1;
  }
  return 0;
}

/* Template t's full-resolution spectrum, as it was set: read back, or made from its taps. */
static int hmf_read_template(const ap_hmf_plan *p,int t,float *spec){
  const int64_t row=t;
  return p->lean ? ap_taps_spectra(p->taps,&row,1,p->n,spec) : ap_mf_get_template(p->full,t,spec);
}
int ap_hmf_set_hold(ap_hmf_plan *p,int what){
  if(!p || what<AP_HMF_HOLD_SPECTRA || what>AP_HMF_HOLD_TAPS) return -1;
  if(what==p->lean) return 0;
  /* Only before any template is loaded: what a plan holds of one is settled when it is. */
  for(int t=0;t<p->nt;t++) if(p->tready[t]) return -1;
  if(!what || p->lean || !p->taps || p->is_dif || (p->shared_from && p->shared_from->lean!=what))
    return -1;
  p->lean=what;
  if(!p->shared_from) ap_mf_drop_templates(p->full);
  for(int i=0;i<p->ntiers;i++) tier_drop_later(p,i);
  return 0;
}
/* Tier i's per-template copies again after ap_hmf_release_unused freed them: every template
   loaded and current (tready 1) is scaled into the tier from the full-resolution templates
   the plan holds -- the half spectra (DIF), else the refine plan's rows read back as they
   were set -- with the reference and offsets it was loaded under (a change of either marks
   it stale), so each row is the one the tier held. The FP16 gate's copy was never freed. */
static int hmf_tier_restore(ap_hmf_plan *p,int i){
  hmf_tier *tr=&p->tier[i];
  if(!tr->dropped) return 0;
  if(tr->shared_tier){
    hmf_tier *dummy=NULL;
    return hmf_resolve_tier_exec(p,i,&dummy,NULL);
  }
  if(p->lean==AP_HMF_HOLD_TAPS && i>0 && tr->qrows){ tr->dropped=0; return 0; }
  if(ap_mf_hold_templates(tr->mf)) return -1;
  if(tr->qrows && !tr->qtm){
    tr->qtm=ap_alloc64((size_t)p->nt*(2*tr->m+32)*sizeof(int16_t));
    tr->qts=calloc((size_t)p->nt,sizeof(float));
    if(!tr->qtm||!tr->qts){
      ap_free(tr->qtm); ap_free(tr->qts); tr->qtm=NULL; tr->qts=NULL;
      return -1;
    }
  }
  const size_t rlen=p->is_dif ? p->k : p->n;
  const int use_half=p->is_dif && p->hermitian && p->tmpls_half;
  float *row=use_half ? NULL : ap_scratch64(2*rlen*sizeof(float));
  if(!use_half && !row) return -1;
  int rc=0;
  for(int t=0;t<p->nt && !rc;t++){
    if(p->tready[t]!=1) continue;
    const float *spec=row;
    if(use_half) spec=p->tmpls_half+(size_t)t*2*p->k;
    else if(hmf_read_template(p,t,row)){ rc=-1; break; }
    rc=load_tier(p,tr,t,spec,0);
  }
  ap_free(row);
  if(rc) return -1;
  tr->dropped=0;
  tier_drop_later(p,i);
  return 0;
}

/* Whether tier i reads its own per-template copies in the configuration as it stands: unless
   shared screeners run the tier, a dump is written (it runs the tiers unclustered), or the
   tier is the last and the direct refine elects its lags on it. */
static int hmf_tier_reads_own(const ap_hmf_plan *p,int i){
  const int screened=(i==0 && p->tier0_clustered) || (i==1 && p->tier1_clustered);
  return !screened || p->dump || (i==p->ntiers-1 && p->direct && p->taps);
}

int ap_hmf_release_unused(ap_hmf_plan *p){
  if(!p) return 0;
  for(int i=0;i<p->ntiers && i<2;i++){
    hmf_tier *tr=&p->tier[i];
    if(tr->dropped || hmf_tier_reads_own(p,i)) continue;
    hmf_tier_drop_own(tr);
  }
  /* the shared screeners in the one form their tier runs */
  if(p->lean && p->q15 && p->tier0_clustered && ap_mf_holds_templates(p->tier0_mf))
    (void)ap_mf_keep_q15_only(p->tier0_mf);
  return 0;
}


/* What a tier's runs read and allocate, as hmf_run_body and its tier paths choose them; the
   paths that depend on the data (a Q15 tier's float fallback when few pairs reach it) are all
   allocated. */
int ap_hmf_reserve(ap_hmf_plan *p){
  if(!p) return -1;
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    const int last=(i==p->ntiers-1);
    // the shared screeners' tiers (hmf_run_tier0_clustered, hmf_run_tier1_clustered)
    if(i==0 && p->tier0_clustered && p->tier0_mf && p->q15
       && ap_mf_reserve(p->tier0_mf,AP_MF_RESERVE_Q15))
      return -1;
    if(i==0 && p->tier0_clustered && p->tier0_g16 && ap_gate16_reserve(p->tier0_g16,0))
      return -1;
    if(i==1 && p->tier1_clustered && p->tier1_mf && !(last && p->direct && p->taps)){
      if(p->tier1_g16 ? ap_gate16_reserve(p->tier1_g16,1)
                      : ap_mf_reserve(p->tier1_mf,AP_MF_RESERVE_PAIRS)) return -1;
    }
    if(!hmf_tier_reads_own(p,i)) continue;
    // a tier the run reads: resolved as the run resolves it (hmf_resolve_tier_exec)
    hmf_tier *x=NULL;
    if(hmf_resolve_tier_exec(p,i,&x,NULL)) return -1;
    if(i==0){
      const int screened=p->tier0_clustered;    /* the 1-tier direct refine's lag election */
      if(!screened && p->q15 && ap_mf_reserve(x->mf,AP_MF_RESERVE_Q15)) return -1;
      if(screened && ap_mf_reserve(x->mf,AP_MF_RESERVE_PAIRS)) return -1;
      if(x->g16 && ap_gate16_reserve(x->g16,0)) return -1;      /* the whole-tier FP16 gate */
    } else {
      const int ql=tr->q15 ? ap_mf_q15_lanes(x->mf) : 0;
      if(ql>0){
        if(!x->qtm && ap_mf_reserve(x->mf,AP_MF_RESERVE_Q15_PAIRS)) return -1;
      }
      if(x->g16 ? ap_gate16_reserve(x->g16,1)
                : ap_mf_reserve(x->mf,AP_MF_RESERVE_PAIRS)) return -1;
    }
    // the direct refine's coarse sub-window peaks (ap_mf_run_pairs_packed)
    if(last && p->direct && p->taps && ap_mf_reserve(x->mf,AP_MF_RESERVE_PAIRS)) return -1;
  }
  // the refine on the full-resolution plan (ap_mf_run_pairs_pooled; the DIF refine runs
  // template by template and reads no other copy)
  if(!p->is_dif && ap_mf_reserve(p->full,AP_MF_RESERVE_PAIRS)) return -1;
  return 0;
}

unsigned ap_hmf_released(const ap_hmf_plan *p){
  if(!p) return 0;
  unsigned bits=0;
  for(int i=0;i<p->ntiers;i++) if(p->tier[i].dropped) bits|=1u<<i;
  return bits;
}
int ap_hmf_set_reference(ap_hmf_plan *p,const float *power){
  if(!p) return -1;
  if(power){
    double total=0,low[AP_HMF_MAX_TIERS]={0};
    for(size_t k=0;k<p->k;k++){
      if(!isfinite(power[k]) || power[k]<0) return -1;
      total+=power[k];
      for(int i=0;i<p->ntiers;i++)
        if(k>=p->tier[i].k0 && k<tier_khi(p,&p->tier[i])) low[i]+=power[k];
    }
    if(total<=0) return -1;
    for(int i=0;i<p->ntiers;i++) p->tier[i].ref_f=(float)(low[i]/total);
    p->ref_on=1;
  } else p->ref_on=0;
  /* The tier templates already loaded were scaled for the old reference: stale until set
     again (a run over them fails rather than use the old scale). */
  ap_hmf_clear_tier0_clusters(p);
  ap_hmf_clear_tier1_clusters(p);
  for(int t=0;t<p->nt;t++) if(p->tready[t]==1){ p->tready[t]=2; p->nstale++; }
  return 0;
}
int ap_hmf_set_sparse(ap_hmf_plan *p,int on){
  if(!p) return -1;
  p->sparse=on?1:0;
  return 0;
}
static int set_data_tiers(ap_hmf_plan *p,int d,const float *spec,int eager){
  p->dspec[d]=spec; p->dready[d]=0;
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    const unsigned char qbit = hmf_tier_needs_q15(p,i) ? HMF_PEND_Q15 : 0u;
    const int is_screened = (i==0 && p->tier0_clustered) || (i==1 && p->tier1_clustered);
    if(i>=eager || (tr->shared_tier && !is_screened)){
      hmf_set_pending(tr,d,(unsigned char)(HMF_PEND_MF | (tr->g16 ? HMF_PEND_G16 : 0u) | qbit));
      continue;
    }
    if(i==0 && tr->g16 && !p->q15){
      if(ingest_tier_data(p,tr,d,spec,0,1)) return -1;
      hmf_set_pending(tr,d,HMF_PEND_MF);
      continue;
    }
    if(i==0 && p->q15 && tr->g16){
      if(ingest_tier_data(p,tr,d,spec,1,0)) return -1;
      hmf_set_pending(tr,d,HMF_PEND_G16);
      continue;
    }
    if(ingest_tier_data(p,tr,d,spec,1,1)) return -1;
    hmf_set_pending(tr,d,qbit);
  }
  return 0;
}
/* A series call is over: its blocks are not data rows a later call may run on. Rows 0..g-1
   drop the caller's samples and the call's spectra (rows set with ap_hmf_set_data keep
   theirs only where no block replaced them), so a run on them fails until data are set again
   (ap_hmf_run) rather than read what the tiers last held: an earlier block, or, in a screener
   bank set since, rows never written. */
static void hmf_series_done(ap_hmf_plan *p,int g){
  const size_t row=2*p->n;
  for(int j=0;j<g && j<p->nd;j++){
    p->dtime[j]=NULL;
    if(p->dspec[j] && !(p->dcopy && p->dspec[j]==p->dcopy+(size_t)j*row)){
      p->dspec[j]=NULL; p->dready[j]=0;
    }
  }
}
int ap_hmf_set_data(ap_hmf_plan *p,int d,const float *spec){
  if(!p||d<0||d>=p->nd||!spec) return -1;
  /* The plan owns what it reads: the refine ingests the full spectrum lazily, long
     after this returns, so it is copied here (as the flat plan copies), not kept as the
     caller's pointer -- a caller that reused its buffer changed the refine's data. */
  const size_t row=2*p->n;
  if(!p->dcopy){
    p->dcopy=ap_alloc64((size_t)p->nd*row*sizeof(float));
    if(!p->dcopy) return -1;
  }
  float *own=p->dcopy+(size_t)d*row;
  memcpy(own,spec,row*sizeof(float));
  p->dmirrored[d]=1;
  /* The rows the tiers and the refine read are a call's: the next run fills them from own. */
  return set_data_tiers(p,d,own,0);
}
static int set_template_impl(ap_hmf_plan *p,int t,const float *spec,int skip_tier0){
  if(!p||t<0||t>=p->nt||!spec) return -1;
  if(p->shared_from && p->shared_from->lean!=p->lean) return -1;
  if(p->tier0_clustered) ap_hmf_clear_tier0_clusters(p);
  if(p->tier1_clustered) ap_hmf_clear_tier1_clusters(p);
  const int shared_loaded=p->shared_from && p->shared_from->tready[t]!=0
                          && p->shared_from->hermitian==p->hermitian
                          && (!p->is_dif || !p->hermitian || p->tmpls_half==p->shared_from->tmpls_half);
  if(p->is_dif){
    if(p->hermitian){
      if(!shared_loaded){
        if(!p->tmpls_half) return -1;
        if(spec!=p->tmpls_half+(size_t)t*2*p->k)
          memcpy(p->tmpls_half+(size_t)t*2*p->k,spec,2*p->k*sizeof(float));
      }
    } else if(!shared_loaded){
      if(ap_mf_hold_templates(p->full) || ap_mf_set_template(p->full,t,spec)) return -1;
    }
  } else {
    if(!shared_loaded && !p->lean && ap_mf_set_template(p->full,t,spec)) return -1;
  }
  double total=0,low[AP_HMF_MAX_TIERS]={0};
  if(p->is_dif && p->hermitian){
    double dc_pow=(double)spec[0]*(double)spec[0];
    double nyq_pow=(double)spec[1]*(double)spec[1];
    double pos_pow=0.0;
    for(size_t k=1;k<p->k;k++){
      double re=spec[2*k],im=spec[2*k+1];
      double pwr=re*re+im*im;
      pos_pow+=pwr;
      for(int i=0;i<p->ntiers;i++)
        if(k>=p->tier[i].k0 && k<tier_khi(p,&p->tier[i])) low[i]+=pwr;
    }
    total=dc_pow+nyq_pow+2.0*pos_pow;
    for(int i=0;i<p->ntiers;i++) if(p->tier[i].k0==0) low[i]+=dc_pow;
  } else {
    for(size_t k=0;k<p->k;k++){
      double re=spec[2*k],im=spec[2*k+1],power=re*re+im*im;
      total+=power;
      for(int i=0;i<p->ntiers;i++)
        if(k>=p->tier[i].k0 && k<tier_khi(p,&p->tier[i])) low[i]+=power;
    }
  }
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    tr->fpow[t]=total>0 ? (float)(low[i]/total) : 0;
  }
  if(p->tready[t]==2 && p->nstale>0) p->nstale--;
  p->tready[t]=1;
  return load_tiers(p,t,spec,skip_tier0);
}
int ap_hmf_set_template(ap_hmf_plan *p,int t,const float *spec){
  return set_template_impl(p,t,spec,0);
}
int ap_hmf_set_template_opts(ap_hmf_plan *p,int t,const float *spec,int skip_tier0){
  return set_template_impl(p,t,spec,skip_tier0);
}

static void hmf_free_tier0_clusters(ap_hmf_plan *p){
  if(!p) return;
  if(p->tier0_mf){ ap_mf_destroy(p->tier0_mf); p->tier0_mf=NULL; }
  if(p->tier0_g16){ ap_gate16_destroy(p->tier0_g16); p->tier0_g16=NULL; }
  ap_free(p->tier0_off); p->tier0_off=NULL;
  ap_free(p->tier0_members); p->tier0_members=NULL;
  ap_free(p->tier0_uncl_pend); p->tier0_uncl_pend=NULL;
  ap_free(p->cluster_marks); p->cluster_marks=NULL;
  p->tier0_clustered=0;
  p->tier0_nt=0;
  p->tier0_lag_pad=0;
}

static void hmf_free_tier1_clusters(ap_hmf_plan *p){
  if(!p) return;
  if(p->tier1_mf){ ap_mf_destroy(p->tier1_mf); p->tier1_mf=NULL; }
  if(p->tier1_g16){ ap_gate16_destroy(p->tier1_g16); p->tier1_g16=NULL; }
  ap_free(p->tier1_qtm); p->tier1_qtm=NULL;
  ap_free(p->tier1_qts); p->tier1_qts=NULL;
  ap_free(p->tier1_off); p->tier1_off=NULL;
  ap_free(p->tier1_members); p->tier1_members=NULL;
  ap_free(p->tier1_map); p->tier1_map=NULL;
  ap_free(p->tier1_uncl_pend); p->tier1_uncl_pend=NULL;
  p->tier1_clustered=0;
  p->tier1_nt=0;
  p->tier1_lag_pad=0;
}

static int hmf_sync_unclustered_tier(ap_hmf_plan *p,int i,int d0,int nd){
  unsigned char *pend = (i==0) ? p->tier0_uncl_pend : p->tier1_uncl_pend;
  if(!pend || p->ntiers<=i) return 0;
  hmf_tier *tr=&p->tier[i];
  hmf_tier *t_exec=NULL;
  for(int d=d0;d<d0+nd;d++){
    if(pend[d]){
      if(p->dspec[d]){
        if(!t_exec && hmf_resolve_tier_exec(p,i,&t_exec,NULL)) return -1;
        const int to_mf=(p->q15 || !t_exec->g16 || !(tr->pending[d] & HMF_PEND_MF)) ? 1 : 0;
        if(ingest_tier_data_target_exec(p,tr,t_exec,d,p->dspec[d],to_mf,1)) return -1;
      }
      pend[d]=0;
    }
  }
  return 0;
}

/* Bring the own copies of tier i (0 or 1, which has screeners) up to date for data rows
   [d0, d0 + nd) before the tier runs on them (a call on part of the templates, or a dump). A row
   still pending for the tier is ingested now: ingest_tier_data writes a screened tier's screener
   bank and marks the row for the own copies, which the sync then writes. Left to the lazy ingest
   inside the run, the row would reach only the screener bank, and the tier would read whatever
   its own copies held: an earlier block's data, or memory never written. */
static int hmf_sync_unclustered(ap_hmf_plan *p,int i,int d0,int nd){
  hmf_tier *tr=&p->tier[i];
  for(int d=d0;tr->npending && d<d0+nd;d++){
    const unsigned char bits=(unsigned char)(tr->pending[d] & (HMF_PEND_MF | HMF_PEND_G16));
    if(!bits || !p->dspec[d]) continue;
    if(ingest_tier_data(p,tr,d,p->dspec[d],(bits & HMF_PEND_MF)!=0,(bits & HMF_PEND_G16)!=0))
      return -1;
    hmf_set_pending(tr,d,(unsigned char)(tr->pending[d] & ~bits));
  }
  return hmf_sync_unclustered_tier(p,i,d0,nd);
}

void ap_hmf_clear_tier0_clusters(ap_hmf_plan *p){
  if(!p || !p->tier0_clustered) return;
  /* Tier-1 sub-screeners are only valid nested inside an active Tier-0 partition: a firing
     Tier-1 screener passes all its members on, which equals the unclustered tier only when
     each of them came out of the same firing Tier-0 screener. */
  ap_hmf_clear_tier1_clusters(p);
  hmf_free_tier0_clusters(p);
  hmf_rows_stale(p);
}

void ap_hmf_clear_tier1_clusters(ap_hmf_plan *p){
  if(!p || !p->tier1_clustered) return;
  hmf_free_tier1_clusters(p);
  hmf_rows_stale(p);
}

int ap_hmf_tier0_cluster_count(const ap_hmf_plan *p){
  return (p && p->tier0_clustered) ? p->tier0_nt : 0;
}

int ap_hmf_tier1_cluster_count(const ap_hmf_plan *p){
  return (p && p->tier1_clustered) ? p->tier1_nt : 0;
}

/* Whether (offsets, members) is a partition of [0, nt) into nc nonempty clusters: CSR offsets
   from 0 to nt, strictly increasing, and every template exactly once. */
static int hmf_valid_partition(int nt,int nc,const int *offsets,const int *members){
  if(nc<1 || nc>nt || offsets[0]!=0 || offsets[nc]!=nt) return 0;
  unsigned char *seen=calloc((size_t)nt,1);
  if(!seen) return 0;
  int ok=1;
  for(int c=0;ok && c<nc;c++){
    if(offsets[c]>=offsets[c+1]){ ok=0; break; }
    for(int m=offsets[c];m<offsets[c+1];m++){
      const int t=members[m];
      if(t<0 || t>=nt || seen[t]){ ok=0; break; }
      seen[t]=1;
    }
  }
  ap_free(seen);
  return ok;
}

/* The coarse plans of a screener bank at band m: a pair-batched FP32 plan where nc fills a
   vector and m is within the pair-batch limit (as hmf_create_tier sizes a tier's; Tier 1 runs
   on listed pairs only, so holds the template-major rows alone: kind), else a plain one, and the FP16 gate where this build has it. Every screener spectrum is loaded. */
static int hmf_cluster_plans(ap_hmf_plan *p,size_t m,int nc,const float *specs,int kind,
                             ap_mf_plan **out_mf,void **out_g16){
  const long pbmax=ap_env_int("MF_PBMAX",-1);
  const int lw=ap_lane_width();
  const size_t pblim=pbmax>=0 ? (size_t)pbmax : (lw>=16 ? 1024u : 512u);
  const size_t min_ntmpl=(lw>0) ? (size_t)lw : 16u;
  ap_mf_plan *cmf=NULL;
  if((size_t)nc>=min_ntmpl && m<=pblim) cmf=ap_mf_create_borrowing(m,p->nd,nc,kind);
  if(!cmf) cmf=ap_mf_create_borrowing(m,p->nd,nc,AP_MF_PLAIN);
  void *cg16=ap_gate16_available() ? ap_gate16_create(m,p->nd,nc) : NULL;
  int ok = cmf && (!ap_gate16_available() || cg16);
  for(int c=0;ok && c<nc;c++){
    const float *cspec=specs+(size_t)c*2*m;
    if(ap_mf_set_template(cmf,c,cspec) || (cg16 && ap_gate16_set_template(cg16,c,cspec))) ok=0;
  }
  if(!ok){
    if(cmf) ap_mf_destroy(cmf);
    if(cg16) ap_gate16_destroy(cg16);
    return -1;
  }
  if(p->q15) ap_mf_set_q15_margin(cmf,0);
  *out_mf=cmf;
  *out_g16=cg16;
  return 0;
}

int ap_hmf_set_tier0_clusters(ap_hmf_plan *p,int nc,const float *specs,
                              const int *offsets,const int *members,int lag_pad){
  if(!p || p->ntiers<1 || p->hermitian || !specs || !offsets || !members) return -1;
  if(lag_pad<0 || (size_t)lag_pad>=p->tier[0].m) return -1;
  if(!hmf_valid_partition(p->nt,nc,offsets,members)) return -1;

  ap_hmf_clear_tier0_clusters(p);

  ap_mf_plan *cmf=NULL;
  void *cg16=NULL;
  if(hmf_cluster_plans(p,p->tier[0].m,nc,specs,AP_MF_PAIRBATCH,&cmf,&cg16)) return -1;
  int *coff=malloc((size_t)(nc+1)*sizeof(int));
  int *cmem=malloc((size_t)p->nt*sizeof(int));
  unsigned char *cpend=calloc((size_t)p->nd,1);
  uint64_t *cmarks=calloc(((size_t)p->nt+63)/64,sizeof(uint64_t));
  if(!coff || !cmem || !cpend || !cmarks){
    ap_mf_destroy(cmf);
    if(cg16) ap_gate16_destroy(cg16);
    ap_free(coff); ap_free(cmem); ap_free(cpend); ap_free(cmarks);
    return -1;
  }
  memcpy(coff,offsets,(size_t)(nc+1)*sizeof(int));
  memcpy(cmem,members,(size_t)p->nt*sizeof(int));
  p->tier0_mf=cmf;
  p->tier0_g16=cg16;
  p->tier0_off=coff;
  p->tier0_members=cmem;
  p->tier0_uncl_pend=cpend;
  p->cluster_marks=cmarks;
  p->tier0_nt=nc;
  p->tier0_lag_pad=lag_pad;
  p->tier0_clustered=1;

  hmf_rows_stale(p);
  return 0;
}

int ap_hmf_set_tier1_clusters(ap_hmf_plan *p,int nc,const float *specs,
                              const int *offsets,const int *members,int lag_pad){
  if(!p || p->ntiers<2 || p->hermitian || !specs || !offsets || !members) return -1;
  if(lag_pad<0 || (size_t)lag_pad>=p->tier[1].m) return -1;
  if(p->lean || !p->tier0_clustered || !hmf_valid_partition(p->nt,nc,offsets,members)) return -1;
  /* Every Tier-1 cluster must lie inside one Tier-0 cluster (see ap_hmf_clear_tier0_clusters). */
  int *t0of=malloc((size_t)p->nt*sizeof(int));
  if(!t0of) return -1;
  for(int c=0;c<p->tier0_nt;c++)
    for(int u=p->tier0_off[c];u<p->tier0_off[c+1];u++) t0of[p->tier0_members[u]]=c;
  int nested=1;
  for(int c=0;nested && c<nc;c++)
    for(int u=offsets[c]+1;u<offsets[c+1];u++)
      if(t0of[members[u]]!=t0of[members[offsets[c]]]){ nested=0; break; }
  ap_free(t0of);
  if(!nested) return -1;

  ap_hmf_clear_tier1_clusters(p);

  const size_t m1=p->tier[1].m;
  ap_mf_plan *cmf=NULL;
  void *cg16=NULL;
  if(hmf_cluster_plans(p,m1,nc,specs,AP_MF_PAIRBATCH_SPARSE,&cmf,&cg16)) return -1;
  const int want_q15=ap_mf_q15_lanes(cmf)>0;
  int16_t *cqtm=want_q15 ? ap_alloc64((size_t)nc*(2*m1+32)*sizeof(int16_t)) : NULL;
  float *cqts=want_q15 ? calloc((size_t)nc,sizeof(float)) : NULL;
  int *coff=malloc((size_t)(nc+1)*sizeof(int));
  int *cmem=malloc((size_t)p->nt*sizeof(int));
  int *cmap=malloc((size_t)p->nt*sizeof(int));
  unsigned char *cpend=calloc((size_t)p->nd,1);
  if((want_q15 && (!cqtm || !cqts)) || !coff || !cmem || !cmap || !cpend){
    ap_mf_destroy(cmf);
    if(cg16) ap_gate16_destroy(cg16);
    ap_free(cqtm); ap_free(cqts); ap_free(coff); ap_free(cmem); ap_free(cmap); ap_free(cpend);
    return -1;
  }
  for(int c=0;c<nc;c++){
    if(cqtm) cqts[c]=hmf_q15_template_row(specs+(size_t)c*2*m1,m1,cqtm+(size_t)c*(2*m1+32));
    for(int u=offsets[c];u<offsets[c+1];u++) cmap[members[u]]=c;
  }
  memcpy(coff,offsets,(size_t)(nc+1)*sizeof(int));
  memcpy(cmem,members,(size_t)p->nt*sizeof(int));
  p->tier1_mf=cmf;
  p->tier1_g16=cg16;
  p->tier1_qtm=cqtm;
  p->tier1_qts=cqts;
  p->tier1_off=coff;
  p->tier1_members=cmem;
  p->tier1_map=cmap;
  p->tier1_uncl_pend=cpend;
  p->tier1_nt=nc;
  p->tier1_lag_pad=lag_pad;
  p->tier1_clustered=1;
  hmf_rows_stale(p);
  return 0;
}

/* The fewest pairs a later tier screens with the arbitrary-pair Q15 gather (ql lanes): it pools
   survivors across SIMD lanes without slab or template-group bucketing, and pays for its data
   quantisation once nfire exceeds one FP32 vector (ql/2). Below that the tier runs in FP32. */
static inline long hmf_min_q15_pairs(int ql){ return ql > 1 ? ql / 2 + 1 : 1; }
/* Whether a tier with Q15 rows (ql lanes) screens npairs pairs with them: by the count, or
   because the plan holds no others (ap_hmf_set_hold_spectra). */
static inline int hmf_use_q15(const hmf_tier *tr,const ap_mf_plan *mf,int ql,int npairs){
  return ql>0 && ((tr->q15 && npairs>=hmf_min_q15_pairs(ql)) || !ap_mf_holds_templates(mf));
}

static int hmf_run_tier0_clustered(ap_hmf_plan *p,hmf_ws *ws,int d0,int nd,int fast_sparse,size_t nb,
                                   ap_peak *peaks,int *counts,size_t start,size_t end,
                                   const int **out_fire_d,const int **out_fire_t,int *out_nfire);
static int hmf_run_tier1_clustered(ap_hmf_plan *p,hmf_ws *ws,int d0,int fast_sparse,size_t nb,
                                   ap_peak *peaks,int *counts,size_t start,size_t end,
                                   const int *in_d,const int *in_t,int nin,
                                   const int **out_fire_d,const int **out_fire_t,int *out_nfire);

static void hmf_ensure_fwd_batch(ap_hmf_plan *p,int is_real){
  ap_hmf_plan *base=p->shared_from ? p->shared_from : p;
  const size_t n=base->n;
  const size_t pblim=hmf_fwd_pb_limit(base);
  if(is_real){
    if(!base->fwd_real_batch && base->half_fft && n>=128 && n/2<=pblim)
      base->fwd_real_batch=ap_create_pairbatch_like(base->full_fft,n/2);
    p->fwd_real_batch=base->fwd_real_batch;
  } else {
    if(!base->fwd_cplx_batch && base->full_fft && n>=64 && n<=pblim)
      base->fwd_cplx_batch=ap_create_pairbatch_like(base->full_fft,n);
    p->fwd_cplx_batch=base->fwd_cplx_batch;
  }
}

int ap_hmf_set_real_series(ap_hmf_plan *p,int on){
  if(!p) return -1;
  ap_hmf_plan *base=p->shared_from ? p->shared_from : p;
  if(on){
    if(!base->half_fft){
      const size_t h=base->n/2;
      if(base->n<4 || !ap_supported(h)) return -1;
      base->half_fft=ap_create_like(base->full_fft,h);     /* shared with child plans */
      base->rtw=malloc(2*(h+1)*sizeof(float));
      if(!base->half_fft||!base->rtw){
        if(base->half_fft) ap_destroy(base->half_fft);
        ap_free(base->rtw); base->half_fft=NULL; base->rtw=NULL; return -1;
      }
      for(size_t k=0;k<=h;k++){
        const double a=2.0*3.14159265358979323846*(double)k/(double)base->n;
        base->rtw[2*k]=(float)cos(a); base->rtw[2*k+1]=(float)sin(a);
      }
      if(h>=64 && h<=hmf_fwd_pb_limit(base))
        base->fwd_real_batch=ap_create_pairbatch_like(base->full_fft,h);
    }
    p->half_fft=base->half_fft;
    p->rtw=base->rtw;
    p->fwd_real_batch=base->fwd_real_batch;
  }
  p->real_series=on?1:0;
  if(!p->real_stride) p->real_stride=1;
  return 0;
}
int ap_hmf_set_real_stride(ap_hmf_plan *p,size_t stride){
  if(!p || stride<1 || stride>2) return -1;
  p->real_stride=stride;
  return 0;
}

#include "hmf.h"

/* The real block at x[s0 .. s0+have) zero-padded to n and scaled by 1/n, transformed into
   non-negative bins 0 .. n/2 of sp: the n reals read as n/2 complex z, Z = FFT_{n/2}(z), then
   X[k] = E[k] + W^k O[k] for k = 0 .. n/2. Negative bins are mirrored lazily on blocks that
   take the transform refine (hmf_refine_fft). */
static int hmf_forward_real(ap_hmf_plan *p,const float *x,size_t s0,size_t have,float *sp){
  const size_t n=p->n;
  const float inv=1.0f/(float)n;
  const size_t st=p->real_stride ? p->real_stride : 1;
  float * restrict Z=hmf_ws_work(hmf_ws_get(),HMF_WORK_FORWARD,n);     /* the h-point transform */
  if(!Z) return -1;
  ap_fft_forward_scaled(p->half_fft,have ? x+s0*st : x,have,st,inv,Z);
  ap_real_split_pos_on(p->half_fft,Z,p->rtw,n,sp);
  return 0;
}

/* Transform blocks start[b0 .. b0+g) of series into p->spec slots 0 .. g-1 and ingest tier 0. */
static int hmf_forward_slab(ap_hmf_plan *p,const float *series,size_t nseries,
                            const size_t *start,int b0,int g){
  const size_t n=p->n;
  const size_t sstride=2*n+16;
  hmf_ensure_fwd_batch(p,p->real_series);
  const size_t st_real = p->real_stride ? p->real_stride : 1;
  const int w_real = p->fwd_real_batch ? ap_plan_lanes(p->fwd_real_batch) : 0;
  const int use_real_batch = (w_real > 0 && n <= 4096);
  if(p->real_series && p->fwd_real_batch && use_real_batch){
    const int W = w_real;
    const size_t st = st_real;
    const float inv = 1.0f/(float)n;
    for(int j=0; j<g; j+=W){
      const int cnt = g-j<W ? g-j : W;
      const float *srcs[AP_MAX_LANES];
      size_t haves[AP_MAX_LANES];
      float *outs[AP_MAX_LANES];
      for(int l=0; l<cnt; l++){
        const size_t s0=start[b0+j+l];
        size_t have = s0<nseries ? nseries-s0 : 0;
        if(have>n) have=n;
        srcs[l]=have ? series+s0*st : series;
        haves[l]=have;
        outs[l]=p->spec+(size_t)(j+l)*sstride;
      }
      if(ap_fft_real_batch(p->fwd_real_batch,srcs,haves,st,cnt,inv,p->rtw,0,outs)<0) return -1;
      for(int l=0; l<cnt; l++){
        p->dmirrored[j+l]=0;
        if(set_data_tiers(p,j+l,outs[l],1)) return -1;
        p->dtime[j+l]=haves[l] ? srcs[l] : NULL; p->dhave[j+l]=haves[l];
      }
    }
  } else if(!p->real_series && p->fwd_cplx_batch){
    /* Band-limited/Hermitian plans (is_dif) and direct time-domain refine plans read only
       [0, n/2) in coarse gates, lazily completing [0, n) in hmf_refine_fft only on blocks whose
       survivor needs full-spectrum FFT refine. Unpacked FFT-refine plans emit all n bins in the
       SIMD batch to avoid per-block scalar re-transforms and keep refine calibration clean. */
    const int W = ap_plan_lanes(p->fwd_cplx_batch);
    const float inv = 1.0f/(float)n;
    const int half_prefix = n>=256u && (p->is_dif || (p->direct && p->taps));
    const size_t out_bins = half_prefix ? n/2u : n;
    const unsigned char full_done = half_prefix ? 0u : 1u;
    for(int j=0; j<g; j+=W){
      const int cnt = g-j<W ? g-j : W;
      const float *srcs[AP_MAX_LANES];
      size_t haves[AP_MAX_LANES];
      float *outs[AP_MAX_LANES];
      for(int l=0; l<cnt; l++){
        const size_t s0=start[b0+j+l];
        size_t have = s0<nseries ? nseries-s0 : 0;
        if(have>n) have=n;
        srcs[l]=have ? series+2*s0 : series;
        haves[l]=have;
        outs[l]=p->spec+(size_t)(j+l)*sstride;
      }
      if(ap_fft_forward_batch_prefix(p->fwd_cplx_batch,srcs,haves,cnt,inv,out_bins,outs)<0)
        return -1;
      for(int l=0; l<cnt; l++){
        p->dmirrored[j+l]=full_done;
        if(set_data_tiers(p,j+l,outs[l],1)) return -1;
        p->dtime[j+l]=haves[l] ? srcs[l] : NULL; p->dhave[j+l]=haves[l];
      }
    }
  } else for(int j=0;j<g;j++){
    const size_t s0=start[b0+j];
    size_t have = s0<nseries ? nseries-s0 : 0;
    if(have>n) have=n;
    if(p->real_series){
      /* A real series: the half-size transform (half-spectrum; negative bins mirrored lazily
         on transform refine), with real block samples kept for direct refine. */
      const size_t st=p->real_stride ? p->real_stride : 1;
      float *sp=p->spec+(size_t)j*sstride;
      if(hmf_forward_real(p,series,s0,have,sp)) return -1;
      p->dmirrored[j]=0;
      if(set_data_tiers(p,j,sp,1)) return -1;
      p->dtime[j]=have ? series+s0*st : NULL; p->dhave[j]=have;
      continue;
    }
    /* pycbc's inverse is unnormalised and so is matchedfilter's, so the
       caller's convention of pre-dividing the block spectrum by n is kept.
       Doing it on the way IN rather than to the result folds it into a copy
       that has to happen anyway and removes a separate pass over 2n floats
       -- 12% of the per-block cost, which is itself 12% of the total at 37
       templates.  n is a power of two, so 1/n is exact and the transform is
       linear: scaling before is bit-for-bit the same as scaling after, which
       the fixtures check by reproducing pycbc's SNRs to 0.0e+00. */
    float *const sp=p->spec+(size_t)j*sstride;
    ap_fft_forward_scaled(p->full_fft,have ? series+2*s0 : series,2*have,1,1.0f/(float)n,sp);
    p->dmirrored[j]=1;
    if(set_data_tiers(p,j,sp,1)) return -1;
    p->dtime[j]=have ? series+2*s0 : NULL; p->dhave[j]=have;
    /* The full spectrum is NOT ingested here.  Only the coarse band is read
       by every pair; the full one is read only when a pair fires, which at
       threshold 5.5 is 0.1% of pairs and so about 4% of blocks.  Ingesting
       it eagerly costs 0.4-1.0 us a block for nothing on the rest.  What
       forced it was that one staging buffer was reused by the next block,
       so set_data's retained pointer went stale; giving the group a buffer
       per slot removes that and lets ap_hmf_run's existing lazy path do it
       on demand.  dready stays 0 to say so. */
  }
  return 0;
}

/* ap_hmf_run on the rows a series call bound (hmf_bind_rows). */
static int hmf_run_bound(ap_hmf_plan *p,int d0,int nd,int t0,int nt,
                         size_t binsize,float threshold,
                         ap_peak *peaks,int *counts,size_t start,size_t end);

int ap_hmf_run_series(ap_hmf_plan *p,
                      const float *series,size_t nseries,
                      const size_t *start,const size_t *win_start,
                      const size_t *win_end,const unsigned *bin_phase,int nblocks,
                      int t0,int nt,size_t binsize,float threshold,
                      ap_peak *peaks,int *counts){
  if(!p||nblocks<1||nt<1||!binsize) return 0;
  if(!ap_range_ok(t0,nt,p->nt)) return -1;
  const unsigned long long call0=ap_ticks();
  const size_t nb0=hmf_nbins_phased(p,binsize,win_start[0],win_end[0],
                                    bin_phase?bin_phase[0]:0u);
  int total=0;
  hmf_ws *ws=hmf_ws_get();
  p->spec=hmf_ws_spec(ws,0,(size_t)p->dgroup*(2*p->n+16));
  if(!p->spec) return -1;
  if(hmf_bind_rows(p,0)){ p->spec=NULL; return -1; }
  ws->in_use++;
  /* Filter several blocks together where they share a window.  Blocks differ
     only at a segment's edges, so runs of equal windows are long. */
  for(int b0=0;b0<nblocks;){
    int g=1;
    while(g<p->dgroup && b0+g<nblocks
          && win_start[b0+g]==win_start[b0] && win_end[b0+g]==win_end[b0]) g++;
    if(hmf_forward_slab(p,series,nseries,start,b0,g)<0) goto fail;
    /* peaks is addressed at a single stride, so every window must produce the
       same bin count. A shorter one at a segment's edge does not: it writes
       where the next block's row begins and runs off the end of the caller's
       buffer -- heap corruption from ordinary overlap-save input, since edge
       blocks are exactly the ragged ones this call exists to accept.
       Refusing is the honest answer; the shape the API returns has one nbins
       in it and cannot express two. */
    for(int j=0;j<g;j++)
      if(hmf_nbins_phased(p,binsize,win_start[b0+j],win_end[b0+j],
                          bin_phase?bin_phase[b0+j]:0u)!=nb0){
        hmf_series_done(p,g);
        goto fail;
      }
    p->bph = bin_phase ? bin_phase+b0 : NULL;    /* rows 0..g-1 are blocks b0..b0+g-1 */
    int r=hmf_run_bound(p,0,g,t0,nt,binsize,threshold,
                     peaks+(size_t)b0*nt*nb0,counts?counts+(size_t)b0*nt:NULL,
                     win_start[b0],win_end[b0]);
    p->bph = NULL;
    hmf_series_done(p,g);                    /* the caller's series is not held past the call */
    if(r<0) goto fail;
    total+=r;
    b0+=g;
  }
  p->spec=NULL;
  hmf_unbind_rows(p);
  ws->in_use--;
  p->c_series += ap_ticks()-call0;
  return total;
fail:
  hmf_series_done(p,p->dgroup);
  p->spec=NULL;
  hmf_unbind_rows(p);
  ws->in_use--;
  return -1;
}

static int hmf_slab_len(const ap_hmf_sparse_job *jb,int b0,size_t nb0){
  int g=1;
  while(g<jb->p->dgroup && b0+g<jb->nblocks
        && jb->win_start[b0+g]==jb->win_start[b0]
        && jb->win_end[b0+g]==jb->win_end[b0]) g++;
  for(int j=0;j<g;j++)
    if(hmf_nbins_phased(jb->p,jb->binsize,jb->win_start[b0+j],jb->win_end[b0+j],
                        jb->bin_phase?jb->bin_phase[b0+j]:0u)!=nb0) return -1;
  return g;
}

static int hmf_forward_real_minibatch(ap_hmf_plan *p,const float *series,size_t nseries,
                                      const size_t *start,int b0,int j,int cnt){
  const size_t n=p->n;
  const size_t sstride=2u*n+16u;
  const size_t st=p->real_stride ? p->real_stride : 1u;
  const float inv=1.0f/(float)n;
  const float *srcs[AP_MAX_LANES];
  size_t haves[AP_MAX_LANES];
  float *outs[AP_MAX_LANES];
  for(int l=0;l<cnt;l++){
    const size_t s0=start[b0+j+l];
    size_t have = s0<nseries ? nseries-s0 : 0;
    if(have>n) have=n;
    srcs[l]=have ? series+s0*st : series;
    haves[l]=have;
    outs[l]=p->spec+(size_t)(j+l)*sstride;
  }
  const unsigned long long t0=ap_ticks();
  if(ap_fft_real_batch(p->fwd_real_batch,srcs,haves,st,cnt,inv,p->rtw,0,outs)<0) return -1;
  for(int l=0;l<cnt;l++){
    p->dmirrored[j+l]=0;
    if(set_data_tiers(p,j+l,outs[l],1)) return -1;
    p->dtime[j+l]=haves[l] ? srcs[l] : NULL;
    p->dhave[j+l]=haves[l];
  }
  p->c_series += ap_ticks()-t0;
  return 0;
}

/* Transform two packed strided real lanes (even/odd floats of one complex64 series) together
   while shared cache lines stay hot in L1/L2: identical block starts fuse into single-load
   ap_fft_quad_pair_batch calls, while unequal block starts interleave W-block mini-batches
   before either fine bank sweeps its template spectra. */
static int hmf_forward_slab_quad_pair(ap_hmf_plan *pa,const float *sa,
                                      const size_t *start_a,int b0a,int ga,
                                      ap_hmf_plan *pb,const float *sb,
                                      const size_t *start_b,int b0b,int gb,
                                      size_t nseries){
  const size_t na=pa->n, nb=pb->n;
  hmf_ensure_fwd_batch(pa,1);
  hmf_ensure_fwd_batch(pb,1);
  const int wa = (pa->fwd_real_batch && na<=4096) ? ap_plan_lanes(pa->fwd_real_batch) : 0;
  const int wb = (pb->fwd_real_batch && nb<=4096) ? ap_plan_lanes(pb->fwd_real_batch) : 0;
  if(na==nb && ga==gb && wa>=2 && wa==wb && (sb==sa+1 || sa==sb+1)
     && memcmp(start_a+b0a,start_b+b0b,(size_t)ga*sizeof(size_t))==0){
    const size_t sstride=2u*na+16u;
    const int H = wa / 2;
    const int swap = (sa == sb + 1);
    const float *zbase = swap ? sb : sa;
    const float inv = 1.0f/(float)na;
    for(int j=0;j<ga;j+=H){
      const int cnt = ga-j<H ? ga-j : H;
      const float *zsrcs[AP_MAX_LANES], *srca[AP_MAX_LANES], *srcb[AP_MAX_LANES];
      size_t haves[AP_MAX_LANES];
      float *outa[AP_MAX_LANES], *outb[AP_MAX_LANES];
      for(int l=0;l<cnt;l++){
        const size_t s0=start_a[b0a+j+l];
        size_t have = s0<nseries ? nseries-s0 : 0;
        if(have>na) have=na;
        zsrcs[l]=have ? zbase+2u*s0 : zbase;
        srca[l]=have ? sa+2u*s0 : sa;
        srcb[l]=have ? sb+2u*s0 : sb;
        haves[l]=have;
        outa[l]=pa->spec+(size_t)(j+l)*sstride;
        outb[l]=pb->spec+(size_t)(j+l)*sstride;
      }
      const unsigned long long t0=ap_ticks();
      if(ap_fft_quad_pair_batch(pa->fwd_real_batch,zsrcs,haves,cnt,inv,pa->rtw,
                                swap ? outb : outa,swap ? outa : outb)<0)
        return -1;
      const unsigned long long t1=ap_ticks();
      const unsigned long long dt = t1 - t0;
      pa->c_series += dt / 2u;
      pb->c_series += dt - dt / 2u;
      for(int l=0;l<cnt;l++){
        pa->dmirrored[j+l]=0;
        if(set_data_tiers(pa,j+l,outa[l],1)) return -1;
        pa->dtime[j+l]=haves[l] ? srca[l] : NULL; pa->dhave[j+l]=haves[l];
      }
      const unsigned long long t2=ap_ticks();
      pa->c_series += t2-t1;
      for(int l=0;l<cnt;l++){
        pb->dmirrored[j+l]=0;
        if(set_data_tiers(pb,j+l,outb[l],1)) return -1;
        pb->dtime[j+l]=haves[l] ? srcb[l] : NULL; pb->dhave[j+l]=haves[l];
      }
      pb->c_series += ap_ticks()-t2;
    }
    return 0;
  }
  if(wa>0 && wb>0 && (sb==sa+1 || sa==sb+1)){
    int ja=0, jb=0;
    while(ja<ga || jb<gb){
      if(ja<ga && (jb>=gb || start_a[b0a+ja]<=start_b[b0b+jb])){
        const int cnt = ga-ja<wa ? ga-ja : wa;
        if(hmf_forward_real_minibatch(pa,sa,nseries,start_a,b0a,ja,cnt)<0) return -1;
        ja+=cnt;
      } else {
        const int cnt = gb-jb<wb ? gb-jb : wb;
        if(hmf_forward_real_minibatch(pb,sb,nseries,start_b,b0b,jb,cnt)<0) return -1;
        jb+=cnt;
      }
    }
    return 0;
  }
  const unsigned long long t0=ap_ticks();
  if(hmf_forward_slab(pa,sa,nseries,start_a,b0a,ga)<0) return -1;
  const unsigned long long t1=ap_ticks();
  pa->c_series += t1-t0;
  if(hmf_forward_slab(pb,sb,nseries,start_b,b0b,gb)<0) return -1;
  pb->c_series += ap_ticks()-t1;
  return 0;
}

static int hmf_job_win_ok(const ap_hmf_sparse_job *jb,int b0,int g,size_t nb){
  for(int j=0;j<g;j++){
    if(jb->win_start[b0+j]!=jb->win_start[b0]
       || jb->win_end[b0+j]!=jb->win_end[b0]
       || hmf_nbins_phased(jb->p,jb->binsize,jb->win_start[b0+j],jb->win_end[b0+j],
                           jb->bin_phase?jb->bin_phase[b0+j]:0u)!=nb)
      return 0;
  }
  return 1;
}

static int hmf_run_sparse_slab(ap_hmf_sparse_job *jb,hmf_ws *ws,size_t *cap,int b0,int g,size_t nb0,
                               ap_peak *slab_pk,int *slab_cnt){
  ap_hmf_plan *p=jb->p;
  int *cnt_ptr = jb->counts ? jb->counts+(size_t)b0*(size_t)jb->nt : slab_cnt;
  const size_t wend = jb->win_end[b0]>p->n ? p->n : jb->win_end[b0];
  if(jb->counts && jb->win_start[b0]>=wend)
    memset(cnt_ptr,0,(size_t)g*(size_t)jb->nt*sizeof(int));
  const hmf_tier *ltr=&p->tier[p->ntiers-1];
  const long prev_passed=ltr->passed;
  const unsigned long long t_run=ap_ticks();
  p->sparse = jb->counts ? 1 : 2;
  p->bph = jb->bin_phase ? jb->bin_phase+b0 : NULL;
  const int r=hmf_run_bound(p,0,g,jb->t0,jb->nt,jb->binsize,jb->threshold,
                         slab_pk,cnt_ptr,jb->win_start[b0],jb->win_end[b0]);
  p->bph = NULL;
  p->sparse = 0;
  p->c_series += ap_ticks()-t_run;
  if(r<0) return -1;
  jb->total += r;
  const int nfire=(int)(ltr->passed-prev_passed);
  if(r>0 && nfire>0){
    const int *fire_d = ws->last_fire_d;
    const int *fire_t = ws->last_fire_t;
    if(!fire_d || !fire_t) return -1;
    for(int f=0;f<nfire;f++){
      const int d=fire_d[f], t=fire_t[f];
      const size_t lrow=(size_t)d*(size_t)jb->nt+(size_t)t;
      if(cnt_ptr[lrow]<=0) continue;
      const size_t grow=((size_t)b0+(size_t)d)*(size_t)jb->nt+(size_t)t;
      const ap_peak *row_pk=slab_pk+lrow*nb0;
      for(size_t b=0;b<nb0;b++){
        if(row_pk[b].index<0) continue;
        if(jb->out_count==*cap){
          const size_t ncap = *cap ? (*cap)*2u : 64u;
          int64_t *nf=realloc(jb->out_flat,ncap*sizeof(int64_t));
          int64_t *ni=realloc(jb->out_idx,ncap*sizeof(int64_t));
          float *nv=realloc(jb->out_val,2u*ncap*sizeof(float));
          if(!nf||!ni||!nv){
            if(nf) jb->out_flat=nf;
            if(ni) jb->out_idx=ni;
            if(nv) jb->out_val=nv;
            return -1;
          }
          jb->out_flat=nf; jb->out_idx=ni; jb->out_val=nv; *cap=ncap;
        }
        const size_t m=jb->out_count++;
        jb->out_flat[m]=(int64_t)(grow*nb0+b);
        jb->out_idx[m]=(int64_t)row_pk[b].index;
        jb->out_val[2u*m]=row_pk[b].re;
        jb->out_val[2u*m+1u]=row_pk[b].im;
      }
    }
  }
  return 0;
}

int ap_hmf_run_series_batch_sparse(ap_hmf_sparse_job *jobs,int njobs){
  if(!jobs || njobs<0) return -1;
  if(njobs==0) return 0;
  for(int i=0;i<njobs;i++){
    jobs[i].out_flat=NULL; jobs[i].out_idx=NULL; jobs[i].out_val=NULL;
    jobs[i].out_count=0; jobs[i].total=0;
  }
  size_t *nb0=calloc((size_t)njobs,sizeof(size_t));
  size_t *caps=calloc((size_t)njobs,sizeof(size_t));
  int *b0=calloc((size_t)njobs,sizeof(int));
  ap_peak *slab_pk=NULL;
  int *slab_cnt=NULL;
  hmf_ws *ws=NULL;
  int ws_held=0;
  if(!nb0||!caps||!b0) goto fail;

  size_t max_pk=1, max_cnt=1;
  for(int i=0;i<njobs;i++){
    const ap_hmf_sparse_job *jb=&jobs[i];
    if(!jb->p || jb->nt<1 || !jb->binsize || !ap_range_ok(jb->t0,jb->nt,jb->p->nt)) goto fail;
    if(jb->nblocks<1) continue;
    nb0[i]=hmf_nbins_phased(jb->p,jb->binsize,jb->win_start[0],jb->win_end[0],
                            jb->bin_phase?jb->bin_phase[0]:0u);
    if(!nb0[i]) goto fail;
    const size_t rc=(size_t)jb->p->dgroup*(size_t)jb->nt;
    if(nb0[i] > SIZE_MAX/sizeof(ap_peak)/rc) goto fail;
    if(rc*nb0[i]>max_pk) max_pk=rc*nb0[i];
    if(rc>max_cnt) max_cnt=rc;
  }
  slab_pk=ap_alloc64(max_pk*sizeof(ap_peak));
  slab_cnt=malloc(max_cnt*sizeof(int));
  if(!slab_pk||!slab_cnt) goto fail;

  ws=hmf_ws_get();
  if(!ws) goto fail;
  ws->in_use++;
  ws_held=1;

  for(int c0=0;c0<njobs;){
    int c1=c0+1;
    while(c1<njobs && jobs[c1].cluster_id==jobs[c0].cluster_id) c1++;
    if(c1==c0+1){
      ap_hmf_sparse_job *jb=&jobs[c0];
      ap_hmf_plan *p=jb->p;
      p->spec=hmf_ws_spec(ws,0,(size_t)p->dgroup*(2*p->n+16));
      if(!p->spec || hmf_bind_rows(p,0)) goto fail;
      for(int cur=0;cur<jb->nblocks;){
        const int g=hmf_slab_len(jb,cur,nb0[c0]);
        const unsigned long long t_fwd=ap_ticks();
        if(g<0 || hmf_forward_slab(p,jb->series,jb->nseries,jb->start,cur,g)<0){
          p->spec=NULL;
          goto fail;
        }
        p->c_series += ap_ticks()-t_fwd;
        const int rc=hmf_run_sparse_slab(jb,ws,&caps[c0],cur,g,nb0[c0],slab_pk,slab_cnt);
        for(int j=0;j<g;j++) p->dtime[j]=NULL;
        if(rc<0){ p->spec=NULL; goto fail; }
        cur+=g;
      }
      p->spec=NULL;
      hmf_unbind_rows(p);
    } else {
      for(;;){
        int lead=-1;
        uintptr_t min_pos=0;
        for(int k=c0;k<c1;k++){
          if(b0[k]>=jobs[k].nblocks) continue;
          const ap_hmf_plan *kp=jobs[k].p;
          const size_t eb=kp->real_series ? (kp->real_stride==2 ? 8u : 4u) : 8u;
          const uintptr_t pos=(uintptr_t)jobs[k].series + jobs[k].start[b0[k]]*eb;
          if(lead<0 || pos<min_pos){ lead=k; min_pos=pos; }
        }
        if(lead<0) break;
        ap_hmf_sparse_job *ljb=&jobs[lead];
        ap_hmf_plan *lp=ljb->p;
        const int g=hmf_slab_len(ljb,b0[lead],nb0[lead]);
        if(g<0) goto fail;

        /* Detect a paired strided quadrature lane on the same complex64 buffer so both lanes
           forward-transform per W-block mini-batch while cache lines are hot in L1/L2. */
        int qpeer=-1, qg=0;
        if(lp->real_series && lp->real_stride==2){
          const size_t a_hi=ljb->start[b0[lead]+g-1]+lp->n;
          size_t best_lo=0;
          for(int k=c0;k<c1;k++){
            if(k==lead || b0[k]>=jobs[k].nblocks) continue;
            ap_hmf_sparse_job *kjb=&jobs[k];
            ap_hmf_plan *kp=kjb->p;
            if(kp==lp || !kp->real_series || kp->real_stride!=2
               || kjb->nseries!=ljb->nseries
               || !(kjb->series==ljb->series+1 || ljb->series==kjb->series+1))
              continue;
            const size_t k_lo=kjb->start[b0[k]];
            if(k_lo>=a_hi) continue;
            const int kg=hmf_slab_len(kjb,b0[k],nb0[k]);
            if(kg<0) goto fail;
            if(kp->n==lp->n && kg==g
               && memcmp(kjb->start+b0[k],ljb->start+b0[lead],(size_t)g*sizeof(size_t))==0){
              qpeer=k; qg=kg;
              break;
            }
            if(qpeer<0 || k_lo<best_lo){
              qpeer=k; qg=kg; best_lo=k_lo;
            }
          }
        }

        lp->spec=hmf_ws_spec(ws,0,(size_t)lp->dgroup*(2*lp->n+16));
        if(!lp->spec || hmf_bind_rows(lp,0)) goto fail;
        if(qpeer>=0){
          ap_hmf_sparse_job *qjb=&jobs[qpeer];
          qjb->p->spec=hmf_ws_spec(ws,1,(size_t)qjb->p->dgroup*(2*qjb->p->n+16));
          if(!qjb->p->spec || hmf_bind_rows(qjb->p,1)) goto fail;
          if(hmf_forward_slab_quad_pair(lp,ljb->series,ljb->start,b0[lead],g,
                                        qjb->p,qjb->series,qjb->start,b0[qpeer],qg,
                                        ljb->nseries)<0) goto fail;
        } else {
          const unsigned long long t_fwd=ap_ticks();
          if(hmf_forward_slab(lp,ljb->series,ljb->nseries,ljb->start,b0[lead],g)<0) goto fail;
          lp->c_series += ap_ticks()-t_fwd;
        }

        for(int pass_q=0;pass_q<(qpeer>=0 ? 2 : 1);pass_q++){
          const int cur_idx = pass_q==0 ? lead : qpeer;
          const int cur_g   = pass_q==0 ? g : qg;
          ap_hmf_sparse_job *cjb=&jobs[cur_idx];
          ap_hmf_plan *cp=cjb->p;
          if(hmf_run_sparse_slab(cjb,ws,&caps[cur_idx],b0[cur_idx],cur_g,nb0[cur_idx],
                                 slab_pk,slab_cnt)<0){
            for(int j=0;j<cur_g;j++) cp->dtime[j]=NULL;
            if(pass_q==0 && qpeer>=0) for(int j=0;j<qg;j++) jobs[qpeer].p->dtime[j]=NULL;
            goto fail;
          }
          /* Share owner's L2-hot forward spectra with any cluster peer on identical block starts. */
          const size_t sstride=2u*cp->n+16u;
          const size_t cst=cp->real_stride ? cp->real_stride : 1u;
          for(int k=c0;k<c1;k++){
            if(k==lead || k==qpeer || b0[k]+cur_g>jobs[k].nblocks) continue;
            ap_hmf_sparse_job *kjb=&jobs[k];
            ap_hmf_plan *kp=kjb->p;
            const size_t kst=kp->real_stride ? kp->real_stride : 1u;
            if(kp->n!=cp->n || cur_g>kp->dgroup || kp->real_series!=cp->real_series || kst!=cst
               || ap_plan_lanes(kp->full_fft)!=ap_plan_lanes(cp->full_fft)
               || kjb->series!=cjb->series || kjb->nseries!=cjb->nseries) continue;
            if(!hmf_job_win_ok(kjb,b0[k],cur_g,nb0[k])) continue;
            if(memcmp(kjb->start+b0[k],cjb->start+b0[cur_idx],(size_t)cur_g*sizeof(size_t))!=0)
              continue;

            if(kp!=cp){
              const unsigned long long t_sh=ap_ticks();
              /* the lead has finished with the rows it ran on */
              if(hmf_bind_rows(kp,pass_q)) goto fail;
              for(int j=0;j<cur_g;j++){
                kp->dmirrored[j]=cp->dmirrored[j];
                if(set_data_tiers(kp,j,cp->spec+(size_t)j*sstride,1)){
                  for(int u=0;u<=j;u++){ kp->dtime[u]=NULL; kp->dspec[u]=NULL; kp->dready[u]=0; }
                  for(int u=0;u<cur_g;u++) cp->dtime[u]=NULL;
                  if(pass_q==0 && qpeer>=0) for(int u=0;u<qg;u++) jobs[qpeer].p->dtime[u]=NULL;
                  goto fail;
                }
                kp->dtime[j]=cp->dtime[j]; kp->dhave[j]=cp->dhave[j];
              }
              kp->c_series += ap_ticks()-t_sh;
            }
            const int rc=hmf_run_sparse_slab(kjb,ws,&caps[k],b0[k],cur_g,nb0[k],slab_pk,slab_cnt);
            if(kp!=cp){
              for(int j=0;j<cur_g;j++){
                cp->dmirrored[j] |= kp->dmirrored[j];
                kp->dtime[j]=NULL; kp->dspec[j]=NULL; kp->dready[j]=0;
              }
            }
            if(rc<0){
              for(int u=0;u<cur_g;u++) cp->dtime[u]=NULL;
              if(pass_q==0 && qpeer>=0) for(int u=0;u<qg;u++) jobs[qpeer].p->dtime[u]=NULL;
              goto fail;
            }
            b0[k]+=cur_g;
          }
          hmf_series_done(cp,cur_g);
          b0[cur_idx]+=cur_g;
        }
        lp->spec=NULL;
        if(qpeer>=0) jobs[qpeer].p->spec=NULL;
        /* all together: plans of the same templates share what is bound */
        for(int k=c0;k<c1;k++) hmf_unbind_rows(jobs[k].p);
      }
    }
    c0=c1;
  }
  for(int i=0;i<njobs;i++) if(jobs[i].p) hmf_series_done(jobs[i].p,jobs[i].p->dgroup);
  if(ws_held){ ws->in_use--; ws_held=0; }
  ap_free(slab_pk); ap_free(slab_cnt); ap_free(nb0); ap_free(caps); ap_free(b0);
  return 0;

fail:
  for(int i=0;i<njobs;i++){
    if(jobs[i].p){
      jobs[i].p->bph=NULL; jobs[i].p->sparse=0; jobs[i].p->spec=NULL;
      hmf_series_done(jobs[i].p,jobs[i].p->dgroup);
      hmf_unbind_rows(jobs[i].p);
    }
    ap_free(jobs[i].out_flat); ap_free(jobs[i].out_idx); ap_free(jobs[i].out_val);
    jobs[i].out_flat=NULL; jobs[i].out_idx=NULL; jobs[i].out_val=NULL;
    jobs[i].out_count=0; jobs[i].total=0;
  }
  if(ws_held){ ws->in_use--; ws_held=0; }
  ap_free(slab_pk); ap_free(slab_cnt); ap_free(nb0); ap_free(caps); ap_free(b0);
  return -1;
}

unsigned long long ap_hmf_series_ticks(const ap_hmf_plan *p){ return p ? p->c_series : 0; }

/* Template rows lent to mf, a plan of this one's that holds none (ap_mf_guest_templates): tier
   tr's, or the refine's (tr NULL), filled from the taps of the templates asked for, the oldest
   replaced first. of: the plan mf is part of, whose reference scales a tier's rows. */
typedef struct {
  ap_hmf_plan *of; hmf_tier *tr; ap_mf_plan *mf;
  float *spec;
  int k;                        /* rows lent; 0: mf holds its own templates */
  int loaded;                   /* loads so far: row loaded % k is the next filled */
  int t[AP_MAX_LANES*4];
} hmf_guests;
static int guests_begin(hmf_guests *g,ap_hmf_plan *of,hmf_tier *tr,ap_mf_plan *mf){
  g->of=of; g->tr=tr; g->mf=mf; g->k=g->loaded=0; g->spec=NULL;
  if(ap_mf_holds_templates(mf)) return 0;
  g->k=ap_mf_guest_templates(mf);
  g->spec=hmf_ws_work(hmf_ws_get(),HMF_WORK_TEMPLATE,2*of->n);
  return g->k>0 && g->k<=(int)(sizeof(g->t)/sizeof(g->t[0])) && g->spec ? 0 : -1;
}
static int guest_find(const hmf_guests *g,int t){
  for(int r=0;r<g->k && r<g->loaded;r++) if(g->t[r]==t) return r;
  return -1;
}
/* The row of mf template t is in: its own, or the guest row it is or is now put in. */
static int guest_row(hmf_guests *g,int t){
  if(!g->k) return t;
  int r=guest_find(g,t);
  if(r>=0) return r;
  r=g->loaded%g->k;
  if(hmf_read_template(g->of,t,g->spec)) return -1;
  if(g->tr) tier_row(g->of,g->tr,t,g->spec);
  if(ap_mf_set_template(g->mf,r,g->tr ? g->tr->scratch : g->spec)) return -1;
  g->t[r]=t; g->loaded++;
  return r;
}

/* ap_mf_run_pairs_packed on a tier whose templates may be guests: as many pairs at a time as
   have their templates in rows together. ts is rewritten. */
static int hmf_pairs_packed(hmf_guests *g,int d0,const int *ds,int *ts,int npairs,int t0,
                            size_t binsize,float thr,ap_peak *out,size_t nb,size_t lo,size_t hi){
  if(!g->k) return ap_mf_run_pairs_packed(g->mf,d0,ds,ts,npairs,t0,binsize,thr,out,lo,hi);
  int any=0;
  for(int j0=0;j0<npairs;){
    int j=j0;
    g->loaded=0;
    for(;j<npairs;j++){
      if(g->loaded==g->k && guest_find(g,t0+ts[j])<0) break;
      if((ts[j]=guest_row(g,t0+ts[j]))<0) return -1;
    }
    const int r=ap_mf_run_pairs_packed(g->mf,d0,ds+j0,ts+j0,j-j0,0,binsize,thr,
                                       out+(size_t)j0*nb,lo,hi);
    if(r<0) return -1;
    any|=r>0;
    j0=j;
  }
  return any;
}

static int hmf_refine_fft(ap_hmf_plan *p, const int *fire_d, const int *fire_t,
                      int d0, int t0, int nt, int nfire,
                      size_t binsize, float threshold,
                      ap_peak *peaks, int *counts, size_t start, size_t end){
  hmf_claim_full(p);
  if(nfire <= 0) return 0;
  /* Complete negative-frequency bins on any block whose survivor reaches FFT refine. */
  if(p->real_series){
    for(int j = 0; j < nfire; j++){
      const int idx = d0 + fire_d[j];
      if(!p->dmirrored[idx]){
        if(!p->dspec[idx]) return -1;
        ap_real_split_mirror_on(p->full_fft, (float *)p->dspec[idx], p->n);
        p->dmirrored[idx] = 1;
      }
    }
  } else if(!p->is_dif || p->hermitian){
    for(int j = 0; j < nfire; j++){
      const int idx = d0 + fire_d[j];
      if(!p->dmirrored[idx]){
        if(!p->dspec[idx]) return -1;
        float *sp = (float *)p->dspec[idx];
        if(p->dtime[idx] && p->dhave[idx] > 0)
          ap_fft_forward_scaled(p->full_fft, p->dtime[idx], 2 * p->dhave[idx], 1,
                                1.0f / (float)p->n, sp);
        else
          memset(sp, 0, 2 * p->n * sizeof(float));
        p->dmirrored[idx] = 1;
      }
    }
  }

  if(p->is_dif && p->hermitian){
    const size_t nb = hmf_nbins_phased(p, binsize, start, end, hmf_row_phase(p, d0 + fire_d[0]));
    const size_t K = p->k;
    const size_t N = p->n;
    int total = 0;

    for(int j = 0; j < nfire; j++){
      int d = fire_d[j];
      int t = fire_t[j];
      const size_t row = (size_t)d * nt + t;
      const float *sp = p->dspec[d0 + d];
      if(!sp) return -1;
      const float *tmpl = p->tmpls_half + (size_t)(t0 + t) * 2 * K;
      float *prod = p->prod_scratch;

      /* DC bin (k = 0): template DC is real in tmpl[0] */
      prod[0] = sp[0] * tmpl[0];
      prod[1] = sp[1] * tmpl[0];

      /* Nyquist bin (k = K): template Nyquist is real in tmpl[1] */
      prod[2 * K]     = sp[2 * K] * tmpl[1];
      prod[2 * K + 1] = sp[2 * K + 1] * tmpl[1];

      /* Positive bins k = 1 .. K - 1 */
      for(size_t k = 1; k < K; k++){
        float xr = sp[2 * k], xi = sp[2 * k + 1];
        float hr = tmpl[2 * k], hi = tmpl[2 * k + 1];
        prod[2 * k]     = xr * hr + xi * hi;
        prod[2 * k + 1] = xi * hr - xr * hi;
      }

      /* Negative bins k = K + 1 .. N - 1:
       * By Hermitian symmetry: H*[k] = H[N - k] = hr + j * hi */
      for(size_t k = K + 1; k < N; k++){
        size_t k_pos = N - k;
        float xr = sp[2 * k], xi = sp[2 * k + 1];
        float hr = tmpl[2 * k_pos], hi = tmpl[2 * k_pos + 1];
        prod[2 * k]     = xr * hr - xi * hi;
        prod[2 * k + 1] = xr * hi + xi * hr;
      }

      int c = 0;
      int r = ap_binmax(p->full_fft, prod, N, 1, binsize, threshold,
                        peaks + row * nb, &c, AP_BACKWARD, start, end,
                        p->bph ? p->bph + d0 + d : NULL);
      if(r < 0) return -1;
      if(counts) counts[row] = c;
      total += c;
    }
    return total;
  } else if(p->is_dif){
    for(int j = 0; j < nfire; j++){
      int d = fire_d[j];
      if(!p->dready[d0 + d]){
        const float *sp = p->dspec[d0 + d];
        if(!sp) return -1;
        if(ap_mf_set_data(p->full, 2 * (d0 + d), sp)) return -1;
        const float * restrict tw = p->twiddles;
        float * restrict d1 = p->tw_scratch;
        for(size_t k = 0; k < p->k; k++){
          float dr = sp[2 * k], di = sp[2 * k + 1];
          float wr = tw[2 * k], wi = tw[2 * k + 1];
          d1[2 * k]     = dr * wr - di * wi;
          d1[2 * k + 1] = dr * wi + di * wr;
        }
        if(ap_mf_set_data(p->full, 2 * (d0 + d) + 1, d1)) return -1;
        p->dready[d0 + d] = 1;
      }
    }

    const size_t nb = hmf_nbins_phased(p, binsize, start, end, hmf_row_phase(p, d0 + fire_d[0]));
    int total = 0;
    for(int j = 0; j < nfire; j++){
      const int d = fire_d[j], t = fire_t[j];
      const size_t row = (size_t)d * nt + t;
      int r = ap_mf_run_dif(p->full, 2 * (d0 + d), t0 + t, 1,
                            binsize, threshold, peaks + row * nb,
                            counts ? counts + row : NULL, start, end,
                            hmf_row_phase(p, d0 + d));
      if(r < 0) return -1;
      total += r;
    }
    return total;
  } else {
    for(int j = 0; j < nfire; j++){
      int d = fire_d[j];
      if(!p->dready[d0 + d]){
        if(!p->dspec[d0 + d]) return -1;
        if(ap_mf_set_data(p->full, d0 + d, p->dspec[d0 + d])) return -1;
        p->dready[d0 + d] = 1;
      }
    }
    ap_mf_set_bin_phase(p->full, p->bph);        /* the full plan's rows are ours */
    int r = 0;
    hmf_guests g;
    if(guests_begin(&g, p, NULL, p->full)) r = -1;
    else if(!g.k) r = ap_mf_run_pairs_pooled(p->full, d0, fire_d, fire_t, nfire,
                                             t0, binsize, threshold,
                                             peaks, counts, start, end, nt);
    else {
      const size_t nb = hmf_nbins_phased(p, binsize, start, end, hmf_row_phase(p, d0 + fire_d[0]));
      for(int j = 0; r >= 0 && j < nfire; j++){
        const size_t row = (size_t)fire_d[j] * nt + fire_t[j];
        const int gt = guest_row(&g, t0 + fire_t[j]);
        const int c = gt < 0 ? -1 : ap_mf_run(p->full, d0 + fire_d[j], 1, gt, 1, binsize, threshold,
                                              peaks + row * nb, counts ? counts + row : NULL,
                                              start, end);
        r = c < 0 ? -1 : r + c;
      }
    }
    ap_mf_set_bin_phase(p->full, NULL);
    return r;
  }
}

/* Ticks a pair costs on the whole-block transform: a plan without spectra makes the
   template's first, one more transform of the block's length. */
static inline double transform_price(const ap_hmf_plan *p){
  return p->lean ? 2.0*p->dir_fftpair : p->dir_fftpair;
}

/* One survivor by direct correlation: every lag within dir_hw coarse samples of the coarse
   lags in loc (ncl entries; index < 0 skipped), binned with phase offset rem = ph % binsize
   into the row's nb touched output bins. Returns the bins written above threshold, or -2 when
   the pair is priced cheaper as a whole block (or its windows would read past the block). */
static int refine_direct_pair(ap_hmf_plan *p,int d,int t,const ap_peak *loc,size_t ncl,
                              size_t R,size_t binsize,size_t rem,float threshold,
                              ap_peak *out,size_t nb,size_t start,size_t end){
  const size_t n=p->n;
  const int L=p->taps->len[t], c=L/2;
  const long hw=(long)p->dir_hw*(long)R;
  /* Build, sort, and merge touching or overlapping lag windows. */
  long rlo[64], rhi[64]; int nr=0;
  for(size_t j=0;j<ncl;j++){
    if(loc[j].index<0) continue;
    long a=(long)loc[j].index*(long)R-hw, b=(long)loc[j].index*(long)R+hw+1;
    if(a<(long)start) a=(long)start;
    if(b>(long)end) b=(long)end;
    if(a>=b) continue;
    if(nr==64) return -2;
    int pos=nr++;
    while(pos>0 && rlo[pos-1]>a){ rlo[pos]=rlo[pos-1]; rhi[pos]=rhi[pos-1]; pos--; }
    rlo[pos]=a; rhi[pos]=b;
  }
  long lo[64], hi[64]; int nw=0; long nlag=0;
  for(int w=0;w<nr;w++){
    if(nw && rlo[w]<=hi[nw-1]){ if(rhi[w]>hi[nw-1]) hi[nw-1]=rhi[w]; continue; }
    lo[nw]=rlo[w]; hi[nw]=rhi[w]; nw++;
  }
  if(!nw) return -2;
  for(int w=0;w<nw;w++) nlag+=hi[w]-lo[w];
  if(p->trace) fprintf(stderr,"    [direct] pair d=%d t=%d coarse lag %ld R=%zu hw=%ld windows %d lags %ld L=%d"
                       " price %.0f vs %.0f\n",d,t,loc[0].index,R,hw,nw,nlag,L,p->dir_lagtap*(double)nlag*L,
                       transform_price(p));
  if(p->dir_lagtap*(double)nlag*L >= transform_price(p)) return -2;
  /* the block's samples; a lag tau reads tau - c .. tau - c + L - 1 */
  const float *x=p->dtime[d];
  const size_t have=p->dhave[d];
  for(int w=0;w<nw;w++)
    if(lo[w]-c<0 || hi[w]-1-c+L>(long)n) return -2;     /* would wrap: the transform's answer */
  /* Lags computed per window: an odd 2*hw*R+1 window is rounded up to a full SIMD vector when
     the extra lags read only samples the block has. The rule looks at the block alone, never at
     where the samples are read from, so a strided or zero-extended series (copied to p->dx
     below) runs the same kernel path, and rounds the same, as the contiguous one. */
  const int lw=ap_plan_lanes(p->full_fft);
  const int q=lw>0 ? (p->real_series ? lw : (lw>=2 ? lw/2 : 1)) : 1;
  int mcalls[64];
  size_t pad_end=0;
  for(int w=0;w<nw;w++){
    const int m=(int)(hi[w]-lo[w]);
    mcalls[w]=m;
    if(q>1){
      const int mpad=(m+q-1)&~(q-1);
      const size_t e=(size_t)(lo[w]-c)+(size_t)mpad-1+(size_t)L;
      if((size_t)mpad<=n && e<=have){ mcalls[w]=mpad; if(e>pad_end) pad_end=e; }
    }
  }
  if(nw>0){
    size_t s_max=(size_t)(hi[nw-1]-1-c+L);
    const size_t s_min=(size_t)(lo[0]-c);
    if(pad_end>s_max) s_max=pad_end;
    if(p->real_series){
      const size_t st=p->real_stride ? p->real_stride : 1;
      if(st!=1 || s_max>have){
        /* Reuse or extend the unpacked sample span in p->dx across survivors of block d. */
        if(p->dx_d==d && s_min<=p->dx_hi && s_max>=p->dx_lo){
          if(s_min<p->dx_lo){
            const size_t len=p->dx_lo-s_min;
            const size_t avail=have>s_min ? (have-s_min<len ? have-s_min : len) : 0;
            ap_scale_load_on(p->full_fft,p->dx+s_min,avail ? x+s_min*st : p->dx,avail,len,st,1.0f);
            p->dx_lo=s_min;
          }
          if(s_max>p->dx_hi){
            const size_t len=s_max-p->dx_hi;
            const size_t avail=have>p->dx_hi ? (have-p->dx_hi<len ? have-p->dx_hi : len) : 0;
            ap_scale_load_on(p->full_fft,p->dx+p->dx_hi,avail ? x+p->dx_hi*st : p->dx,avail,len,st,
                             1.0f);
            p->dx_hi=s_max;
          }
        } else {
          const size_t avail=have>s_min ? (have-s_min<s_max-s_min ? have-s_min : s_max-s_min) : 0;
          ap_scale_load_on(p->full_fft,p->dx+s_min,avail ? x+s_min*st : p->dx,avail,s_max-s_min,st,
                           1.0f);
          p->dx_d=d; p->dx_lo=s_min; p->dx_hi=s_max;
        }
        x=p->dx;
      }
    } else if(s_max>have){
      const size_t avail=have>s_min ? have-s_min : 0;
      if(avail) memcpy(p->dx+2*s_min,x+2*s_min,2*avail*sizeof(float));
      memset(p->dx+2*(s_min+avail),0,2*(s_max-s_min-avail)*sizeof(float));
      x=p->dx;
    }
  }
  const float *tr=ap_taps_re(p->taps,t), *ti=ap_taps_im(p->taps,t);
  const float t2=threshold>0.f ? threshold*threshold : 0.f;
  for(size_t b=0;b<nb;b++) out[b]=(ap_peak){-1,0.f,0.f,t2};
  for(int w=0;w<nw;w++){
    const int m=(int)(hi[w]-lo[w]);
    const int mcall=mcalls[w];
    const float *xw=p->real_series ? x+(lo[w]-c) : x+2*(lo[w]-c);
    ap_td_corr_ex_on(p->full_fft,xw,p->real_series,tr,ti,L,mcall,p->dout);
    for(int i=0;i<m;i++){
      const float re=p->dout[2*i], im=p->dout[2*i+1], m2=re*re+im*im;
      const long k=lo[w]+i;
      const size_t b=((size_t)(k-(long)start)+rem)/binsize;
      if(m2>out[b].magnitude){ out[b].magnitude=m2; out[b].index=k; out[b].re=re; out[b].im=im; }
    }
  }
  /* A maximum on an internal edge of a direct window inside its bin may be the shoulder of a
     peak outside the window; fall back to the whole-block transform to preserve exactness. */
  for(size_t b=0;b<nb;b++){
    const long k=out[b].index;
    if(k<0) continue;
    const size_t blo = b==0 ? start : start+b*binsize-rem;
    size_t bhi = start+(b+1)*binsize-rem;
    if(bhi>end) bhi=end;
    for(int w=0;w<nw;w++)
      if((k==lo[w] && lo[w]>(long)blo) || (k==hi[w]-1 && hi[w]<(long)bhi)){ p->dir_edge++; return -2; }
  }
  int cnt=0;
  for(size_t b=0;b<nb;b++){
    if(out[b].index>=0){ out[b].magnitude=sqrtf(out[b].magnitude); cnt++; }
    else out[b].magnitude=0.f;
  }
  p->dir_pairs++; p->dir_lags+=nlag;
  return cnt;
}

static int survivor_needs_sub(const ap_hmf_plan *p,const hmf_tier *tr,
                              int gd,int gt,size_t row,size_t start,size_t hi,
                              size_t R,size_t binsize){
  if(!p->dtime[gd]) return 0;
  const size_t ph=hmf_row_phase(p,gd);
  const size_t ntouch=(hi-1-start+ph)/binsize - ph/binsize + 1;
  if(ntouch<2 || ntouch>HMF_MAX_DIRECT_BINS) return 0;
  const ap_peak ce=tr->cebuf[row];
  if(ce.index<0) return 0;
  const long hw=(long)p->dir_hw*(long)R;
  long a0=(long)ce.index*(long)R-hw, b0=(long)ce.index*(long)R+hw+1;
  if(a0<(long)start) a0=(long)start;
  if(b0>(long)hi) b0=(long)hi;
  return b0>a0 && p->dir_lagtap*(double)(b0-a0)*p->taps->len[gt] < transform_price(p);
}

static int hmf_refine(ap_hmf_plan *p, hmf_ws *ws, const int *fire_d, const int *fire_t,
                      int d0, int t0, int nt, int nfire,
                      size_t binsize, float threshold,
                      ap_peak *peaks, int *counts, size_t start, size_t end){
  if(nfire<=0) return 0;
  const size_t nb=hmf_nbins_phased(p,binsize,start,end,hmf_row_phase(p,d0+fire_d[0]));
  /* Refine rows touching up to HMF_MAX_DIRECT_BINS output bins directly around each touched
     bin's last-tier coarse peak (no extra work when unsplit into 1 bin; batched sub-window
     coarse election on tr->mf for 2..4 touched bins). Rows touching more bins, or whose
     window cost exceeds dir_fftpair, refine by whole-block transform. */
  const size_t hi=end>p->n ? p->n : end;
  if(!(p->direct && p->taps && start<hi
       && (hi-1-start)/binsize < HMF_MAX_DIRECT_BINS
       && p->tier[p->ntiers-1].lagged))
    return hmf_refine_fft(p,fire_d,fire_t,d0,t0,nt,nfire,binsize,threshold,
                          peaks,counts,start,end);
  hmf_tier *tr=&p->tier[p->ntiers-1], *t_exec=NULL;
  float thr_scale=1.0f;
  /* the direct refine elects lags on the last tier's execution bank */
  if(hmf_resolve_tier_exec(p,p->ntiers-1,&t_exec,&thr_scale)) return -1;
  const size_t R=p->n/tr->m;
  size_t cstart=start/R; if(cstart>0) cstart--;
  size_t cend=(hi+R-1)/R+1; if(cend>tr->m) cend=tr->m;
  const size_t cspan=cend>cstart ? cend-cstart : 1;
  const size_t cbs=(cspan+HMF_COARSE_SUBBINS-1)/HMF_COARSE_SUBBINS;
  const int ncb=(int)((cspan+cbs-1)/cbs);
  const float sthr=(tr->last_q15 ? tr->thr*0.97f : tr->thr)*thr_scale;
  const float thr2=sthr>0.f ? sthr*sthr : 0.f;
  unsigned long long q1=ap_ticks();

  hmf_guests g;
  if(guests_begin(&g,tr->shared_tier==t_exec ? p->shared_from : p,t_exec,t_exec->mf)) return -1;
  p->dx=hmf_ws_work(ws,HMF_WORK_BLOCK,2*p->n);
  p->dout=hmf_ws_work(ws,HMF_WORK_DIRECT,2*p->n);
  if(!p->dx || !p->dout) return -1;

  /* Batch coarse sub-window peaks across multi-bin direct survivors in one call. */
  if(hmf_ws_ensure_df(ws,(size_t)nfire)) return -1;
  int ns=0, have_sub=0;
  for(int j=0;j<nfire;j++){
    const int d=fire_d[j], t=fire_t[j];
    if(survivor_needs_sub(p,tr,d0+d,t0+t,(size_t)d*nt+t,start,hi,R,binsize)){
      ws->dfd[ns]=d; ws->dft[ns]=t; ns++;
    }
  }
  if(ns>0 && ncb>1){
    for(int k=0;tr->npending && k<ns;k++){
      const int gd=d0+ws->dfd[k];
      if(tr->pending[gd] & HMF_PEND_MF){
        if(ingest_tier_data_target_exec(p,tr,t_exec,gd,p->dspec[gd],1,0)) return -1;
        hmf_set_pending(tr,gd,(unsigned char)(tr->pending[gd] & ~HMF_PEND_MF));
      }
    }
    const size_t need=(size_t)ns*(size_t)ncb;
    if(hmf_ws_ensure_dir_sub(ws,need)) return -1;
    const int rc=hmf_pairs_packed(&g,d0,ws->dfd,ws->dft,ns,t0,
                                  cbs,sthr,ws->dir_sub,(size_t)ncb,cstart,cend);
    if(rc<0) return -1;
    have_sub=(rc>0);
  }

  int total=0, nf=0, s=0;
  p->dx_d=-1;
  for(int j=0;j<nfire;j++){
    const int d=fire_d[j], t=fire_t[j];
    const size_t row=(size_t)d*nt+t;
    const size_t ph=hmf_row_phase(p,d0+d);
    const size_t jb0=ph/binsize, jb1=(hi-1-start+ph)/binsize;
    const size_t ntouch=jb1-jb0+1, rem=ph%binsize;
    int c=-2;
    if(ntouch==1 && p->dtime[d0+d] && tr->cebuf[row].index>=0){
      const ap_peak ce=tr->cebuf[row];
      c=refine_direct_pair(p,d0+d,t0+t,&ce,1,R,binsize,rem,threshold,
                           peaks+row*nb+jb0,1,start,hi);
    } else if(survivor_needs_sub(p,tr,d0+d,t0+t,row,start,hi,R,binsize)){
      const ap_peak ce=tr->cebuf[row];
      const ap_peak *cp=have_sub ? ws->dir_sub+(size_t)s*(size_t)ncb : NULL;
      s++;
      ap_peak loc[HMF_MAX_DIRECT_BINS];
      int need_corr=0, corr_ok=1;
      for(size_t u=0;u<ntouch;u++){
        const size_t blo = u==0 ? start : start+u*binsize-rem;
        size_t bhi = start+(u+1)*binsize-rem;
        if(bhi>hi) bhi=hi;
        size_t cblo=blo/R; if(cblo>0) cblo--;
        size_t cbhi=(bhi+R-1)/R+1; if(cbhi>tr->m) cbhi=tr->m;
        if((size_t)ce.index>=cblo && (size_t)ce.index<cbhi){
          loc[u]=ce;
          continue;
        }
        if(cp){
          const size_t qlo=cblo>cstart ? (cblo-cstart)/cbs : 0;
          size_t qhi=cbhi>cstart ? (cbhi-1-cstart)/cbs : 0;
          if(qhi>=(size_t)ncb) qhi=(size_t)ncb-1;
          ap_peak best={-1,0.f,0.f,0.f};
          int ambig=0;
          for(size_t q=qlo;q<=qhi;q++){
            const ap_peak pk=cp[q];
            if(pk.index<0) continue;
            if((size_t)pk.index>=cblo && (size_t)pk.index<cbhi){
              if(best.index<0 || pk.magnitude>best.magnitude) best=pk;
            } else if(best.index<0 || pk.magnitude>best.magnitude){
              ambig=1;
            }
          }
          if(!ambig){
            loc[u]=best;
            continue;
          }
        }
        if(!need_corr){
          const int gd=d0+d;
          if(tr->pending[gd] & HMF_PEND_MF){
            if(ingest_tier_data_target_exec(p,tr,t_exec,gd,p->dspec[gd],1,0)){ corr_ok=0; break; }
            hmf_set_pending(tr,gd,(unsigned char)(tr->pending[gd] & ~HMF_PEND_MF));
          }
          const int gt=guest_row(&g,t0+t);
          if(gt<0 || ap_mf_correlate(t_exec->mf,gd,1,gt,1,tr->scratch)){ corr_ok=0; break; }
          need_corr=1;
        }
        long bk=-1;
        float bm2=thr2;
        for(size_t jc=cblo;jc<cbhi;jc++){
          const float re=tr->scratch[2*jc], im=tr->scratch[2*jc+1], m2=re*re+im*im;
          if(bk<0 ? (m2>=bm2) : (m2>bm2)){ bm2=m2; bk=(long)jc; }
        }
        loc[u]=(ap_peak){bk,0.f,0.f,0.f};
      }
      if(corr_ok)
        c=refine_direct_pair(p,d0+d,t0+t,loc,ntouch,R,binsize,rem,threshold,
                             peaks+row*nb+jb0,ntouch,start,hi);
    }
    if(c==-2){ ws->dfd[nf]=d; ws->dft[nf]=t; nf++; continue; }
    for(size_t b=0;b<jb0;b++) peaks[row*nb+b]=(ap_peak){-1,0.f,0.f,0.f};
    for(size_t b=jb1+1;b<nb;b++) peaks[row*nb+b]=(ap_peak){-1,0.f,0.f,0.f};
    if(counts) counts[row]=c;
    total+=c;
  }
  unsigned long long q2=ap_ticks();
  p->dir_ttd+=q2-q1;
  if(nf){
    p->dir_fft+=nf;
    int r=hmf_refine_fft(p,ws->dfd,ws->dft,d0,t0,nt,nf,binsize,threshold,peaks,counts,start,end);
    if(r<0) return -1;
    total+=r;
    p->dir_tfft+=ap_ticks()-q2;
  }
  return total;
}

static void empty_row(ap_peak *peaks,int *counts,size_t row,size_t nb){
  if(nb==1){
    peaks[row].index=-1;
    peaks[row].re=peaks[row].im=peaks[row].magnitude=0.f;
  }else{
    const ap_peak empty_peak = {-1, 0.f, 0.f, 0.f};
    ap_peak * restrict dst = peaks + row*nb;
    for(size_t b=0;b<nb;b++) dst[b] = empty_peak;
  }
  if(counts) counts[row]=0;
}

static void reject_row(ap_hmf_plan *p,ap_peak *peaks,int *counts,size_t row,size_t nb){
  if(p->sparse && counts) counts[row]=0;
  else empty_row(peaks,counts,row,nb);
}

/* Evaluate an already selected pair list. Logical gate identity and thresholds
   stay fixed even when its position in the execution order changes. */
static int run_gate_pairs(ap_hmf_plan *p,hmf_tier *tr,hmf_tier *t_exec,int d0,int t0,int nt,
                          const int *ds,const int *ts,int count,size_t start,size_t end,
                          float thr,int use_q15,int elect_g16_lag,int16_t *qlag,
                          int *dst_d,int *dst_t){
  const size_t r=p->n/tr->m;
  size_t lo=start/r, hi=(end+r-1)/r+1;      /* as ap_hmf_run: one coarse sample past each end */
  if(lo>0) lo--;
  if(hi>tr->m) hi=tr->m;
  const int use_g16 = (!use_q15 && t_exec->g16 != NULL);
  const unsigned char pend_bit = use_g16 ? HMF_PEND_G16 : HMF_PEND_MF;
  for(int j=0;tr->npending && j<count;j++){
    const int d=d0+ds[j];
    if(tr->pending[d] & pend_bit){
      if(ingest_tier_data_target_exec(p,tr,t_exec,d,p->dspec[d],!use_g16,use_g16)) return -1;
      hmf_set_pending(tr,d,(unsigned char)(tr->pending[d] & ~pend_bit));
    }
  }
  /* A Q15 tier's decision per listed pair goes to p->qpass[j] (free once the first tier's
     survivors are compacted), with optional coarse argmax lag in qlag[j]; an FP16 or FP32
     tier's maximum goes to its cebuf (with optional direct survivor compaction on FP16). */
  if(use_q15)
    return ap_mf_q15_pairs_lag(t_exec->mf,d0,ds,ts,count,t0,thr,lo,hi,p->qpass,NULL,qlag);
  if(hmf_ensure_cebuf(p,tr)) return -1;
  if(use_g16)
    return ap_gate16_run_pairs_lag(t_exec->g16,d0,t0,ds,ts,count,nt,lo,hi,elect_g16_lag,thr,
                                   dst_d,dst_t,tr->cebuf);
  return ap_mf_run_pairs_pooled(t_exec->mf,d0,ds,ts,count,t0,hi>lo?hi-lo:1,thr,
                                tr->cebuf,NULL,lo,hi,nt);
}

/* Q15 rows of tier i for the npairs templates ts (from t0), in the thread's rows of the plan
   that runs the tier: those not made yet are, from the taps, a vector of templates to a
   transform. One transform gives a template's rows for every later tier too. */
static const ap_mf_q15_made *hmf_make_rows(ap_hmf_plan *p,int i,const int *ts,int npairs,int t0){
  struct { ap_mf_q15_made *m; double root_f; } out[AP_HMF_MAX_TIERS];
  size_t bins=0;
  for(int j=i;j<p->ntiers;j++){
    const hmf_tier *tr=&p->tier[j], *x=tr->shared_tier ? tr->shared_tier : tr;
    out[j].m=ap_mf_holds_templates(x->mf) || !x->qrows ? NULL : ap_mf_q15_made_rows(x->mf);
    if(!out[j].m){ if(j==i) return NULL; continue; }
    out[j].root_f=sqrt((double)x->ref_f);
    if(tier_khi(p,tr)>bins) bins=tier_khi(p,tr);
    if(!tr->k0 && tr->m>bins) bins=tr->m;
  }
  const size_t n=p->n;
  hmf_ensure_fwd_batch(p,0);
  ap_plan *fft=p->fwd_cplx_batch;
  const int w=fft ? ap_plan_lanes(fft) : 1;
  float *blocks=hmf_ws_work(hmf_ws_get(),HMF_WORK_TEMPLATE,(size_t)w*4*n);
  if(!blocks) return NULL;
  float *spectra=blocks+(size_t)w*2*n;
  unsigned char *made=out[i].m->made;
  const float *srcs[AP_MAX_LANES]; float *outs[AP_MAX_LANES]; size_t haves[AP_MAX_LANES];
  for(int l=0;l<w;l++){ srcs[l]=blocks+(size_t)l*2*n; outs[l]=spectra+(size_t)l*2*n; haves[l]=n; }
  int t[AP_MAX_LANES], held[AP_MAX_LANES]={0}, cnt=0, begun=0;
  for(int j=0;j<=npairs;j++){
    if(j<npairs){
      const int gt=t0+ts[j];
      if(made[gt]) continue;
      made[gt]=1;                         /* claimed: a template comes once however often it fired */
      t[cnt++]=gt;
    }
    if(cnt<w && (j<npairs || !cnt)) continue;
    if(fft){
      if(!begun){ memset(blocks,0,(size_t)w*2*n*sizeof(float)); begun=1; }
      for(int l=0;l<cnt;l++)
        ap_taps_block_over(ap_taps_re(p->taps,t[l]),ap_taps_im(p->taps,t[l]),p->taps->len[t[l]],n,
                           blocks+(size_t)l*2*n,&held[l]);
      if(ap_fft_forward_batch_prefix(fft,srcs,haves,cnt,1.0f,bins,outs)<0) goto fail;
    } else {
      const int64_t row=t[0];
      if(ap_taps_spectra(p->taps,&row,1,n,spectra)) goto fail;
    }
    for(int k=i;k<p->ntiers;k++){
      const hmf_tier *tr=&p->tier[k];
      if(!out[k].m) continue;
      for(int l=0;l<cnt;l++){
        int16_t *q=out[k].m->rows+(size_t)t[l]*(2*tr->m+32);
        float *scale=out[k].m->scale+t[l];
        if(ap_q15_template_band_on(p->full_fft,tr->m,outs[l],tr->k0,tier_khi(p,tr),q,q+tr->m,
                                   scale)) goto fail;
        *scale=(float)(*scale*out[k].root_f);       /* the tier's templates are over sqrt(ref_f) */
        out[k].m->made[t[l]]=1;
      }
    }
    cnt=0;
  }
  return out[i].m;
fail:
  for(int l=0;l<cnt;l++) made[t[l]]=0;
  return NULL;
}

static int hmf_run_body(ap_hmf_plan *p,hmf_ws *ws,int d0,int nd,int t0,int nt,
                        size_t binsize,float threshold,
                        ap_peak *peaks,int *counts,size_t start,size_t end){
  const size_t n=p->n;
  const size_t nb=hmf_nbins_phased(p,binsize,start,end,hmf_row_phase(p,d0));
  const int fast_sparse = p->sparse && counts;
  if(fast_sparse && p->sparse == 1) memset(counts, 0, (size_t)nd * (size_t)nt * sizeof(int));

  ws->last_fire_d=NULL;
  ws->last_fire_t=NULL;
  const int *fire_d=NULL,*fire_t=NULL;
  int nfire=0;
  for(int i=0;i<p->ntiers;i++){
    hmf_tier *tr=&p->tier[i];
    const int fslot = i & 1;
    /* Coarse sample j maps to full lag j*R. Widen by one coarse sample at each end, so a
       signal near either end of the caller's window has coarse samples on both sides: without
       the far one, one up to R lags past the last coarse sample kept 0.47 of its SNR. */
    const size_t R=n/tr->m;
    size_t cstart = start/R;
    size_t cend   = (end+R-1)/R+1; if(cend>tr->m) cend=tr->m;
    if(cstart>0) cstart--;
    const size_t cspan = cend>cstart ? cend-cstart : 1;
    if(i==0 && p->tier0_clustered){
      if(t0==0 && nt==p->nt && !p->dump){
        int rc=hmf_run_tier0_clustered(p,ws,d0,nd,fast_sparse,nb,peaks,counts,start,end,
                                       &fire_d,&fire_t,&nfire);
        if(rc<=0) return rc;
        /* For a 1-tier clustered chain with direct time-domain refine active, elect each
           surviving member template's own coarse peak lag at threshold 0 (dismissing none). */
        if(p->ntiers==1 && p->direct && p->taps && start<end
           && (end-1-start)/binsize < HMF_MAX_DIRECT_BINS){
          int any_time=0;
          for(int j=0;j<nfire;j++){ if(p->dtime[d0+fire_d[j]]){ any_time=1; break; } }
          if(any_time){
            unsigned long long t_el=ap_ticks();
            hmf_tier *t_el_exec=NULL;
            if(hmf_ensure_cebuf(p,tr)) return -1;
            if(hmf_resolve_tier_exec(p,0,&t_el_exec,NULL)) return -1;
            for(int j=0;j<nfire;j++){
              const int gd=d0+fire_d[j];
              if((p->tier0_uncl_pend && p->tier0_uncl_pend[gd])
                 || (tr->pending[gd] & HMF_PEND_MF)){
                if(p->dspec[gd]
                   && ingest_tier_data_target_exec(p,tr,t_el_exec,gd,p->dspec[gd],1,0))
                  return -1;
                if(p->tier0_uncl_pend) p->tier0_uncl_pend[gd]=0;
                hmf_set_pending(tr,gd,(unsigned char)(tr->pending[gd] & ~HMF_PEND_MF));
              }
            }
            if(ap_mf_run_pairs_pooled(t_el_exec->mf,d0,fire_d,fire_t,nfire,0,cspan,0.0f,
                                      tr->cebuf,NULL,cstart,cend,nt)<0)
              return -1;
            tr->lagged=1;
            tr->ticks+=ap_ticks()-t_el;
          }
        }
        continue;
      }
      if(hmf_sync_unclustered(p,0,d0,nd)) return -1;
    }
    if(i==1 && p->tier1_clustered){
      const int elect_last1 = (i==p->ntiers-1 && p->direct && p->taps) ? 1 : 0;
      if(t0==0 && nt==p->nt && !p->dump && !elect_last1){
        int rc=hmf_run_tier1_clustered(p,ws,d0,fast_sparse,nb,peaks,counts,start,end,
                                       fire_d,fire_t,nfire,&fire_d,&fire_t,&nfire);
        if(rc<=0) return rc;
        continue;
      }
      if(hmf_sync_unclustered(p,1,d0,nd)) return -1;
    }
    /* Resolve execution tier (own or borrowed owner) and threshold scale. */
    hmf_tier *t_exec=NULL;
    float thr_scale=1.0f;
    if(hmf_resolve_tier_exec(p,i,&t_exec,&thr_scale)) return -1;
    const float thr=tr->thr*thr_scale;
    tr->lagged = !(t_exec->g16 && i==0 && !p->q15);
    tr->last_q15 = 0;
    const int *checked_d=fire_d,*checked_t=fire_t;
    int nchecked=i==0 ? nd*nt : nfire;
    if(i==0 && tr->npending){
      const int use_g16_0 = (!p->q15 && t_exec->g16 != NULL);
      const unsigned char pbit0 = use_g16_0 ? HMF_PEND_G16 : HMF_PEND_MF;
      for(int d=d0;d<d0+nd;d++)
        if(tr->pending[d] & pbit0){
          if(ingest_tier_data_target_exec(p,tr,t_exec,d,p->dspec[d],!use_g16_0,use_g16_0))
            return -1;
          hmf_set_pending(tr,d,(unsigned char)(tr->pending[d] & ~pbit0));
        }
    }
    unsigned long long t_0=ap_ticks();
    int screened=0;                  /* the screen decided */
    float *qstat=NULL;               /* its maxima, under MF_HMF_DUMP/TRACE */
    int16_t *qlag=NULL;
    int use_q15=0;
    int q15_direct_fire=0;
    int nnext=0;
    if(i==0 && p->q15){
      /* The screen is the first tier: a pair passes when its int16 maximum reaches the
         tier's threshold, and no float run of the tier follows.  Like every tier it answers
         to the chain's false-dismissal budget against the flat filter, not to the float
         tier's decisions; its rounding (rms 0.46 sqrt(N) LSB, about 0.2% of the threshold)
         is small beside the band's own loss (docs/reduced-precision-gates.md). */
      unsigned long long q0=ap_ticks();
      screened=1;
      qstat=(p->dump||p->trace) ? p->qstat : NULL;
      int ns=ap_mf_q15_screen(t_exec->mf,d0,nd,t0,nt,thr,cstart,cend,p->qpass,qstat);
      if(ns<0) return -1;
      int k=0;
      if(fast_sparse && !p->dump && !p->trace){
        if(ns>0){
          if(hmf_ws_ensure_fire(ws,fslot,(size_t)ns)) return -1;
          int * restrict dst_d = ws->fire_d[fslot];
          int * restrict dst_t = ws->fire_t[fslot];
          for(int d=0;d<nd;d++){
            const unsigned char *qp = p->qpass + (size_t)d*nt;
            int t=0;
            for(; t+8<=nt; t+=8){
              uint64_t w;
              memcpy(&w, qp+t, sizeof w);
              if(!w) continue;
              uint64_t m = (w | ((w & 0x7f7f7f7f7f7f7f7fULL) + 0x7f7f7f7f7f7f7f7fULL))
                           & 0x8080808080808080ULL;
              while(m){
                const int off = __builtin_ctzll(m) >> 3;
                dst_d[k] = d;
                dst_t[k] = t + off;
                k++;
                m &= m - 1;
              }
            }
            for(; t<nt; t++){
              if(qp[t]){ dst_d[k]=d; dst_t[k]=t; k++; }
            }
          }
        }
        q15_direct_fire = 1;
      } else {
        for(int d=0;d<nd;d++) for(int t=0;t<nt;t++){
          const size_t row=(size_t)d*nt+t;
          if(p->qpass[row]){ p->qd[k]=d; p->qt[k]=t; k++; }
          else if(!fast_sparse) reject_row(p,peaks,counts,row,nb);
        }
      }
      /* Rejected rows are finished; the next tier sees only the compacted survivors,
         without another scan of the full data/template grid. */
      checked_d=p->qd; checked_t=p->qt; nchecked=k;
      p->qpassed+=k;
      p->qticks+=ap_ticks()-q0;
      tr->lagged=0;                  /* the screen reports no coarse lag */
    } else if(i==0){
      /* The first tier runs on every pair of the segment in one call: the data
         spectrum is read once and stays resident across the whole template sweep. */
      if(hmf_ensure_cebuf(p,tr)) return -1;
      if(t_exec->g16){
        /* FP16: the reported magnitude is an upper bound on the FP32 one, so every pair
           the FP32 gate would pass passes here too (gate16.cc). */
        if(ap_gate16_run(t_exec->g16,d0,nd,t0,nt,cstart,cend,tr->cebuf)<0) return -1;
      } else if(ap_mf_run(t_exec->mf,d0,nd,t0,nt,cspan,thr,tr->cebuf,NULL,cstart,cend)<0) return -1;
    } else {
      const int ql = ap_mf_q15_lanes(t_exec->mf);
      use_q15 = hmf_use_q15(tr,t_exec->mf,ql,nfire);
      const int elect_last = (i==p->ntiers-1 && p->direct && p->taps) ? 1 : 0;
      qlag = (use_q15 && elect_last) ? p->qidx : NULL;
      if(qlag && hmf_ensure_cebuf(p,tr)) return -1;
      const int16_t *qtm=t_exec->qtm;
      const float *qts=t_exec->qts;
      if(use_q15 && !qtm && p->lean){
        const ap_mf_q15_made *made=hmf_make_rows(p,i,checked_t,nfire,t0);
        if(!made) return -1;
        qtm=made->rows; qts=made->scale;
      }
      if(use_q15 && qtm){
        const ap_mf_q15_band *q=ap_mf_q15_band_rows(t_exec->mf,ql);
        if(!q) return -1;
        const size_t stride = 2*tr->m + 32;
        const size_t khi = tier_khi(p,tr);
        for(int j=0;tr->npending && j<nfire;j++){
          const int gd=d0+checked_d[j];
          if(tr->pending[gd] & HMF_PEND_Q15){
            int16_t *qdr = q->rows + (size_t)gd * stride;
            if(ap_q15_data_band_on(p->full_fft,tr->m,p->dspec[gd],tr->k0,khi,
                                   qdr,qdr+tr->m,&q->scale[gd]))
              return -1;
            hmf_set_pending(tr,gd,(unsigned char)(tr->pending[gd] & ~HMF_PEND_Q15));
          }
        }
        if(fast_sparse && checked_d && checked_t){
          if(hmf_ws_ensure_fire(ws,fslot,(size_t)nfire)) return -1;
          nnext = ap_q15_pairs_batch_on(p->full_fft,tr->m,q->rows,q->scale,qtm,qts,
                                        d0,t0,checked_d,checked_t,nfire,thr,1,cstart,cend,
                                        ws->fire_d[fslot],ws->fire_t[fslot],NULL,qlag,q->scratch);
          if(nnext < 0) return -1;
          if(qlag){
            for(int k=0;k<nnext;k++)
              tr->cebuf[(size_t)ws->fire_d[fslot][k]*nt + ws->fire_t[fslot][k]].index = qlag[k];
          }
          q15_direct_fire = 2;
        } else {
          if(ap_q15_pairs_batch_on(p->full_fft,tr->m,q->rows,q->scale,qtm,qts,
                                   d0,t0,checked_d,checked_t,nfire,thr,1,cstart,cend,
                                   NULL,NULL,p->qpass,qlag,q->scratch) < 0)
            return -1;
        }
      } else if(!use_q15 && t_exec->g16 && fast_sparse && checked_d && checked_t
                && !p->dump && !p->trace){
        if(hmf_ws_ensure_fire(ws,fslot,(size_t)nfire)) return -1;
        nnext = run_gate_pairs(p,tr,t_exec,d0,t0,nt,checked_d,checked_t,nfire,start,end,
                               thr,use_q15,elect_last,qlag,ws->fire_d[fslot],ws->fire_t[fslot]);
        if(nnext < 0) return -1;
        q15_direct_fire = 2;
      } else if(run_gate_pairs(p,tr,t_exec,d0,t0,nt,checked_d,checked_t,nfire,start,end,
                               thr,use_q15,elect_last,qlag,NULL,NULL)<0){
        return -1;
      }
      if(use_q15){
        tr->lagged = (qlag != NULL);
        tr->last_q15 = 1;
      } else if(t_exec->g16){
        tr->lagged = elect_last;
      }
    }
    tr->ticks += ap_ticks()-t_0;
    const long first_pair=p->pairs;
    if(i==0) p->pairs+=(long)nd*nt;
    if(q15_direct_fire == 1){
      nnext = nchecked;
    } else if(q15_direct_fire == 2){
      /* Survivors already compacted directly into ws->fire_d[fslot], ws->fire_t[fslot]. */
    } else if(i>0 && use_q15 && fast_sparse && checked_d && checked_t){
      /* Fast 8-byte SWAR scan of p->qpass in incoming (d, t) order without touching cebuf. */
      if(nchecked>0 && hmf_ws_ensure_fire(ws,fslot,(size_t)nchecked)) return -1;
      const unsigned char * restrict qp = p->qpass;
      int * restrict dst_d = ws->fire_d[fslot];
      int * restrict dst_t = ws->fire_t[fslot];
      int j=0;
      for(;j+8<=nchecked;j+=8){
        uint64_t w;
        memcpy(&w,qp+j,sizeof w);
        if(!w) continue;
        uint64_t m=(w | ((w & 0x7f7f7f7f7f7f7f7fULL) + 0x7f7f7f7f7f7f7f7fULL))
                   & 0x8080808080808080ULL;
        while(m){
          const int idx=j+(__builtin_ctzll(m)>>3);
          const int d=checked_d[idx], t=checked_t[idx];
          if(qlag) tr->cebuf[(size_t)d*nt+t].index=qlag[idx];
          dst_d[nnext]=d; dst_t[nnext]=t; nnext++;
          m&=m-1;
        }
      }
      for(;j<nchecked;j++){
        if(!qp[j]) continue;
        const int d=checked_d[j], t=checked_t[j];
        if(qlag) tr->cebuf[(size_t)d*nt+t].index=qlag[j];
        dst_d[nnext]=d; dst_t[nnext]=t; nnext++;
      }
    } else {
      if(nchecked>0 && hmf_ws_ensure_fire(ws,fslot,(size_t)nchecked)) return -1;
      for(int j=0;j<nchecked;j++){
        const int d = checked_d ? checked_d[j] : j/nt;
        const int t = checked_t ? checked_t[j] : j%nt;
        const size_t row=(size_t)d*nt+t;
        const ap_peak ce = screened ? (ap_peak){.index=0,
                                                .magnitude=qstat ? qstat[row] : 0.0f}
                                    : (use_q15 ? (ap_peak){0,0.f,0.f,0.f} : tr->cebuf[row]);
        int fire = screened || (use_q15 ? p->qpass[j]!=0 : (ce.index>=0 && ce.magnitude>=thr));
        if(i==0 && fire){
          /* rec[2] repeats the maximum */
          if(p->dump){ float rec[8]={ce.magnitude,0.0f,ce.magnitude,thr,thr,thr,
                                     (float)(d0+d),(float)(t0+t)};
                       fwrite(rec,sizeof rec,1,p->dump); }
          const long pair=first_pair+(long)row+1;
          if(p->trace && pair<6)
            fprintf(stderr,"    [trace] pair=%ld thr=%.3f coarse max=%.3f\n",pair,thr,ce.magnitude);
        }
        if(fire){
          if(qlag) tr->cebuf[row].index = qlag[j];
          ws->fire_d[fslot][nnext]=d; ws->fire_t[fslot][nnext]=t; nnext++;
        } else if(!fast_sparse){
          reject_row(p,peaks,counts,row,nb);
        }
      }
    }
    tr->checked += i==0 ? (long)nd*nt : nchecked;
    tr->passed += nnext;
    fire_d=ws->fire_d[fslot]; fire_t=ws->fire_t[fslot]; nfire=nnext;
    if(!nfire) return 0;
  }
  ws->last_fire_d=fire_d;
  ws->last_fire_t=fire_t;
  p->trig += nfire;
  unsigned long long r0=ap_ticks();
  int r = hmf_refine(p, ws, fire_d, fire_t, d0, t0, nt, nfire, binsize, threshold,
                     peaks, counts, start, end);
  p->c_ref += ap_ticks()-r0;
  return r;
}

static int hmf_run_bound(ap_hmf_plan *p,int d0,int nd,int t0,int nt,
               size_t binsize,float threshold,
               ap_peak *peaks,int *counts,size_t start,size_t end){
  if(!p||nd<1||nt<1||!binsize) return 0;
  if(!ap_range_ok(d0,nd,p->nd)||!ap_range_ok(t0,nt,p->nt)) return -1;
  for(int t=t0;t<t0+nt;t++) if(p->tready[t]==2) return -1;   /* stale since a reference change */
  for(int d=d0;d<d0+nd;d++) if(!p->dspec[d]) return -1;      /* no data (hmf_series_done) */
  if(end>p->n) end=p->n;
  if(start>=end) return 0;
  for(int i=0;i<p->ntiers;i++)
    if(!isfinite(p->tier[i].thr) || p->tier[i].thr < 0) return -1;
  hmf_ws *ws=hmf_ws_get();
  if(!ws) return -1;
  ws->in_use++;
  if((p->q15 || p->tier1_clustered) && hmf_ws_bind_q(ws,p,(p->dump||p->trace))){
    ws->in_use--;
    return -1;
  }
  int rc=hmf_run_body(p,ws,d0,nd,t0,nt,binsize,threshold,peaks,counts,start,end);
  p->qpass=NULL; p->qd=NULL; p->qt=NULL; p->qidx=NULL; p->qstat=NULL;
  for(int i=0;i<p->ntiers;i++) p->tier[i].cebuf=NULL;
  ws->in_use--;
  return rc;
}

int ap_hmf_run(ap_hmf_plan *p,int d0,int nd,int t0,int nt,
               size_t binsize,float threshold,
               ap_peak *peaks,int *counts,size_t start,size_t end){
  if(!p||nd<1||nt<1||!binsize) return 0;
  if(hmf_bind_rows(p,0)) return -1;
  const int r=hmf_run_bound(p,d0,nd,t0,nt,binsize,threshold,peaks,counts,start,end);
  hmf_unbind_rows(p);
  return r;
}

/* Mark the members u0..u1-1 of one firing screener in a row's bitmap. A screener bank's
   member lists partition the templates (hmf_valid_partition), so no bit is marked twice in a
   row and the marked count is the row's survivor count. */
static inline void hmf_mark_members(uint64_t * restrict marks,const int * restrict members,
                                    int u0,int u1){
  for(int u=u0;u<u1;u++){
    const int t=members[u];
    marks[t>>6]|=1ULL<<(t&63);
  }
}

/* Append the indices marked in the nwords words of marks to (dst_d, dst_t) from position k,
   in ascending order and each with row d, and clear the words. The caller has room for them.
   Returns the new length. */
static inline int hmf_take_marked(uint64_t * restrict marks,int nwords,int d,
                                  int * restrict dst_d,int * restrict dst_t,int k){
  const int k0=k;
  for(int w=0;w<nwords;w++){
    uint64_t m=marks[w];
    if(!m) continue;
    marks[w]=0;
    const int base=w*64;
    do {
      dst_t[k++]=base+__builtin_ctzll(m);
      m&=m-1;
    } while(m);
  }
  for(int j=k0;j<k;j++) dst_d[j]=d;
  return k;
}

static int hmf_run_tier0_clustered(ap_hmf_plan *p,hmf_ws *ws,int d0,int nd,int fast_sparse,size_t nb,
                                   ap_peak *peaks,int *counts,size_t start,size_t end,
                                   const int **out_fire_d,const int **out_fire_t,int *out_nfire){
  hmf_tier *tr=&p->tier[0];
  const int nc=p->tier0_nt, nt=p->nt;
  const int * restrict off=p->tier0_off;
  const int * restrict members=p->tier0_members;
  const size_t R=p->n/tr->m;
  const size_t pad=(size_t)(1+p->tier0_lag_pad);
  size_t cstart=start/R;
  size_t cend=(end+R-1)/R+pad;
  if(cend>tr->m) cend=tr->m;
  cstart=cstart>pad ? cstart-pad : 0;
  if(p->tier0_lag_pad>0 && (start<(size_t)p->tier0_lag_pad*R
                            || end+(size_t)p->tier0_lag_pad*R>p->n)){
    cstart=0;
    cend=tr->m;
  }
  const size_t cspan=cend>cstart ? cend-cstart : 1;
  const float thr=tr->thr;
  tr->lagged=0;
  tr->last_q15=0;

  if(tr->npending){
    const int use_g16_0 = (!p->q15 && p->tier0_g16 != NULL);
    const unsigned char pbit0 = use_g16_0 ? HMF_PEND_G16 : HMF_PEND_MF;
    for(int d=d0;d<d0+nd;d++){
      if(tr->pending[d] & pbit0){
        if(ingest_tier_data_target(p,tr,p->tier0_mf,p->tier0_g16,d,p->dspec[d],!use_g16_0,use_g16_0))
          return -1;
        hmf_set_pending(tr,d,(unsigned char)(tr->pending[d] & ~pbit0));
      }
    }
  }

  unsigned long long t_0=ap_ticks();
  const int dump_or_trace=(p->dump || p->trace);
  const long first_pair=p->pairs;
  int nnext=0;
  /* Each data row's survivors are the members of its firing screeners, listed in ascending
     template order: they are marked in cluster_marks and read back in order. The marks are
     cleared first in case an earlier call failed between marking and reading them. */
  uint64_t * restrict marks=p->cluster_marks;
  const int nwords=(nt+63)/64;
  memset(marks,0,(size_t)nwords*sizeof(uint64_t));

  if(p->q15){
    unsigned long long q0=ap_ticks();
    int ns=ap_mf_q15_screen(p->tier0_mf,d0,nd,0,nc,thr,cstart,cend,p->qpass,
                            dump_or_trace ? p->qstat : NULL);
    if(ns<0) return -1;
    if(fast_sparse && !dump_or_trace){
      if(ns>0){
        for(int d=0;d<nd;d++){
          const unsigned char *qp=p->qpass+(size_t)d*nc;
          int nrow=0;
          int c=0;
          for(;c+8<=nc;c+=8){
            uint64_t w;
            memcpy(&w,qp+c,sizeof w);
            if(!w) continue;
            uint64_t m=(w | ((w & 0x7f7f7f7f7f7f7f7fULL) + 0x7f7f7f7f7f7f7f7fULL))
                       & 0x8080808080808080ULL;
            while(m){
              const int ci=c+(__builtin_ctzll(m)>>3);
              hmf_mark_members(marks,members,off[ci],off[ci+1]);
              nrow+=off[ci+1]-off[ci];
              m&=m-1;
            }
          }
          for(;c<nc;c++){
            if(qp[c]){
              hmf_mark_members(marks,members,off[c],off[c+1]);
              nrow+=off[c+1]-off[c];
            }
          }
          if(!nrow) continue;
          if(hmf_ws_ensure_fire(ws,0,(size_t)(nnext+nrow))) return -1;
          nnext=hmf_take_marked(marks,nwords,d,ws->fire_d[0],ws->fire_t[0],nnext);
        }
      }
    } else {
      for(int d=0;d<nd;d++){
        int nrow=0;
        for(int c=0;c<nc;c++){
          const size_t crow=(size_t)d*nc+c;
          const int fire=p->qpass[crow]!=0;
          const float mag=dump_or_trace ? p->qstat[crow] : 0.0f;
          for(int u=off[c];u<off[c+1];u++){
            const int t=members[u];
            const size_t row=(size_t)d*nt+t;
            if(fire){
              if(p->dump){
                float rec[8]={mag,0.0f,mag,thr,thr,thr,(float)(d0+d),(float)t};
                fwrite(rec,sizeof rec,1,p->dump);
              }
              const long pair=first_pair+(long)row+1;
              if(p->trace && pair<6)
                fprintf(stderr,"    [trace] pair=%ld thr=%.3f coarse max=%.3f\n",pair,thr,mag);
            } else if(!fast_sparse){
              reject_row(p,peaks,counts,row,nb);
            }
          }
          if(fire){
            hmf_mark_members(marks,members,off[c],off[c+1]);
            nrow+=off[c+1]-off[c];
          }
        }
        if(!nrow) continue;
        if(hmf_ws_ensure_fire(ws,0,(size_t)(nnext+nrow))) return -1;
        nnext=hmf_take_marked(marks,nwords,d,ws->fire_d[0],ws->fire_t[0],nnext);
      }
    }
    p->qpassed+=nnext;
    p->qticks+=ap_ticks()-q0;
    tr->ticks+=ap_ticks()-t_0;
  } else {
    if(hmf_ensure_cebuf(p,tr)) return -1;
    if(p->tier0_g16){
      if(ap_gate16_run(p->tier0_g16,d0,nd,0,nc,cstart,cend,tr->cebuf)<0) return -1;
    } else if(ap_mf_run(p->tier0_mf,d0,nd,0,nc,cspan,thr,tr->cebuf,NULL,cstart,cend)<0){
      return -1;
    }
    tr->ticks+=ap_ticks()-t_0;
    if(fast_sparse && !dump_or_trace){
      for(int d=0;d<nd;d++){
        const ap_peak *ce_row=tr->cebuf+(size_t)d*nc;
        int nrow=0;
        for(int c=0;c<nc;c++){
          if(ce_row[c].index>=0 && ce_row[c].magnitude>=thr){
            hmf_mark_members(marks,members,off[c],off[c+1]);
            nrow+=off[c+1]-off[c];
          }
        }
        if(!nrow) continue;
        if(hmf_ws_ensure_fire(ws,0,(size_t)(nnext+nrow))) return -1;
        nnext=hmf_take_marked(marks,nwords,d,ws->fire_d[0],ws->fire_t[0],nnext);
      }
    } else {
      for(int d=0;d<nd;d++){
        int nrow=0;
        for(int c=0;c<nc;c++){
          const ap_peak ce=tr->cebuf[(size_t)d*nc+c];
          const int fire=(ce.index>=0 && ce.magnitude>=thr);
          for(int u=off[c];u<off[c+1];u++){
            const int t=members[u];
            const size_t row=(size_t)d*nt+t;
            if(fire){
              if(p->dump){
                float rec[8]={ce.magnitude,0.0f,p->tier0_g16 ? ce.im : ce.magnitude,
                              thr,thr,thr,(float)(d0+d),(float)t};
                fwrite(rec,sizeof rec,1,p->dump);
              }
              const long pair=first_pair+(long)row+1;
              if(p->trace && pair<6)
                fprintf(stderr,"    [trace] pair=%ld thr=%.3f coarse max=%.3f\n",
                        pair,thr,ce.magnitude);
            } else if(!fast_sparse){
              reject_row(p,peaks,counts,row,nb);
            }
          }
          if(fire){
            hmf_mark_members(marks,members,off[c],off[c+1]);
            nrow+=off[c+1]-off[c];
          }
        }
        if(!nrow) continue;
        if(hmf_ws_ensure_fire(ws,0,(size_t)(nnext+nrow))) return -1;
        nnext=hmf_take_marked(marks,nwords,d,ws->fire_d[0],ws->fire_t[0],nnext);
      }
    }
  }

  p->pairs+=(long)nd*nt;
  tr->checked+=(long)nd*nc;
  tr->passed+=nnext;
  *out_fire_d=ws->fire_d[0];
  *out_fire_t=ws->fire_t[0];
  *out_nfire=nnext;
  return nnext>0 ? 1 : 0;
}

static int hmf_run_tier1_clustered(ap_hmf_plan *p,hmf_ws *ws,int d0,int fast_sparse,size_t nb,
                                   ap_peak *peaks,int *counts,size_t start,size_t end,
                                   const int *in_d,const int *in_t,int nin,
                                   const int **out_fire_d,const int **out_fire_t,int *out_nfire){
  if(nin<=0){ *out_nfire=0; return 0; }
  hmf_tier *tr=&p->tier[1];
  const int nc1=p->tier1_nt, nt=p->nt;
  const int * restrict off1=p->tier1_off;
  const int * restrict mem1=p->tier1_members;
  const int * restrict map1=p->tier1_map;
  const size_t R=p->n/tr->m;
  const size_t pad=(size_t)(1+p->tier1_lag_pad);
  size_t cstart=start/R;
  size_t cend=(end+R-1)/R+pad;
  if(cend>tr->m) cend=tr->m;
  cstart=cstart>pad ? cstart-pad : 0;
  if(p->tier1_lag_pad>0 && (start<(size_t)p->tier1_lag_pad*R
                            || end+(size_t)p->tier1_lag_pad*R>p->n)){
    cstart=0;
    cend=tr->m;
  }
  const size_t cspan=cend>cstart ? cend-cstart : 1;
  const float thr=tr->thr;
  tr->lagged=0;
  tr->last_q15=0;

  /* Map incoming (d, t) pairs to unique (d, c1) Tier-1 screener pairs per block using TLS buffers. */
  /* The incoming survivors arrive grouped by row (hmf_run_tier0_clustered); each row's Tier-1
     screeners are marked in cluster_marks and read back once each, in ascending order. The
     marks are cleared first in case an earlier call failed between marking and reading them. */
  int * restrict cd=p->qd;
  int * restrict ct=p->qt;
  uint64_t * restrict marks=p->cluster_marks;
  const int nwords1=(nc1+63)/64, nwords=(nt+63)/64;
  memset(marks,0,(size_t)nwords*sizeof(uint64_t));
  int ncand=0;
  for(int j0=0;j0<nin;){
    const int d=in_d[j0];
    int j1=j0;
    while(j1<nin && in_d[j1]==d){
      const int c1=map1[in_t[j1]];
      marks[c1>>6]|=1ULL<<(c1&63);
      j1++;
    }
    ncand=hmf_take_marked(marks,nwords1,d,cd,ct,ncand);
    j0=j1;
  }

  unsigned long long t_0=ap_ticks();
  int ql=0, use_q15=0;
  if(p->tier1_qtm){
    ql=ap_mf_q15_lanes(p->tier1_mf);
    use_q15=hmf_use_q15(tr,p->tier1_mf,ql,ncand);
  }
  if(use_q15){
    /* in the tier's own rows, where its unclustered run reads them too */
    hmf_tier *x=tr->shared_tier ? tr->shared_tier : tr;
    hmf_claim_tier(p,tr,x);
    const ap_mf_q15_band *q=ap_mf_q15_band_rows(x->mf,ql);
    if(!q) return -1;
    const size_t stride=2*tr->m+32;
    const size_t khi=tier_khi(p,tr);
    for(int j=0;tr->npending && j<ncand;j++){
      const int gd=d0+cd[j];
      if(tr->pending[gd] & HMF_PEND_Q15){
        int16_t *qdr=q->rows+(size_t)gd*stride;
        if(ap_q15_data_band_on(p->full_fft,tr->m,p->dspec[gd],tr->k0,khi,
                               qdr,qdr+tr->m,&q->scale[gd]))
          return -1;
        hmf_set_pending(tr,gd,(unsigned char)(tr->pending[gd] & ~HMF_PEND_Q15));
      }
    }
    if(ap_q15_pairs_batch_on(p->full_fft,tr->m,q->rows,q->scale,p->tier1_qtm,p->tier1_qts,
                             d0,0,cd,ct,ncand,thr,1,cstart,cend,
                             NULL,NULL,p->qpass,NULL,q->scratch) < 0)
      return -1;
    tr->last_q15=1;
  } else {
    const int use_g16=(p->tier1_g16 != NULL);
    const unsigned char pbit=use_g16 ? HMF_PEND_G16 : HMF_PEND_MF;
    for(int j=0;tr->npending && j<ncand;j++){
      const int gd=d0+cd[j];
      if(tr->pending[gd] & pbit){
        if(ingest_tier_data_target(p,tr,p->tier1_mf,p->tier1_g16,gd,p->dspec[gd],!use_g16,use_g16))
          return -1;
        hmf_set_pending(tr,gd,(unsigned char)(tr->pending[gd] & ~pbit));
      }
    }
    if(hmf_ensure_cebuf(p,tr)) return -1;
    if(use_g16){
      if(ap_gate16_run_pairs_lag(p->tier1_g16,d0,0,cd,ct,ncand,nc1,cstart,cend,0,thr,
                                 NULL,NULL,tr->cebuf)<0)
        return -1;
    } else if(ap_mf_run_pairs_pooled(p->tier1_mf,d0,cd,ct,ncand,0,cspan,thr,
                                     tr->cebuf,NULL,cstart,cend,nc1)<0){
      return -1;
    }
    for(int j=0;j<ncand;j++){
      const ap_peak ce=tr->cebuf[(size_t)cd[j]*nc1+ct[j]];
      p->qpass[j]=(unsigned char)(ce.index>=0 && ce.magnitude>=thr);
    }
  }
  tr->ticks+=ap_ticks()-t_0;

  /* Expand firing Tier-1 screeners into their member template indices per block, in ascending
     order (marked and read back as at Tier 0). Every member of a firing screener came in as a
     Tier-0 survivor: Tier-1 clusters nest inside Tier-0 clusters (ap_hmf_set_tier1_clusters),
     and this path runs only after hmf_run_tier0_clustered passed whole Tier-0 clusters on in
     the same call (ap_hmf_run's conditions match). */
  int nnext=0;
  for(int j0=0;j0<ncand;){
    const int d=cd[j0];
    int nrow=0;
    int j1=j0;
    while(j1<ncand && cd[j1]==d){
      const int c1=ct[j1];
      const int u0=off1[c1], u1=off1[c1+1];
      if(p->qpass[j1]){
        hmf_mark_members(marks,mem1,u0,u1);
        nrow+=u1-u0;
      } else if(!fast_sparse){
        for(int u=u0;u<u1;u++)
          reject_row(p,peaks,counts,(size_t)d*nt+mem1[u],nb);
      }
      j1++;
    }
    if(nrow){
      if(hmf_ws_ensure_fire(ws,1,(size_t)(nnext+nrow))) return -1;
      nnext=hmf_take_marked(marks,nwords,d,ws->fire_d[1],ws->fire_t[1],nnext);
    }
    j0=j1;
  }

  tr->checked+=ncand;
  tr->passed+=nnext;
  *out_fire_d=ws->fire_d[1];
  *out_fire_t=ws->fire_t[1];
  *out_nfire=nnext;
  return nnext>0 ? 1 : 0;
}

