/* One pass of the shared-screener merging (_screeners.cluster_tier0_candidates): every
 * candidate merge of two clusters turned into a group of templates with one screener, or
 * turned down.
 *
 * The templates are C (nt, K) complex128 over a band of K bins, with weights w of the inner
 * product <a, b> = sum_k w[k] conj(a[k]) b[k], variances v and 1 / sqrt(v); a lag d turns a
 * vector by exp_all[d + R] (K unit phases), |d| <= R. The clusters of the level being merged
 * are cur (nc, K), their members cur_members[cur_offsets[c] : cur_offsets[c + 1]]. Candidate
 * g merges clusters ca[g] and cb[g], the second lagged cdl[g] against the first. For each:
 *
 *   1. Its members are the two clusters', sorted. It is turned down if the smallest member
 *      variance is under 0.80 of the largest.
 *   2. The frame the members are aligned in is the two clusters' unit vectors added in
 *      phase (the second at its lag), normalised.
 *   3. Each member's lag against that frame: the best of the coarse shifts (float32), then
 *      the best lag within half_span of it (ap_tier0_refine_lags_f32, float32 + FMA).
 *   4. The screener of the members at those lags (ap_tier0_mwu_f32, float32 + FMA with an
 *      early-skip floor of 0.995f when every group in a lane vector already clears it),
 *      scaled to the members' mean variance; a member's retention is its overlap with it
 *      times sqrt(mean variance / its own) computed in double, at most 1. The group is
 *      accepted if every retention reaches alpha_floor.
 *
 * The coarse shift sums, fine-lag refinement, and MWU screener synthesis run in float32 with
 * FMA enabled in setup.py for vector throughput, while double precision is preserved for
 * final variance scaling, retention checks, and acceptance bounds. */
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include <algorithm>
#include <vector>

extern "C" void ap_tier0_refine_lags(const double *prod_ab, const double *exp_all,
                                     const int64_t *pdl, long long npairs, long long len,
                                     long long R, long long half_span, int64_t *out_dl,
                                     double *out_g);
extern "C" void ap_tier0_refine_lags_f32(const float *prod_ab, const float *exp_all,
                                         const int64_t *pdl, long long npairs, long long len,
                                         long long R, long long half_span, int64_t *out_dl,
                                         float *out_g);
extern "C" void ap_tier0_coarse_sums(const float *xr, const float *xi, const float *sr,
                                     const float *si, long long K, long long nshp, float *re,
                                     float *im);
extern "C" int ap_tier0_mwu_f32(const float *u, const int64_t *counts, const float *ref,
                                const float *w, long long nb, long long M, long long K,
                                int steps, float skip_floor, float *c_out, float *ov_out);

namespace {

struct Cx { double r, i; };
struct Cx32 { float r, i; };
inline Cx mul(Cx a, Cx b) { return Cx{a.r * b.r - a.i * b.i, a.r * b.i + a.i * b.r}; }
inline Cx real(double x) { return Cx{x, 0.0}; }
inline Cx over(Cx a, double x) {
  const double rat = 0.0 / x, scl = 1.0 / (x + 0.0 * rat);
  return Cx{(a.r + a.i * rat) * scl, (a.i - a.r * rat) * scl};
}
inline double modulus(Cx a) {
  const double x = fabs(a.r), y = fabs(a.i), hi = x > y ? x : y, lo = x > y ? y : x;
  if (hi == 0.0) return 0.0;
  const double q = lo / hi;
  return hi * sqrt(fma(q, q, 1.0));
}
inline Cx32 mul32(Cx32 a, Cx32 b) { return Cx32{a.r * b.r - a.i * b.i, a.r * b.i + a.i * b.r}; }
inline float modulusf(float re, float im) {
  return sqrtf(re * re + im * im);
}

}  // namespace

