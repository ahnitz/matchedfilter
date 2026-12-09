/* Kernels of the shared-screener merging (_screeners.cluster_tier0_candidates) that run
 * independent group reductions in float32 with FMA + SIMD vectorization:
 * a group's shared screener (MwuImpl / ap_tier0_mwu_f32 / ap_tier0_mwu), and a vector's
 * sums against the coarse shifts (CoarseSums).
 *
 * A group's shared screener: the unit-norm vector over a band of K bins that its m members,
 * each phase-aligned to it, overlap best in the worst case.
 *   u: the members, (m, K) complex, lag-aligned. ref: initial frame, (K,). w: K real weights.
 * Two candidates are made and the one whose smallest member overlap is larger is kept:
 *   the mean of the members phased to ref, normalised;
 *   a minimax vector by `steps` rounds of multiplicative weights (skipped when every group
 *   in the vector already meets skip_floor under the mean candidate).
 * c_out: kept screener (K complex). ov_out: its overlap with each member (m).
 *
 * Both the batched routine (ScalableTag<float>, N groups per vector) and the single-group
 * plain routine (CappedTag<float, 1>) share MwuImpl so every group's result matches across
 * lanes and is strictly batch-independent when skip_floor >= 1.0f (as ap_tier0_mwu uses).
 * When skip_floor < 1.0f, MWU is skipped only if all groups in the lane vector already meet
 * skip_floor under their mean screener. */
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "alloc.h"

#ifndef AP_TIER0_MWU_SCRATCH_DEFINED
#define AP_TIER0_MWU_SCRATCH_DEFINED
namespace ap_t0mwu {
struct MwuScratch {
  float *buf = nullptr;
  size_t cap = 0;

  void reset() {
    ap_free(buf);
    buf = nullptr;
    cap = 0;
  }

  ~MwuScratch() { reset(); }

  float *ensure(size_t need) {
    if (need <= cap && buf) return buf;
    float *next = (float *)ap_alloc64(need * sizeof(float));
    if (!next) return nullptr;
    ap_free(buf);
    buf = next;
    cap = need;
    return buf;
  }
};
static thread_local MwuScratch tl_mwu_scratch;
}  // namespace ap_t0mwu
#endif

#undef HWY_TARGET_INCLUDE
#define HWY_TARGET_INCLUDE "tier0_mwu.cc"
#include "hwy/foreach_target.h"  // must come before highway.h
#include "hwy/highway.h"

