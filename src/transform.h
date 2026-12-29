#ifndef AP_TRANSFORM_H
#define AP_TRANSFORM_H
/* Internal transform API.
 *
 * matchedfilter's interface is the matched filter; this is the machinery under it.  It
 * is a separate header rather than part of matchedfilter.h because a caller has no
 * reason to hold a transform plan - the MatchedFilter is the plan - and every
 * symbol here is used only by src/matchfilt.c, the tests and the benchmarks. */
#include <stddef.h>
#include <stdint.h>
#include "matchedfilter.h"

typedef struct ap_plan ap_plan;

/* Whether [lo, lo + cnt) lies in [0, max), without forming lo + cnt (which overflows int for
   a caller's lo near INT_MAX, and the check then passes). */
static inline int ap_range_ok(int lo, int cnt, int max){
  return lo >= 0 && cnt >= 0 && lo <= max && cnt <= max - lo;
}

ap_plan *ap_create(size_t N);
ap_plan *ap_create_pairbatch(size_t N);
void     ap_destroy(ap_plan *p);
int      ap_lane_width(void);

/* The same on a given plan's back end (the active one when like is NULL): a plan's
   sub-plans and kernel calls use the kernel the plan was built with, whatever target is
   selected when they are made. */
ap_plan *ap_create_like(const ap_plan *like, size_t N);
ap_plan *ap_create_pairbatch_like(const ap_plan *like, size_t N);
int      ap_plan_lanes(const ap_plan *p);
/* Names the back end plan p runs on. */
const void *ap_plan_backend(const ap_plan *p);
/* The heap bytes plan p holds now: its handle, and its transform's blocks where it has one of
   its own (0 for NULL). Up to 65536 points a transform is the running thread's, shared by
   every plan of its kind and length there and kept until the thread exits:
   ap_transforms_nbytes is what the calling thread's hold. */
#define AP_THREAD_TRANSFORM_MAX 65536u
size_t   ap_plan_nbytes(const ap_plan *p);
size_t   ap_transforms_nbytes(void);

/* Template storage of a matched-filter plan whose templates its caller holds elsewhere
   (matchfilt.c): ap_mf_drop_templates frees every copy, ap_mf_hold_templates gives zeroed
   rows back to set again, and ap_mf_get_template reads row t back as it was set. */
void ap_mf_drop_templates(ap_mf_plan *p);
int  ap_mf_hold_templates(ap_mf_plan *p);
int  ap_mf_get_template(const ap_mf_plan *p, int t, float *spec);

/* A matched-filter plan that owns its templates but not the rows it runs on (matchfilt.c,
   mf_rows): the plans a hierarchical plan is made of. ap_mf_bind_rows lends p the calling
   thread's rows of its shape until ap_mf_unbind_rows, so that a bank's plans run on one set;
   rows of different slots are different memory, for two plans of one shape loaded at once.
   Returns 1 when the rows do not hold what p last wrote there (another plan has used them),
   0 when they do or p has rows already, -1 when they cannot be allocated. Between bindings
   only calls on p's templates are valid. */
enum { AP_MF_PLAIN, AP_MF_PAIRBATCH, AP_MF_PAIRBATCH_SPARSE };
ap_mf_plan *ap_mf_create_borrowing(size_t n, int ndata, int ntmpl, int kind);
int  ap_mf_bind_rows(ap_mf_plan *p, int slot);
void ap_mf_unbind_rows(ap_mf_plan *p);
/* Free the calling thread's rows; no plan may be bound to them. */
void ap_mf_trim_rows(void);

/* A bound plan whose templates were dropped (ap_mf_drop_templates) can run on a few at a time:
   ap_mf_guest_templates lends it template rows until it is unbound and says how many (0: it
   holds its templates, or none can be had), and ap_mf_set_template then fills rows 0.. of
   them, which the run calls take as its templates. */
int  ap_mf_holds_templates(const ap_mf_plan *p);
int  ap_mf_guest_templates(ap_mf_plan *p);

/* Quantise every template for the Q15 screen (ap_mf_q15_screen) and free the FP32 rows: the plan
   then runs that screen and nothing else. 0, or -1 where it has no such screen. */
int  ap_mf_keep_q15_only(ap_mf_plan *p);

/* The thread's space for Q15 template rows of a plan that holds none: [nt][2n+32] rows, a scale
   each, and which are made. A few plans' last, the least recently run giving way;
   ap_mf_forget_made has a plan's made again (its templates changed). NULL when it cannot be
   allocated. */
typedef struct { int16_t *rows; float *scale; unsigned char *made; int nt; } ap_mf_q15_made;
ap_mf_q15_made *ap_mf_q15_made_rows(ap_mf_plan *p);
void ap_mf_forget_made(ap_mf_plan *p);

