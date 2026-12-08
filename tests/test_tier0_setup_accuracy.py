"""Accuracy, retention parity, and cross-profile reuse tests for Tier-0 clustering setup."""
import gc
import math
import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import _core, _hierarchical, _screeners
from matchedfilter._gatedraws import _band_slice, _norm_profile
from spectral_profiles import make_spectral_profile


def _make_chirp_bank(n, nt, band, profile_name, seed=101, drift_scale=0.04):
    """Build a synthetic bank of chirp-like templates normalized to unit energy under `profile_name`."""
    raw = make_spectral_profile(profile_name, n).astype(np.float64)
    power = raw / raw.sum()
    base_amp = np.sqrt(power)
    k = np.arange(n, dtype=np.float64)
    r_step = max(1, n // band)

    bank = np.empty((nt, n), dtype=np.complex64)
    # Create groups of 8 closely spaced chirps separated across groups so passes k=2..8..16 exercise well.
    group_size = 8
    for t in range(nt):
        gid = t // group_size
        mid = t % group_size
        base_phase = 14.0 * gid * (k / (n / 2.0)) ** 2 + 5.0 * gid * (k / (n / 2.0)) ** 3
        drift = (drift_scale * (mid - 3.5)) * (k / (n / 2.0)) ** 1.5
        dl = int((mid % 3 - 1) * max(1, r_step // 4))
        phase = base_phase + drift - (2.0 * math.pi * dl / n) * k + 0.15 * mid
        tilt = 1.0 + 0.04 * math.sin(0.7 * mid + seed) * ((k / (n / 2.0)) - 0.5)
        spec = base_amp * tilt * np.exp(1j * phase)
        norm = math.sqrt(float(np.sum(spec.real ** 2 + spec.imag ** 2)))
        bank[t] = (spec / norm).astype(np.complex64)
    return power.astype(np.float32), bank


def _exact_complex128_retentions_and_variances(cl, bank, power, n, band, k0=0):
    """Exact complex128 screener weighted variances, target member mean variances, and retentions."""
    p = _norm_profile(np.asarray(power, dtype=np.float32), int(n))
    k_lo, k_hi = _band_slice(int(n), int(band), int(k0))
    length = k_hi - k_lo
    p_band = np.asarray(p[k_lo:k_hi], dtype=np.float64)
    total = float(p_band.sum())

    H_band = np.ascontiguousarray(bank[:, k_lo:k_hi], dtype=np.complex128)
    C = H_band / math.sqrt(total)
    mean_h2 = np.mean(C.real ** 2 + C.imag ** 2, axis=0)
    W = np.where(mean_h2 > 0.0, p_band / np.maximum(mean_h2, 1e-300), 0.0)
    v = np.sum((C.real ** 2 + C.imag ** 2) * W[None, :], axis=1)

    bvecs = _screeners._unwrap_band_slots(cl.specs, int(band), int(k0), k_lo, length).astype(np.complex128)
    v_c = np.sum((bvecs.real ** 2 + bvecs.imag ** 2) * W[None, :], axis=1)

    offsets = np.asarray(cl.offsets, dtype=np.int64)
    members = np.asarray(cl.members, dtype=np.int64)
    nc = offsets.size - 1
    sizes = np.diff(offsets)
    target_v = np.add.reduceat(v[members], offsets[:-1]) / sizes

    R = int(n) // int(band)
    reach = min(R, int(cl.lag_pad) * R)
    dls = np.arange(-reach, reach + 1, dtype=np.float64)
    k_idx = np.arange(k_lo, k_hi, dtype=np.float64)
    taus = np.exp((-2j * np.pi / int(n)) * (dls[:, None] * k_idx[None, :]))

    alphas = np.ones(bank.shape[0], dtype=np.float64)
    for cid in range(nc):
        if sizes[cid] <= 1:
            continue
        cvec = bvecs[cid]
        for pos in range(offsets[cid], offsets[cid + 1]):
            t = int(members[pos])
            prod = np.conj(cvec) * W * (C[t] / math.sqrt(v[t]))
            ov = float(np.max(np.abs(taus @ prod))) / math.sqrt(v_c[cid])
            alphas[t] = min(1.0, math.sqrt(v_c[cid] / v[t]) * ov)
    return alphas, v_c, target_v, sizes


@pytest.mark.parametrize("profile_name", ["inspiral_canonical", "aligo_o4_inspiral"])
def test_cluster_candidates_exact_retention_and_compression(profile_name):
    """Tier-0 candidates produce valid partitions, compressed ratios, unit variance, and accurate retentions."""
    n, nt, band = 2048, 64, 256
    power, bank = _make_chirp_bank(n, nt, band, profile_name, seed=314)
    cands = _screeners.cluster_tier0_candidates(bank, power, n, band, max_arity=16)
    valid_cands = [c for c in cands if c is not None]
    assert len(valid_cands) >= 2
    assert valid_cands[-1].ratio < 0.45

    for cl in valid_cands:
        offsets = np.asarray(cl.offsets, dtype=np.int64)
        members = np.asarray(cl.members, dtype=np.int64)
        assert offsets[0] == 0 and offsets[-1] == nt
        sizes = np.diff(offsets)
        assert np.all((sizes >= 1) & (sizes <= 16))
        assert np.array_equal(np.sort(members), np.arange(nt))

        exact_a, v_c, target_v, sizes = _exact_complex128_retentions_and_variances(cl, bank, power, n, band)
        np.testing.assert_allclose(cl.member_alphas, exact_a, rtol=0.0, atol=1e-3)
        multi = sizes >= 2
        np.testing.assert_allclose(v_c[multi], target_v[multi], rtol=1e-4, atol=0.0)


def test_hierarchical_vs_matched_filter_o4_accuracy_and_fdr(monkeypatch):
    """HierarchicalFilter matches flat MatchedFilter on loud signals and respects fd on an O4-like PSD."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, fd, cal_snr = 2048, 48, 1e-3, 6.25
    power, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=77)

    rng = np.random.default_rng(7701)
    nd_sig, binsize = 12, 256
    data = ((rng.standard_normal((nd_sig, n)) + 1j * rng.standard_normal((nd_sig, n))) / math.sqrt(2.0)).astype(np.complex64)
    k = np.arange(n, dtype=np.float64)
    planted = [(1, 3, 210, 8.5), (4, 19, 640, 10.0), (8, 41, 1320, 9.2)]
    for b_idx, t_idx, lag, snr in planted:
        data[b_idx] += (snr * bank[t_idx].astype(np.complex128) * np.exp((-2j * np.pi * lag / n) * k)).astype(np.complex64)

    flat = mf.MatchedFilter(n, ndata=nd_sig, ntemplates=nt, device="cpu")
    flat.set_templates(bank)
    flat.set_data(data)
    ref_peaks = flat.run(binsize=binsize, threshold=7.5).copy()

    hier = mf.HierarchicalFilter(n, ndata=nd_sig, ntemplates=nt, snr=cal_snr, fd=fd, device="cpu")
    hier.set_reference(power)
    hier.set_templates(bank)
    hier.set_data(data)
    got_peaks = hier.run(binsize=binsize, threshold=7.5)

    for b_idx, t_idx, lag, _ in planted:
        bin_idx = lag // binsize
        assert int(got_peaks["index"][b_idx, t_idx, bin_idx]) == int(ref_peaks["index"][b_idx, t_idx, bin_idx])
        got_snr = abs(complex(got_peaks["value"][b_idx, t_idx, bin_idx]))
        ref_snr = abs(complex(ref_peaks["value"][b_idx, t_idx, bin_idx]))
        np.testing.assert_allclose(got_snr, ref_snr, rtol=2e-3, atol=2e-3)

    # Empirical FDR check over 256 planted trials in unit-variance complex noise
    n_trials = 256
    trial_data = ((rng.standard_normal((n_trials, n)) + 1j * rng.standard_normal((n_trials, n))) / math.sqrt(2.0)).astype(np.complex64)
    tmpl_ids = np.arange(n_trials) % nt
    lags = rng.integers(0, n, size=n_trials)
    for row in range(n_trials):
        t_idx = int(tmpl_ids[row])
        lag = int(lags[row])
        trial_data[row] += (7.0 * bank[t_idx].astype(np.complex128) * np.exp((-2j * np.pi * lag / n) * k)).astype(np.complex64)

    flat_fdr = mf.MatchedFilter(n, ndata=n_trials, ntemplates=nt, device="cpu")
    flat_fdr.set_templates(bank)
    flat_fdr.set_data(trial_data)
    ref_fdr = flat_fdr.run(binsize=n, threshold=5.0).copy()

    hf_fdr = mf.HierarchicalFilter(n, ndata=n_trials, ntemplates=nt, snr=cal_snr, fd=fd, device="cpu")
    hf_fdr.set_reference(power)
    hf_fdr.set_templates(bank)
    hf_fdr.set_data(trial_data)
    peaks = hf_fdr.run(binsize=n, threshold=5.0)
    above = [row for row in range(n_trials)
             if int(ref_fdr["index"][row, int(tmpl_ids[row]), 0]) >= 0
             and abs(complex(ref_fdr["value"][row, int(tmpl_ids[row]), 0])) >= cal_snr]
    assert len(above) >= 150
    misses = sum(1 for row in above if int(peaks["index"][row, int(tmpl_ids[row]), 0]) < 0)
    assert misses <= 2


def test_multiprofile_reuse_reprices_accurately_and_skips_reclustering(monkeypatch):
    """Multi-profile L1 reuses H1 Tier-0 screeners after _release_unused and reprices accurately."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, nd, binsize = 2048, 48, 4, 256
    power_h1, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=505)
    k = np.arange(n, dtype=np.float64)
    # Realistic ~15% detector sensitivity tilt between H1 and L1 (cosine > 0.98 in band).
    power_l1 = (power_h1.astype(np.float64) * (1.15 + 0.14 * np.cos(2.0 * np.pi * k / 256.0))).astype(np.float32)

    rng = np.random.default_rng(5050)
    data = ((rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))) / math.sqrt(2.0)).astype(np.complex64)
    data[2] += (9.0 * bank[7].astype(np.complex128) * np.exp((-2j * np.pi * 412 / n) * k)).astype(np.complex64)

    built_h1 = []
    calls = []
    recording = [built_h1]
    orig_cluster = _screeners.cluster_tier0_candidates

    def spy(*args, **kwargs):
        recording[0].append(int(args[3]))
        return orig_cluster(*args, **kwargs)

    monkeypatch.setattr(_screeners, "cluster_tier0_candidates", spy)

    hf = mf.HierarchicalFilter(n, ndata=nd, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf.set_reference(power_h1)
    hf.set_templates(bank)
    hf.set_data(data)
    hf.run(binsize=binsize, threshold=6.0)
    # _release_unused cleared H1's _tier0_cand_cache, yet L1 still reuses via _TIER0_REUSE_CACHE.
    assert hf._tier0_cand_cache == {}
    cl_h1 = hf._active_tier0_cluster()
    assert cl_h1 is not None
    b0_h1 = int(hf.config[0])
    assert b0_h1 in built_h1

    recording[0] = calls
    hf.use_profile("L1")
    hf.set_reference(power_l1)
    got_l1 = hf.run(binsize=binsize, threshold=6.0)

    # Every band built on H1 must be reused without fresh clustering on L1.
    assert set(calls).isdisjoint(built_h1), f"re-clustered H1 bands {set(calls) & set(built_h1)}"

    cl_l1 = hf._active_tier0_cluster()
    assert cl_l1 is not None
    b0_l1 = int(hf.config[0])
    exact_a, v_c, target_v, sizes = _exact_complex128_retentions_and_variances(
        cl_l1, bank, power_l1, n, b0_l1, k0=int(hf.band_offsets[0]),
    )
    np.testing.assert_allclose(cl_l1.member_alphas, exact_a, rtol=0.0, atol=1e-3)
    multi = sizes >= 2
    np.testing.assert_allclose(v_c[multi], target_v[multi], rtol=1e-4, atol=0.0)

    flat = mf.MatchedFilter(n, ndata=nd, ntemplates=nt, device="cpu")
    flat.set_templates(bank)
    flat.set_data(data)
    ref_l1 = flat.run(binsize=binsize, threshold=6.0)
    bin_idx = 412 // binsize
    ref_snr = abs(complex(ref_l1["value"][2, 7, bin_idx]))
    got_snr = abs(complex(got_l1["value"][2, 7, bin_idx]))
    np.testing.assert_allclose(got_snr, ref_snr, rtol=2e-3, atol=2e-3)


def test_multiprofile_dissimilar_and_notched_profiles_fall_back(monkeypatch):
    """Dissimilar cosine or retention degradation forces fresh clustering rather than poor reuse."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt = 2048, 32
    power_h1, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=616)

    # Case 1: completely different spectral profile (low band cosine) triggers fresh clustering.
    hf = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf.set_reference(power_h1)
    hf.set_templates(bank)
    hf._execution_plan()

    calls = []
    orig_cluster = _screeners.cluster_tier0_candidates

    def spy(*args, **kwargs):
        calls.append(int(args[3]))
        return orig_cluster(*args, **kwargs)

    monkeypatch.setattr(_screeners, "cluster_tier0_candidates", spy)
    hf.use_profile("L1_dissimilar")
    hf.set_reference(make_spectral_profile("skewed_edge", n))
    hf._execution_plan()
    assert len(calls) >= 1

    # Case 2: high-frequency phase flip between merged pair members drops retention when upper bins dominate.
    b0 = 256
    k = np.arange(n, dtype=np.float64)
    # Two widely separated pairs ([0, 1] and [24, 25]) so cross-group pairing is impossible.
    drift_bank = bank[[0, 1, 24, 25]].copy()
    hi_flip = np.where(k >= 180, math.pi, 0.0)
    drift_bank[1] = (drift_bank[1].astype(np.complex128) * np.exp(1j * hi_flip)).astype(np.complex64)
    drift_bank[3] = (drift_bank[3].astype(np.complex128) * np.exp(1j * hi_flip)).astype(np.complex64)
    cands = orig_cluster(drift_bank, power_h1, n, b0, max_arity=4)
    assert cands[0] is not None
    tilted = power_h1.astype(np.float64)
    tilted[180:b0] *= 200.0
    repriced_strict, complete_strict = _screeners.reprice_tier0_candidates(
        drift_bank, tilted.astype(np.float32), n, b0, cands, max_alpha_drop=0.04,
    )
    assert repriced_strict is None and not complete_strict

    # Zeroing the spectral support inside the band also rejects repricing and falls back cleanly.
    zeroed = power_h1.copy()
    zeroed[:b0] = 0.0
    repriced_zero, complete_zero = _screeners.reprice_tier0_candidates(drift_bank, zeroed, n, b0, cands)
    assert repriced_zero is None and not complete_zero


def test_set_templates_invalidates_reuse_cache(monkeypatch):
    """Updating templates clears cached donor clusters so a second profile never reuses stale screeners."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt = 2048, 32
    power_h1, bank_a = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=818)
    _, bank_b = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=919)

    hf = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf.set_reference(power_h1)
    hf.set_templates(bank_a)
    hf._execution_plan()
    old_gen = hf._tmpl_gen
    plan_id = id(hf)
    assert any(k[0] == plan_id and k[1] == old_gen for k in _hierarchical._TIER0_REUSE_CACHE)

    # Spy before set_templates(bank_b) because updating templates eagerly replans the active profile.
    calls = []
    orig_cluster = _screeners.cluster_tier0_candidates

    def spy(*args, **kwargs):
        calls.append((args[0].ctypes.data, int(args[3])))
        return orig_cluster(*args, **kwargs)

    monkeypatch.setattr(_screeners, "cluster_tier0_candidates", spy)
    hf.set_templates(bank_b)
    assert hf._tmpl_gen == old_gen + 1
    assert not any(k[0] == plan_id and k[1] == old_gen for k in _hierarchical._TIER0_REUSE_CACHE)

    hf.use_profile("L1")
    hf.set_reference((power_h1 * 1.05).astype(np.float32))
    hf._execution_plan()

    assert len(calls) >= 1
    cl_b = hf._active_tier0_cluster()
    if cl_b is not None:
        exact_a, _, _, _ = _exact_complex128_retentions_and_variances(
            cl_b, bank_b, power_h1 * 1.05, n, int(hf.config[0]), k0=int(hf.band_offsets[0]),
        )
        np.testing.assert_allclose(cl_b.member_alphas, exact_a, rtol=0.0, atol=1e-3)