HWY_BEFORE_NAMESPACE();
namespace ap_t0mwu {
namespace HWY_NAMESPACE {
namespace hn = hwy::HWY_NAMESPACE;

/* Shared screener over Tag (ScalableTag<float> for batched N-lane execution, or
 * CappedTag<float, 1> for single-group plain execution). Returns 0, or -1 on OOM. */
template <class Tag>
int MwuImpl(Tag d, const float *u, const int64_t *counts, const float *ref, const float *w,
            long long nb, long long M, long long K, int steps, float skip_floor, float *c_out,
            float *ov_out) {
  using V = hn::Vec<Tag>;
  const long long N = (long long)hn::Lanes(d);
  const size_t vecs = (size_t)(4 * M * K + 4 * K + 3 * M);
  float *buf = tl_mwu_scratch.ensure(vecs * (size_t)N);
  if (!buf) return -1;
  float *ur = buf, *ui = ur + M * K * N, *tr = ui + M * K * N, *ti = tr + M * K * N;
  float *cr = ti + M * K * N, *ci = cr + K * N, *mr = ci + K * N, *mi = mr + K * N;
  float *wt = mi + K * N, *om = wt + M * N, *ov = om + M * N;
  HWY_ALIGN float a[HWY_MAX_LANES_D(Tag)];
  HWY_ALIGN float lane_m[HWY_MAX_LANES_D(Tag)];
  const V one = hn::Set(d, 1.0f), zero = hn::Zero(d), tiny = hn::Set(d, 1e-12f);
  const V floor_ = hn::Set(d, 1e-30f), inf = hn::Set(d, HUGE_VALF);
  const V skip_v = hn::Set(d, skip_floor);

  auto hyp = [&](V x, V y) {
    return hn::Sqrt(hn::MulAdd(x, x, hn::Mul(y, y)));
  };
  auto dot = [&](const float *xr, const float *xi, const float *yr, const float *yi, V *gr,
                 V *gi) {
    V sr = zero, si = zero;
    for (long long k = 0; k < K; k++) {
      const V wk = hn::Set(d, w[k]);
      const V xrk = hn::Load(d, xr + k * N), xik = hn::Load(d, xi + k * N);
      const V yrk = hn::Load(d, yr + k * N), yik = hn::Load(d, yi + k * N);
      const V pr = hn::MulAdd(xrk, yrk, hn::Mul(xik, yik));
      const V pi = hn::NegMulAdd(xik, yrk, hn::Mul(xrk, yik));
      sr = hn::MulAdd(wk, pr, sr);
      si = hn::MulAdd(wk, pi, si);
    }
    *gr = sr;
    *gi = si;
  };
  auto normalise = [&](float *xr, float *xi, V nrm) {
    const V inv = hn::Div(one, hn::Sqrt(hn::IfThenElse(hn::Gt(nrm, floor_), nrm, floor_)));
    for (long long k = 0; k < K; k++) {
      hn::Store(hn::Mul(hn::Load(d, xr + k * N), inv), d, xr + k * N);
      hn::Store(hn::Mul(hn::Load(d, xi + k * N), inv), d, xi + k * N);
    }
  };

  for (long long g0 = 0; g0 < nb; g0 += N) {
    long long m = 0;
    for (long long l = 0; l < N; l++) {
      const long long mg = counts[g0 + l < nb ? g0 + l : nb - 1];
      lane_m[l] = (float)mg;
      m = mg > m ? mg : m;
    }
    for (long long l = 0; l < N; l++) {
      const long long g = g0 + l < nb ? g0 + l : nb - 1;
      const long long mg = counts[g];
      const float *ug = u + 2 * g * M * K, *rg = ref + 2 * g * K;
      for (long long e = 0; e < m * K; e++) {
        ur[e * N + l] = e < mg * K ? ug[2 * e] : 0.0f;
        ui[e * N + l] = e < mg * K ? ug[2 * e + 1] : 0.0f;
      }
      for (long long k = 0; k < K; k++) {
        cr[k * N + l] = rg[2 * k];
        ci[k * N + l] = rg[2 * k + 1];
      }
    }
    const V count = hn::Load(d, lane_m);
    auto has = [&](long long j) { return hn::Lt(hn::Set(d, (float)j), count); };

    // Phase every member to the reference frame
    for (long long j = 0; j < m; j++) {
      V gr, gi;
      dot(cr, ci, ur + j * K * N, ui + j * K * N, &gr, &gi);
      const V ag = hyp(gr, gi);
      const auto ok = hn::Gt(ag, tiny);
      const V pr = hn::IfThenElse(ok, hn::Div(gr, ag), one);
      const V pi = hn::IfThenElse(ok, hn::Div(hn::Neg(gi), ag), zero);
      for (long long k = 0; k < K; k++) {
        const V xr = hn::Load(d, ur + (j * K + k) * N), xi = hn::Load(d, ui + (j * K + k) * N);
        hn::Store(hn::NegMulAdd(xi, pi, hn::Mul(xr, pr)), d, tr + (j * K + k) * N);
        hn::Store(hn::MulAdd(xr, pi, hn::Mul(xi, pr)), d, ti + (j * K + k) * N);
      }
    }

    // Mean candidate and its member overlaps (inactive j >= mg have tr = ti = 0)
    V nrm = zero;
    for (long long k = 0; k < K; k++) {
      V sr = zero, si = zero;
      for (long long j = 0; j < m; j++) {
        sr = hn::Add(sr, hn::Load(d, tr + (j * K + k) * N));
        si = hn::Add(si, hn::Load(d, ti + (j * K + k) * N));
      }
      sr = hn::Div(sr, count);
      si = hn::Div(si, count);
      hn::Store(sr, d, mr + k * N);
      hn::Store(si, d, mi + k * N);
      nrm = hn::MulAdd(hn::MulAdd(sr, sr, hn::Mul(si, si)), hn::Set(d, w[k]), nrm);
    }
    normalise(mr, mi, nrm);
    V min_mean = inf;
    for (long long j = 0; j < m; j++) {
      V gr, gi;
      dot(mr, mi, ur + j * K * N, ui + j * K * N, &gr, &gi);
      const V o = hyp(gr, gi);
      hn::Store(o, d, om + j * N);
      min_mean = hn::IfThenElse(hn::And(has(j), hn::Lt(o, min_mean)), o, min_mean);
    }

    // Skip iterative minimax refinement when every group in the vector already clears skip_floor
    if (hn::AllTrue(d, hn::Ge(min_mean, skip_v))) {
      for (long long l = 0; l < N && g0 + l < nb; l++) {
        const long long g = g0 + l;
        for (long long k = 0; k < K; k++) {
          c_out[2 * (g * K + k)] = mr[k * N + l];
          c_out[2 * (g * K + k) + 1] = mi[k * N + l];
        }
        for (long long j = 0; j < counts[g]; j++) ov_out[g * M + j] = om[j * N + l];
      }
      continue;
    }

    // Minimax candidate: steps rounds of multiplicative weights, then the final sum
    for (long long j = 0; j < m; j++) hn::Store(one, d, wt + j * N);
    for (int it = 0; it <= steps; it++) {
      nrm = zero;
      for (long long k = 0; k < K; k++) {
        V sr = zero, si = zero;
        for (long long j = 0; j < m; j++) {
          const V wj = hn::Load(d, wt + j * N);
          sr = hn::MulAdd(wj, hn::Load(d, tr + (j * K + k) * N), sr);
          si = hn::MulAdd(wj, hn::Load(d, ti + (j * K + k) * N), si);
        }
        hn::Store(sr, d, cr + k * N);
        hn::Store(si, d, ci + k * N);
        nrm = hn::MulAdd(hn::MulAdd(sr, sr, hn::Mul(si, si)), hn::Set(d, w[k]), nrm);
      }
      normalise(cr, ci, nrm);
      if (it == steps) break;
      V dmin = inf;
      for (long long j = 0; j < m; j++) {
        float *yr = tr + j * K * N, *yi = ti + j * K * N;
        V gr, gi;
        dot(cr, ci, yr, yi, &gr, &gi);
        const V ag = hyp(gr, gi);
        const auto ok = hn::Gt(ag, tiny);
        const V pr = hn::IfThenElse(ok, hn::Div(gr, ag), one);
        const V pi = hn::IfThenElse(ok, hn::Div(hn::Neg(gi), ag), zero);
        for (long long k = 0; k < K; k++) {
          const V xr = hn::Load(d, yr + k * N), xi = hn::Load(d, yi + k * N);
          hn::Store(hn::NegMulAdd(xi, pi, hn::Mul(xr, pr)), d, yr + k * N);
          hn::Store(hn::MulAdd(xr, pi, hn::Mul(xi, pr)), d, yi + k * N);
        }
        const V gap = hn::Sub(one, ag);
        const V def = hn::IfThenElse(hn::Gt(gap, zero), gap, zero);
        hn::Store(def, d, ov + j * N);
        dmin = hn::IfThenElse(hn::And(has(j), hn::Lt(def, dmin)), def, dmin);
      }
      V mean = zero;
      const V rate = hn::Set(d, 25.0f), cap = hn::Set(d, 10.0f);
      for (long long j = 0; j < m; j++) {
        const V e = hn::Mul(rate, hn::Sub(hn::Load(d, ov + j * N), dmin));
        hn::Store(hn::IfThenElse(hn::Lt(e, cap), e, cap), d, a);
        for (long long l = 0; l < N; l++) a[l] = (float)j < lane_m[l] ? expf(a[l]) : 1.0f;
        const V wj = hn::Mul(hn::Load(d, wt + j * N), hn::Load(d, a));
        hn::Store(wj, d, wt + j * N);
        mean = hn::IfThenElse(has(j), hn::Add(mean, wj), mean);
      }
      mean = hn::Div(mean, count);
      for (long long j = 0; j < m; j++)
        hn::Store(hn::Div(hn::Load(d, wt + j * N), mean), d, wt + j * N);
    }
    V min_mwu = inf;
    for (long long j = 0; j < m; j++) {
      V gr, gi;
      dot(cr, ci, ur + j * K * N, ui + j * K * N, &gr, &gi);
      const V o = hyp(gr, gi);
      hn::Store(o, d, ov + j * N);
      min_mwu = hn::IfThenElse(hn::And(has(j), hn::Lt(o, min_mwu)), o, min_mwu);
    }
    hn::Store(hn::IfThenElse(hn::Ge(min_mwu, min_mean), one, zero), d, a);
    for (long long l = 0; l < N && g0 + l < nb; l++) {
      const long long g = g0 + l;
      const float *xr = a[l] != 0.0f ? cr : mr, *xi = a[l] != 0.0f ? ci : mi;
      const float *xo = a[l] != 0.0f ? ov : om;
      for (long long k = 0; k < K; k++) {
        c_out[2 * (g * K + k)] = xr[k * N + l];
        c_out[2 * (g * K + k) + 1] = xi[k * N + l];
      }
      for (long long j = 0; j < counts[g]; j++) ov_out[g * M + j] = xo[j * N + l];
    }
  }
  return 0;
}

int MwuBatchF32(const float *u, const int64_t *counts, const float *ref, const float *w,
                long long nb, long long M, long long K, int steps, float skip_floor,
                float *c_out, float *ov_out) {
  return MwuImpl(hn::ScalableTag<float>(), u, counts, ref, w, nb, M, K, steps, skip_floor,
                 c_out, ov_out);
}

int MwuPlainF32(const float *u, const int64_t *counts, const float *ref, const float *w,
                long long nb, long long M, long long K, int steps, float skip_floor,
                float *c_out, float *ov_out) {
  const hn::CappedTag<float, 1> d1;
  for (long long g = 0; g < nb; g++) {
    if (MwuImpl(d1, u + 2 * g * M * K, counts + g, ref + 2 * g * K, w, 1, M, K, steps,
                skip_floor, c_out + 2 * g * K, ov_out + g * M) != 0)
      return -1;
  }
  return 0;
}

/* A vector's float32 FMA sums against every coarse shift (src/tier0_pass.cc). */
void CoarseSums(const float *xr, const float *xi, const float *sr, const float *si,
                long long K, long long nshp, float *re, float *im) {
  const hn::ScalableTag<float> d;
  using V = hn::Vec<decltype(d)>;
  const long long N = (long long)hn::Lanes(d);
  for (long long s0 = 0; s0 < nshp; s0 += N) {
    V ar = hn::Zero(d), ai = hn::Zero(d);
    for (long long k = 0; k < K; k++) {
      const V a = hn::Set(d, xr[k]), b = hn::Set(d, xi[k]);
      const V cr = hn::LoadU(d, sr + k * nshp + s0), ci = hn::LoadU(d, si + k * nshp + s0);
      ar = hn::MulAdd(a, cr, hn::NegMulAdd(b, ci, ar));
      ai = hn::MulAdd(a, ci, hn::MulAdd(b, cr, ai));
    }
    hn::StoreU(ar, d, re + s0);
    hn::StoreU(ai, d, im + s0);
  }
}

}  // namespace HWY_NAMESPACE
}  // namespace ap_t0mwu
HWY_AFTER_NAMESPACE();

