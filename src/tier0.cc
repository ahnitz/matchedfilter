/* Tier-0 pair screener scoring (_screeners.cluster_tier0_candidates), under Highway's dispatch.
 *
 * For a chunk of mc unit-variance coarse template vectors U (mc x len, split real and
 * imaginary) and nsh candidate lag shifts S (nsh x len, unit-modulus phases), the coherence
 * of templates a < b at shift s is |sum_k conj(U_a[k]) U_b[k] S_s[k]|^2; the score of the pair
 * is its largest over the shifts and the shift is the first (in S's order) that reaches it.
 * Pairs whose variances v differ by more than 15% are not scored (0). The caller's floor is
 * the least score it reads: a pair is summed only as far as it can still reach the floor or
 * beat its best shift so far (ScoreBlocks), so a score below the floor is only known to be
 * below it, and every score at or above it is the one summing the whole band gives.
 *
 * The templates are laid out transposed once (len x mcp, mc padded to a multiple of the
 * vector width with zeros) and each shift's B = U S_s is a vector multiply by a broadcast
 * phase, so the inner loop runs over b in vector lanes with a's values broadcast:
 * accumulators in registers across the band, nothing to reduce across lanes. A shift's set
 * is 8 len mcp bytes (196 KB at len 512, mc 48), inside L2. The plain C loop this replaced
 * (_core.c) ran 4 SSE4 lanes and reduced a dot product per pair and shift. */
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include <algorithm>
#include <cmath>
#include <vector>

#if AP_HAVE_AVX1
#include <immintrin.h>
#include "backend.h"
#endif

#include "alloc.h"

#ifndef AP_TIER0_PAIR_SCRATCH_DEFINED
#define AP_TIER0_PAIR_SCRATCH_DEFINED
namespace ap_tier0 {
struct PairScratch {
  float *utr = nullptr, *uti = nullptr, *tr = nullptr, *ti = nullptr;
  float *ar = nullptr, *ai = nullptr, *best = nullptr, *best_r = nullptr, *ta = nullptr,
        *tb = nullptr;
  int32_t *bidx = nullptr, *perm = nullptr;
  double *col_e = nullptr;
  long long cap_u = 0, cap_a = 0, cap_b = 0, cap_ta = 0, cap_tb = 0, cap_len = 0;

  void reset() {
    ap_free(utr); ap_free(uti); ap_free(tr); ap_free(ti);
    ap_free(ar); ap_free(ai); ap_free(best); ap_free(best_r); ap_free(bidx);
    ap_free(ta); ap_free(tb); ap_free(col_e); ap_free(perm);
    utr = uti = tr = ti = ar = ai = best = best_r = ta = tb = nullptr;
    bidx = perm = nullptr;
    col_e = nullptr;
    cap_u = cap_a = cap_b = cap_ta = cap_tb = cap_len = 0;
  }

  ~PairScratch() { reset(); }

  template <typename T>
  static bool ensure_one(T **ptr, long long *cap, long long need) {
    if (need <= *cap && *ptr) return true;
    T *next = (T *)ap_alloc64((size_t)need * sizeof(T));
    if (!next) return false;
    ap_free(*ptr);
    *ptr = next;
    *cap = need;
    return true;
  }

  bool ensure(long long len, long long mcp, long long mca, long long Q) {
    const long long nu = len * mcp;
    const long long na = mca * len;
    const long long nb = mca * mcp;
    const long long nta = Q * mca + mca;
    const long long ntb = Q * mcp + mcp;
    if (nu > cap_u || !utr || !uti || !tr || !ti) {
      float *u1 = (float *)ap_alloc64((size_t)nu * sizeof(float));
      float *u2 = (float *)ap_alloc64((size_t)nu * sizeof(float));
      float *t1 = (float *)ap_alloc64((size_t)nu * sizeof(float));
      float *t2 = (float *)ap_alloc64((size_t)nu * sizeof(float));
      if (!u1 || !u2 || !t1 || !t2) {
        ap_free(u1); ap_free(u2); ap_free(t1); ap_free(t2);
        return false;
      }
      ap_free(utr); ap_free(uti); ap_free(tr); ap_free(ti);
      utr = u1; uti = u2; tr = t1; ti = t2;
      cap_u = nu;
    }
    if (na > cap_a || !ar || !ai) {
      float *a1 = (float *)ap_alloc64((size_t)na * sizeof(float));
      float *a2 = (float *)ap_alloc64((size_t)na * sizeof(float));
      if (!a1 || !a2) { ap_free(a1); ap_free(a2); return false; }
      ap_free(ar); ap_free(ai);
      ar = a1; ai = a2;
      cap_a = na;
    }
    if (nb > cap_b || !best || !best_r || !bidx) {
      float *b1 = (float *)ap_alloc64((size_t)nb * sizeof(float));
      float *b2 = (float *)ap_alloc64((size_t)nb * sizeof(float));
      int32_t *b3 = (int32_t *)ap_alloc64((size_t)nb * sizeof(int32_t));
      if (!b1 || !b2 || !b3) { ap_free(b1); ap_free(b2); ap_free(b3); return false; }
      ap_free(best); ap_free(best_r); ap_free(bidx);
      best = b1; best_r = b2; bidx = b3;
      cap_b = nb;
    }
    if (nta > 0 && !ensure_one(&ta, &cap_ta, nta)) return false;
    if (ntb > 0 && !ensure_one(&tb, &cap_tb, ntb)) return false;
    if (len > cap_len || !col_e || !perm) {
      double *c1 = (double *)ap_alloc64((size_t)len * sizeof(double));
      int32_t *p1 = (int32_t *)ap_alloc64((size_t)len * sizeof(int32_t));
      if (!c1 || !p1) { ap_free(c1); ap_free(p1); return false; }
      ap_free(col_e); ap_free(perm);
      col_e = c1; perm = p1;
      cap_len = len;
    }
    return true;
  }
};

static thread_local PairScratch tl_pair_scratch;

struct RetentionScratch {
  float *er = nullptr, *ei = nullptr, *pr = nullptr, *pi = nullptr;
  long long cap_e = 0, cap_p = 0;

  void reset() {
    ap_free(er); ap_free(ei); ap_free(pr); ap_free(pi);
    er = ei = pr = pi = nullptr;
    cap_e = cap_p = 0;
  }

  ~RetentionScratch() { reset(); }

  bool ensure(long long n_lags, long long len_p) {
    const long long ne = n_lags * len_p;
    if (ne > 0 && (ne > cap_e || !er || !ei)) {
      float *e1 = (float *)ap_alloc64((size_t)ne * sizeof(float));
      float *e2 = (float *)ap_alloc64((size_t)ne * sizeof(float));
      if (!e1 || !e2) { ap_free(e1); ap_free(e2); return false; }
      ap_free(er); ap_free(ei);
      er = e1; ei = e2;
      cap_e = ne;
    }
    if (len_p > cap_p || !pr || !pi) {
      float *p1 = (float *)ap_alloc64((size_t)len_p * sizeof(float));
      float *p2 = (float *)ap_alloc64((size_t)len_p * sizeof(float));
      if (!p1 || !p2) { ap_free(p1); ap_free(p2); return false; }
      ap_free(pr); ap_free(pi);
      pr = p1; pi = p2;
      cap_p = len_p;
    }
    return true;
  }
};

static thread_local RetentionScratch tl_ret_scratch;
}  // namespace ap_tier0
#endif

#undef HWY_TARGET_INCLUDE
#define HWY_TARGET_INCLUDE "tier0.cc"
#include "hwy/foreach_target.h"  // must come before highway.h
#include "hwy/highway.h"