namespace {

/* Reusable per-thread buffers for tier0_pass, Groups, and tier0_pair_level. */
struct PassScratch {
  std::vector<long long> kept, first, order, group, partner, slot, pl_partner;
  std::vector<int64_t> lag, fine, sizes, far, pl_lag;
  std::vector<float> w_f, sr, si, xr, xi, re, im, overlap;
  std::vector<double> screener, v_bar, alpha, rho;
  std::vector<Cx> pl_g;
  std::vector<Cx32> ex_f, frame, unit, prod, ua, ub, turned, refs, made, prod_f, g_f;
  std::vector<uint8_t> accepted;
  std::vector<int32_t> members, offsets;

  void reset() {
    std::vector<long long>().swap(kept);
    std::vector<long long>().swap(first);
    std::vector<long long>().swap(order);
    std::vector<long long>().swap(group);
    std::vector<long long>().swap(partner);
    std::vector<long long>().swap(slot);
    std::vector<long long>().swap(pl_partner);
    std::vector<int64_t>().swap(lag);
    std::vector<int64_t>().swap(fine);
    std::vector<int64_t>().swap(sizes);
    std::vector<int64_t>().swap(far);
    std::vector<int64_t>().swap(pl_lag);
    std::vector<float>().swap(w_f);
    std::vector<float>().swap(sr);
    std::vector<float>().swap(si);
    std::vector<float>().swap(xr);
    std::vector<float>().swap(xi);
    std::vector<float>().swap(re);
    std::vector<float>().swap(im);
    std::vector<float>().swap(overlap);
    std::vector<double>().swap(screener);
    std::vector<double>().swap(v_bar);
    std::vector<double>().swap(alpha);
    std::vector<double>().swap(rho);
    std::vector<Cx>().swap(pl_g);
    std::vector<Cx32>().swap(ex_f);
    std::vector<Cx32>().swap(frame);
    std::vector<Cx32>().swap(unit);
    std::vector<Cx32>().swap(prod);
    std::vector<Cx32>().swap(ua);
    std::vector<Cx32>().swap(ub);
    std::vector<Cx32>().swap(turned);
    std::vector<Cx32>().swap(refs);
    std::vector<Cx32>().swap(made);
    std::vector<Cx32>().swap(prod_f);
    std::vector<Cx32>().swap(g_f);
    std::vector<uint8_t>().swap(accepted);
    std::vector<int32_t>().swap(members);
    std::vector<int32_t>().swap(offsets);
  }
};
static thread_local PassScratch tl_pass_scratch;

/* Every candidate made a group or turned down. accepted (ncand): 1 for a group that is
   accepted. members, alpha (the candidates' member counts summed) and offsets (ncand + 1):
   every candidate's sorted members and, for an accepted one, their retentions. screener
   (ncand, K) complex128, v_bar and reach (ncand), written for the accepted: the group's
   screener, its mean variance and its largest member lag in absolute value. Either
   shifts_tr/shifts_ti (K, nshp) float32 or shifts (nsh, K) complex64 supplies the coarse shifts;
   either exp_all64 (2R+1, K) complex64 or exp_all (2R+1, K) complex128 supplies phases. */
long long Groups(
    const double *C, const double *inv_sqrt_v, const double *v, const double *w,
    const double *exp_all, const float *exp_all64, const float *shifts,
    const float *shifts_tr, const float *shifts_ti, const int64_t *shift_lags, long long K,
    long long R, long long nsh, long long half_span, const double *cur,
    const double *inv_sqrt_vc, const int32_t *cur_offsets, const int32_t *cur_members,
    const int64_t *ca, const int64_t *cb, const int64_t *cdl, long long ncand, int steps,
    double alpha_floor, uint8_t *accepted, double *screener, double *v_bar, int64_t *reach,
    int32_t *members, int32_t *offsets, double *alpha) {
  const Cx *Cz = (const Cx *)C, *ex = (const Cx *)exp_all, *cz = (const Cx *)cur;
  PassScratch &ws = tl_pass_scratch;
  // 1. every candidate's members, sorted; those whose variances are compatible go on
  std::vector<long long> &kept = ws.kept;
  kept.clear();
  long long total = 0, kept_members = 0;
  offsets[0] = 0;
  for (long long g = 0; g < ncand; g++) {
    int32_t *mem = members + total;
    long long m = 0;
    for (const int64_t c : {ca[g], cb[g]})
      for (int32_t p = cur_offsets[c]; p < cur_offsets[c + 1]; p++) mem[m++] = cur_members[p];
    std::sort(mem, mem + m);
    total += m;
    offsets[g + 1] = (int32_t)total;
    accepted[g] = 0;
    double lo = v[mem[0]], hi = lo;
    for (long long j = 1; j < m; j++) {
      lo = v[mem[j]] < lo ? v[mem[j]] : lo;
      hi = v[mem[j]] > hi ? v[mem[j]] : hi;
    }
    if (lo < 0.80 * hi) continue;
    kept.push_back(g);
    kept_members += m;
  }
  if (kept.empty()) return 0;
  const long long nk = (long long)kept.size();
  const long long n_ex = (2 * R + 1) * K;
  std::vector<float> &w_f = ws.w_f; w_f.resize((size_t)K);
  for (long long k = 0; k < K; k++) w_f[k] = (float)w[k];
  const Cx32 *ex_f_ptr = (const Cx32 *)exp_all64;
  if (!ex_f_ptr) {
    std::vector<Cx32> &ex_f = ws.ex_f; ex_f.resize((size_t)n_ex);
    for (long long i = 0; i < n_ex; i++) ex_f[i] = Cx32{(float)ex[i].r, (float)ex[i].i};
    ex_f_ptr = ex_f.data();
  }
  std::vector<Cx32> &frame = ws.frame; frame.resize((size_t)(nk * K));
  std::vector<Cx32> &unit = ws.unit; unit.resize((size_t)(kept_members * K));
  std::vector<Cx32> &prod = ws.prod; prod.resize((size_t)(kept_members * K));
  std::vector<int64_t> &lag = ws.lag; lag.resize((size_t)kept_members);
  std::vector<int64_t> &fine = ws.fine; fine.resize((size_t)kept_members);
  std::vector<Cx32> &ua = ws.ua; ua.resize((size_t)K);
  std::vector<Cx32> &ub = ws.ub; ub.resize((size_t)K);
  // the coarse shifts a lane each (src/tier0_mwu.cc): transposed, padded to 16
  const long long nshp = (nsh + 15) / 16 * 16;
  const float *sr_ptr = shifts_tr, *si_ptr = shifts_ti;
  if (!sr_ptr || !si_ptr) {
    std::vector<float> &sr = ws.sr; sr.resize((size_t)(K * nshp));
    std::vector<float> &si = ws.si; si.resize((size_t)(K * nshp));
    std::fill(sr.begin(), sr.begin() + (size_t)(K * nshp), 0.0f);
    std::fill(si.begin(), si.begin() + (size_t)(K * nshp), 0.0f);
    for (long long s = 0; s < nsh; s++)
      for (long long k = 0; k < K; k++) {
        sr[k * nshp + s] = shifts[2 * (s * K + k)];
        si[k * nshp + s] = shifts[2 * (s * K + k) + 1];
      }
    sr_ptr = sr.data();
    si_ptr = si.data();
  }
  std::vector<float> &xr = ws.xr; xr.resize((size_t)K);
  std::vector<float> &xi = ws.xi; xi.resize((size_t)K);
  std::vector<float> &re = ws.re; re.resize((size_t)nshp);
  std::vector<float> &im = ws.im; im.resize((size_t)nshp);
  long long row = 0;
  for (long long q = 0; q < nk; q++) {
    const long long g = kept[q];
    // 2. the frame: the two clusters' unit vectors added in phase, normalised in float32
    const Cx *a = cz + ca[g] * K, *b = cz + cb[g] * K;
    const float sa = (float)inv_sqrt_vc[ca[g]], sb = (float)inv_sqrt_vc[cb[g]];
    const int64_t d = cdl[g] < -R ? -R : (cdl[g] > R ? R : cdl[g]);
    const Cx32 *turn = ex_f_ptr + (d + R) * K;
    float ipr = 0.0f, ipi = 0.0f;
    for (long long k = 0; k < K; k++) {
      const Cx32 uak{(float)a[k].r * sa, (float)a[k].i * sa};
      const Cx32 ubk = mul32(Cx32{(float)b[k].r * sb, (float)b[k].i * sb}, turn[k]);
      ua[k] = uak;
      ub[k] = ubk;
      const float wr = w_f[k];
      ipr += wr * (uak.r * ubk.r + uak.i * ubk.i);
      ipi += wr * (uak.r * ubk.i - uak.i * ubk.r);
    }
    const float size = modulusf(ipr, ipi);
    const Cx32 phase = size > 1e-12f ? Cx32{ipr / size, -ipi / size} : Cx32{1.0f, 0.0f};
    Cx32 *f = frame.data() + q * K;
    float sum = 0.0f;
    for (long long k = 0; k < K; k++) {
      const Cx32 t = mul32(phase, ub[k]);
      const float fr = ua[k].r + t.r, fi = ua[k].i + t.i;
      f[k] = Cx32{fr, fi};
      sum += (fr * fr + fi * fi) * w_f[k];
    }
    const float inv_norm = 1.0f / sqrtf(sum > 1e-30f ? sum : 1e-30f);
    for (long long k = 0; k < K; k++) {
      f[k].r *= inv_norm;
      f[k].i *= inv_norm;
    }
    // 3. each member against the frame, and the best coarse shift
    for (int32_t p = offsets[g]; p < offsets[g + 1]; p++, row++) {
      const int32_t t = members[p];
      const Cx *ct = Cz + (long long)t * K;
      const float invt = (float)inv_sqrt_v[t];
      Cx32 *un = unit.data() + row * K, *pr = prod.data() + row * K;
      for (long long k = 0; k < K; k++) {
        const Cx32 uk{(float)ct[k].r * invt, (float)ct[k].i * invt};
        un[k] = uk;
        const float wfr = w_f[k] * f[k].r, wfi = -w_f[k] * f[k].i;
        const float prr = wfr * uk.r - wfi * uk.i;
        const float pri = wfr * uk.i + wfi * uk.r;
        pr[k] = Cx32{prr, pri};
        xr[k] = prr;
        xi[k] = pri;
      }
      ap_tier0_coarse_sums(xr.data(), xi.data(), sr_ptr, si_ptr, K, nshp, re.data(), im.data());
      float best = -1.0f;
      long long at = 0;
      for (long long s = 0; s < nsh; s++) {
        const float mag2 = re[s] * re[s] + im[s] * im[s];
        if (mag2 > best) { best = mag2; at = s; }
      }
      lag[row] = shift_lags[at];
    }
  }
  // the best lag within half_span of each coarse one (float32 SIMD)
  if (half_span > 0) {
    ap_tier0_refine_lags_f32((const float *)prod.data(), (const float *)ex_f_ptr, lag.data(),
                             kept_members, K, R, half_span, fine.data(), nullptr);
    lag.swap(fine);
  }
  // 4. the screeners, every kept group's in one batched float32 MWU call, ordered by size
  long long largest = 0;
  for (const long long g : kept) largest = std::max<long long>(largest, offsets[g + 1] - offsets[g]);
  std::vector<long long> &first = ws.first; first.resize((size_t)nk);
  for (long long q = 0, at = 0; q < nk; q++) {
    first[q] = at;
    at += offsets[kept[q] + 1] - offsets[kept[q]];
  }
  std::vector<long long> &order = ws.order; order.resize((size_t)nk);
  for (long long q = 0; q < nk; q++) order[q] = q;
  std::stable_sort(order.begin(), order.end(), [&](long long x, long long y) {
    return offsets[kept[x] + 1] - offsets[kept[x]] < offsets[kept[y] + 1] - offsets[kept[y]];
  });
  std::vector<Cx32> &turned = ws.turned; turned.resize((size_t)(nk * largest * K));
  std::vector<Cx32> &refs = ws.refs; refs.resize((size_t)(nk * K));
  std::vector<Cx32> &made = ws.made; made.resize((size_t)(nk * K));
  std::vector<float> &overlap = ws.overlap; overlap.resize((size_t)(nk * largest));
  std::vector<int64_t> &sizes = ws.sizes; sizes.resize((size_t)nk);
  for (long long x = 0; x < nk; x++) {
    const long long q = order[x], m = offsets[kept[q] + 1] - offsets[kept[q]];
    sizes[x] = m;
    memcpy(refs.data() + x * K, frame.data() + q * K, (size_t)K * sizeof(Cx32));
    for (long long j = 0; j < m; j++) {
      const Cx32 *un = unit.data() + (first[q] + j) * K;
      const Cx32 *turn = ex_f_ptr + (lag[first[q] + j] + R) * K;
      Cx32 *out = turned.data() + (x * largest + j) * K;
      for (long long k = 0; k < K; k++) out[k] = mul32(un[k], turn[k]);
    }
  }
  // Run MWU refinement unless every group's mean candidate already clears 0.995 retention
  const float skip_floor = 0.995f;
  if (ap_tier0_mwu_f32((const float *)turned.data(), sizes.data(), (const float *)refs.data(),
                       w_f.data(), nk, largest, K, steps, skip_floor, (float *)made.data(),
                       overlap.data()) != 0)
    throw std::bad_alloc();
  long long count = 0;
  for (long long x = 0; x < nk; x++) {
    const long long q = order[x], g = kept[q], m = sizes[x];
    const int32_t *mem = members + offsets[g];
    double vsum = 0.0;
    for (long long j = 0; j < m; j++) vsum += v[mem[j]];
    const double mean = vsum / (double)m;
    double least = HUGE_VAL;
    int64_t far = 0;
    for (long long j = 0; j < m; j++) {
      const double ratio = v[mem[j]] > 0.0 ? (mean / v[mem[j]]) : 0.0;
      const double keep = sqrt(ratio) * (double)overlap[x * largest + j];
      const double al = keep < 1.0 ? keep : 1.0;
      alpha[offsets[g] + j] = al;
      least = al < least ? al : least;
      const int64_t dj = lag[first[q] + j] < 0 ? -lag[first[q] + j] : lag[first[q] + j];
      far = dj > far ? dj : far;
    }
    if (!(least >= alpha_floor)) continue;
    accepted[g] = 1;
    count++;
    v_bar[g] = mean;
    reach[g] = far;
    const double scale = sqrt(mean);
    const Cx32 *c = made.data() + x * K;
    Cx *out = (Cx *)screener + g * K;
    for (long long k = 0; k < K; k++) out[k] = Cx{scale * (double)c[k].r, scale * (double)c[k].i};
  }
  return count;
}

}  // namespace