/* The bound rows' space for a hierarchical tier's own band-sliced Q15 data (ap_q15_data_band_on):
   [nd][2n+32] rows with a scale each, and the pair screen's scratch. NULL when it cannot be
   allocated. */
typedef struct { int16_t *rows; float *scale; void *scratch; } ap_mf_q15_band;
ap_mf_q15_band *ap_mf_q15_band_rows(ap_mf_plan *p, int lanes);

/* The buffers a matched-filter plan's runs of these kinds allocate on first use, allocated
   now (ap_mf_reserve; matchfilt.c): the Q15 screen's quantised copies of both sides
   (ap_mf_q15_screen), the Q15 pair screen's (ap_mf_q15_pairs, ap_mf_q15_pairs_lag), and the
   template-major copy of the templates that the pair kernels read (ap_mf_run_pairs_pooled,
   ap_mf_run_pairs_packed), and the transforms and buffers that correlating a complex or a
   real series reads (ap_mf_correlate_series_continuous, ..._real). */
enum { AP_MF_RESERVE_Q15 = 1u, AP_MF_RESERVE_Q15_PAIRS = 2u, AP_MF_RESERVE_PAIRS = 4u,
       AP_MF_RESERVE_SERIES = 8u, AP_MF_RESERVE_SERIES_REAL = 16u };
int  ap_mf_reserve(ap_mf_plan *p, unsigned kinds);

/* The SIMD targets this build holds that this CPU can run, widest first (only MF_ISA's
   when it is set), and a way to narrow the choice to one of them for a comparison.
   NULL restores the baseline: MF_ISA's target, else the hardware's choice.  A target
   outside that list returns -1 and changes nothing.  ap_isa_init applies MF_ISA and
   returns -1 when it names no target of this build. */
int         ap_isa_init(void);
int         ap_target_count(void);
const char *ap_target_name(int i);
int         ap_set_target(const char *name);

/* The plan's actual N1 x N2 split.  The matched filter stores spectra in the
   layout stage A walks, which depends on this - recomputing it independently
   would silently diverge the moment the split heuristic changed.  Returns 0 if
   the plan has no such split (the specialised 1024 kernel). */
int      ap_plan_split(const ap_plan *p, int *n1, int *n2);

/* Full transform, AP_FORWARD or AP_BACKWARD.  Neither direction scales by 1/N. */
void ap_fft(ap_plan *p, const float *in, float *out, int sign);
void ap_fft_forward_scaled(ap_plan *p, const float *in, size_t have_floats, size_t stride,
                           float scale, float *out);
void ap_fft_forward_scaled_gm(ap_plan *p, const float *in, size_t have_floats, size_t stride,
                              float scale, float *re, float *im, float *scratch);
int  ap_fft_forward_batch(ap_plan *p, const float *const *srcs, const size_t *haves, int cnt,
                          float scale, float *const *outs);
int  ap_fft_forward_batch_prefix(ap_plan *p, const float *const *srcs, const size_t *haves,
                                 int cnt, float scale, size_t out_bins, float *const *outs);
int  ap_fft_real_batch(ap_plan *p, const float *const *srcs, const size_t *haves, size_t stride,
                       int cnt, float scale, const float *rtw, int mirror, float *const *outs);
int  ap_fft_quad_pair_batch(ap_plan *p, const float *const *zsrcs, const size_t *haves, int cnt,
                            float scale, const float *rtw, float *const *out_re,
                            float *const *out_im);
int  ap_fft_backward_batch(ap_plan *p, const float *const *srcs, size_t have_bins, int cnt,
                           float *const *outs);
void ap_fft_backward_padded(ap_plan *p, const float *in, size_t have_bins, float *out);

/* Direct correlation over nlag consecutive lags: out[i] = sum_{k<L} (tr[k] + j ti[k]) x[i+k]
   (td-inl.h). x holds nlag + L - 1 samples (real when x_real != 0, else interleaved complex);
   ti is NULL for real taps. */
void ap_td_corr(const float *x, const float *taps, int L, int nlag, float *out);
void ap_td_corr_ex(const float *x, int x_real, const float *tr, const float *ti, int L, int nlag,
                   float *out);
void ap_td_corr_ex_on(const ap_plan *p, const float *x, int x_real, const float *tr,
                      const float *ti, int L, int nlag, float *out);

/* A real block's full n-point spectrum X from Z, the n/2-point transform of its samples read
   as n/2 complex ones; tw: cos, sin of 2 pi k/n for k = 0 .. n/2 (rsplit-inl.h). */
/* A spectrum into a plan's split, group-major layout: [n1/w groups][n2][w lanes] (natural
   order when n1 = 0), conjugated if conj. */