HWY_BEFORE_NAMESPACE();
namespace ap_tier0 {
namespace HWY_NAMESPACE {
namespace hn = hwy::HWY_NAMESPACE;

/* Column blocks of B scored together against four rows of a: 2 where the target has 32
   vector registers (the 4 NB re and im sums, NB of B's real and imaginary vectors, the
   broadcasts), 1 on x86 below AVX-512, which has 16. Each pair's sums are the same
   operations in the same order either way. */
#if HWY_ARCH_X86 && HWY_TARGET > HWY_AVX3
constexpr int kBlocks = 1;
#else
constexpr int kBlocks = 2;
#endif

/* The band is summed in five energy-adaptive stretches (cumulative energy milestones
   30%, 55%, 75%, 92%, 100%); dead (block, row) accumulators stop independently after each. */
constexpr int kStretches = 5;

/* Shift s's scores of rows a0 .. a0 + 3 (u0, w0: their real and imaginary parts, len apart)
   against the NB column blocks of B (tr, ti; len x mcp) from b0, folded into best, best_r, and
   bidx (the first shift to reach a pair's largest score keeps it).

   A block stops early when none of its pairs can reach max(floor_r, best_r). After
   the first k bins of the band a pair's sum is p; the rest is at most sqrt(T_a T_b) in
   modulus (Cauchy-Schwarz, T the energy of a row's bins k and up; B's column b is U_b's
   bins times unit phases), and the float sums the kernel goes on to form differ from the
   exact ones by less than eps sqrt(N_a N_b), N a row's whole energy and eps = (8 len + 64)
   2^-24: the 2 len rounded multiply-adds of each of the two parts, B's own rounding and the
   bound's arithmetic, each at most 2^-24 relative. So a pair whose
   |p| + sqrt(T_a T_b) + eps sqrt(N_a N_b) < r_need is pruned without a square root. ta, tb
   (kStretches - 1 rows of mca and of mcp) hold sqrt(T) at the stops, ea, eb sqrt(eps N);
   a pair not to be scored has best = +inf and so never holds a block back. */
template <int NB>
void ScoreBlocks(const float *u0, const float *w0, const float *tr, const float *ti,
                 long long len, long long mca, long long mcp, long long b0, int32_t s,
                 float floor_r, const long long *send, const float *ta, const float *ea,
                 const float *tb, const float *eb, float *best, float *best_r,
                 int32_t *bidx) {
  const hn::ScalableTag<float> df;
  const hn::RebindToSigned<decltype(df)> di;
  using V = hn::Vec<decltype(df)>;
  const long long N = (long long)hn::Lanes(df);
  constexpr long long A = 4;
  // Pre-prune dead (block, row) accumulators whose entire vector of best entries is +inf.
  V re[NB][A], im[NB][A];
  uint8_t row_mask[NB];
  uint8_t init_live = 0;
  const V inf_v = hn::Set(df, HUGE_VALF);
  for (int c = 0; c < NB; c++) {
    uint8_t mask = 0;
    for (long long j = 0; j < A; j++) {
      re[c][j] = im[c][j] = hn::Zero(df);
      if (!hn::AllTrue(df, hn::Eq(hn::Load(df, best + j * mcp + b0 + c * N), inf_v)))
        mask |= (uint8_t)(1u << j);
    }
    row_mask[c] = mask;
    init_live |= mask;
  }
  if (!init_live) return;
  const V zero = hn::Zero(df);
  const V lowest_r = hn::Set(df, floor_r);
  for (int q = 0; q < kStretches; q++) {
    const long long k_lo = (q == 0) ? 0 : send[q - 1];
    const long long k_hi = send[q];
    bool all_full = true;
    for (int c = 0; c < NB; c++) all_full = all_full && (row_mask[c] == (uint8_t)((1u << A) - 1u));
    if (all_full) {
      for (long long k = k_lo; k < k_hi; k++) {
        V br[NB], bi[NB];
        for (int c = 0; c < NB; c++) {
          br[c] = hn::Load(df, tr + k * mcp + b0 + c * N);
          bi[c] = hn::Load(df, ti + k * mcp + b0 + c * N);
        }
        for (long long j = 0; j < A; j++) {
          const V x = hn::Set(df, u0[j * len + k]), y = hn::Set(df, w0[j * len + k]);
          for (int c = 0; c < NB; c++) {
            re[c][j] = hn::MulAdd(x, br[c], hn::MulAdd(y, bi[c], re[c][j]));
            im[c][j] = hn::MulAdd(y, br[c], hn::NegMulAdd(x, bi[c], im[c][j]));
          }
        }
      }
    } else {
      // Accumulate only live (c, j) rows; dead blocks and dead rows stay skipped in registers.
      for (int c = 0; c < NB; c++) {
        const uint8_t mask = row_mask[c];
        if (!mask) continue;
        int lj[A];
        int nj = 0;
        for (int j = 0; j < A; j++) {
          if ((mask >> j) & 1u) lj[nj++] = j;
        }
        const float *trc = tr + b0 + c * N;
        const float *tic = ti + b0 + c * N;
        switch (nj) {
          case 1: {
            const int j0 = lj[0];
            V r0 = re[c][j0], i0 = im[c][j0];
            const float *ur0 = u0 + j0 * len, *wi0 = w0 + j0 * len;
            for (long long k = k_lo; k < k_hi; k++) {
              const V br = hn::Load(df, trc + k * mcp), bi = hn::Load(df, tic + k * mcp);
              const V x0 = hn::Set(df, ur0[k]), y0 = hn::Set(df, wi0[k]);
              r0 = hn::MulAdd(x0, br, hn::MulAdd(y0, bi, r0));
              i0 = hn::MulAdd(y0, br, hn::NegMulAdd(x0, bi, i0));
            }
            re[c][j0] = r0; im[c][j0] = i0;
            break;
          }
          case 2: {
            const int j0 = lj[0], j1 = lj[1];
            V r0 = re[c][j0], i0 = im[c][j0], r1 = re[c][j1], i1 = im[c][j1];
            const float *ur0 = u0 + j0 * len, *wi0 = w0 + j0 * len;
            const float *ur1 = u0 + j1 * len, *wi1 = w0 + j1 * len;
            for (long long k = k_lo; k < k_hi; k++) {
              const V br = hn::Load(df, trc + k * mcp), bi = hn::Load(df, tic + k * mcp);
              const V x0 = hn::Set(df, ur0[k]), y0 = hn::Set(df, wi0[k]);
              r0 = hn::MulAdd(x0, br, hn::MulAdd(y0, bi, r0));
              i0 = hn::MulAdd(y0, br, hn::NegMulAdd(x0, bi, i0));
              const V x1 = hn::Set(df, ur1[k]), y1 = hn::Set(df, wi1[k]);
              r1 = hn::MulAdd(x1, br, hn::MulAdd(y1, bi, r1));
              i1 = hn::MulAdd(y1, br, hn::NegMulAdd(x1, bi, i1));
            }
            re[c][j0] = r0; im[c][j0] = i0;
            re[c][j1] = r1; im[c][j1] = i1;
            break;
          }
          case 3: {
            const int j0 = lj[0], j1 = lj[1], j2 = lj[2];
            V r0 = re[c][j0], i0 = im[c][j0], r1 = re[c][j1], i1 = im[c][j1], r2 = re[c][j2],
              i2 = im[c][j2];
            const float *ur0 = u0 + j0 * len, *wi0 = w0 + j0 * len;
            const float *ur1 = u0 + j1 * len, *wi1 = w0 + j1 * len;
            const float *ur2 = u0 + j2 * len, *wi2 = w0 + j2 * len;
            for (long long k = k_lo; k < k_hi; k++) {
              const V br = hn::Load(df, trc + k * mcp), bi = hn::Load(df, tic + k * mcp);
              const V x0 = hn::Set(df, ur0[k]), y0 = hn::Set(df, wi0[k]);
              r0 = hn::MulAdd(x0, br, hn::MulAdd(y0, bi, r0));
              i0 = hn::MulAdd(y0, br, hn::NegMulAdd(x0, bi, i0));
              const V x1 = hn::Set(df, ur1[k]), y1 = hn::Set(df, wi1[k]);
              r1 = hn::MulAdd(x1, br, hn::MulAdd(y1, bi, r1));
              i1 = hn::MulAdd(y1, br, hn::NegMulAdd(x1, bi, i1));
              const V x2 = hn::Set(df, ur2[k]), y2 = hn::Set(df, wi2[k]);
              r2 = hn::MulAdd(x2, br, hn::MulAdd(y2, bi, r2));
              i2 = hn::MulAdd(y2, br, hn::NegMulAdd(x2, bi, i2));
            }
            re[c][j0] = r0; im[c][j0] = i0;
            re[c][j1] = r1; im[c][j1] = i1;
            re[c][j2] = r2; im[c][j2] = i2;
            break;
          }
          default: {
            V r0 = re[c][0], i0 = im[c][0], r1 = re[c][1], i1 = im[c][1],
              r2 = re[c][2], i2 = im[c][2], r3 = re[c][3], i3 = im[c][3];
            for (long long k = k_lo; k < k_hi; k++) {
              const V br = hn::Load(df, trc + k * mcp), bi = hn::Load(df, tic + k * mcp);
              const V x0 = hn::Set(df, u0[k]), y0 = hn::Set(df, w0[k]);
              r0 = hn::MulAdd(x0, br, hn::MulAdd(y0, bi, r0));
              i0 = hn::MulAdd(y0, br, hn::NegMulAdd(x0, bi, i0));
              const V x1 = hn::Set(df, u0[len + k]), y1 = hn::Set(df, w0[len + k]);
              r1 = hn::MulAdd(x1, br, hn::MulAdd(y1, bi, r1));
              i1 = hn::MulAdd(y1, br, hn::NegMulAdd(x1, bi, i1));
              const V x2 = hn::Set(df, u0[2 * len + k]), y2 = hn::Set(df, w0[2 * len + k]);
              r2 = hn::MulAdd(x2, br, hn::MulAdd(y2, bi, r2));
              i2 = hn::MulAdd(y2, br, hn::NegMulAdd(x2, bi, i2));
              const V x3 = hn::Set(df, u0[3 * len + k]), y3 = hn::Set(df, w0[3 * len + k]);
              r3 = hn::MulAdd(x3, br, hn::MulAdd(y3, bi, r3));
              i3 = hn::MulAdd(y3, br, hn::NegMulAdd(x3, bi, i3));
            }
            re[c][0] = r0; im[c][0] = i0; re[c][1] = r1; im[c][1] = i1;
            re[c][2] = r2; im[c][2] = i2; re[c][3] = r3; im[c][3] = i3;
            break;
          }
        }
      }
    }
    if (q + 1 == kStretches) break;
    // Prune each (block c, row j) independently without sqrt once |p| < r_need - rem.
    uint8_t any_live = 0;
    for (int c = 0; c < NB; c++) {
      if (!row_mask[c]) continue;
      const V tcol = hn::Load(df, tb + q * mcp + b0 + c * N);
      const V ecol = hn::Load(df, eb + b0 + c * N);
      for (long long j = 0; j < A; j++) {
        if (!((row_mask[c] >> j) & 1u)) continue;
        const V p2 = hn::MulAdd(re[c][j], re[c][j], hn::Mul(im[c][j], im[c][j]));
        const V rem = hn::MulAdd(hn::Set(df, ta[q * mca + j]), tcol,
                                 hn::Mul(hn::Set(df, ea[j]), ecol));
        const V r_need = hn::Max(lowest_r, hn::Load(df, best_r + j * mcp + b0 + c * N));
        const V gap = hn::Sub(r_need, rem);
        if (hn::AllTrue(df, hn::And(hn::Gt(gap, zero), hn::Lt(p2, hn::Mul(gap, gap)))))
          row_mask[c] &= (uint8_t)~(1u << j);
      }
      any_live |= row_mask[c];
    }
    if (!any_live) return;
  }
  const auto vs = hn::Set(di, s);
  for (int c = 0; c < NB; c++) {
    if (!row_mask[c]) continue;
    for (long long j = 0; j < A; j++) {
      if (!((row_mask[c] >> j) & 1u)) continue;
      const V val = hn::MulAdd(re[c][j], re[c][j], hn::Mul(im[c][j], im[c][j]));
      float *bp = best + j * mcp + b0 + c * N;
      const V old = hn::Load(df, bp);
      const auto gt = hn::Gt(val, old);              // strictly greater: first wins
      if (!hn::AllFalse(df, gt)) {
        int32_t *ip = bidx + j * mcp + b0 + c * N;
        float *brp = best_r + j * mcp + b0 + c * N;
        hn::Store(hn::IfThenElse(gt, val, old), df, bp);
        hn::Store(hn::IfThenElse(hn::RebindMask(di, gt), vs, hn::Load(di, ip)), di, ip);
        hn::Store(hn::IfThenElse(gt, hn::Sqrt(val), hn::Load(df, brp)), df, brp);
      }
    }
  }
}

/* Scores of every pair a < b of the chunk into r2[a mc + b] and the winning shift's index
   into bs[a mc + b]; every other entry 0. A score below floor need not be exact: it is
   some value below floor, its shift any (a pair at or above floor has its exact score and
   shift, whatever floor is). Returns 0, or -1 when out of memory. Four rows of a share each
   load of B and each broadcast of a's values serves kBlocks blocks of B (the independent
   multiply-add chains, eight a block, keep the multiply-add units busy: a row's two alone
   were bound by their latency). */
int PairScores(const float *ur, const float *ui, const float *sr, const float *si,
               const double *v, long long mc, long long len, long long nsh, float floor,
               const int32_t *sizes, long long size_cap, float *r2, int32_t *bs) {
  const hn::ScalableTag<float> df;
  using V = hn::Vec<decltype(df)>;
  const long long N = (long long)hn::Lanes(df);
  constexpr long long A = 4;                         // rows of a sharing each load of B
  constexpr long long Q = kStretches - 1;            // the stops in the band
  memset(r2, 0, (size_t)(mc * mc) * sizeof(float));
  memset(bs, 0, (size_t)(mc * mc) * sizeof(int32_t));
  if (mc < 2) return 0;
  const long long mcp = (mc + N - 1) / N * N;
  const long long mca = (mc + A - 1) / A * A;
  // U transposed (eff_len x mcp), one shift's B = U S_s transposed, and per pair the best score
  // and shift; 64-byte aligned via thread-local PairScratch to avoid per-chunk alloc/free.
  if (!tl_pair_scratch.ensure(len, mcp, mca, Q)) return -1;
  float *utr = tl_pair_scratch.utr, *uti = tl_pair_scratch.uti;
  float *tr = tl_pair_scratch.tr, *ti = tl_pair_scratch.ti;
  float *ar = tl_pair_scratch.ar, *ai = tl_pair_scratch.ai;
  float *best = tl_pair_scratch.best, *best_r = tl_pair_scratch.best_r;
  int32_t *bidx = tl_pair_scratch.bidx;
  float *ta = tl_pair_scratch.ta, *ea = ta + Q * mca;
  float *tb = tl_pair_scratch.tb, *eb = tb + Q * mcp;
  double *col_e = tl_pair_scratch.col_e;
  int32_t *perm = tl_pair_scratch.perm;
  // Order frequency bins by descending chunk energy and trim exact-zero trailing bins.
  memset(col_e, 0, (size_t)len * sizeof(double));
  for (long long b = 0; b < mc; b++) {
    const float *rb = ur + b * len, *ib = ui + b * len;
    for (long long k = 0; k < len; k++)
      col_e[k] += (double)rb[k] * (double)rb[k] + (double)ib[k] * (double)ib[k];
  }
  for (long long k = 0; k < len; k++) perm[k] = (int32_t)k;
  std::stable_sort(perm, perm + len, [col_e](int32_t a, int32_t b) {
    const double ea_ = col_e[a], eb_ = col_e[b];
    const bool na = !(ea_ == ea_), nb = !(eb_ == eb_);
    if (na != nb) return !na;
    return ea_ > eb_;
  });
  long long eff_len = len;
  while (eff_len > 0 && col_e[perm[eff_len - 1]] == 0.0) eff_len--;
  if (eff_len == 0) return 0;
  double total_e = 0.0;
  for (long long k = 0; k < eff_len; k++) total_e += col_e[perm[k]];
  long long send[kStretches];
  if (total_e > 0.0) {
    static constexpr double kCumFracs[Q] = {0.30, 0.55, 0.75, 0.92};
    double cum = 0.0;
    int q = 0;
    for (long long k = 0; k < eff_len && q < Q; k++) {
      cum += col_e[perm[k]];
      while (q < Q && cum >= kCumFracs[q] * total_e) send[q++] = k + 1;
    }
    while (q < Q) send[q++] = eff_len;
    send[kStretches - 1] = eff_len;
  } else {
    for (int q = 0; q < kStretches; q++) send[q] = ((q + 1) * eff_len) / kStretches;
    send[kStretches - 1] = eff_len;
  }
  memset(utr, 0, (size_t)(eff_len * mcp) * sizeof(float));
  memset(uti, 0, (size_t)(eff_len * mcp) * sizeof(float));
  memset(ar, 0, (size_t)(mca * eff_len) * sizeof(float));
  memset(ai, 0, (size_t)(mca * eff_len) * sizeof(float));
  for (long long b = 0; b < mc; b++) {
    const float *rb = ur + b * len, *ib = ui + b * len;
    float *arb = ar + b * eff_len, *aib = ai + b * eff_len;
    for (long long k = 0; k < eff_len; k++) {
      const int32_t pk = perm[k];
      utr[k * mcp + b] = arb[k] = rb[pk];
      uti[k * mcp + b] = aib[k] = ib[pk];
    }
  }
  // the tails and error terms over the permuted bin order; padding is zero
  memset(ta, 0, (size_t)(Q * mca + mca) * sizeof(float));
  memset(tb, 0, (size_t)(Q * mcp + mcp) * sizeof(float));
  const double eps = (8.0 * (double)eff_len + 64.0) / 16777216.0;
  for (long long b = 0; b < mc; b++) {
    double tail = 0.0;
    for (long long q = kStretches - 1, k = eff_len - 1; q >= 0; q--) {
      const long long k_start = (q == 0) ? 0 : send[q - 1];
      for (; k >= k_start; k--) {
        const double xr = ar[b * eff_len + k], xi = ai[b * eff_len + k];
        tail += xr * xr + xi * xi;
      }
      if (q > 0) ta[(q - 1) * mca + b] = tb[(q - 1) * mcp + b] = (float)sqrt(tail);
    }
    ea[b] = eb[b] = (float)sqrt(eps * tail);
  }
  // a pair not scored (b <= a, padding, disallowed size sum, variances >15% apart) never holds a block back
  for (long long a = 0; a < mca; a++)
    for (long long b = 0; b < mcp; b++) {
      bool scored = a < b && b < mc;
      if (scored && sizes && (long long)sizes[a] + (long long)sizes[b] > size_cap)
        scored = false;
      if (scored) {
        const double vmin = v[a] < v[b] ? v[a] : v[b], vmax = v[a] > v[b] ? v[a] : v[b];
        scored = !(vmin < 0.85 * vmax);
      }
      best[a * mcp + b] = scored ? -1.f : HUGE_VALF;
      best_r[a * mcp + b] = scored ? 0.f : HUGE_VALF;
      bidx[a * mcp + b] = 0;
    }
  const float floor_r = floor > 0.0f ? std::nextafterf((float)sqrt((double)floor), 0.0f) : 0.0f;
  for (long long s = 0; s < nsh; s++) {
    // B_s[k][b] = U_b[perm[k]] S_s[perm[k]], over the permuted active bins
    for (long long k = 0; k < eff_len; k++) {
      const int32_t pk = perm[k];
      const V c = hn::Set(df, sr[s * len + pk]), d = hn::Set(df, si[s * len + pk]);
      for (long long b0 = 0; b0 < mcp; b0 += N) {
        const V xr = hn::Load(df, utr + k * mcp + b0), xi = hn::Load(df, uti + k * mcp + b0);
        hn::Store(hn::NegMulAdd(d, xi, hn::Mul(c, xr)), df, tr + k * mcp + b0);
        hn::Store(hn::MulAdd(d, xr, hn::Mul(c, xi)), df, ti + k * mcp + b0);
      }
    }
    for (long long a0 = 0; a0 + 1 < mc; a0 += A) {
      const float *u0 = ar + a0 * eff_len, *w0 = ai + a0 * eff_len;
      long long b0 = (a0 + 1) / N * N;
      for (; b0 + kBlocks * N <= mcp; b0 += kBlocks * N)
        ScoreBlocks<kBlocks>(u0, w0, tr, ti, eff_len, mca, mcp, b0, (int32_t)s, floor_r, send,
                             ta + a0, ea + a0, tb, eb, best + a0 * mcp, best_r + a0 * mcp,
                             bidx + a0 * mcp);
      for (; b0 < mcp; b0 += N)
        ScoreBlocks<1>(u0, w0, tr, ti, eff_len, mca, mcp, b0, (int32_t)s, floor_r, send,
                       ta + a0, ea + a0, tb, eb, best + a0 * mcp, best_r + a0 * mcp,
                       bidx + a0 * mcp);
    }
  }
  for (long long a = 0; a < mc; a++) {
    for (long long b = a + 1; b < mc; b++) {
      if (best[a * mcp + b] == HUGE_VALF || best[a * mcp + b] < 0.0f) continue;
      r2[a * mc + b] = best[a * mcp + b];
      bs[a * mc + b] = bidx[a * mcp + b];
    }
  }
  return 0;
}

/* Exact complex128 fine-lag refinement around each pair's coarse lag pdl[i] over
   [max(-R, pdl[i] - half_span), min(R, pdl[i] + half_span)], keeping prod_ab[i] L1-resident
   and avoiding (npairs, len) complex128 temporary shift matrices. */
void RefineLags(const double *prod_ab, const double *exp_all, const int64_t *pdl,
                long long npairs, long long len, long long R, long long half_span,
                int64_t *out_dl, double *out_g) {
  const hn::ScalableTag<double> dd;
  using VD = hn::Vec<decltype(dd)>;
  const long long W = (long long)hn::Lanes(dd);
  for (long long i = 0; i < npairs; i++) {
    const double *pa = prod_ab + i * 2 * len;
    long long lo = pdl[i] - half_span;
    long long hi = pdl[i] + half_span;
    if (lo < -R) lo = -R;
    if (hi > R) hi = R;
    double best_abs = -1.0, best_re = 0.0, best_im = 0.0;
    long long best_d = lo;
    for (long long dl = lo; dl <= hi; dl++) {
      const double *ex = exp_all + (dl + R) * 2 * len;
      VD vre = hn::Zero(dd), vim = hn::Zero(dd);
      long long k = 0;
      for (; k + W <= len; k += W) {
        VD ar, ai, br, bi;
        hn::LoadInterleaved2(dd, pa + 2 * k, ar, ai);
        hn::LoadInterleaved2(dd, ex + 2 * k, br, bi);
        vre = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vre));
        vim = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vim));
      }
      double re = hn::ReduceSum(dd, vre);
      double im = hn::ReduceSum(dd, vim);
      for (; k < len; k++) {
        const double ar = pa[2 * k], ai = pa[2 * k + 1];
        const double br = ex[2 * k], bi = ex[2 * k + 1];
        re += ar * br - ai * bi;
        im += ar * bi + ai * br;
      }
      const double mag = hypot(re, im);
      if (mag > best_abs) {
        best_abs = mag;
        best_d = dl;
        best_re = re;
        best_im = im;
      }
    }
    out_dl[i] = (int64_t)best_d;
    if (out_g) {
      out_g[2 * i] = best_re;
      out_g[2 * i + 1] = best_im;
    }
  }
}

