/* SIMD layer on Google Highway.
 *
 * codelets-inl.h and balanced-inl.h speak only through the V_* macros below,
 * and Highway lowers each one to the target's intrinsics.  That matters for
 * more than portability: the GCC SLP pass re-vectorised plain vector-extension
 * arithmetic and cost 2.3x, and intrinsics are opaque to it.
 *
 * This header is included once per target by foreach_target.h, so it uses
 * Highway's toggle guard rather than a plain include guard, and everything in
 * it lives in ap::HWY_NAMESPACE.  AP_W is whatever the current target's vector
 * holds, capped at 16 lanes -- the kernel keeps AP_W vectors live in a
 * transpose, and 32 of them would spill on every machine that exists.
 */
#if defined(AP_SIMD_AVX1)
/* kernel_avx1.cc: the float kernels at 8 lanes on AVX1, without Highway (simd-avx1.h). */
#include "simd-avx1.h"
#else
#include <stdint.h>
#include <string.h>
#include "hwy/highway.h"
#if HWY_ARCH_X86
#include <immintrin.h>
#endif

/* Not target-dependent, so outside the toggle guard. */
#ifndef AP_SIMD_ONCE
#define AP_SIMD_ONCE
/* `restrict` is C99 and not a C++ keyword.  The generated codelets use it
   heavily, so map it rather than generate different code per language. */
#define restrict __restrict
#if defined(__GNUC__) || defined(__clang__)
#define AP_ALWAYS_INLINE inline __attribute__((always_inline))
#define AP_LAMBDA_INLINE __attribute__((always_inline))
#else
#define AP_ALWAYS_INLINE inline
#define AP_LAMBDA_INLINE
#endif
#endif

#if defined(AP_SIMD_INL_H_) == defined(HWY_TARGET_TOGGLE)
#ifdef AP_SIMD_INL_H_
#undef AP_SIMD_INL_H_
#else
#define AP_SIMD_INL_H_
#endif

