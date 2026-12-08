"""_core.tier0_mwu builds each group's shared screener (_screeners.cluster_tier0_candidates):
the mean of the members phased to a common frame, or the minimax vector multiplicative
weights find, whichever the worst-matched member overlaps better. Checked against the numpy
code it replaced."""
import numpy as np
import pytest

from matchedfilter import _core


def _reference(U_raw, ref, W, steps):
    """The numpy implementation the C routine replaced: (c_unit, exact_ov)."""
    ref_frame = ref[:, None, :]
    g0 = np.sum(W[None, None, :] * ref_frame.conj() * U_raw, axis=2)
    abs_g0 = np.abs(g0)
    phase0 = np.where(abs_g0 > 1e-12, g0.conj() / np.maximum(abs_g0, 1e-12), 1.0 + 0.0j)
    U_tilde = U_raw * phase0[:, :, None]
    mean_vec = np.mean(U_tilde, axis=1)
    mean_norm = np.sqrt(np.maximum(
        np.sum((mean_vec.real ** 2 + mean_vec.imag ** 2) * W[None, :], axis=1), 1e-30))
    c_mean = mean_vec / mean_norm[:, None]
    ov_mean = np.abs(np.sum(W[None, None, :] * c_mean[:, None, :].conj() * U_raw, axis=2))
    weights = np.ones(U_raw.shape[:2])
    U_iter = U_tilde.copy()
    for _ in range(steps):
        s_vec = np.sum(weights[:, :, None] * U_iter, axis=1)
        s_norm = np.sqrt(np.maximum(
            np.sum((s_vec.real ** 2 + s_vec.imag ** 2) * W[None, :], axis=1), 1e-30))
        c_iter = s_vec / s_norm[:, None]
        ov = np.sum(W[None, None, :] * c_iter[:, None, :].conj() * U_iter, axis=2)
        abs_ov = np.abs(ov)
        rephase = np.where(abs_ov > 1e-12, ov.conj() / np.maximum(abs_ov, 1e-12), 1.0 + 0.0j)
        U_iter = U_iter * rephase[:, :, None]
        deficit = np.maximum(1.0 - abs_ov, 0.0)
        shift_def = deficit - np.min(deficit, axis=1, keepdims=True)
        weights = weights * np.exp(np.minimum(25.0 * shift_def, 10.0))
        weights = weights / np.mean(weights, axis=1, keepdims=True)
    s_vec = np.sum(weights[:, :, None] * U_iter, axis=1)
    s_norm = np.sqrt(np.maximum(
        np.sum((s_vec.real ** 2 + s_vec.imag ** 2) * W[None, :], axis=1), 1e-30))
    c_mwu = s_vec / s_norm[:, None]
    ov_mwu = np.abs(np.sum(W[None, None, :] * c_mwu[:, None, :].conj() * U_raw, axis=2))
    use_mwu = np.min(ov_mwu, axis=1) >= np.min(ov_mean, axis=1)
    return (np.where(use_mwu[:, None], c_mwu, c_mean),
            np.where(use_mwu[:, None], ov_mwu, ov_mean), use_mwu)


def _groups(rng, nb, m, K, spread):
    """nb groups of m unit-norm members: a common vector plus `spread` of their own, each
    turned by a random phase."""
    W = rng.uniform(0.2, 2.0, K)
    base = rng.standard_normal((nb, 1, K)) + 1j * rng.standard_normal((nb, 1, K))
    own = rng.standard_normal((nb, m, K)) + 1j * rng.standard_normal((nb, m, K))
    U = (base + spread * own) * np.exp(2j * np.pi * rng.uniform(size=(nb, m, 1)))
    U /= np.sqrt(np.sum(np.abs(U) ** 2 * W, axis=2, keepdims=True))
    ref = U[:, 0, :] + U[:, -1, :]
    return np.ascontiguousarray(U), np.ascontiguousarray(ref), W


@pytest.mark.parametrize("m, steps", [(2, 4), (3, 4), (4, 4), (8, 6), (16, 8)])
@pytest.mark.parametrize("spread", [0.05, 0.3, 1.0])
def test_matches_the_numpy_implementation(m, steps, spread):
    rng = np.random.default_rng([m, steps, int(100 * spread)])
    nb, K = 9, 128
    U, ref, W = _groups(rng, nb, m, K, spread)
    c = np.empty((nb, K), np.complex128)
    ov = np.empty((nb, m), np.float64)
    _core.tier0_mwu(U, np.full(nb, m), ref, W, steps, c, ov)
    c_ref, ov_ref, use_mwu = _reference(U, ref, W, steps)
    # Computed in float32 + FMA for speed; matches float64 NumPy reference within float32 rounding.
    np.testing.assert_allclose(ov, ov_ref, rtol=0, atol=5e-4)
    np.testing.assert_allclose(c, c_ref, rtol=0, atol=2e-3)
    np.testing.assert_allclose(np.sum(np.abs(c) ** 2 * W, axis=1), 1.0, atol=1e-5)
    assert (ov <= 1.0 + 1e-5).all()
    if spread == 0.3 and m >= 3:
        assert use_mwu.any()                      # the minimax candidate is exercised