/* Float32 + FMA fine-lag refinement around each pair's coarse lag pdl[i] over
   [max(-R, pdl[i] - half_span), min(R, pdl[i] + half_span)], deinterleaving pa once per pair
   and unrolling 4 lags per k pass while preserving exact float32 math and ascending tie order. */
void RefineLagsF32(const float *prod_ab, const float *exp_all, const int64_t *pdl,
                   long long npairs, long long len, long long R, long long half_span,
                   int64_t *out_dl, float *out_g) {
  if (npairs <= 0) return;
  const hn::ScalableTag<float> df;
  using VF = hn::Vec<decltype(df)>;
  const long long W = (long long)hn::Lanes(df);
  const long long vec_len = (len / W) * W;
  const bool have_ws = tl_ret_scratch.ensure(0, ((len + W - 1) / W) * W);
  float *pr = have_ws ? tl_ret_scratch.pr : nullptr;
  float *pi = have_ws ? tl_ret_scratch.pi : nullptr;
  for (long long i = 0; i < npairs; i++) {
    const float *pa = prod_ab + i * 2 * len;
    const long long d0 = pdl[i] < -R ? -R : (pdl[i] > R ? R : pdl[i]);
    long long lo = d0 - half_span;
    long long hi = d0 + half_span;
    if (lo < -R) lo = -R;
    if (hi > R) hi = R;
    float best_abs2 = -1.0f, best_re = 0.0f, best_im = 0.0f;
    long long best_d = lo;
    if (have_ws) {
      long long k = 0;
      for (; k < vec_len; k += W) {
        VF ar, ai;
        hn::LoadInterleaved2(df, pa + 2 * k, ar, ai);
        hn::StoreU(ar, df, pr + k);
        hn::StoreU(ai, df, pi + k);
      }
      for (; k < len; k++) {
        pr[k] = pa[2 * k];
        pi[k] = pa[2 * k + 1];
      }
      long long dl = lo;
      for (; dl + 3 <= hi; dl += 4) {
        const float *ex0 = exp_all + (dl + R) * 2 * len;
        const float *ex1 = exp_all + (dl + 1 + R) * 2 * len;
        const float *ex2 = exp_all + (dl + 2 + R) * 2 * len;
        const float *ex3 = exp_all + (dl + 3 + R) * 2 * len;
        VF vr0 = hn::Zero(df), vi0 = hn::Zero(df);
        VF vr1 = hn::Zero(df), vi1 = hn::Zero(df);
        VF vr2 = hn::Zero(df), vi2 = hn::Zero(df);
        VF vr3 = hn::Zero(df), vi3 = hn::Zero(df);
        long long k2 = 0;
        for (; k2 < vec_len; k2 += W) {
          const VF ar = hn::LoadU(df, pr + k2), ai = hn::LoadU(df, pi + k2);
          VF br, bi;
          hn::LoadInterleaved2(df, ex0 + 2 * k2, br, bi);
          vr0 = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vr0));
          vi0 = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vi0));
          hn::LoadInterleaved2(df, ex1 + 2 * k2, br, bi);
          vr1 = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vr1));
          vi1 = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vi1));
          hn::LoadInterleaved2(df, ex2 + 2 * k2, br, bi);
          vr2 = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vr2));
          vi2 = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vi2));
          hn::LoadInterleaved2(df, ex3 + 2 * k2, br, bi);
          vr3 = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vr3));
          vi3 = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vi3));
        }
        float re[4] = {hn::ReduceSum(df, vr0), hn::ReduceSum(df, vr1),
                       hn::ReduceSum(df, vr2), hn::ReduceSum(df, vr3)};
        float im[4] = {hn::ReduceSum(df, vi0), hn::ReduceSum(df, vi1),
                       hn::ReduceSum(df, vi2), hn::ReduceSum(df, vi3)};
        const float *exs[4] = {ex0, ex1, ex2, ex3};
        for (; k2 < len; k2++) {
          const float ar = pr[k2], ai = pi[k2];
          for (int q = 0; q < 4; q++) {
            const float br = exs[q][2 * k2], bi = exs[q][2 * k2 + 1];
            re[q] += ar * br - ai * bi;
            im[q] += ar * bi + ai * br;
          }
        }
        for (int q = 0; q < 4; q++) {
          const float mag2 = re[q] * re[q] + im[q] * im[q];
          if (mag2 > best_abs2) {
            best_abs2 = mag2;
            best_d = dl + q;
            best_re = re[q];
            best_im = im[q];
          }
        }
      }
      for (; dl <= hi; dl++) {
        const float *ex = exp_all + (dl + R) * 2 * len;
        VF vre = hn::Zero(df), vim = hn::Zero(df);
        long long k2 = 0;
        for (; k2 < vec_len; k2 += W) {
          const VF ar = hn::LoadU(df, pr + k2), ai = hn::LoadU(df, pi + k2);
          VF br, bi;
          hn::LoadInterleaved2(df, ex + 2 * k2, br, bi);
          vre = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vre));
          vim = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vim));
        }
        float re = hn::ReduceSum(df, vre);
        float im = hn::ReduceSum(df, vim);
        for (; k2 < len; k2++) {
          const float ar = pr[k2], ai = pi[k2];
          const float br = ex[2 * k2], bi = ex[2 * k2 + 1];
          re += ar * br - ai * bi;
          im += ar * bi + ai * br;
        }
        const float mag2 = re * re + im * im;
        if (mag2 > best_abs2) {
          best_abs2 = mag2;
          best_d = dl;
          best_re = re;
          best_im = im;
        }
      }
    } else {
      for (long long dl = lo; dl <= hi; dl++) {
        const float *ex = exp_all + (dl + R) * 2 * len;
        VF vre = hn::Zero(df), vim = hn::Zero(df);
        long long k = 0;
        for (; k + W <= len; k += W) {
          VF ar, ai, br, bi;
          hn::LoadInterleaved2(df, pa + 2 * k, ar, ai);
          hn::LoadInterleaved2(df, ex + 2 * k, br, bi);
          vre = hn::NegMulAdd(ai, bi, hn::MulAdd(ar, br, vre));
          vim = hn::MulAdd(ai, br, hn::MulAdd(ar, bi, vim));
        }
        float re = hn::ReduceSum(df, vre);
        float im = hn::ReduceSum(df, vim);
        for (; k < len; k++) {
          const float ar = pa[2 * k], ai = pa[2 * k + 1];
          const float br = ex[2 * k], bi = ex[2 * k + 1];
          re += ar * br - ai * bi;
          im += ar * bi + ai * br;
        }
        const float mag2 = re * re + im * im;
        if (mag2 > best_abs2) {
          best_abs2 = mag2;
          best_d = dl;
          best_re = re;
          best_im = im;
        }
      }
    }
    out_dl[i] = (int64_t)best_d;
    if (out_g) {
      out_g[2 * i] = best_re;
      out_g[2 * i + 1] = best_im;
    }
  }
}