/* A pass: the level's clusters (cur (nc, K) complex128, variances cur_v, largest member lags
   cur_dl, members cur_members[cur_offsets[c] : cur_offsets[c + 1]]) and the candidate merges
   (ca, cb, cdl) in, the next level out. A merge that is accepted (see the top of this file)
   stands where the smaller of its two clusters stood, with its screener, its members' mean
   variance, its largest member lag and its members sorted; every other cluster stays as it
   is. next (nc, K), next_v, next_dl (nc), next_offsets (nc + 1) and next_members (the
   templates) take the next level's clusters, the first nc less the number accepted of them;
   alphas (the templates' retentions, in and out) gets the accepted groups' members'; *reach
   the largest lag of the next level. shifts (nsh, K) complex64 are the coarse shifts and
   shift_lags their lags. Returns the number accepted (0: nothing is written), or -1 when out
   of memory. */
extern "C" long long ap_tier0_pass(
    const double *C, const double *inv_sqrt_v, const double *v, const double *w,
    const double *exp_all, const float *exp_all64, const float *shifts,
    const float *shifts_tr, const float *shifts_ti, const int64_t *shift_lags, long long K,
    long long R, long long nsh, long long half_span, const double *cur,
    const double *inv_sqrt_vc, const double *cur_v, const int64_t *cur_dl,
    const int32_t *cur_offsets, const int32_t *cur_members, long long nc, const int64_t *ca,
    const int64_t *cb, const int64_t *cdl, long long ncand, int steps, double alpha_floor,
    double *next, double *next_v, int64_t *next_dl, int32_t *next_offsets,
    int32_t *next_members, double *alphas, int64_t *reach) try {
  long long total = 0;
  for (long long g = 0; g < ncand; g++)
    total += (cur_offsets[ca[g] + 1] - cur_offsets[ca[g]])
             + (cur_offsets[cb[g] + 1] - cur_offsets[cb[g]]);
  PassScratch &ws = tl_pass_scratch;
  auto &accepted = ws.accepted; accepted.resize((size_t)ncand);
  auto &screener = ws.screener; screener.resize((size_t)(2 * ncand * K));
  auto &v_bar = ws.v_bar; v_bar.resize((size_t)ncand);
  auto &alpha = ws.alpha; alpha.resize((size_t)total);
  auto &far = ws.far; far.resize((size_t)ncand);
  auto &members = ws.members; members.resize((size_t)total);
  auto &offsets = ws.offsets; offsets.resize((size_t)ncand + 1);
  const long long count = Groups(
      C, inv_sqrt_v, v, w, exp_all, exp_all64, shifts, shifts_tr, shifts_ti, shift_lags, K, R,
      nsh, half_span, cur, inv_sqrt_vc, cur_offsets, cur_members, ca, cb, cdl, ncand, steps,
      alpha_floor, accepted.data(), screener.data(), v_bar.data(), far.data(), members.data(),
      offsets.data(), alpha.data());
  if (count == 0) return 0;
  // the group a cluster went into, and the cluster it went there with
  auto &group = ws.group; group.assign((size_t)nc, -1);
  auto &partner = ws.partner; partner.assign((size_t)nc, -1);
  for (long long g = 0; g < ncand; g++) {
    if (!accepted[g]) continue;
    const long long lo = ca[g] < cb[g] ? ca[g] : cb[g], hi = ca[g] < cb[g] ? cb[g] : ca[g];
    group[lo] = g;
    partner[lo] = hi;
    partner[hi] = lo;
  }
  long long at = 0, pos = 0;
  int64_t largest = 0;
  for (long long c = 0; c < nc; c++) {
    if (partner[c] >= 0 && partner[c] < c) continue;
    next_offsets[at] = (int32_t)pos;
    if (partner[c] > c) {
      const long long g = group[c];
      memcpy(next + 2 * at * K, screener.data() + 2 * g * K, (size_t)(2 * K) * sizeof(double));
      next_v[at] = v_bar[g];
      next_dl[at] = far[g];
      for (int32_t p = offsets[g]; p < offsets[g + 1]; p++) {
        next_members[pos++] = members[p];
        alphas[members[p]] = alpha[p];
      }
    } else {
      memcpy(next + 2 * at * K, cur + 2 * c * K, (size_t)(2 * K) * sizeof(double));
      next_v[at] = cur_v[c];
      next_dl[at] = cur_dl[c];
      for (int32_t p = cur_offsets[c]; p < cur_offsets[c + 1]; p++)
        next_members[pos++] = cur_members[p];
    }
    largest = next_dl[at] > largest ? next_dl[at] : largest;
    at++;
  }
  next_offsets[at] = (int32_t)pos;
  *reach = largest;
  return count;
} catch (const std::bad_alloc &) {
  return -1;
}