#if HWY_ONCE
namespace ap_t0mwu {
HWY_EXPORT(MwuBatchF32);
HWY_EXPORT(MwuPlainF32);
HWY_EXPORT(CoarseSums);
}  // namespace ap_t0mwu

extern "C" void ap_tier0_mwu_trim_scratch(void) {
  ap_t0mwu::tl_mwu_scratch.reset();
}

static int RunMwuDouble(bool plain, const double *u, const int64_t *counts, const double *ref,
                        const double *w, long long nb, long long M, long long K, int steps,
                        double *c_out, double *ov_out) {
  const size_t nu = (size_t)(2 * nb * M * K);
  const size_t nref = (size_t)(2 * nb * K);
  const size_t nw = (size_t)K;
  const size_t nov = (size_t)(nb * M);
  float *fbuf = (float *)ap_scratch64((nu + nref + nw + nref + nov) * sizeof(float));
  if (!fbuf) return -1;
  float *uf = fbuf, *rf = uf + nu, *wf = rf + nref, *cf = wf + nw, *ovf = cf + nref;
  for (size_t i = 0; i < nu; i++) uf[i] = (float)u[i];
  for (size_t i = 0; i < nref; i++) rf[i] = (float)ref[i];
  for (size_t i = 0; i < nw; i++) wf[i] = (float)w[i];
  const int rc = plain
      ? HWY_DYNAMIC_DISPATCH(ap_t0mwu::MwuPlainF32)(uf, counts, rf, wf, nb, M, K, steps, 2.0f,
                                                    cf, ovf)
      : HWY_DYNAMIC_DISPATCH(ap_t0mwu::MwuBatchF32)(uf, counts, rf, wf, nb, M, K, steps, 2.0f,
                                                    cf, ovf);
  if (rc == 0) {
    for (size_t i = 0; i < nref; i++) c_out[i] = (double)cf[i];
    for (long long g = 0; g < nb; g++)
      for (long long j = 0; j < counts[g]; j++) ov_out[g * M + j] = (double)ovf[g * M + j];
  }
  ap_free(fbuf);
  return rc;
}