/* Measure each multi-member template's peak |sum_k conj(bvecs[c, k]) * wc[t, k] * exp[l, k]|^2
   across lags [R - reach, R + reach], reusing pre-split exp_r/exp_i directly when aligned. */
int RetentionF32(const float *bvecs, const float *wc, const float *exp_all,
                 const float *exp_r, const float *exp_i, const int32_t *offsets,
                 const int32_t *members, long long nc, long long len, long long R,
                 long long reach, double *out_max2) {
  const hn::ScalableTag<float> df;
  using VF = hn::Vec<decltype(df)>;
  const long long W = (long long)hn::Lanes(df);
  const long long len_p = ((len + W - 1) / W) * W;
  const long long n_lags = 2 * reach + 1;
  const bool zero_copy_exp = (exp_r != nullptr && exp_i != nullptr && len == len_p);
  if (!tl_ret_scratch.ensure(zero_copy_exp ? 0 : n_lags, len_p)) return -1;
  const float *er = nullptr, *ei = nullptr;
  if (zero_copy_exp) {
    er = exp_r + (R - reach) * len;
    ei = exp_i + (R - reach) * len;
  } else {
    float *ewr = tl_ret_scratch.er, *ewi = tl_ret_scratch.ei;
    for (long long l = 0; l < n_lags; l++) {
      float *erl = ewr + l * len_p;
      float *eil = ewi + l * len_p;
      if (exp_r && exp_i) {
        memcpy(erl, exp_r + (R - reach + l) * len, (size_t)len * sizeof(float));
        memcpy(eil, exp_i + (R - reach + l) * len, (size_t)len * sizeof(float));
      } else {
        const float *ex = exp_all + (R - reach + l) * 2 * len;
        long long k = 0;
        for (; k + W <= len; k += W) {
          VF xr, xi;
          hn::LoadInterleaved2(df, ex + 2 * k, xr, xi);
          hn::StoreU(xr, df, erl + k);
          hn::StoreU(xi, df, eil + k);
        }
        for (; k < len; k++) {
          erl[k] = ex[2 * k];
          eil[k] = ex[2 * k + 1];
        }
      }
      for (long long k = len; k < len_p; k++) erl[k] = eil[k] = 0.0f;
    }
    er = ewr;
    ei = ewi;
  }
  float *pr = tl_ret_scratch.pr, *pi = tl_ret_scratch.pi;
  for (long long k = len; k < len_p; k++) pr[k] = pi[k] = 0.0f;
  for (long long c = 0; c < nc; c++) {
    const int32_t p0 = offsets[c], p1 = offsets[c + 1];
    if (p1 - p0 <= 1) {
      for (int32_t p = p0; p < p1; p++) out_max2[members[p]] = 0.0;
      continue;
    }
    const float *bc = bvecs + c * 2 * len;
    for (int32_t p = p0; p < p1; p++) {
      const int32_t t = members[p];
      const float *wt = wc + (long long)t * 2 * len;
      long long k = 0;
      for (; k + W <= len; k += W) {
        VF br, bi, wr, wi;
        hn::LoadInterleaved2(df, bc + 2 * k, br, bi);
        hn::LoadInterleaved2(df, wt + 2 * k, wr, wi);
        hn::StoreU(hn::MulAdd(br, wr, hn::Mul(bi, wi)), df, pr + k);
        hn::StoreU(hn::NegMulAdd(bi, wr, hn::Mul(br, wi)), df, pi + k);
      }
      for (; k < len; k++) {
        const float br = bc[2 * k], bi = bc[2 * k + 1];
        const float wr = wt[2 * k], wi = wt[2 * k + 1];
        pr[k] = br * wr + bi * wi;
        pi[k] = br * wi - bi * wr;
      }
      float max2 = 0.0f;
      long long l = 0;
      for (; l + 3 < n_lags; l += 4) {
        const float *er0 = er + l * len_p, *ei0 = ei + l * len_p;
        const float *er1 = er0 + len_p, *ei1 = ei0 + len_p;
        const float *er2 = er1 + len_p, *ei2 = ei1 + len_p;
        const float *er3 = er2 + len_p, *ei3 = ei2 + len_p;
        VF vr0 = hn::Zero(df), vi0 = hn::Zero(df);
        VF vr1 = hn::Zero(df), vi1 = hn::Zero(df);
        VF vr2 = hn::Zero(df), vi2 = hn::Zero(df);
        VF vr3 = hn::Zero(df), vi3 = hn::Zero(df);
        for (long long k2 = 0; k2 < len_p; k2 += W) {
          const VF xr = hn::LoadU(df, pr + k2), xi = hn::LoadU(df, pi + k2);
          const VF b0r = hn::LoadU(df, er0 + k2), b0i = hn::LoadU(df, ei0 + k2);
          vr0 = hn::NegMulAdd(xi, b0i, hn::MulAdd(xr, b0r, vr0));
          vi0 = hn::MulAdd(xi, b0r, hn::MulAdd(xr, b0i, vi0));
          const VF b1r = hn::LoadU(df, er1 + k2), b1i = hn::LoadU(df, ei1 + k2);
          vr1 = hn::NegMulAdd(xi, b1i, hn::MulAdd(xr, b1r, vr1));
          vi1 = hn::MulAdd(xi, b1r, hn::MulAdd(xr, b1i, vi1));
          const VF b2r = hn::LoadU(df, er2 + k2), b2i = hn::LoadU(df, ei2 + k2);
          vr2 = hn::NegMulAdd(xi, b2i, hn::MulAdd(xr, b2r, vr2));
          vi2 = hn::MulAdd(xi, b2r, hn::MulAdd(xr, b2i, vi2));
          const VF b3r = hn::LoadU(df, er3 + k2), b3i = hn::LoadU(df, ei3 + k2);
          vr3 = hn::NegMulAdd(xi, b3i, hn::MulAdd(xr, b3r, vr3));
          vi3 = hn::MulAdd(xi, b3r, hn::MulAdd(xr, b3i, vi3));
        }
        const float r0 = hn::ReduceSum(df, vr0), i0 = hn::ReduceSum(df, vi0);
        const float r1 = hn::ReduceSum(df, vr1), i1 = hn::ReduceSum(df, vi1);
        const float r2 = hn::ReduceSum(df, vr2), i2 = hn::ReduceSum(df, vi2);
        const float r3 = hn::ReduceSum(df, vr3), i3 = hn::ReduceSum(df, vi3);
        const float ms[4] = {
          r0 * r0 + i0 * i0, r1 * r1 + i1 * i1, r2 * r2 + i2 * i2, r3 * r3 + i3 * i3
        };
        for (int q = 0; q < 4; q++) {
          if (ms[q] > max2 || std::isnan(ms[q])) max2 = ms[q];
        }
      }
      for (; l + 1 < n_lags; l += 2) {
        const float *er0 = er + l * len_p, *ei0 = ei + l * len_p;
        const float *er1 = er0 + len_p, *ei1 = ei0 + len_p;
        VF vr0 = hn::Zero(df), vi0 = hn::Zero(df);
        VF vr1 = hn::Zero(df), vi1 = hn::Zero(df);
        for (long long k2 = 0; k2 < len_p; k2 += W) {
          const VF xr = hn::LoadU(df, pr + k2), xi = hn::LoadU(df, pi + k2);
          const VF b0r = hn::LoadU(df, er0 + k2), b0i = hn::LoadU(df, ei0 + k2);
          const VF b1r = hn::LoadU(df, er1 + k2), b1i = hn::LoadU(df, ei1 + k2);
          vr0 = hn::NegMulAdd(xi, b0i, hn::MulAdd(xr, b0r, vr0));
          vi0 = hn::MulAdd(xi, b0r, hn::MulAdd(xr, b0i, vi0));
          vr1 = hn::NegMulAdd(xi, b1i, hn::MulAdd(xr, b1r, vr1));
          vi1 = hn::MulAdd(xi, b1r, hn::MulAdd(xr, b1i, vi1));
        }
        const float r0 = hn::ReduceSum(df, vr0), i0 = hn::ReduceSum(df, vi0);
        const float r1 = hn::ReduceSum(df, vr1), i1 = hn::ReduceSum(df, vi1);
        const float m0 = r0 * r0 + i0 * i0, m1 = r1 * r1 + i1 * i1;
        if (m0 > max2 || std::isnan(m0)) max2 = m0;
        if (m1 > max2 || std::isnan(m1)) max2 = m1;
      }
      if (l < n_lags) {
        const float *er0 = er + l * len_p, *ei0 = ei + l * len_p;
        VF vr0 = hn::Zero(df), vi0 = hn::Zero(df);
        for (long long k2 = 0; k2 < len_p; k2 += W) {
          const VF xr = hn::LoadU(df, pr + k2), xi = hn::LoadU(df, pi + k2);
          const VF b0r = hn::LoadU(df, er0 + k2), b0i = hn::LoadU(df, ei0 + k2);
          vr0 = hn::NegMulAdd(xi, b0i, hn::MulAdd(xr, b0r, vr0));
          vi0 = hn::MulAdd(xi, b0r, hn::MulAdd(xr, b0i, vi0));
        }
        const float r0 = hn::ReduceSum(df, vr0), i0 = hn::ReduceSum(df, vi0);
        const float m0 = r0 * r0 + i0 * i0;
        if (m0 > max2 || std::isnan(m0)) max2 = m0;
      }
      out_max2[t] = (double)max2;
    }
  }
  return 0;
}

}  // namespace HWY_NAMESPACE
}  // namespace ap_tier0
HWY_AFTER_NAMESPACE();