def test_a_member_orthogonal_to_the_frame_keeps_its_phase():
    """A member with no overlap with the reference frame is not rephased (the numpy code's
    guard at 1e-12), and nothing divides by zero."""
    K = 16
    W = np.ones(K)
    U = np.zeros((1, 2, K), np.complex128)
    U[0, 0, 0] = 1.0
    U[0, 1, 1] = 1.0j
    ref = np.zeros((1, K), np.complex128)
    ref[0, 0] = 1.0
    c = np.empty((1, K), np.complex128)
    ov = np.empty((1, 2))
    _core.tier0_mwu(U, np.array([2]), ref, W, 4, c, ov)
    c_ref, ov_ref, _ = _reference(U, ref, W, 4)
    assert np.isfinite(c).all() and np.isfinite(ov).all()
    np.testing.assert_allclose(ov, ov_ref, atol=1e-12)
    np.testing.assert_allclose(c, c_ref, atol=1e-12)


def test_rejects_mismatched_shapes():
    W = np.ones(8)
    U = np.zeros((2, 3, 8), np.complex128)
    counts = np.full(2, 3)
    with pytest.raises(ValueError):
        _core.tier0_mwu(U, counts, np.zeros((2, 7), np.complex128), W, 4,
                        np.empty((2, 8), np.complex128), np.empty((2, 3)))
    with pytest.raises(ValueError):
        _core.tier0_mwu(U.astype(np.complex64), counts, np.zeros((2, 8), np.complex128), W, 4,
                        np.empty((2, 8), np.complex128), np.empty((2, 3)))
    for bad in (np.array([3, 4]), np.array([0, 3]), np.full(3, 3)):   # past M, empty, too many
        with pytest.raises(ValueError):
            _core.tier0_mwu(U, bad, np.zeros((2, 8), np.complex128), W, 4,
                            np.empty((2, 8), np.complex128), np.empty((2, 3)))


@pytest.mark.parametrize("m, nb", [(2, 1), (2, 37), (3, 8), (5, 19), (8, 64), (16, 5)])
def test_a_groups_result_does_not_depend_on_its_batch(m, nb):
    """The groups of a call are computed several to a vector, a group a lane. Each lane does
    the one-group routine's operations in its order, so the bytes are that routine's (plain=1)
    for any count of groups, and for a group alone or among others."""
    rng = np.random.default_rng([m, nb])
    K = 96
    U, ref, W = _groups(rng, nb, m, K, 0.3)
    U[0, 0] = 0.0                                            # the guards' side of each select
    out = {}
    for plain in (0, 1):
        c = np.empty((nb, K), np.complex128)
        ov = np.empty((nb, m), np.float64)
        _core.tier0_mwu(U, np.full(nb, m), ref, W, 4, c, ov, plain)
        out[plain] = (c, ov)
    assert out[0][0].tobytes() == out[1][0].tobytes()
    assert out[0][1].tobytes() == out[1][1].tobytes()
    last = nb - 1                                            # alone: a batch of its repeats
    c = np.empty((1, K), np.complex128)
    ov = np.empty((1, m), np.float64)
    _core.tier0_mwu(U[last:], np.array([m]), ref[last:], W, 4, c, ov)
    assert c.tobytes() == out[1][0][last:].tobytes() and ov.tobytes() == out[1][1][last:].tobytes()


@pytest.mark.parametrize("seed", [1, 2])
def test_groups_of_different_sizes_share_a_call(seed):
    """Groups of 2 .. 16 members in one call, in runs of one size as the pass orders them and
    shuffled: a lane runs to its own group's count, so each group's bytes are the one-group
    routine's (plain=1) and those of a call that holds its group alone."""
    rng = np.random.default_rng([seed, 99])
    K, M = 64, 16
    sizes = np.repeat(np.arange(2, M + 1), rng.integers(1, 6, M - 1))
    if seed == 2:
        sizes = rng.permutation(sizes)
    nb = sizes.size
    U = np.zeros((nb, M, K), np.complex128)
    ref = np.empty((nb, K), np.complex128)
    for g, m in enumerate(sizes):
        Ug, rg, W = _groups(np.random.default_rng([seed, g]), 1, int(m), K, 0.3)
        U[g, :m], ref[g] = Ug[0], rg[0]
    W = np.random.default_rng(seed).uniform(0.2, 2.0, K)
    U[:, :, :] /= np.sqrt(np.maximum(np.sum(np.abs(U) ** 2 * W, axis=2, keepdims=True), 1e-300))
    out = {}
    for plain in (0, 1):
        c = np.empty((nb, K), np.complex128)
        ov = np.full((nb, M), -5.0)
        _core.tier0_mwu(U, sizes.astype(np.int64), ref, W, 6, c, ov, plain)
        out[plain] = (c, ov)
    assert out[0][0].tobytes() == out[1][0].tobytes()
    for g, m in enumerate(sizes):
        assert out[0][1][g, :m].tobytes() == out[1][1][g, :m].tobytes()
        assert np.all(out[0][1][g, m:] == -5.0)                 # past a group's count: untouched
    for g in (0, nb // 2, nb - 1):
        m = int(sizes[g])
        c = np.empty((1, K), np.complex128)
        ov = np.empty((1, m))
        _core.tier0_mwu(np.ascontiguousarray(U[g:g + 1, :m]), np.array([m]), ref[g:g + 1], W, 6,
                        c, ov)
        assert c.tobytes() == out[0][0][g:g + 1].tobytes()
        assert ov.tobytes() == out[0][1][g:g + 1, :m].tobytes()