void ap_split_store_on(const ap_plan *p, const float *x, float *re, float *im, size_t n, int conj,
                       int n1, int n2, int w);
/* dst[k] = src[k * stride] * scale for k < have, zeros to n (stride 1, or 2 for one lane of
   a complex series; others element by element). */
void ap_scale_load_on(const ap_plan *p, float *dst, const float *src, size_t have, size_t n,
                      size_t stride, float scale);
/* dst[k*w + l] = src[l][k] for l < cnt (zero for cnt <= l < w), k < n: rows into the
   lane-interleaved layout of the pair-batch kernels. */
void ap_lanes_transpose_on(const ap_plan *p, float *dst, const float *const *src, int cnt,
                           size_t n, int w);
void ap_real_split_on(const ap_plan *p, const float *Z, const float *tw, size_t n, float *X);
void ap_real_split_pos_on(const ap_plan *p, const float *Z, const float *tw, size_t n, float *X);
void ap_real_split_mirror_on(const ap_plan *p, float *X, size_t n);

/* The root stage's product scale * conj(T) D over bins [k0, k1) of two one-sided spectra of
   n/2 + 1 bins, merged into the n/2-point spectrum Z whose backward transform is the real
   series C2R(product) read as n/2 complex samples; tw as for ap_real_split_on (rsplit-inl.h). */
void ap_root_merge_on(const ap_plan *p, const float *D, const float *T, size_t k0, size_t k1,
                      float scale, const float *tw, size_t n, float *Z);

/* The widest CPU vector, in floats: lane arrays (a pair batch's bin phases) are this long. */
#define AP_MAX_LANES 16

/* Bins of a peak search over [start, end) whose bins are numbered from start - ph: ph = 0
   numbers them from start, the block's own window; a window's bins put the origin where
   the window's bin grid does (backend.h, binmax), and a whole bin or more of phase leaves
   empty bins before start. (Differences are modular, so start - ph may wrap.) */
static inline size_t ap_bin_count(size_t binsize, size_t start, size_t end, unsigned ph){
  return end > start ? (end - start + ph + binsize - 1) / binsize : 0;
}

/* Binned maximum over one transform, and the split-input variant the matched
   filter uses (consumed in place, input not conjugated); the fused product form
   that builds conj(D*T) inside the transform's load is ap_plan_prod_kernel. Every scan
   takes ph, the bin origin's offset before start: NULL for 0, else one per transform
   (ap_binmax: B of them) or per lane (the pair batches). */
int ap_binmax(ap_plan *p, const float *in, size_t dist, int B,
              size_t binsize, float threshold, ap_peak *peaks, int *counts,
              int sign, size_t start, size_t end, const unsigned *ph);
int ap_binmax_split(ap_plan *p, const float *re, const float *im,
                    size_t binsize, float threshold, ap_peak *peaks, int *count,
                    int sign, size_t start, size_t end, const unsigned *ph);
/* Does this plan have a fused product path?  The matched filter needs to know
   before ingest, because group-major storage is only correct if the fused
   loader will consume it. */
int ap_has_fused_prod(const ap_plan *p);

/* AP_W when this plan runs the pair-batched small-N path, 0 otherwise.  A
   caller that gets a non-zero answer must store its template bank
   [group][element][lane] and hand pairs over AP_W at a time. */
int ap_plan_pairbatch(const ap_plan *p);
/* Data is scalar [element] iff ap_plan_broadcast_data; otherwise lane-expanded. */
int ap_plan_broadcast_data(const ap_plan *p);
/* Peak-only batch: 0 on success, -1 on error; the bank owns crossing counts. */
int ap_binmax_prod_batch_peaks(ap_plan *p, const float *dr, const float *di,
                         const float *tr, const float *ti, int nlane,
                         size_t binsize, float threshold, ap_peak *peaks,
                         int sign, size_t start, size_t end, const unsigned *ph);
int ap_binmax_prod_batch_lanes_peaks(ap_plan *p, const float *dr, const float *di,
                                     const float *tr, const float *ti, int nlane,
                                     size_t binsize, float threshold, ap_peak *peaks,
                                     int sign, size_t start, size_t end, const unsigned *ph);

/* Bind once after bank-level argument validation. run returns 0 on success;
   the caller counts nonnegative peak indices. Valid only while the plan lives. */
typedef struct {
  void *context;
  int (*run)(void *,const float *,const float *,const float *,const float *,
             size_t,float,ap_peak *,int,size_t,size_t,const unsigned *);
} ap_prod_kernel;
ap_prod_kernel ap_plan_prod_kernel(const ap_plan *,float threshold);
int ap_corr_prod(ap_plan *p, const float *dr, const float *di,
                 const float *tr, const float *ti, float *out);