#if HWY_ONCE
#if AP_HAVE_AVX1
HWY_PUSH_ATTRIBUTES("avx")
namespace ap_tier0 {
namespace avx1 {

static int PairScores(const float *ur, const float *ui, const float *sr, const float *si,
                      const double *v, long long mc, long long len, long long nsh,
                      const int32_t *sizes, long long size_cap, float *r2, int32_t *bs) {
  constexpr long long N = 8;
  constexpr long long A = 4;
  memset(r2, 0, (size_t)(mc * mc) * sizeof(float));
  memset(bs, 0, (size_t)(mc * mc) * sizeof(int32_t));
  if (mc < 2) return 0;
  const long long mcp = (mc + N - 1) / N * N;
  const long long mca = (mc + A - 1) / A * A;
  if (!tl_pair_scratch.ensure(len, mcp, mca, 0)) return -1;
  float *utr = tl_pair_scratch.utr, *uti = tl_pair_scratch.uti;
  float *tr = tl_pair_scratch.tr, *ti = tl_pair_scratch.ti;
  float *ar = tl_pair_scratch.ar, *ai = tl_pair_scratch.ai;
  float *best = tl_pair_scratch.best;
  int32_t *bidx = tl_pair_scratch.bidx;
  memset(utr, 0, (size_t)(len * mcp) * sizeof(float));
  memset(uti, 0, (size_t)(len * mcp) * sizeof(float));
  for (long long b = 0; b < mc; b++)
    for (long long k = 0; k < len; k++) {
      utr[k * mcp + b] = ur[b * len + k];
      uti[k * mcp + b] = ui[b * len + k];
    }
  memset(ar, 0, (size_t)(mca * len) * sizeof(float));
  memset(ai, 0, (size_t)(mca * len) * sizeof(float));
  memcpy(ar, ur, (size_t)(mc * len) * sizeof(float));
  memcpy(ai, ui, (size_t)(mc * len) * sizeof(float));
  for (long long i = 0; i < mca * mcp; i++) { best[i] = -1.f; bidx[i] = 0; }
  for (long long s = 0; s < nsh; s++) {
    for (long long k = 0; k < len; k++) {
      const __m256 c = _mm256_broadcast_ss(sr + s * len + k);
      const __m256 d = _mm256_broadcast_ss(si + s * len + k);
      for (long long b0 = 0; b0 < mcp; b0 += N) {
        const __m256 xr = _mm256_load_ps(utr + k * mcp + b0);
        const __m256 xi = _mm256_load_ps(uti + k * mcp + b0);
        _mm256_store_ps(tr + k * mcp + b0, _mm256_sub_ps(_mm256_mul_ps(c, xr), _mm256_mul_ps(d, xi)));
        _mm256_store_ps(ti + k * mcp + b0, _mm256_add_ps(_mm256_mul_ps(d, xr), _mm256_mul_ps(c, xi)));
      }
    }
    const __m256 vs_ps = _mm256_castsi256_ps(_mm256_set1_epi32((int)s));
    for (long long a0 = 0; a0 + 1 < mc; a0 += A) {
      const float *u0 = ar + a0 * len, *w0 = ai + a0 * len;
      for (long long b0 = (a0 + 1) / N * N; b0 < mcp; b0 += N) {
        __m256 re0 = _mm256_setzero_ps(), re1 = re0, re2 = re0, re3 = re0;
        __m256 im0 = re0, im1 = re0, im2 = re0, im3 = re0;
        for (long long k = 0; k < len; k++) {
          const __m256 br = _mm256_load_ps(tr + k * mcp + b0);
          const __m256 bi = _mm256_load_ps(ti + k * mcp + b0);
          __m256 x = _mm256_broadcast_ss(u0 + k), y = _mm256_broadcast_ss(w0 + k);
          re0 = _mm256_add_ps(_mm256_mul_ps(x, br), _mm256_add_ps(_mm256_mul_ps(y, bi), re0));
          im0 = _mm256_add_ps(_mm256_mul_ps(y, br), _mm256_sub_ps(im0, _mm256_mul_ps(x, bi)));
          x = _mm256_broadcast_ss(u0 + len + k); y = _mm256_broadcast_ss(w0 + len + k);
          re1 = _mm256_add_ps(_mm256_mul_ps(x, br), _mm256_add_ps(_mm256_mul_ps(y, bi), re1));
          im1 = _mm256_add_ps(_mm256_mul_ps(y, br), _mm256_sub_ps(im1, _mm256_mul_ps(x, bi)));
          x = _mm256_broadcast_ss(u0 + 2 * len + k); y = _mm256_broadcast_ss(w0 + 2 * len + k);
          re2 = _mm256_add_ps(_mm256_mul_ps(x, br), _mm256_add_ps(_mm256_mul_ps(y, bi), re2));
          im2 = _mm256_add_ps(_mm256_mul_ps(y, br), _mm256_sub_ps(im2, _mm256_mul_ps(x, bi)));
          x = _mm256_broadcast_ss(u0 + 3 * len + k); y = _mm256_broadcast_ss(w0 + 3 * len + k);
          re3 = _mm256_add_ps(_mm256_mul_ps(x, br), _mm256_add_ps(_mm256_mul_ps(y, bi), re3));
          im3 = _mm256_add_ps(_mm256_mul_ps(y, br), _mm256_sub_ps(im3, _mm256_mul_ps(x, bi)));
        }
        const __m256 vals[A] = {
          _mm256_add_ps(_mm256_mul_ps(re0, re0), _mm256_mul_ps(im0, im0)),
          _mm256_add_ps(_mm256_mul_ps(re1, re1), _mm256_mul_ps(im1, im1)),
          _mm256_add_ps(_mm256_mul_ps(re2, re2), _mm256_mul_ps(im2, im2)),
          _mm256_add_ps(_mm256_mul_ps(re3, re3), _mm256_mul_ps(im3, im3))
        };
        for (long long j = 0; j < A; j++) {
          float *bp = best + (a0 + j) * mcp + b0;
          float *ip = (float *)(bidx + (a0 + j) * mcp + b0);
          const __m256 old = _mm256_load_ps(bp);
          const __m256 gt = _mm256_cmp_ps(vals[j], old, _CMP_GT_OQ);
          _mm256_store_ps(bp, _mm256_blendv_ps(old, vals[j], gt));
          _mm256_store_ps(ip, _mm256_blendv_ps(_mm256_load_ps(ip), vs_ps, gt));
        }
      }
    }
  }
  for (long long a = 0; a < mc; a++) {
    for (long long b = a + 1; b < mc; b++) {
      if (sizes && (long long)sizes[a] + (long long)sizes[b] > size_cap) continue;
      const double vmin = v[a] < v[b] ? v[a] : v[b], vmax = v[a] > v[b] ? v[a] : v[b];
      if (vmin < 0.85 * vmax) continue;
      r2[a * mc + b] = best[a * mcp + b];
      bs[a * mc + b] = bidx[a * mcp + b];
    }
  }
  return 0;
}

static void RefineLags(const double *prod_ab, const double *exp_all, const int64_t *pdl,
                       long long npairs, long long len, long long R, long long half_span,
                       int64_t *out_dl, double *out_g) {
  for (long long i = 0; i < npairs; i++) {
    const double *pa = prod_ab + i * 2 * len;
    long long lo = pdl[i] - half_span;
    long long hi = pdl[i] + half_span;
    if (lo < -R) lo = -R;
    if (hi > R) hi = R;
    double best_abs = -1.0, best_re = 0.0, best_im = 0.0;
    long long best_d = lo;
    for (long long dl = lo; dl <= hi; dl++) {
      const double *ex = exp_all + (dl + R) * 2 * len;
      __m256d vre = _mm256_setzero_pd(), vim = _mm256_setzero_pd();
      long long k = 0;
      for (; k + 4 <= len; k += 4) {
        const __m256d p0 = _mm256_loadu_pd(pa + 2 * k);
        const __m256d p1 = _mm256_loadu_pd(pa + 2 * k + 4);
        const __m256d ar = _mm256_unpacklo_pd(p0, p1);
        const __m256d ai = _mm256_unpackhi_pd(p0, p1);
        const __m256d e0 = _mm256_loadu_pd(ex + 2 * k);
        const __m256d e1 = _mm256_loadu_pd(ex + 2 * k + 4);
        const __m256d br = _mm256_unpacklo_pd(e0, e1);
        const __m256d bi = _mm256_unpackhi_pd(e0, e1);
        vre = _mm256_sub_pd(_mm256_add_pd(_mm256_mul_pd(ar, br), vre), _mm256_mul_pd(ai, bi));
        vim = _mm256_add_pd(_mm256_mul_pd(ai, br), _mm256_add_pd(_mm256_mul_pd(ar, bi), vim));
      }
      alignas(32) double rbuf[4], ibuf[4];
      _mm256_store_pd(rbuf, vre);
      _mm256_store_pd(ibuf, vim);
      double re = (rbuf[0] + rbuf[2]) + (rbuf[1] + rbuf[3]);
      double im = (ibuf[0] + ibuf[2]) + (ibuf[1] + ibuf[3]);
      for (; k < len; k++) {
        const double ar = pa[2 * k], ai = pa[2 * k + 1];
        const double br = ex[2 * k], bi = ex[2 * k + 1];
        re += ar * br - ai * bi;
        im += ar * bi + ai * br;
      }
      const double mag = hypot(re, im);
      if (mag > best_abs) {
        best_abs = mag;
        best_d = dl;
        best_re = re;
        best_im = im;
      }
    }
    out_dl[i] = (int64_t)best_d;
    if (out_g) {
      out_g[2 * i] = best_re;
      out_g[2 * i + 1] = best_im;
    }
  }
}

static void RefineLagsF32(const float *prod_ab, const float *exp_all, const int64_t *pdl,
                          long long npairs, long long len, long long R, long long half_span,
                          int64_t *out_dl, float *out_g) {
  for (long long i = 0; i < npairs; i++) {
    const float *pa = prod_ab + i * 2 * len;
    const long long d0 = pdl[i] < -R ? -R : (pdl[i] > R ? R : pdl[i]);
    long long lo = d0 - half_span;
    long long hi = d0 + half_span;
    if (lo < -R) lo = -R;
    if (hi > R) hi = R;
    float best_abs2 = -1.0f, best_re = 0.0f, best_im = 0.0f;
    long long best_d = lo;
    for (long long dl = lo; dl <= hi; dl++) {
      const float *ex = exp_all + (dl + R) * 2 * len;
      __m256 vre = _mm256_setzero_ps(), vim = _mm256_setzero_ps();
      long long k = 0;
      for (; k + 8 <= len; k += 8) {
        const __m256 p0 = _mm256_loadu_ps(pa + 2 * k);
        const __m256 p1 = _mm256_loadu_ps(pa + 2 * k + 8);
        const __m256 ar = _mm256_shuffle_ps(p0, p1, 0x88);
        const __m256 ai = _mm256_shuffle_ps(p0, p1, 0xDD);
        const __m256 e0 = _mm256_loadu_ps(ex + 2 * k);
        const __m256 e1 = _mm256_loadu_ps(ex + 2 * k + 8);
        const __m256 br = _mm256_shuffle_ps(e0, e1, 0x88);
        const __m256 bi = _mm256_shuffle_ps(e0, e1, 0xDD);
        vre = _mm256_sub_ps(_mm256_add_ps(_mm256_mul_ps(ar, br), vre), _mm256_mul_ps(ai, bi));
        vim = _mm256_add_ps(_mm256_mul_ps(ai, br), _mm256_add_ps(_mm256_mul_ps(ar, bi), vim));
      }
      alignas(32) float rbuf[8], ibuf[8];
      _mm256_store_ps(rbuf, vre);
      _mm256_store_ps(ibuf, vim);
      float re = ((rbuf[0] + rbuf[1]) + (rbuf[2] + rbuf[3])) + ((rbuf[4] + rbuf[5]) + (rbuf[6] + rbuf[7]));
      float im = ((ibuf[0] + ibuf[1]) + (ibuf[2] + ibuf[3])) + ((ibuf[4] + ibuf[5]) + (ibuf[6] + ibuf[7]));
      for (; k < len; k++) {
        const float ar = pa[2 * k], ai = pa[2 * k + 1];
        const float br = ex[2 * k], bi = ex[2 * k + 1];
        re += ar * br - ai * bi;
        im += ar * bi + ai * br;
      }
      const float mag2 = re * re + im * im;
      if (mag2 > best_abs2) {
        best_abs2 = mag2;
        best_d = dl;
        best_re = re;
        best_im = im;
      }
    }
    out_dl[i] = (int64_t)best_d;
    if (out_g) {
      out_g[2 * i] = best_re;
      out_g[2 * i + 1] = best_im;
    }
  }
}

static int RetentionF32(const float *bvecs, const float *wc, const float *exp_all,
                        const float *exp_r, const float *exp_i, const int32_t *offsets,
                        const int32_t *members, long long nc, long long len, long long R,
                        long long reach, double *out_max2) {
  const long long n_lags = 2 * reach + 1;
  const long long len_p = ((len + 7) / 8) * 8;
  const bool zero_copy_exp = (exp_r != nullptr && exp_i != nullptr && len == len_p);
  if (!tl_ret_scratch.ensure(zero_copy_exp ? 0 : n_lags, len_p)) return -1;
  const float *er = nullptr, *ei = nullptr;
  if (zero_copy_exp) {
    er = exp_r + (R - reach) * len;
    ei = exp_i + (R - reach) * len;
  } else {
    float *ewr = tl_ret_scratch.er, *ewi = tl_ret_scratch.ei;
    for (long long l = 0; l < n_lags; l++) {
      float *erl = ewr + l * len_p;
      float *eil = ewi + l * len_p;
      if (exp_r && exp_i) {
        memcpy(erl, exp_r + (R - reach + l) * len, (size_t)len * sizeof(float));
        memcpy(eil, exp_i + (R - reach + l) * len, (size_t)len * sizeof(float));
      } else {
        const float *ex = exp_all + (R - reach + l) * 2 * len;
        for (long long k = 0; k < len; k++) {
          erl[k] = ex[2 * k];
          eil[k] = ex[2 * k + 1];
        }
      }
      for (long long k = len; k < len_p; k++) erl[k] = eil[k] = 0.0f;
    }
    er = ewr;
    ei = ewi;
  }
  float *pr = tl_ret_scratch.pr, *pi = tl_ret_scratch.pi;
  for (long long k = len; k < len_p; k++) pr[k] = pi[k] = 0.0f;
  for (long long c = 0; c < nc; c++) {
    const int32_t p0 = offsets[c], p1 = offsets[c + 1];
    if (p1 - p0 <= 1) {
      for (int32_t p = p0; p < p1; p++) out_max2[members[p]] = 0.0;
      continue;
    }
    const float *bc = bvecs + c * 2 * len;
    for (int32_t p = p0; p < p1; p++) {
      const int32_t t = members[p];
      const float *wt = wc + (long long)t * 2 * len;
      for (long long k = 0; k < len; k++) {
        const float br = bc[2 * k], bi = bc[2 * k + 1];
        const float wr = wt[2 * k], wi = wt[2 * k + 1];
        pr[k] = br * wr + bi * wi;
        pi[k] = br * wi - bi * wr;
      }
      float max2 = 0.0f;
      for (long long l = 0; l < n_lags; l++) {
        const float *erl = er + l * len_p, *eil = ei + l * len_p;
        __m256 vre = _mm256_setzero_ps(), vim = _mm256_setzero_ps();
        for (long long k = 0; k < len_p; k += 8) {
          const __m256 ar = _mm256_loadu_ps(pr + k), ai = _mm256_loadu_ps(pi + k);
          const __m256 br = _mm256_loadu_ps(erl + k), bi = _mm256_loadu_ps(eil + k);
          vre = _mm256_sub_ps(_mm256_add_ps(_mm256_mul_ps(ar, br), vre), _mm256_mul_ps(ai, bi));
          vim = _mm256_add_ps(_mm256_mul_ps(ai, br), _mm256_add_ps(_mm256_mul_ps(ar, bi), vim));
        }
        alignas(32) float rbuf[8], ibuf[8];
        _mm256_store_ps(rbuf, vre);
        _mm256_store_ps(ibuf, vim);
        const float re = ((rbuf[0] + rbuf[1]) + (rbuf[2] + rbuf[3])) + ((rbuf[4] + rbuf[5]) + (rbuf[6] + rbuf[7]));
        const float im = ((ibuf[0] + ibuf[1]) + (ibuf[2] + ibuf[3])) + ((ibuf[4] + ibuf[5]) + (ibuf[6] + ibuf[7]));
        const float m2 = re * re + im * im;
        if (m2 > max2 || std::isnan(m2)) max2 = m2;
      }
      out_max2[t] = (double)max2;
    }
  }
  return 0;
}

}  // namespace avx1
}  // namespace ap_tier0
HWY_POP_ATTRIBUTES
#endif