/* The first level: the templates' pairs (pa, pb, the second lagged pdl against the first,
   from ap_tier0_match) made clusters of two, every other template a cluster of its own.
   A pair's lag is refined within half_span (ap_tier0_refine_lags) and the pair is kept if
   the two unit vectors' coherence rho there reaches rho_min; its screener is the two added
   in phase, scaled to their mean variance, and each member's retention
   sqrt(mean variance / its own) sqrt((1 + rho) / 2), at most 1. level (nt, K) complex128,
   level_v, level_dl (nt), offsets (nt + 1), members (nt) take the clusters, in the order of
   their first member; alphas (nt) every template's retention; *reach the largest pair lag.
   Returns the number of clusters; 0 when no pair is kept or they leave more than max_nc
   clusters (nothing is to be used); -1 when out of memory. */
extern "C" long long ap_tier0_pair_level(
    const double *C, const double *inv_sqrt_v, const double *v, const double *w,
    const double *exp_all, const float *exp_all64, long long nt, long long K, long long R,
    long long half_span, double rho_min, long long max_nc, const int32_t *pa, const int32_t *pb,
    const int64_t *pdl, long long npairs, double *level, double *level_v, int64_t *level_dl,
    int32_t *offsets, int32_t *members, double *alphas, int64_t *reach) try {
  if (npairs == 0 || nt - npairs > max_nc) return 0;
  const Cx *Cz = (const Cx *)C, *ex = (const Cx *)exp_all;
  PassScratch &ws = tl_pass_scratch;
  auto &lag = ws.pl_lag; lag.resize((size_t)npairs);
  auto &g = ws.pl_g; g.assign((size_t)npairs, Cx{0.0, 0.0});
  auto eval_exact_lag = [&](long long i, long long dl) -> Cx {
    const Cx *a = Cz + (long long)pa[i] * K, *b = Cz + (long long)pb[i] * K;
    const Cx *turn = ex + (dl + R) * K;
    const double scale = inv_sqrt_v[pa[i]] * inv_sqrt_v[pb[i]];
    double re = 0.0, im = 0.0;
    for (long long k = 0; k < K; k++) {
      const Cx x{a[k].r, -a[k].i};
      const Cx ab = mul(x, b[k]);
      const Cx z = mul(ab, turn[k]);
      const double wk = w[k] * scale;
      re += wk * z.r;
      im += wk * z.i;
    }
    return Cx{re, im};
  };
  if (half_span == 0) {
    for (long long i = 0; i < npairs; i++) {
      long long dl = pdl[i];
      if (dl < -R) dl = -R;
      if (dl > R) dl = R;
      lag[i] = dl;
      g[i] = eval_exact_lag(i, dl);
    }
  } else {
    const long long nlag = 2 * R + 1;
    const float *exf_ptr = exp_all64;
    if (!exf_ptr) {
      auto &ex_f = ws.ex_f; ex_f.resize((size_t)(nlag * K));
      for (long long j = 0; j < nlag * K; j++) ex_f[j] = Cx32{(float)ex[j].r, (float)ex[j].i};
      exf_ptr = (const float *)ex_f.data();
    }
    // Tiled L2-resident float32+FMA lag refinement, then exact double dot product on candidates.
    constexpr long long kTile = 64;
    const long long tile = npairs < kTile ? npairs : kTile;
    auto &prod_f = ws.prod_f; prod_f.resize((size_t)(tile * K));
    auto &g_f = ws.g_f; g_f.resize((size_t)tile);
    const double pre_floor = rho_min > 1e-3 ? rho_min - 1e-3 : 0.0;
    for (long long i0 = 0; i0 < npairs; i0 += kTile) {
      const long long cnt = npairs - i0 < kTile ? npairs - i0 : kTile;
      for (long long j = 0; j < cnt; j++) {
        const long long i = i0 + j;
        const Cx *a = Cz + (long long)pa[i] * K, *b = Cz + (long long)pb[i] * K;
        const double inv_a = inv_sqrt_v[pa[i]], inv_b = inv_sqrt_v[pb[i]];
        Cx32 *pf = prod_f.data() + j * K;
        for (long long k = 0; k < K; k++) {
          const Cx x = mul(a[k], real(inv_a)), y = mul(b[k], real(inv_b));
          const Cx pr = mul(mul(real(w[k]), Cx{x.r, -x.i}), y);
          pf[k] = Cx32{(float)pr.r, (float)pr.i};
        }
      }
      ap_tier0_refine_lags_f32((const float *)prod_f.data(), exf_ptr, pdl + i0,
                               cnt, K, R, half_span, lag.data() + i0, (float *)g_f.data());
      for (long long j = 0; j < cnt; j++) {
        const double r_est = hypot((double)g_f[j].r, (double)g_f[j].i);
        if (r_est >= pre_floor) g[i0 + j] = eval_exact_lag(i0 + j, lag[i0 + j]);
      }
    }
  }
  // the pairs coherent enough, and the template each is paired with
  auto &slot = ws.slot; slot.assign((size_t)nt, -1);
  auto &partner = ws.pl_partner; partner.assign((size_t)nt, -1);
  auto &rho = ws.rho; rho.resize((size_t)npairs);
  long long kept = 0;
  for (long long i = 0; i < npairs; i++) {
    rho[i] = modulus(g[i]);
    if (!(rho[i] >= rho_min)) continue;
    kept++;
    partner[pa[i]] = pb[i];
    partner[pb[i]] = pa[i];
    slot[pa[i]] = i;
  }
  if (kept == 0 || nt - kept > max_nc) return 0;
  for (long long t = 0; t < nt; t++) alphas[t] = 1.0;
  long long at = 0, pos = 0;
  int64_t largest = 0;
  Cx *out = (Cx *)level;
  for (long long t = 0; t < nt; t++) {
    if (partner[t] >= 0 && partner[t] < t) continue;
    offsets[at] = (int32_t)pos;
    if (partner[t] > t) {
      const long long i = slot[t], b = partner[t];
      const Cx *a_ptr = Cz + t * K, *b_ptr = Cz + b * K, *turn = ex + (lag[i] + R) * K;
      const double inv_a = inv_sqrt_v[t], inv_b = inv_sqrt_v[b];
      const Cx psi = over(Cx{g[i].r, -g[i].i}, rho[i]);
      const double target = 0.5 * (v[t] + v[b]);
      const double coef = sqrt(target) / sqrt(2.0 * (1.0 + rho[i]));
      const double base = sqrt(0.5 * (1.0 + rho[i]));
      for (long long k = 0; k < K; k++) {
        const Cx x = mul(a_ptr[k], real(inv_a));
        const Cx y = mul(b_ptr[k], real(inv_b));
        const Cx s = mul(psi, mul(y, turn[k]));
        out[at * K + k] = mul(real(coef), Cx{x.r + s.r, x.i + s.i});
      }
      const double ra = sqrt(target / v[t]) * base, rb = sqrt(target / v[b]) * base;
      alphas[t] = ra < 1.0 ? ra : 1.0;
      alphas[b] = rb < 1.0 ? rb : 1.0;
      level_v[at] = target;
      level_dl[at] = lag[i] < 0 ? -lag[i] : lag[i];
      largest = level_dl[at] > largest ? level_dl[at] : largest;
      members[pos++] = (int32_t)t;
      members[pos++] = (int32_t)b;
    } else {
      memcpy(out + at * K, Cz + t * K, (size_t)K * sizeof(Cx));
      level_v[at] = v[t];
      level_dl[at] = 0;
      members[pos++] = (int32_t)t;
    }
    at++;
  }
  offsets[at] = (int32_t)pos;
  *reach = largest;
  return at;
} catch (const std::bad_alloc &) {
  return -1;
}

extern "C" void ap_tier0_pass_trim_scratch(void) {
  tl_pass_scratch.reset();
}