@pytest.mark.parametrize("length", [3, 97])
def test_pair_scores_permutation_nonmonotonic_and_odd_lengths(length):
    """PairScores energy-ordered permutation preserves exact scores on non-monotonic and odd-length bands."""
    mc, nsh = 14, 9
    rng = np.random.default_rng(1200 + length)
    k = np.arange(length, dtype=np.float64)
    # Multi-peak high-frequency spectrum (descending energy perm != identity).
    profile = 0.05 + np.exp(-0.5 * ((k - 0.72 * length) / max(1.0, 0.08 * length)) ** 2)
    profile += 0.6 * (k == (length - 1)).astype(np.float64)
    U = np.zeros((mc, length), dtype=np.complex64)
    v = np.ones(mc, dtype=np.float64)
    for t in range(mc):
        shift = (t % 4) - 1
        ph = 0.2 * (t // 4) * np.sin(0.3 * k) - (2.0 * np.pi * shift / max(length, 4)) * k
        vec = np.sqrt(profile) * np.exp(1j * ph)
        vec /= np.linalg.norm(vec)
        U[t] = vec.astype(np.complex64)
        v[t] = 1.0 + 0.03 * (t % 3)

    dls = np.arange(-4, 5, dtype=np.float64)
    shifts = np.exp((-2j * np.pi / max(length * 8, 32)) * (dls[:, None] * k[None, :])).astype(np.complex64)
    ur = np.ascontiguousarray(U.real, dtype=np.float32)
    ui = np.ascontiguousarray(U.imag, dtype=np.float32)
    sr = np.ascontiguousarray(shifts.real, dtype=np.float32)
    si = np.ascontiguousarray(shifts.imag, dtype=np.float32)

    # Exact complex128 reference over all coarse shifts for pairs with compatible variances.
    exact = np.zeros((mc, mc), dtype=np.float64)
    U128 = U.astype(np.complex128)
    S128 = shifts.astype(np.complex128)
    for a in range(mc):
        for b in range(a + 1, mc):
            exact[a, b] = max(abs(np.vdot(U128[a], U128[b] * S128[s])) ** 2 for s in range(nsh))

    try:
        for target in mf.targets():
            mf.set_target(target)
            r2_0 = np.empty((mc, mc), dtype=np.float32)
            bs_0 = np.empty((mc, mc), dtype=np.int32)
            _core.tier0_pair_scores(ur, ui, sr, si, v, 0.0, r2_0, bs_0)
            np.testing.assert_allclose(r2_0, exact, rtol=0.0, atol=2e-5)

            r2_f = np.empty((mc, mc), dtype=np.float32)
            bs_f = np.empty((mc, mc), dtype=np.int32)
            _core.tier0_pair_scores(ur, ui, sr, si, v, 0.7, r2_f, bs_f)
            above = exact >= 0.7 + 1e-4
            np.testing.assert_allclose(r2_f[above], r2_0[above], rtol=0.0, atol=1e-6)
            assert np.all(bs_f[above] == bs_0[above])
            assert np.all(r2_f[exact < 0.7 - 1e-3] < 0.7)
    finally:
        mf.set_target(None)


def test_tier0_pass_cross_isa_and_subnormal_variance():
    """tier0_pass (float32+FMA refine & MWU) agrees across ISAs and avoids NaN on subnormal variances."""
    nt, nc, K, R, s_step = 8, 4, 37, 8, 2
    rng = np.random.default_rng(2025)
    W = np.full(K, 1.0, dtype=np.float64)
    k_idx = np.arange(K, dtype=np.float64)
    n_ff = R * K * 2
    all_dls = np.arange(-R, R + 1, dtype=np.int64)
    exp_all = np.exp((-2j * np.pi / n_ff) * (all_dls[:, None] * k_idx[None, :])).astype(np.complex128)
    dls = np.ascontiguousarray(all_dls[::s_step], dtype=np.int64)
    shifts64 = np.ascontiguousarray(exp_all[::s_step].astype(np.complex64))

    # Build 2 pairs: pair 0 is tight (clears skip_floor=0.995), pair 1 has slight drift (triggers MWU).
    C = np.zeros((nt, K), dtype=np.complex128)
    for g in range(4):
        base = np.exp(1j * (1.2 * g * (k_idx / K) ** 2 + rng.uniform(0, 2 * np.pi)))
        for j in range(2):
            idx = 2 * g + j
            drift = (0.01 if g == 0 else 0.15) * j * (k_idx / K)
            vec = base * np.exp(1j * drift - (2j * np.pi * j / n_ff) * k_idx)
            C[idx] = vec / np.linalg.norm(vec)

    v = np.ones(nt, dtype=np.float64)
    inv_sqrt_v = 1.0 / np.sqrt(v)
    cur = np.ascontiguousarray(C[::2], dtype=np.complex128)
    cur_v = np.full(nc, 2.0, dtype=np.float64)
    inv_sqrt_vc = 1.0 / np.sqrt(cur_v)
    cur_dl = np.zeros(nc, dtype=np.int64)
    cur_offsets = np.arange(0, nt + 1, 2, dtype=np.int32)
    cur_members = np.arange(nt, dtype=np.int32)
    ca = np.array([0, 2], dtype=np.int64)
    cb = np.array([1, 3], dtype=np.int64)
    cdl = np.array([0, 0], dtype=np.int64)

    ref_alphas = None
    try:
        for target in mf.targets():
            mf.set_target(target)
            out_v = np.empty((nc, K), dtype=np.complex128)
            out_var = np.empty(nc, dtype=np.float64)
            out_dl = np.empty(nc, dtype=np.int64)
            out_off = np.empty(nc + 1, dtype=np.int32)
            out_mem = np.empty(nt, dtype=np.int32)
            out_al = np.ones(nt, dtype=np.float64)
            cnt, _ = _core.tier0_pass(
                C, inv_sqrt_v, v, W, exp_all, shifts64, dls, s_step - 1, cur, inv_sqrt_vc, cur_v, cur_dl,
                cur_offsets, cur_members, ca, cb, cdl, 4, 0.90, out_v, out_var, out_dl, out_off, out_mem, out_al,
            )
            assert cnt == 2
            assert np.all(np.isfinite(out_al)) and np.all(out_al >= 0.90)
            if ref_alphas is None:
                ref_alphas = out_al.copy()
            else:
                np.testing.assert_allclose(out_al, ref_alphas, rtol=0.0, atol=5e-4)
    finally:
        mf.set_target(None)

    # Verify subnormal template variances (< float32 min normal 1.4e-45) do not produce NaN.
    v_sub = np.full(nt, 1e-50, dtype=np.float64)
    C_sub = C * np.sqrt(1e-50)
    inv_sub = 1.0 / np.sqrt(v_sub)
    cur_sub = np.ascontiguousarray(C_sub[::2], dtype=np.complex128)
    cur_v_sub = np.full(nc, 2e-50, dtype=np.float64)
    inv_vc_sub = 1.0 / np.sqrt(cur_v_sub)
    out_v = np.empty((nc, K), dtype=np.complex128)
    out_var = np.empty(nc, dtype=np.float64)
    out_dl = np.empty(nc, dtype=np.int64)
    out_off = np.empty(nc + 1, dtype=np.int32)
    out_mem = np.empty(nt, dtype=np.int32)
    out_al = np.ones(nt, dtype=np.float64)
    cnt_sub, _ = _core.tier0_pass(
        C_sub, inv_sub, v_sub, W, exp_all, shifts64, dls, s_step - 1, cur_sub, inv_vc_sub, cur_v_sub, cur_dl,
        cur_offsets, cur_members, ca, cb, cdl, 4, 0.90, out_v, out_var, out_dl, out_off, out_mem, out_al,
    )
    assert cnt_sub == 2 and np.all(np.isfinite(out_al)) and np.all(out_al <= 1.0)


def test_reprice_rejects_localized_single_cluster_collapse():
    """A single cluster collapsing below min_alpha fails reprice even if mean-0.5*std stays high."""
    n, nt, b0 = 2048, 64, 256
    power_h1, bank = _make_chirp_bank(n, nt, b0, "aligo_o4_inspiral", seed=707)
    k = np.arange(n, dtype=np.float64)
    # Zero [200:b0] on template 0 only: negligible under power_h1, orthogonal to partner when [200:b0] is boosted.
    mod_bank = bank.copy()
    mod_bank[0, 200:b0] = 0.0
    mod_bank[0] /= np.linalg.norm(mod_bank[0])
    cands = _screeners.cluster_tier0_candidates(mod_bank, power_h1, n, b0, max_arity=16)
    assert cands[0] is not None and float(cands[0].alpha) >= 0.95

    notched = power_h1.astype(np.float64)
    notched[200:b0] = notched.max()
    repriced_cl = _screeners.reprice_tier0_cluster(
        cands[0],
        *_unwrap_setup_args(mod_bank, notched.astype(np.float32), n, b0),
    )
    # Confirm mean - 0.5*std stays above min_alpha - max_alpha_drop while min(member_alphas) collapses.
    assert repriced_cl is not None
    assert float(np.min(repriced_cl.member_alphas)) < 0.85
    assert repriced_cl.alpha >= cands[0].alpha - 0.04
    res, complete = _screeners.reprice_tier0_candidates(
        mod_bank, notched.astype(np.float32), n, b0, cands, min_alpha=0.85, max_alpha_drop=0.04,
    )
    assert res is None and not complete


def _unwrap_setup_args(spectra, power, n, band, k0=0):
    """Extract target arguments of reprice_tier0_cluster for direct unit verification."""
    s = _screeners._band_setup(spectra, power, n, band, k0)
    return (s.C, s.W, s.v, s.valid, s.WC64, s.W32, s.exp_all64, s.R, band, k0, s.k_lo, s.length)


def test_multiprofile_reuse_k0_wrapped_and_invalidation_edge_cases(monkeypatch):
    """Cross-profile reuse handles k0 > 0 wrapping, rejects k0 mismatch, and evicts on hermitian/index/GC."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, band = 2048, 32, 256
    power_h1, bank = _make_chirp_bank(n, nt, band, "aligo_o4_inspiral", seed=808)

    # Bandpass profile peaking around [160, 240) gives k0 > 0 on b0 = 64/128.
    p_dz_h1 = np.zeros(n, dtype=np.float32)
    p_dz_h1[160:240] = (np.hanning(80) + 0.2).astype(np.float32)
    p_dz_h1 /= p_dz_h1.sum()
    dz_bank = np.zeros((nt, n), dtype=np.complex64)
    k = np.arange(n, dtype=np.float64)
    amp_dz = np.sqrt(p_dz_h1.astype(np.float64))
    for t in range(nt):
        spec = amp_dz * np.exp(1j * (0.04 * (t % 8) * (k - 160) / 80.0 + 12.0 * (t // 8) * ((k - 160) / 80.0) ** 2))
        dz_bank[t] = (spec / np.linalg.norm(spec)).astype(np.complex64)

    hf = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf.set_reference(p_dz_h1)
    hf.set_templates(dz_bank)
    hf._execution_plan()
    b0_dz = int(hf.config[0])
    k0_dz = int(hf.band_offsets[0])
    assert k0_dz > 0

    calls = []
    orig_cluster = _screeners.cluster_tier0_candidates
    monkeypatch.setattr(_screeners, "cluster_tier0_candidates",
                        lambda *a, **kw: (calls.append(int(a[3])), orig_cluster(*a, **kw))[1])

    p_dz_l1 = p_dz_h1.copy()
    p_dz_l1[160:240] *= (1.0 + 0.08 * np.cos(0.1 * np.arange(80))).astype(np.float32)
    hf.use_profile("L1_dz")
    hf.set_reference(p_dz_l1)
    hf._execution_plan()
    assert b0_dz not in calls

    cl_l1 = hf._active_tier0_cluster()
    assert cl_l1 is not None
    exact_a, v_c, target_v, sizes = _exact_complex128_retentions_and_variances(
        cl_l1, dz_bank, p_dz_l1, n, int(hf.config[0]), k0=int(hf.band_offsets[0]),
    )
    np.testing.assert_allclose(cl_l1.member_alphas, exact_a, rtol=0.0, atol=1e-3)
    np.testing.assert_allclose(v_c[sizes >= 2], target_v[sizes >= 2], rtol=1e-4, atol=0.0)

    # Switch to a profile whose k0 differs from p_dz_h1 (k0 == 0 vs k0 > 0) -> must re-cluster cleanly.
    calls.clear()
    hf.use_profile("L1_diff_k0")
    hf.set_reference(power_h1)
    hf._execution_plan()
    assert len(calls) >= 1

    # Invalidation via set_hermitian(True) and set_templates(single, index=0), plus weakref GC eviction.
    plan_id = id(hf)
    assert any(key[0] == plan_id for key in _hierarchical._TIER0_REUSE_CACHE)
    hf.set_hermitian(True)
    assert not any(key[0] == plan_id for key in _hierarchical._TIER0_REUSE_CACHE)
    hf.set_hermitian(False)
    hf.set_templates(dz_bank)
    hf._execution_plan()
    assert any(key[0] == plan_id for key in _hierarchical._TIER0_REUSE_CACHE)
    hf.set_templates(dz_bank[0], index=0)
    assert not any(key[0] == plan_id for key in _hierarchical._TIER0_REUSE_CACHE)

    hf2 = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf2.set_reference(power_h1)
    hf2.set_templates(bank)
    hf2._execution_plan()
    pid2 = id(hf2)
    assert any(key[0] == pid2 for key in _hierarchical._TIER0_REUSE_CACHE)
    del hf2
    gc.collect()
    assert not any(key[0] == pid2 for key in _hierarchical._TIER0_REUSE_CACHE)


@pytest.mark.parametrize("drift_scale", [0.02, 0.25, 2.0])
def test_next_can_win_bound_matches_unpruned_plan(monkeypatch, drift_scale):
    """next_can_win pass pruning picks the same chain, screener count, and thresholds as unpruned."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt = 2048, 48
    power, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=909, drift_scale=drift_scale)

    hf_pruned = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf_pruned.set_reference(power)
    hf_pruned.set_templates(bank)
    r_pruned = hf_pruned._resolve()
    cl_pruned = hf_pruned._active_tier0_cluster()

    orig_for_band = mf.HierarchicalFilter._tier0_candidates_for_band
    monkeypatch.setattr(
        mf.HierarchicalFilter,
        "_tier0_candidates_for_band",
        lambda self, band, templates=None, pass2=None: orig_for_band(self, band, templates=templates, pass2=None),
    )
    hf_full = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf_full.set_reference(power)
    hf_full.set_templates(bank)
    r_full = hf_full._resolve()
    cl_full = hf_full._active_tier0_cluster()

    assert tuple(hf_pruned.config) == tuple(hf_full.config)
    assert (None if cl_pruned is None else int(cl_pruned.specs.shape[0])) == (
        None if cl_full is None else int(cl_full.specs.shape[0])
    )
    np.testing.assert_allclose(r_pruned.thresholds, r_full.thresholds, rtol=1e-5)