namespace ap_tier0 {
HWY_EXPORT(PairScores);
HWY_EXPORT(RefineLags);
HWY_EXPORT(RefineLagsF32);
HWY_EXPORT(RetentionF32);
#if AP_HAVE_AVX1
static inline bool use_avx1() {
  const ap_backend *b = ap_backend_active();
  return b && !strcmp(b->name, "AVX");
}
#endif
/* Dispatched unqualified from inside the namespace (see gauss.cc). */
static int Dispatch(const float *ur, const float *ui, const float *sr, const float *si,
                    const double *v, long long mc, long long len, long long nsh, float floor,
                    const int32_t *sizes, long long size_cap, float *r2, int32_t *bs) {
#if AP_HAVE_AVX1
  // every score exact: floor only allows less
  if (use_avx1()) return avx1::PairScores(ur, ui, sr, si, v, mc, len, nsh, sizes, size_cap, r2, bs);
#endif
  return HWY_DYNAMIC_DISPATCH(PairScores)(ur, ui, sr, si, v, mc, len, nsh, floor, sizes, size_cap, r2, bs);
}
static void DispatchRefine(const double *prod_ab, const double *exp_all, const int64_t *pdl,
                           long long npairs, long long len, long long R, long long half_span,
                           int64_t *out_dl, double *out_g) {
#if AP_HAVE_AVX1
  if (use_avx1()) {
    avx1::RefineLags(prod_ab, exp_all, pdl, npairs, len, R, half_span, out_dl, out_g);
    return;
  }
#endif
  HWY_DYNAMIC_DISPATCH(RefineLags)(prod_ab, exp_all, pdl, npairs, len, R, half_span, out_dl, out_g);
}
static void DispatchRefineF32(const float *prod_ab, const float *exp_all, const int64_t *pdl,
                              long long npairs, long long len, long long R, long long half_span,
                              int64_t *out_dl, float *out_g) {
#if AP_HAVE_AVX1
  if (use_avx1()) {
    avx1::RefineLagsF32(prod_ab, exp_all, pdl, npairs, len, R, half_span, out_dl, out_g);
    return;
  }
#endif
  HWY_DYNAMIC_DISPATCH(RefineLagsF32)(prod_ab, exp_all, pdl, npairs, len, R, half_span, out_dl,
                                      out_g);
}
static int DispatchRetentionF32(const float *bvecs, const float *wc, const float *exp_all,
                                const float *exp_r, const float *exp_i, const int32_t *offsets,
                                const int32_t *members, long long nc, long long len, long long R,
                                long long reach, double *out_max2) {
#if AP_HAVE_AVX1
  if (use_avx1())
    return avx1::RetentionF32(bvecs, wc, exp_all, exp_r, exp_i, offsets, members, nc, len, R,
                              reach, out_max2);
#endif
  return HWY_DYNAMIC_DISPATCH(RetentionF32)(bvecs, wc, exp_all, exp_r, exp_i, offsets, members,
                                            nc, len, R, reach, out_max2);
}
}  // namespace ap_tier0
/* The tier-0 pair scores of an mc-template chunk (see the top of this file), for the best
   target this CPU runs: exact where they reach floor, below floor where they do not.
   Returns 0, or -1 when out of memory. */
