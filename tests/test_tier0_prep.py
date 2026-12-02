"""The shared screeners' preparation of a band (_core.tier0_band, tier0_units; src/tier0_prep.cc)
gives the numpy code it replaced bit for bit: the weights, variances, unit vectors and the
order of the templates by mean in-band frequency, at band lengths on either side of numpy's
pairwise-sum block (128), with templates that have no power in the band."""
import math

import numpy as np
import pytest

from matchedfilter import _core, _screeners
from matchedfilter._gatedraws import _band_slice, _norm_profile


def _numpy_band(H, power, n, band, k0):
    # the numpy code of _band_setup before src/tier0_prep.cc, kept as the reference
    p = _norm_profile(np.asarray(power, dtype=np.float32), n)
    k_lo, k_hi = _band_slice(n, band, k0)
    p_band = p[k_lo:k_hi]
    total = float(p_band.sum())
    H_band = np.asarray(H[:, k_lo:k_hi], dtype=np.complex128)
    C = H_band * (1.0 / math.sqrt(total))
    m_bin = (H_band.real * H_band.real + H_band.imag * H_band.imag).mean(axis=0)
    m_max = float(m_bin.max())
    W = p_band / np.maximum(m_bin, 1e-6 * m_max)
    v = np.sum((C.real * C.real + C.imag * C.imag) * W[None, :], axis=1)
    valid = v > 0.0
    inv_sqrt_v = np.zeros(H.shape[0], dtype=np.float64)
    inv_sqrt_v[valid] = 1.0 / np.sqrt(v[valid])
    U64 = (C * (inv_sqrt_v[:, None] * np.sqrt(W)[None, :])).astype(np.complex64)
    WC64 = (W[None, :] * C * inv_sqrt_v[:, None]).astype(np.complex64)
    return dict(C=C, W=W, v=v, valid=valid, inv_sqrt_v=inv_sqrt_v, U64=U64, WC64=WC64,
                sqrt_W=np.sqrt(W), k_lo=k_lo)


def _numpy_order(U, valid, k_lo):
    # the numpy code of cluster_tier0_candidates' ordering before src/tier0_prep.cc
    length = U.shape[1]
    idx = np.flatnonzero(valid)
    u_pow = U.real * U.real + U.imag * U.imag
    k_f32 = np.arange(k_lo, k_lo + length, dtype=np.float64).astype(np.float32)
    f_mean = np.sum(u_pow[idx] * k_f32[None, :], axis=1)
    return idx[np.argsort(f_mean, kind="stable")]


def _bank(seed, nt, n, dead=()):
    rng = np.random.default_rng(seed)
    taps = n // 4
    h = np.zeros((nt, n), np.complex64)
    h[:, :taps] = (rng.standard_normal((nt, taps)) * np.linspace(1.0, 0.1, taps)).astype(np.float32)
    H = np.fft.fft(h, axis=1).astype(np.complex64)
    for i in dead:
        H[i] = 0
    power = (1.0 / (1.0 + (np.arange(n) / (0.1 * n)) ** 2)).astype(np.float32)
    return H, power


def _same(a, b):
    a, b = np.asarray(a), np.asarray(b)
    assert a.dtype == b.dtype and a.shape == b.shape
    assert a.tobytes() == b.tobytes()


@pytest.mark.parametrize("n,band,k0,nt,dead", [
    (1024, 64, 0, 37, ()), (1024, 128, 0, 180, (3, 90)), (1024, 256, 0, 61, (0,)),
    (2048, 512, 0, 25, ()), (1024, 128, 40, 50, (7,)), (4096, 1024, 300, 19, ())])
def test_a_band_is_prepared_as_numpy_prepared_it(n, band, k0, nt, dead):
    H, power = _bank(n + band + nt, nt, n, dead)
    ref = _numpy_band(H, power, n, band, k0)
    got = _screeners._band_setup(H, power, n, band, k0)
    for name in ("C", "W", "v", "valid", "inv_sqrt_v", "U64", "WC64", "sqrt_W"):
        _same(getattr(got, name), ref[name])
    _same(got.W32, ref["W"].astype(np.float32))
    _same(got.order, _numpy_order(ref["U64"], ref["valid"], ref["k_lo"]))
    assert not got.valid[list(dead)].any()


@pytest.mark.parametrize("m,K,k_lo", [(5, 7, 0), (40, 64, 3), (33, 129, 0), (12, 300, 77)])
def test_unit_vectors_and_their_order_are_numpys(m, K, k_lo):
    rng = np.random.default_rng(m * K + k_lo)
    x = rng.standard_normal((m, K)) + 1j * rng.standard_normal((m, K))
    var = rng.uniform(0.5, 2.0, m)
    var[1] = 0.0
    take = (var > 0.0) & (rng.uniform(size=m) > 0.2)
    sqrt_w = np.sqrt(rng.uniform(0.1, 3.0, K))
    inv_ref = np.zeros(m)
    inv_ref[take] = 1.0 / np.sqrt(var[take])
    u_ref = (x * (inv_ref[:, None] * sqrt_w[None, :])).astype(np.complex64)
    inv = np.empty(m)
    u = np.empty((m, K), np.complex64)
    order = np.empty(m, np.int64)
    count = _core.tier0_units(x, var, take.view(np.uint8), sqrt_w, k_lo, inv, u, order)
    _same(inv, inv_ref)
    _same(u, u_ref)
    _same(order[:count], _numpy_order(u_ref, take, k_lo))


def test_equal_frequencies_keep_their_index_order():
    """Rows of equal mean frequency stay in index order (numpy's stable argsort)."""
    K = 16
    x = np.tile(np.exp(1j * np.arange(K))[None, :], (6, 1))
    var = np.ones(6)
    take = np.array([1, 1, 0, 1, 1, 1], np.uint8)
    out = np.empty(6, np.int64)
    count = _core.tier0_units(x, var, take, np.ones(K), 0, np.empty(6),
                              np.empty((6, K), np.complex64), out)
    assert list(out[:count]) == [0, 1, 3, 4, 5]


def test_a_band_without_template_power_is_refused():
    H = np.zeros((4, 256), np.complex64)
    power = np.ones(256, np.float32)
    assert _screeners._band_setup(H, power, 256, 32, 0) is None


def test_the_lag_tables_are_shared_and_read_only():
    a = _screeners._lag_tables(1024, 0, 128, 128)
    b = _screeners._lag_tables(1024, 0, 128, 128)
    assert a is b
    for t in a[2:]:
        assert not t.flags.writeable
    with pytest.raises(ValueError):
        a[2][0, 0] = 0