extern "C" int ap_tier0_mwu_f32(const float *u, const int64_t *counts, const float *ref,
                                const float *w, long long nb, long long M, long long K,
                                int steps, float skip_floor, float *c_out, float *ov_out) {
  return HWY_DYNAMIC_DISPATCH(ap_t0mwu::MwuBatchF32)(u, counts, ref, w, nb, M, K, steps,
                                                  skip_floor, c_out, ov_out);
}

/* Every group's shared screener (MwuBatchF32), for the best target this CPU runs. Returns 0,
   or -1 when out of memory. */
extern "C" int ap_tier0_mwu(const double *u, const int64_t *counts, const double *ref,
                            const double *w, long long nb, long long M, long long K, int steps,
                            double *c_out, double *ov_out) {
  return RunMwuDouble(false, u, counts, ref, w, nb, M, K, steps, c_out, ov_out);
}

/* A vector's float32 sums against every coarse shift (CoarseSums above). */
extern "C" void ap_tier0_coarse_sums(const float *xr, const float *xi, const float *sr,
                                     const float *si, long long K, long long nshp, float *re,
                                     float *im) {
  HWY_DYNAMIC_DISPATCH(ap_t0mwu::CoarseSums)(xr, xi, sr, si, K, nshp, re, im);
}

/* The same by the single-group routine, group by group. */
extern "C" int ap_tier0_mwu_plain(const double *u, const int64_t *counts, const double *ref,
                                  const double *w, long long nb, long long M, long long K,
                                  int steps, double *c_out, double *ov_out) {
  return RunMwuDouble(true, u, counts, ref, w, nb, M, K, steps, c_out, ov_out);
}
#endif