extern "C" int ap_tier0_pair_scores_sized(const float *ur, const float *ui, const float *sr,
                                          const float *si, const double *v, long long mc,
                                          long long len, long long nsh, float floor,
                                          const int32_t *sizes, long long size_cap,
                                          float *r2, int32_t *bs) {
  return ap_tier0::Dispatch(ur, ui, sr, si, v, mc, len, nsh, floor, sizes, size_cap, r2, bs);
}
extern "C" int ap_tier0_pair_scores(const float *ur, const float *ui, const float *sr,
                                    const float *si, const double *v, long long mc,
                                    long long len, long long nsh, float floor, float *r2,
                                    int32_t *bs) {
  return ap_tier0::Dispatch(ur, ui, sr, si, v, mc, len, nsh, floor, nullptr, 0, r2, bs);
}
extern "C" void ap_tier0_trim_scratch(void) {
  ap_tier0::tl_pair_scratch.reset();
  ap_tier0::tl_ret_scratch.reset();
}
extern "C" void ap_tier0_refine_lags(const double *prod_ab, const double *exp_all,
                                     const int64_t *pdl, long long npairs, long long len,
                                     long long R, long long half_span, int64_t *out_dl,
                                     double *out_g) {
  ap_tier0::DispatchRefine(prod_ab, exp_all, pdl, npairs, len, R, half_span, out_dl, out_g);
}
extern "C" void ap_tier0_refine_lags_f32(const float *prod_ab, const float *exp_all,
                                         const int64_t *pdl, long long npairs, long long len,
                                         long long R, long long half_span, int64_t *out_dl,
                                         float *out_g) {
  ap_tier0::DispatchRefineF32(prod_ab, exp_all, pdl, npairs, len, R, half_span, out_dl, out_g);
}
extern "C" int ap_tier0_retention_f32(const float *bvecs, const float *wc, const float *exp_all,
                                      const float *exp_r, const float *exp_i,
                                      const int32_t *offsets, const int32_t *members, long long nc,
                                      long long len, long long R, long long reach,
                                      double *out_max2) {
  return ap_tier0::DispatchRetentionF32(bvecs, wc, exp_all, exp_r, exp_i, offsets, members, nc,
                                        len, R, reach, out_max2);
}
#endif
