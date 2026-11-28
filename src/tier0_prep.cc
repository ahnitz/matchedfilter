/* The shared-screener clustering's preparation of a band's vectors
 * (_screeners._band_setup and the start of each merging pass in cluster_tier0_candidates).
 *
 * ap_tier0_band: a bank's templates over the K bins of a band, H (nt, K) complex128, scaled
 * by `scale` (1 / sqrt of the profile's power there) as C;
 * the weights W = p / max(m, 1e-6 max(m)), m each bin's mean |H|^2 over the templates; each
 * template's variance v = sum_k W |C|^2; 1 / sqrt(v) where v > 0, else 0; sqrt(W); and the
 * complex64 rows W C / sqrt(v).
 *
 * ap_tier0_units: rows x (m of K complex128) with variances var and a mask of the rows to
 * take part: 1 / sqrt(var) for those (0 for the others), the complex64 unit vectors
 * x sqrt(W) / sqrt(var), and the taking-part rows in order of their mean in-band frequency,
 * sum_k |u_k|^2 (k_lo + k), a stable sort.
 *
 * This is the numpy code it replaced, operation for operation: a product of a complex number
 * and a real one is the complex product with a zero imaginary part (numpy promotes the real),
 * a mean over the templates adds them one after another (numpy's reduction along the first
 * axis) and divides by their count, a sum over a row is numpy's pairwise sum (in float32 for
 * the float32 rows), and every value is rounded where numpy stores it. Built with
 * floating-point contraction off (setup.py). tests/test_tier0_prep.py holds the numpy code as
 * the reference. */
#include <math.h>
#include <stddef.h>
#include <stdint.h>

#include <algorithm>
#include <vector>

namespace {

struct Cx { double r, i; };
inline Cx mul(Cx a, Cx b) { return Cx{a.r * b.r - a.i * b.i, a.r * b.i + a.i * b.r}; }
inline Cx real(double x) { return Cx{x, 0.0}; }

// numpy's pairwise sum (loops_utils.h), in the element type T
template <typename T>
T pairwise(const T *a, long long n) {
  if (n < 8) {
    T res = 0;
    for (long long i = 0; i < n; i++) res += a[i];
    return res;
  }
  if (n <= 128) {
    T r[8];
    for (int j = 0; j < 8; j++) r[j] = a[j];
    long long i = 8;
    for (; i < n - (n % 8); i += 8)
      for (int j = 0; j < 8; j++) r[j] += a[i + j];
    T res = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
    for (; i < n; i++) res += a[i];
    return res;
  }
  long long n2 = n / 2;
  n2 -= n2 % 8;
  return pairwise(a, n2) + pairwise(a + n2, n - n2);
}

}  // namespace

extern "C" long long ap_tier0_units(const double *x, const double *var, const uint8_t *take,
                                    const double *sqrt_w, long long m, long long K,
                                    long long k_lo, double *inv, float *u, int64_t *order) {
  const Cx *xz = (const Cx *)x;
  for (long long i = 0; i < m; i++) inv[i] = take[i] ? 1.0 / sqrt(var[i]) : 0.0;
  for (long long i = 0; i < m; i++)
    for (long long k = 0; k < K; k++) {
      const Cx z = mul(xz[i * K + k], real(inv[i] * sqrt_w[k]));
      u[2 * (i * K + k)] = (float)z.r;
      u[2 * (i * K + k) + 1] = (float)z.i;
    }
  // the taking-part rows by mean in-band frequency, sum_k |u_k|^2 (float32) * (float32) k
  std::vector<float> kf((size_t)K), prod((size_t)K);
  for (long long k = 0; k < K; k++) kf[(size_t)k] = (float)(double)(k_lo + k);
  std::vector<std::pair<float, long long>> keyed;
  for (long long i = 0; i < m; i++) {
    if (!take[i]) continue;
    for (long long k = 0; k < K; k++) {
      const float re = u[2 * (i * K + k)], im = u[2 * (i * K + k) + 1];
      prod[(size_t)k] = (re * re + im * im) * kf[(size_t)k];
    }
    keyed.emplace_back(0.0f + pairwise(prod.data(), K), i);
  }
  std::stable_sort(keyed.begin(), keyed.end(),
                   [](const std::pair<float, long long> &a, const std::pair<float, long long> &b) {
                     return a.first < b.first;
                   });
  for (size_t j = 0; j < keyed.size(); j++) order[j] = keyed[j].second;
  return (long long)keyed.size();
}

extern "C" int ap_tier0_band(const double *H, long long nt, long long K, const double *p,
                             double scale, double *C, double *w,
                             double *v, uint8_t *valid, double *inv, double *sqrt_w,
                             float *wc) {
  Cx *Cz = (Cx *)C;
  std::vector<double> mean((size_t)K, 0.0);
  for (long long i = 0; i < nt; i++)
    for (long long k = 0; k < K; k++) {
      const double hr = H[2 * (i * K + k)], hi = H[2 * (i * K + k) + 1];
      Cz[i * K + k] = mul(Cx{hr, hi}, real(scale));
      mean[(size_t)k] = mean[(size_t)k] + (hr * hr + hi * hi);
    }
  double top = 0.0;
  for (long long k = 0; k < K; k++) {
    mean[(size_t)k] = mean[(size_t)k] / (double)nt;
    top = (k == 0 || mean[(size_t)k] > top) ? mean[(size_t)k] : top;
  }
  if (!(top > 0.0)) return -1;
  const double least = 1e-6 * top;
  for (long long k = 0; k < K; k++) {
    w[k] = p[k] / (mean[(size_t)k] > least ? mean[(size_t)k] : least);
    sqrt_w[k] = sqrt(w[k]);
  }
  std::vector<double> row((size_t)K);
  for (long long i = 0; i < nt; i++) {
    for (long long k = 0; k < K; k++) {
      const Cx c = Cz[i * K + k];
      row[(size_t)k] = (c.r * c.r + c.i * c.i) * w[k];
    }
    v[i] = 0.0 + pairwise(row.data(), K);
    valid[i] = v[i] > 0.0;
    inv[i] = valid[i] ? 1.0 / sqrt(v[i]) : 0.0;
  }
  for (long long i = 0; i < nt; i++)
    for (long long k = 0; k < K; k++) {
      const Cx z = mul(mul(real(w[k]), Cz[i * K + k]), real(inv[i]));
      wc[2 * (i * K + k)] = (float)z.r;
      wc[2 * (i * K + k) + 1] = (float)z.i;
    }
  return 0;
}
