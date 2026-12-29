#ifndef AP_TAPS_H
#define AP_TAPS_H
#include <stddef.h>
#include <stdint.h>
/* A bank's FIR taps, held once and read by everything that filters with them: the direct refine
   (hmf.c), the follow-up kernels (followup.c) and whatever makes spectra. Reference counted and
   never written after ap_taps_create, so plans on several threads can hold the same one.

   Template t has len[t] taps, centre tap len[t] / 2 at lag 0. They lie split, 64-byte aligned
   and unpadded beyond that, complex ones conjugated: what the direct correlation multiplies the
   data by (backend.h, td_corr_ex). */
struct ap_plan;
struct ap_taps {
  int refs, nt, cplx;
  int *len;                   /* [nt] taps, 0 or more */
  size_t *off;                /* [nt] template t's first float in slab */
  float *slab;
};
typedef struct ap_taps ap_taps;

/* Rows of stride taps each (float32, or interleaved complex64 with cplx), counts[t] of them
   used. NULL for a count outside [0, stride] or when it cannot be allocated. */
ap_taps *ap_taps_create(const float *taps, size_t stride, const int64_t *counts, int nt, int cplx);
ap_taps *ap_taps_retain(ap_taps *t);
void ap_taps_release(ap_taps *t);
size_t ap_taps_nbytes(const ap_taps *t);

static inline size_t ap_taps_lane(int len){ return ((size_t)len + 15u) & ~(size_t)15u; }
static inline const float *ap_taps_re(const ap_taps *t, int i){ return t->slab + t->off[i]; }
/* The conjugated imaginary parts; NULL for real taps. */
static inline const float *ap_taps_im(const ap_taps *t, int i){
  return t->cplx ? ap_taps_re(t, i) + ap_taps_lane(t->len[i]) : NULL;
}

/* A split filter's first min(len, n) taps as given (not conjugated), interleaved in an n-sample
   block, centre tap at sample 0: what its spectrum is the transform of. ti NULL: real. */
void ap_taps_block(const float *tr, const float *ti, int len, size_t n, float *block);
/* The same into a block that is zero but for what the last such call left there, a filter of
   *held taps (0: nothing), which it clears: a short filter then costs its length, not n. */
void ap_taps_block_over(const float *tr, const float *ti, int len, size_t n, float *block,
                        int *held);

/* Templates rows[0..count) (NULL: 0..count) written out: their taps as given, zero-padded to
   stride and interleaved where complex; or their n-point spectra [count][2n], not conjugated,
   by the transform fft (NULL: one of the active back end).
   0, or -1 when a transform or its buffer cannot be had. */
void ap_taps_rows(const ap_taps *t, const int64_t *rows, int count, size_t stride, float *out);
int ap_taps_spectra(const ap_taps *t, const int64_t *rows, int count, size_t n,
                    struct ap_plan *fft, float *out);
#endif