int ap_corr_prod_window(ap_plan *p, const float *dr, const float *di,
                        const float *tr, const float *ti, size_t blo, size_t end, float *dst,
                        float *scratch, int stream);
int ap_corr_prod_window_multi(ap_plan *p, const float *dr, const float *di,
                              const float *tr, const float *ti, size_t t_stride, int nt,
                              size_t blo, size_t end, float *dst, size_t dst_stride,
                              float *scratch, int stream);
int ap_corr_tile_slots(ap_plan *p, int want, float **dr_out, float **di_out);
int ap_corr_split(ap_plan *p, const float *re, const float *im, float *out);
int ap_corr_prod_batch(ap_plan *p, const float *dr, const float *di,
                       const float *tr, const float *ti, int nlane, float *out);

/* Merge the even/odd correlations in consecutive data rows of a half-size
   filter into bins on the full-rate lag grid. */
/* Bin phases of a matched filter's data rows for the calls that follow, NULL to clear:
   row d's bins are numbered from start - bph[d] (ap_mf_run_series' bin_phase). */
void ap_mf_set_bin_phase(ap_mf_plan *p, const unsigned *bph);

int ap_mf_run_dif(ap_mf_plan *p, int d0, int t0, int nt,
                  size_t binsize, float threshold, ap_peak *peaks, int *counts,
                  size_t start, size_t end, unsigned ph);
int ap_mf_run_pairs_packed(ap_mf_plan *p, int d0,
                           const int *dsel, const int *tsel, int npairs,
                           int t0, size_t binsize, float threshold,
                           ap_peak *peaks, size_t start, size_t end);

/* Q15 coarse screen (q15-inl.h).  ap_q15_lanes: int16 lanes per screen call
   on the plan's back end, 0 if it has none.  ap_q15_screen: for that many
   pairs, bit l of *bits is set when lane l's maximum of |z|^2/2^15 over
   [start,end) reaches lanethr[l]; lanemax (may be NULL) receives the maxima.
   dq is [N][3] = (dr, di, -di), tr/ti are [N][lanes].  0 on success. */
int ap_q15_lanes(const ap_plan *p);
int ap_q15_has_tile(const ap_plan *p);
int ap_q15_screen(const ap_plan *p, const int16_t *dq, const int16_t *tr, const int16_t *ti,
                  size_t start, size_t end, const int16_t *lanethr, uint64_t *bits,
                  int16_t *lanemax, void *scratch);
int ap_mf_q15_pairs_lag(ap_mf_plan *p, int d0, const int *dsel, const int *tsel, int npairs,
                        int t0, float threshold, size_t start, size_t end, unsigned char *pass,
                        float *stat, int16_t *lag_idx);
/* A partial lane group's tile, at any N ap_q15_screen takes (ap_q15_has_tile). dq has QW/T
   consecutive [N][3] blocks; tr/ti retain stride QW and contain at least T lanes from the
   selected offset. Output lane b*T+l is data block b, template l. */
int ap_q15_screen_tile(const ap_plan *p, int T, const int16_t *dq,
                       const int16_t *tr, const int16_t *ti, size_t start, size_t end,
                       const int16_t *lanethr, uint64_t *bits, int16_t *lanemax, void *scratch);
int ap_q15_sumsq(const ap_plan *p, const float *re, const float *im, double *ss_out);
int ap_q15_data(const ap_plan *p, const float *re, const float *im, int n1, int n2, int w,
                int16_t *qd, float *scale_out);
int ap_q15_lanethr(const ap_plan *p, float threshold, const float *qds, int qds_stride,
                   const float *qts, float margin, int nomargin, int16_t *out);
int ap_q15_template_band_on(const ap_plan *p, size_t n, const float *spec, size_t k0, size_t khi,
                            int16_t *qtr, int16_t *qti, float *scale_out);
int ap_q15_data_band_on(const ap_plan *p, size_t n, const float *spec, size_t k0, size_t khi,
                        int16_t *qdr, int16_t *qdi, float *scale_out);
int ap_q15_pairs_batch_on(const ap_plan *p, size_t n, const int16_t *qdm, const float *qds,
                          const int16_t *qtm, const float *qts, int d0, int t0,
                          const int *dsel, const int *tsel, int npairs,
                          float threshold, int nomargin, size_t start, size_t end,
                          int *dst_d, int *dst_t, unsigned char *pass_out,
                          int16_t *lag_out, void *scratch);
int ap_q15_screen_blocks(const ap_plan *p, const int16_t *dq, const float *qds, int nd,
                         const int16_t *tr, const int16_t *ti, const float *qts,
                         int l0, int nlanes, float threshold, float margin, int nomargin,
                         size_t start, size_t end, unsigned char *pass, size_t pass_stride,
                         void *scratch);

#endif