HWY_BEFORE_NAMESPACE();
namespace ap {
namespace HWY_NAMESPACE {
namespace hn = hwy::HWY_NAMESPACE;

using ap_tag  = hn::CappedTag<float, 16>;
using ap_itag = hn::RebindToSigned<ap_tag>;
constexpr ap_tag  AP_D{};
constexpr ap_itag AP_DI{};
constexpr int AP_W = (int)HWY_MAX_LANES_D(ap_tag);

typedef hn::Vec<ap_tag>  vf;
typedef hn::Vec<ap_itag> vi;
typedef decltype(hn::Gt(hn::Zero(AP_D), hn::Zero(AP_D))) vm;

#define V_ZERO()        hn::Zero(AP_D)
#define V_SET1(x)       hn::Set(AP_D, (float)(x))
#define V_LOAD(p)       hn::LoadU(AP_D, (p))
#define V_LOADU(p)      hn::LoadU(AP_D, (p))
#define V_STORE(p, v)   hn::StoreU((v), AP_D, (p))
#define V_STOREU(p, v)  hn::StoreU((v), AP_D, (p))
#define V_ADD(a, b)     hn::Add((a), (b))
#define V_SUB(a, b)     hn::Sub((a), (b))
#define V_MUL(a, b)     hn::Mul((a), (b))
#define V_MAX(a, b)     hn::Max((a), (b))
#define V_FMADD(a,b,c)  hn::MulAdd((a), (b), (c))          /*  a*b + c */
#define V_FMSUB(a,b,c)  hn::MulSub((a), (b), (c))          /*  a*b - c */
#define V_FNMADD(a,b,c) hn::NegMulAdd((a), (b), (c))       /* -a*b + c */
#define V_FNMSUB(a,b,c) hn::NegMulSub((a), (b), (c))       /* -a*b - c */

#define VI_SET1(x)      hn::Set(AP_DI, (int32_t)(x))
#define VI_LOADU(p)     hn::LoadU(AP_DI, (const int32_t *)(p))
#define VI_STOREU(p, v) hn::StoreU((v), AP_DI, (int32_t *)(p))

/* Sign flip by xor, as the callers expect: they build a sign mask and xor it
   rather than negating, because the mask is loop-invariant. */
#define V_SIGNMASK()    hn::BitCast(AP_D, hn::Set(AP_DI, (int32_t)0x80000000))
#define V_XOR(a, b)     hn::Xor((a), (b))

/* Opaque lane mask: native on AVX-512, a vector mask elsewhere.  Comparing
   and selecting never materialises bits, which is what the bitmask round trip
   used to cost. */
#define V_CMP_GT(a, b)  hn::Gt((a), (b))
#define V_MASK_ANY(m)   (!hn::AllFalse(AP_D, (m)))
#define V_MASK_AND(a, b)    hn::And((a), (b))
#define V_MASK_ANDNOT(a, b) hn::AndNot((a), (b))   /* ~a & b */
/* select b where the mask is set, a where clear */
#define V_SEL(m, a, b)  hn::IfThenElse((m), (b), (a))
#define VI_SEL(m, a, b) hn::IfThenElse(hn::RebindMask(AP_DI, (m)), (b), (a))

static HWY_ATTR HWY_INLINE vm ap_mask_from_bits(unsigned bits) {
  uint64_t b = bits;
  return hn::LoadMaskBits(AP_D, (const uint8_t *)&b);
}
#define V_MASK_FROM_BITS(u) ap_mask_from_bits((unsigned)(u))

static HWY_ATTR HWY_INLINE unsigned ap_bits_from_mask(vm m) {
  uint64_t b = 0;
  hn::StoreMaskBits(AP_D, m, (uint8_t *)&b);
  return (unsigned)b;
}
#define V_BITS_FROM_MASK(m) ap_bits_from_mask(m)

static HWY_ATTR HWY_INLINE float v_reduce_max(vf v) {
  return hn::ReduceMax(AP_D, v);
}

/* Deinterleave one vector's worth of complex, and the inverse. */
static HWY_ATTR HWY_INLINE void v_deint(const float *p, vf *re, vf *im) {
  hn::LoadInterleaved2(AP_D, p, *re, *im);
}
static HWY_ATTR HWY_INLINE void v_deint_vec(vf lo, vf hi, vf *re, vf *im) {
  *re = hn::ConcatEven(AP_D, hi, lo);
  *im = hn::ConcatOdd(AP_D, hi, lo);
}
static HWY_ATTR HWY_INLINE void v_inter(float *p, vf re, vf im) {
  hn::StoreInterleaved2(re, im, AP_D, p);
}
static HWY_ATTR HWY_INLINE vf v_reverse(vf v) {
  return hn::Reverse(AP_D, v);
}

/* W x W transpose: one network, every width.
 *
 * log2(W) stages.  Stage with pairing distance m takes rows i and i+m and
 * replaces them with the element-wise interleave of the two, m halving from
 * W/2 down to 1.  Verified exact at W = 4, 8 and 16.
 *
 * InterleaveWholeLower/Upper is the whole-vector interleave.  Highway's
 * plain InterleaveLower/Upper act within 128-bit blocks, following the x86
 * instructions they wrap, and building the network from those needs a
 * different index pattern per width plus a bit-reversal of the rows -- two
 * code paths and a subtlety.  This needs neither.
 *
 * Written straight from in[] into out[] with no working array: the caller
 * already holds TR/TI/OR/OI, which is 64 vectors at W=16, and a local copy
 * here spilled.
 */
#if HWY_TARGET == HWY_AVX2
/* AVX2 is the primary target, so it gets the one specialisation: block-wise
   interleaves plus a lane swap.  The generic network below is correct here
   too and costs 12% -- on AVX2 a whole-vector interleave crosses 128-bit
   lanes and needs vpermps, while InterleaveLower is one vunpcklps.  On
   AVX-512 the whole interleave is a single vpermt2ps, but the generic network
   stays rolled and goes through memory; AVX-512 has its own network below. */
static HWY_ATTR HWY_INLINE void v_transpose(const vf *in, vf *out) {
  const hn::Repartition<uint64_t, ap_tag> d64;
  vf t[8], u[8];
  for (int i = 0; i < 8; i += 2) {
    t[i]     = hn::InterleaveLower(AP_D, in[i], in[i + 1]);
    t[i + 1] = hn::InterleaveUpper(AP_D, in[i], in[i + 1]);
  }
  for (int i = 0; i < 4; i++) {
    const int a = (i & 1) + ((i & 2) << 1);      /* 0,1,4,5 */
    const int b = a + 2;
    u[2 * i]     = hn::BitCast(AP_D, hn::InterleaveLower(
                     d64, hn::BitCast(d64, t[a]), hn::BitCast(d64, t[b])));
    u[2 * i + 1] = hn::BitCast(AP_D, hn::InterleaveUpper(
                     d64, hn::BitCast(d64, t[a]), hn::BitCast(d64, t[b])));
  }
  for (int i = 0; i < 4; i++) {
    out[i]     = hn::ConcatLowerLower(AP_D, u[i + 4], u[i]);
    out[i + 4] = hn::ConcatUpperUpper(AP_D, u[i + 4], u[i]);
  }
}

static HWY_ATTR HWY_INLINE void v_transpose_store(const vf *in, float *out) {
  const hn::Repartition<uint64_t, ap_tag> d64;

  // Phase 1: lower 32-bit halves (yields out rows 0, 4, 1, 5)
  const vf t0 = hn::InterleaveLower(AP_D, in[0], in[1]);
  const vf t2 = hn::InterleaveLower(AP_D, in[2], in[3]);
  const vf t4 = hn::InterleaveLower(AP_D, in[4], in[5]);
  const vf t6 = hn::InterleaveLower(AP_D, in[6], in[7]);

  const vf u0 = hn::BitCast(AP_D, hn::InterleaveLower(d64, hn::BitCast(d64, t0), hn::BitCast(d64, t2)));
  const vf u4 = hn::BitCast(AP_D, hn::InterleaveLower(d64, hn::BitCast(d64, t4), hn::BitCast(d64, t6)));
  V_STOREU(out + 0 * AP_W, hn::ConcatLowerLower(AP_D, u4, u0));
  V_STOREU(out + 4 * AP_W, hn::ConcatUpperUpper(AP_D, u4, u0));

  const vf u1 = hn::BitCast(AP_D, hn::InterleaveUpper(d64, hn::BitCast(d64, t0), hn::BitCast(d64, t2)));
  const vf u5 = hn::BitCast(AP_D, hn::InterleaveUpper(d64, hn::BitCast(d64, t4), hn::BitCast(d64, t6)));
  V_STOREU(out + 1 * AP_W, hn::ConcatLowerLower(AP_D, u5, u1));
  V_STOREU(out + 5 * AP_W, hn::ConcatUpperUpper(AP_D, u5, u1));

  // Phase 2: upper 32-bit halves (yields out rows 2, 6, 3, 7)
  const vf t1 = hn::InterleaveUpper(AP_D, in[0], in[1]);
  const vf t3 = hn::InterleaveUpper(AP_D, in[2], in[3]);
  const vf t5 = hn::InterleaveUpper(AP_D, in[4], in[5]);
  const vf t7 = hn::InterleaveUpper(AP_D, in[6], in[7]);

  const vf u2 = hn::BitCast(AP_D, hn::InterleaveLower(d64, hn::BitCast(d64, t1), hn::BitCast(d64, t3)));
  const vf u6 = hn::BitCast(AP_D, hn::InterleaveLower(d64, hn::BitCast(d64, t5), hn::BitCast(d64, t7)));
  V_STOREU(out + 2 * AP_W, hn::ConcatLowerLower(AP_D, u6, u2));
  V_STOREU(out + 6 * AP_W, hn::ConcatUpperUpper(AP_D, u6, u2));

  const vf u3 = hn::BitCast(AP_D, hn::InterleaveUpper(d64, hn::BitCast(d64, t1), hn::BitCast(d64, t3)));
  const vf u7 = hn::BitCast(AP_D, hn::InterleaveUpper(d64, hn::BitCast(d64, t5), hn::BitCast(d64, t7)));
  V_STOREU(out + 3 * AP_W, hn::ConcatLowerLower(AP_D, u7, u3));
  V_STOREU(out + 7 * AP_W, hn::ConcatUpperUpper(AP_D, u7, u3));
}
#elif HWY_ARCH_X86 && HWY_TARGET <= HWY_AVX3 && HWY_MAX_BYTES == 64
/* AVX-512, 16 lanes: in-lane unpacks (32- then 64-bit), then two rounds of 128-bit block
   shuffles. Every step is a register op on all 16 rows, with no loop left for the compiler
   to keep rolled. The generic network below was 195 cycles per re+im pair of 16x16 transposes on
   Zen 5 (four rolled stages of vpermt2ps through memory, 863 instructions); this is 35
   (179 instructions), and the transpose was ~20% of a flat n=2048 call (2026-10-23). */
static HWY_ATTR HWY_INLINE void v_transpose(const vf *in, vf *out) {
  __m512 r[16], t[16];
  for (int i = 0; i < 16; i++) r[i] = in[i].raw;
  for (int i = 0; i < 16; i += 2) {
    t[i] = _mm512_unpacklo_ps(r[i], r[i + 1]);
    t[i + 1] = _mm512_unpackhi_ps(r[i], r[i + 1]);
  }
  for (int i = 0; i < 16; i += 4) {
    const __m512d a = _mm512_castps_pd(t[i]), b = _mm512_castps_pd(t[i + 2]);
    const __m512d c = _mm512_castps_pd(t[i + 1]), d = _mm512_castps_pd(t[i + 3]);
    r[i] = _mm512_castpd_ps(_mm512_unpacklo_pd(a, b));
    r[i + 1] = _mm512_castpd_ps(_mm512_unpackhi_pd(a, b));
    r[i + 2] = _mm512_castpd_ps(_mm512_unpacklo_pd(c, d));
    r[i + 3] = _mm512_castpd_ps(_mm512_unpackhi_pd(c, d));
  }
  for (int h = 0; h < 16; h += 8)
    for (int i = 0; i < 4; i++) {
      t[h + i] = _mm512_shuffle_f32x4(r[h + i], r[h + i + 4], 0x88);
      t[h + i + 4] = _mm512_shuffle_f32x4(r[h + i], r[h + i + 4], 0xdd);
    }
  for (int i = 0; i < 8; i++) {
    out[i].raw = _mm512_shuffle_f32x4(t[i], t[i + 8], 0x88);
    out[i + 8].raw = _mm512_shuffle_f32x4(t[i], t[i + 8], 0xdd);
  }
}

static HWY_ATTR HWY_INLINE void v_transpose_store(const vf *in, float *out) {
  vf tmp[AP_W];
  v_transpose(in, tmp);
  for (int i = 0; i < AP_W; i++) V_STOREU(out + (size_t)i * AP_W, tmp[i]);
}
#else
static HWY_ATTR HWY_INLINE void v_transpose(const vf *in, vf *out) {
  for (int m = AP_W / 2; m >= 1; m >>= 1) {
    const vf *src = (m == AP_W / 2) ? in : out;
    for (int i = 0; i < AP_W; i++) {
      if (i & m) continue;
      const int j = i | m;
      const vf a = src[i], b = src[j];
      out[i] = hn::InterleaveWholeLower(AP_D, a, b);
      out[j] = hn::InterleaveWholeUpper(AP_D, a, b);
    }
  }
}

static HWY_ATTR HWY_INLINE void v_transpose_store(const vf *in, float *out) {
  vf tmp[AP_W];
  v_transpose(in, tmp);
  float *ptr = out;
  for (int i = 0; i < AP_W; i++, ptr += AP_W) {
    V_STOREU(ptr, tmp[i]);
  }
}
#endif
#define V_TRANSPOSE(in, out) v_transpose((in), (out))

}  // namespace HWY_NAMESPACE
}  // namespace ap
HWY_AFTER_NAMESPACE();

#endif  // toggle guard
#endif  // AP_SIMD_AVX1
