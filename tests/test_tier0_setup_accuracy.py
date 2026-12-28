"""Accuracy, retention parity, memory slab, and cross-profile reuse tests for Tier-0 setup."""
import gc
import math
import weakref
import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import _core, _screeners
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
    # _release_unused cleared H1's _tier0_cand_cache, yet L1 still reuses via _tier0_donors.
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
    assert cands[1] is not None
    repriced_strict = _screeners.reprice_tier0_cluster(
        cands[1], drift_bank, tilted.astype(np.float32), n, b0, max_alpha_drop=0.04,
    )
    assert repriced_strict is None

    # Zeroing the spectral support inside the band also rejects repricing and falls back cleanly.
    zeroed = power_h1.copy()
    zeroed[:b0] = 0.0
    repriced_zero = _screeners.reprice_tier0_cluster(cands[1], drift_bank, zeroed, n, b0)
    assert repriced_zero is None


def test_set_templates_invalidates_reuse_cache(monkeypatch):
    """Updating templates clears donor clusters so a second profile never reuses stale screeners."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt = 2048, 32
    power_h1, bank_a = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=818)
    _, bank_b = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=919)

    hf = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf.set_reference(power_h1)
    hf.set_templates(bank_a)
    hf._execution_plan()
    assert hf._tier0_donors

    # Spy before set_templates(bank_b) because updating templates eagerly replans the active profile.
    calls = []
    orig_cluster = _screeners.cluster_tier0_candidates

    def spy(*args, **kwargs):
        calls.append((args[0].ctypes.data, int(args[3])))
        return orig_cluster(*args, **kwargs)

    monkeypatch.setattr(_screeners, "cluster_tier0_candidates", spy)
    old_donor = dict(hf._tier0_donors)
    hf.set_templates(bank_b)
    assert all(k not in hf._tier0_donors or hf._tier0_donors[k].cluster is not v.cluster for k, v in old_donor.items())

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


def test_reprice_rejects_localized_single_cluster_collapse():
    """A single cluster collapsing below min_alpha fails reprice even if mean-0.5*std stays high."""
    n, nt, b0 = 2048, 64, 256
    power_h1, bank = _make_chirp_bank(n, nt, b0, "aligo_o4_inspiral", seed=707)
    # Zero [200:b0] on template 0 only: negligible under power_h1, orthogonal to partner when [200:b0] is boosted.
    mod_bank = bank.copy()
    mod_bank[0, 200:b0] = 0.0
    mod_bank[0] /= np.linalg.norm(mod_bank[0])
    cands = _screeners.cluster_tier0_candidates(mod_bank, power_h1, n, b0, max_arity=16)
    assert cands[0] is not None and float(cands[0].alpha) >= 0.95

    notched = power_h1.astype(np.float64)
    notched[200:b0] = notched.max()
    repriced_cl = _screeners.reprice_tier0_cluster(
        cands[0], mod_bank, notched.astype(np.float32), n, b0,
        min_alpha=None, max_alpha_drop=None,
    )
    # Confirm mean - 0.5*std stays above min_alpha - max_alpha_drop while min(member_alphas) collapses.
    assert repriced_cl is not None
    assert float(np.min(repriced_cl.member_alphas)) < 0.85
    assert repriced_cl.alpha >= cands[0].alpha - 0.04
    res = _screeners.reprice_tier0_cluster(
        cands[0], mod_bank, notched.astype(np.float32), n, b0,
        min_alpha=0.85, max_alpha_drop=0.04,
    )
    assert res is None


def test_multiprofile_reuse_k0_wrapped_and_invalidation_edge_cases(monkeypatch):
    """Cross-profile reuse handles k0 > 0 wrapping, rejects k0 mismatch, and clears on hermitian/index/GC."""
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

    # Invalidation via set_hermitian(True) and set_templates(single, index=0), plus GC cleanup.
    assert hf._tier0_donors
    hf.set_hermitian(True)
    assert not hf._tier0_donors
    hf.set_hermitian(False)
    hf.set_templates(dz_bank)
    hf._execution_plan()
    assert hf._tier0_donors
    hf.set_templates(dz_bank[0], index=0)
    assert not hf._tier0_donors

    hf2 = mf.HierarchicalFilter(n, ndata=2, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf2.set_reference(power_h1)
    hf2.set_templates(bank)
    hf2._execution_plan()
    assert hf2._tier0_donors
    wref = weakref.ref(hf2)
    del hf2
    gc.collect()
    assert wref() is None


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


@pytest.mark.parametrize("cplx", [False, True])
def test_taps_slab_direct_refine_and_sharing(monkeypatch, cplx):
    """Contiguous C taps slab matches flat MatchedFilter on mixed-length real/complex taps,
    re-setting taps, multi-profile sharing, and nbytes accounting."""
    from matchedfilter import _prices
    from matchedfilter.benchmark import _inspiral_power

    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_DIRECT_REFINE", "1")
    monkeypatch.setattr(_prices, "_direct_lagtap", lambda *a, **kw: 0.05)
    monkeypatch.setattr(_prices, "_direct_pair_prices", lambda *a, **kw: (0.01, 1.0e9))
    n, nt, nd = 2048, 24, 4
    rng = np.random.default_rng(1414 + int(cplx))
    counts_a = np.array([17 + (i % 5) * 19 for i in range(nt)], dtype=np.int64)
    stride_a = int(counts_a.max()) + 8
    taps_a = np.zeros((nt, stride_a), dtype=np.complex64 if cplx else np.float32)
    for i in range(nt):
        L = int(counts_a[i])
        x = np.zeros(L, dtype=taps_a.dtype)
        x[L // 2] = 1.0
        ph = np.linspace(0.0, 3.0 + 0.1 * i, L)
        pert = 0.15 * np.hanning(L) * (np.cos(ph) + (1j * np.sin(ph) if cplx else 0.0)) / math.sqrt(L)
        x += pert.astype(taps_a.dtype)
        taps_a[i, :L] = (x / np.linalg.norm(x)).astype(taps_a.dtype)

    power = _inspiral_power(n).astype(np.float32)
    spec_a = np.zeros((nt, n), dtype=np.complex64)
    for i in range(nt):
        cnt = int(counts_a[i])
        buf = np.zeros(n, dtype=taps_a.dtype)
        buf[:cnt] = taps_a[i, :cnt]
        spec_a[i] = np.fft.fft(np.roll(buf, -(cnt // 2))).astype(np.complex64)

    data = ((rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))) / math.sqrt(2.0)).astype(np.complex64)
    sig_td = np.fft.ifft(spec_a[5]).real if not cplx else np.fft.ifft(spec_a[5])
    data[2] += np.fft.fft(np.roll(sig_td.astype(taps_a.dtype), 300)).astype(np.complex64) * 12.0

    flat = mf.MatchedFilter(n, ndata=nd, ntemplates=nt, device="cpu")
    flat.set_templates(spec_a)
    flat.set_data(data)
    ref_peaks = flat.run(binsize=256, threshold=7.0).copy()

    hf = mf.HierarchicalFilter(n, ndata=nd, ntemplates=nt, snr=6.0, fd=1e-2,
                               chain=(256, 512), valid=(256, n - 256),
                               search_window=(256, n - 256), device="cpu")
    hf.set_reference(power)
    hf.set_templates(spec_a)
    hf.set_taps(taps_a, counts_a)
    hf.set_data(data)
    got_peaks = hf.run(binsize=256, threshold=7.0)
    assert got_peaks["index"][2, 5, 300 // 256] == ref_peaks["index"][2, 5, 300 // 256]
    np.testing.assert_allclose(
        abs(complex(got_peaks["value"][2, 5, 300 // 256])),
        abs(complex(ref_peaks["value"][2, 5, 300 // 256])),
        rtol=2e-3, atol=2e-3,
    )

    # Time-domain run_series exercises direct refine through the contiguous C taps slab.
    p2 = _inspiral_power(2 * n)
    p2 = p2 / p2.sum()
    pulse2 = (np.fft.ifft(p2) * (2 * n)).astype(np.complex64)
    ser_a = ((rng.standard_normal(n * 2) + 1j * rng.standard_normal(n * 2)) * 0.05).astype(np.complex64)
    ser_a += 18.0 * np.roll(pulse2, n + 400)
    flat_ser = mf.MatchedFilter(n, ndata=4, ntemplates=nt, valid=(256, n - 256), device="cpu")
    flat_ser.set_templates(spec_a)
    want_ser_a = flat_ser.run_series(ser_a, binsize=n, threshold=7.0)
    got_ser_a = hf.run_series(ser_a, binsize=n, threshold=7.0)
    assert hf.direct_stats()["pairs"] > 0
    wa = np.abs(want_ser_a["value"][:, 5, :])
    wb_a, bb_a = np.unravel_index(int(np.argmax(wa)), wa.shape)
    assert float(wa[wb_a, bb_a]) > 8.0
    assert int(got_ser_a["index"][wb_a, 5, bb_a]) == int(want_ser_a["index"][wb_a, 5, bb_a])
    np.testing.assert_allclose(abs(complex(got_ser_a["value"][wb_a, 5, bb_a])), float(wa[wb_a, bb_a]), rtol=2e-3, atol=2e-3)

    # Re-setting taps replaces the slab cleanly and keeps nbytes finite/positive.
    counts_b = np.full(nt, 64, dtype=np.int64)
    taps_b = np.zeros((nt, 64), dtype=np.float32)
    for i in range(nt):
        x = np.zeros(64, dtype=np.float32)
        x[32] = 1.0
        ph = np.linspace(0.0, 3.0 + 0.1 * i, 64)
        x += (0.15 * np.hanning(64) * np.cos(ph) / math.sqrt(64)).astype(np.float32)
        taps_b[i] = (x / np.linalg.norm(x)).astype(np.float32)
    spec_b = np.zeros((nt, n), dtype=np.complex64)
    for i in range(nt):
        buf = np.zeros(n, dtype=np.float32)
        buf[:64] = taps_b[i]
        spec_b[i] = np.fft.fft(np.roll(buf, -32)).astype(np.complex64)
    hf.set_templates(spec_b)
    hf.set_taps(taps_b, counts_b)
    assert hf._ensure().nbytes > 0

    # Secondary profile shares the taps slab and matches flat MatchedFilter on run_series.
    hf.use_profile("L1")
    hf.set_reference((power * 1.05).astype(np.float32))
    plan_l1 = hf._ensure()
    assert plan_l1.nbytes > 0
    ser_b = ((rng.standard_normal(n * 2) + 1j * rng.standard_normal(n * 2)) * 0.05).astype(np.complex64)
    ser_b += 18.0 * np.roll(pulse2, n + 520)
    flat_ser.set_templates(spec_b)
    want_ser_b = flat_ser.run_series(ser_b, binsize=n, threshold=6.0)
    got_l1 = hf.run_series(ser_b, binsize=n, threshold=6.0)
    assert hf.direct_stats()["pairs"] > 0
    assert got_l1["value"].shape == want_ser_b["value"].shape
    wb = np.abs(want_ser_b["value"][:, 9, :])
    wb_b, bb_b = np.unravel_index(int(np.argmax(wb)), wb.shape)
    assert float(wb[wb_b, bb_b]) > 8.0
    assert int(got_l1["index"][wb_b, 9, bb_b]) == int(want_ser_b["index"][wb_b, 9, bb_b])
    np.testing.assert_allclose(abs(complex(got_l1["value"][wb_b, 9, bb_b])), float(wb[wb_b, bb_b]), rtol=2e-3, atol=2e-3)


def test_eager_tier_release_and_one_copy_of_the_taps(monkeypatch):
    """A bank's group, its filter and its plan hold one Taps, and unused tiers are released
    when the bank is built."""
    monkeypatch.setenv("MF_GATE16", "0")
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, cnt = 2048, 200, 200  # 200 * 200 * 4 = 160 KB >= _MAP_MIN (128 KiB)
    # Pin FFT length and a 2-tier clusterable chain so all ISAs (including ARM64 NEON) exercise Tier-0 release.
    monkeypatch.setenv("MF_CHAIN_FORCE", f"{n}:128,512")
    power_raw, chirp_bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=2026)
    taps = np.zeros((nt, cnt), dtype=np.float32)
    for i in range(nt):
        h_sym = chirp_bank[i].copy()
        h_sym[n // 2 + 1:] = np.conj(h_sym[n // 2 - 1:0:-1])
        h_sym[0] = h_sym[0].real
        h_sym[n // 2] = h_sym[n // 2].real
        td = np.fft.ifft(h_sym).real
        row = np.roll(td, cnt // 2)[:cnt].astype(np.float32)
        taps[i] = row / np.linalg.norm(row)
    counts = np.full(nt, cnt, dtype=np.int64)
    power = power_raw.astype(np.float32)

    bank = mf.TimeDomainFilterBank(
        taps, counts, engine="hier", threshold=6.0, false_dismissal=1e-2,
        binsize=256, data_sample_rate=2048.0, tap_sample_rate=2048.0, fft_lengths=(n,),
    )
    bank.set_reference(power, delta_f=2048.0 / n)
    grp = bank._groups[0]
    assert isinstance(grp.taps, _core.Taps)
    assert grp.plan._taps[0] is grp.taps
    assert grp.plan._mf.tier0_cluster_count() > 0
    assert "tier0" in grp.plan._mf.released()


def test_secondary_profile_materializes_template_source_once(monkeypatch):
    """Building a secondary profile from a template source invokes _spectra_source once, not twice."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, cnt = 2048, 48, 256
    rng = np.random.default_rng(3031)
    power_h1, chirp_bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=3031)
    power_l1 = (power_h1 * 1.05).astype(np.float32)
    taps = np.zeros((nt, cnt), dtype=np.float32)
    for i in range(nt):
        # Convert positive-frequency chirp spectrum to a real causal FIR tap row centered at cnt // 2.
        h_sym = chirp_bank[i].copy()
        h_sym[n // 2 + 1:] = np.conj(h_sym[n // 2 - 1:0:-1])
        h_sym[0] = h_sym[0].real
        h_sym[n // 2] = h_sym[n // 2].real
        td = np.fft.ifft(h_sym).real
        row = np.roll(td, cnt // 2)[:cnt].astype(np.float32)
        taps[i] = row / np.linalg.norm(row)
    counts = np.full(nt, cnt, dtype=np.int64)

    bank = mf.TimeDomainFilterBank(
        taps, counts, engine="hier", threshold=6.0, false_dismissal=1e-3,
        binsize=256, data_sample_rate=2048.0, tap_sample_rate=2048.0, fft_lengths=(n,),
    )
    grp = bank._groups[0]
    src_calls = [0]
    orig_src = grp._spectra_source

    def counting_src():
        src_calls[0] += 1
        return orig_src()

    grp._spectra_source = counting_src
    grp.plan.set_template_source(counting_src)

    bank.set_reference(power_h1, profile="H1")
    assert src_calls[0] >= 1

    src_calls[0] = 0
    bank.set_reference(power_l1, profile="L1")
    assert src_calls[0] == 1

    # Verify peaks match a standalone L1 bank.
    x = rng.standard_normal(n * 4).astype(np.float32) * 0.05
    x[n:n + cnt] += 12.0 * taps[7]
    alone = mf.TimeDomainFilterBank(
        taps, counts, engine="hier", threshold=6.0, false_dismissal=1e-3,
        binsize=256, data_sample_rate=2048.0, tap_sample_rate=2048.0, fft_lengths=(n,),
    )
    alone.set_reference(power_l1)
    got = bank.filter_series(x, binsize=256, threshold=6.0, profile="L1")
    want = alone.filter_series(x, binsize=256, threshold=6.0)
    assert got.snr.size > 0 and want.snr.size > 0
    np.testing.assert_array_equal(got.sample_indices, want.sample_indices)
    np.testing.assert_allclose(got.snr, want.snr, rtol=1e-3, atol=1e-3)


@pytest.mark.parametrize("pinned", [None, (256, 1024)])
@pytest.mark.parametrize("reload_on", ["owner", "secondary"])
def test_multiprofile_template_reload_and_single_index_accuracy(monkeypatch, pinned, reload_on):
    """Reloading all templates or one index across profiles updates owner/full plans without stale bank data."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, nd, binsize = 2048, 16, 2, 256
    power_a = make_spectral_profile("aligo_o4_inspiral", n).astype(np.float32)
    power_b = (power_a * 1.05).astype(np.float32)
    _, bank_a = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=4101)
    _, bank_b = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=4202)
    # Use a distinct positive-frequency carrier for bank_b so peaks from bank_a vs bank_b cannot collide.
    k = np.arange(n, dtype=np.float64)
    bank_b = (np.abs(bank_b) * np.exp(1j * (0.37 * k))).astype(np.complex64)
    bank_b /= np.linalg.norm(bank_b, axis=1, keepdims=True)

    rng = np.random.default_rng(4303)
    data = ((rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))) / math.sqrt(2.0)).astype(np.complex64) * 0.05
    data[1] += bank_b[3] * 14.0 * np.exp((-2j * math.pi * 512 / n) * k).astype(np.complex64)

    hf = mf.HierarchicalFilter(n, ndata=nd, ntemplates=nt, snr=6.25, fd=1e-3, chain=pinned, device="cpu")
    hf.set_reference(power_a)
    hf.set_templates(bank_a)
    hf.set_data(data)
    hf.run(binsize=binsize, threshold=6.0)
    hf.use_profile("L1")
    hf.set_reference(power_b)
    hf.run(binsize=binsize, threshold=6.0)

    if reload_on == "owner":
        hf.use_profile(None)
    hf.set_templates(bank_b)

    flat = mf.MatchedFilter(n, ndata=nd, ntemplates=nt, device="cpu")
    flat.set_templates(bank_b)
    flat.set_data(data)
    ref = flat.run(binsize=binsize, threshold=6.0)

    for prof in ("L1", None):
        hf.use_profile(prof)
        got = hf.run(binsize=binsize, threshold=6.0)
        b_idx = 512 // binsize
        assert got["index"][1, 3, b_idx] == ref["index"][1, 3, b_idx]
        np.testing.assert_allclose(
            abs(complex(got["value"][1, 3, b_idx])),
            abs(complex(ref["value"][1, 3, b_idx])),
            rtol=2e-3, atol=2e-3,
        )

    # Single-template update (index != None) while secondary profile is active must also propagate to both.
    alt_spec = (np.abs(bank_b[0]) * np.exp(-1j * 0.21 * k)).astype(np.complex64)
    alt_spec /= np.linalg.norm(alt_spec)
    data_idx = data.copy()
    data_idx[0] += alt_spec * 14.0 * np.exp((-2j * math.pi * 768 / n) * k).astype(np.complex64)
    hf.use_profile("L1")
    hf.set_templates(alt_spec, index=4)
    hf.set_data(data_idx)
    flat.set_templates(alt_spec, index=4)
    flat.set_data(data_idx)
    ref_idx = flat.run(binsize=binsize, threshold=6.0)
    for prof in ("L1", None):
        hf.use_profile(prof)
        got_idx = hf.run(binsize=binsize, threshold=6.0)
        b_idx = 768 // binsize
        assert got_idx["index"][0, 4, b_idx] == ref_idx["index"][0, 4, b_idx]
        np.testing.assert_allclose(
            abs(complex(got_idx["value"][0, 4, b_idx])),
            abs(complex(ref_idx["value"][0, 4, b_idx])),
            rtol=2e-3, atol=2e-3,
        )


def test_multiprofile_hermitian_toggle_accuracy(monkeypatch):
    """Toggling set_hermitian(True -> False) across profiles updates shared plans and full spectra."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nt, nd, binsize = 2048, 16, 2, 256
    rng = np.random.default_rng(4404)
    power = make_spectral_profile("aligo_o4_inspiral", n).astype(np.float32)
    amp = np.sqrt(power[:n // 2].astype(np.float64))
    half_bank = (amp[None, :] * (rng.standard_normal((nt, n // 2)) + 1j * rng.standard_normal((nt, n // 2)))).astype(np.complex64)
    half_bank[:, 0] = half_bank[:, 0].real.astype(np.float32) + 1j * (amp[0] * rng.standard_normal(nt)).astype(np.float32)
    half_bank /= np.linalg.norm(half_bank, axis=1, keepdims=True)

    full_bl = np.zeros((nt, n), dtype=np.complex64)
    full_bl[:, :n // 2] = half_bank
    k = np.arange(n, dtype=np.float64)
    data = ((rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))) / math.sqrt(2.0)).astype(np.complex64) * 0.05
    data[1] += full_bl[6] * 14.0 * np.exp((-2j * math.pi * 640 / n) * k).astype(np.complex64)

    hf = mf.HierarchicalFilter(n, ndata=nd, ntemplates=nt, snr=6.25, fd=1e-3, device="cpu")
    hf.set_hermitian(True)
    hf.set_reference(power)
    hf.set_templates(half_bank)
    hf.set_data(data)
    hf.run(binsize=binsize, threshold=6.0)
    hf.use_profile("L1")
    hf.set_reference((power * 1.05).astype(np.float32))
    hf.run(binsize=binsize, threshold=6.0)

    # Toggle hermitian=False on the secondary profile: both profiles must run as bandlimited full_bl.
    hf.set_hermitian(False)

    flat = mf.MatchedFilter(n, ndata=nd, ntemplates=nt, device="cpu")
    flat.set_templates(full_bl)
    flat.set_data(data)
    ref = flat.run(binsize=binsize, threshold=6.0)

    for prof in ("L1", None):
        hf.use_profile(prof)
        got = hf.run(binsize=binsize, threshold=6.0)
        b_idx = 640 // binsize
        assert got["index"][1, 6, b_idx] == ref["index"][1, 6, b_idx]
        np.testing.assert_allclose(
            abs(complex(got["value"][1, 6, b_idx])),
            abs(complex(ref["value"][1, 6, b_idx])),
            rtol=2e-3, atol=2e-3,
        )


def _spec_from_taps(taps_arr, counts_arr, n):
    """Build length-``n`` FFT template spectra centered at lag 0 from FIR ``taps_arr``."""
    nt_arr = taps_arr.shape[0]
    out = np.zeros((nt_arr, n), dtype=np.complex64)
    for i in range(nt_arr):
        c = int(counts_arr[i])
        buf = np.zeros(n, dtype=taps_arr.dtype)
        buf[:c] = taps_arr[i, :c]
        out[i] = np.fft.fft(np.roll(buf, -(c // 2))).astype(np.complex64)
    return out


@pytest.mark.parametrize("pinned", [None, (256, 1024)])
def test_set_taps_grow_complex_and_non_owner_accuracy(monkeypatch, pinned):
    """Replacing real short taps with longer complex taps updates non-owner and pinned plans accurately."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_DIRECT_REFINE", "1")
    n, nt, binsize = 2048, 16, 256
    rng = np.random.default_rng(4505)
    power = np.ones(n, dtype=np.float32)

    counts_r = np.full(nt, 64, dtype=np.int64)
    taps_r = rng.standard_normal((nt, 64)).astype(np.float32)
    taps_r /= np.linalg.norm(taps_r, axis=1, keepdims=True)
    spec_r = _spec_from_taps(taps_r, counts_r, n)

    counts_c = np.full(nt, 128, dtype=np.int64)
    taps_c = (rng.standard_normal((nt, 128)) + 1j * rng.standard_normal((nt, 128))).astype(np.complex64)
    taps_c /= np.linalg.norm(taps_c, axis=1, keepdims=True)
    spec_c = _spec_from_taps(taps_c, counts_c, n)

    hf = mf.HierarchicalFilter(n, ndata=4, ntemplates=nt, snr=6.0, fd=1e-3,
                               valid=(256, n - 256), chain=pinned, device="cpu")
    hf.set_reference(power)
    hf.set_templates(spec_r)
    hf.set_taps(taps_r, counts_r)
    hf.use_profile("L1")
    hf.set_reference((power * 1.05).astype(np.float32))
    hf._execution_plan()

    # Replace with longer complex taps while secondary profile L1 is active.
    hf.set_templates(spec_c)
    hf.set_taps(taps_c, counts_c)
    # Test same-counts replacement on non-owner as well.
    taps_c2 = (rng.standard_normal((nt, 128)) + 1j * rng.standard_normal((nt, 128))).astype(np.complex64)
    taps_c2 /= np.linalg.norm(taps_c2, axis=1, keepdims=True)
    spec_c2 = _spec_from_taps(taps_c2, counts_c, n)
    hf.set_templates(spec_c2)
    hf.set_taps(taps_c2, counts_c)

    x = (rng.standard_normal(n * 4) + 1j * rng.standard_normal(n * 4)).astype(np.complex64) * 0.05
    x[n:n + 128] += 14.0 * taps_c2[9]
    flat = mf.MatchedFilter(n, ndata=4, ntemplates=nt, valid=(256, n - 256), device="cpu")
    flat.set_templates(spec_c2)

    for prof in ("L1", None):
        hf.use_profile(prof)
        got = hf.run_series(x, binsize=binsize, threshold=6.0)
        ref = flat.run_series(x, binsize=binsize, threshold=6.0)
        ref_abs = np.abs(ref["value"][:, 9, :])
        w_idx, b_idx = np.unravel_index(int(np.argmax(ref_abs)), ref_abs.shape)
        assert float(ref_abs[w_idx, b_idx]) > 8.0
        assert int(got["index"][w_idx, 9, b_idx]) == int(ref["index"][w_idx, 9, b_idx])
        np.testing.assert_allclose(
            abs(complex(got["value"][w_idx, 9, b_idx])),
            float(ref_abs[w_idx, b_idx]),
            rtol=2e-3, atol=2e-3,
        )


@pytest.mark.parametrize("cplx", [False, True])
def test_time_domain_set_reference_uses_cached_direct_pair_prices(monkeypatch, cplx):
    """TimeDomainFilterBank._load_templates caches direct pair prices and handles complex64 series on cplx taps."""
    from matchedfilter import _prices

    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_DIRECT_REFINE", "1")
    n, nt = 2048, 32
    rng = np.random.default_rng(4606 + int(cplx))
    counts = np.array([64] * 16 + [192] * 16, dtype=np.int64)
    dtype = np.complex64 if cplx else np.float32
    taps = np.zeros((nt, 192), dtype=dtype)
    for i in range(nt):
        c = int(counts[i])
        row = (rng.standard_normal(c) + (1j * rng.standard_normal(c) if cplx else 0.0)).astype(dtype)
        taps[i, :c] = row / np.linalg.norm(row)
    power = np.ones(n, dtype=np.float32)

    seen_calls = []
    orig_dp = _prices._direct_pair_prices

    def spy_dp(n_arg, plan_arg, real_series=False, complex_taps=False):
        seen_calls.append((int(n_arg), bool(real_series), bool(complex_taps)))
        return orig_dp(n_arg, plan_arg, real_series=real_series, complex_taps=complex_taps)

    monkeypatch.setattr(_prices, "_direct_pair_prices", spy_dp)
    bank = mf.TimeDomainFilterBank(
        taps, counts, engine="hier", threshold=6.0, false_dismissal=1e-2,
        binsize=256, data_sample_rate=2048.0, tap_sample_rate=2048.0,
    )
    bank.set_reference(power, delta_f=2048.0 / n)

    hier_groups = [g for g in bank._groups if g.is_hier and g.plan.device.kind == "cpu"]
    direct_groups = [g for g in hier_groups if g.plan._resolve().direct_hw is not None]
    if direct_groups:
        assert len(seen_calls) >= len(direct_groups)
        expected = _prices._direct_pair_prices(
            direct_groups[0].plan.n, direct_groups[0].plan._mf,
            real_series=cplx, complex_taps=cplx,
        )
        for g in direct_groups:
            assert g.plan.direct_stats()["lagtap"] == pytest.approx(expected[0], rel=1e-6)

    if cplx:
        # Subsequent complex64 series must reset _ep_real/real_series cleanly and match flat engine.
        x = (rng.standard_normal(n * 4) + 1j * rng.standard_normal(n * 4)).astype(np.complex64) * 0.05
        c5 = int(counts[5])
        x[n:n + c5] += 14.0 * taps[5, :c5]
        flat_bank = mf.TimeDomainFilterBank(
            taps, counts, engine="flat", threshold=6.0,
            binsize=256, data_sample_rate=2048.0, tap_sample_rate=2048.0,
        )
        flat_bank.set_reference(power, delta_f=2048.0 / n)
        got = bank.filter_series(x, binsize=256, threshold=6.0)
        want = flat_bank.filter_series(x, binsize=256, threshold=6.0)
        assert got.snr.size > 0 and want.snr.size > 0
        np.testing.assert_array_equal(got.sample_indices, want.sample_indices)
        np.testing.assert_allclose(got.snr, want.snr, rtol=2e-3, atol=2e-3)


def _run_hmf_slice(plan, n, binsize, threshold, nd=4, t0=0, nt=32, start=0, end=None):
    """Execute ``_core.HMF.run`` and return ``(index, value, counts, total)``."""
    end = n if end is None else end
    nb = plan.nbins(binsize, start, end)
    size = nd * nt * nb
    idx = np.zeros(size, dtype=np.int64)
    val = np.zeros(size, dtype=np.complex64)
    mag = np.zeros(size, dtype=np.float32)
    cnt = np.zeros(nd * nt, dtype=np.int32)
    total = plan.run(0, nd, t0, nt, binsize, threshold, start, end, idx, val, mag, cnt)
    return idx, val, cnt, total


@pytest.mark.parametrize("q15", [False, True])
def test_cross_profile_shared_tier_accuracy_and_nbytes(monkeypatch, q15):
    """Cross-profile shared ``_core.HMF`` reuses owner's coarse tier store with minimal memory."""
    monkeypatch.setenv("MF_GATE16", "0")
    n, nt, nd, binsize = 2048, 32, 4, 256
    ref_own, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=711)
    tilt = np.linspace(1.0, 2.8, n, dtype=np.float64)
    ref_child = (ref_own.astype(np.float64) * tilt)
    ref_child = (ref_child / ref_child.sum()).astype(np.float32)

    rng = np.random.default_rng(712 + int(q15))
    noise = lambda *shape: (rng.standard_normal(shape) + 1j * rng.standard_normal(shape)).astype(np.complex64)
    td0 = np.fft.ifft(bank[5]) * math.sqrt(n)
    td1 = np.fft.ifft(bank[19]) * math.sqrt(n)

    def _make_data(sig_scale, row_idx, sig_td, lag):
        d = noise(nd, n) * math.sqrt(n / 2.0) * 0.1
        d_td = np.fft.ifft(d, axis=1)
        d_td[row_idx, lag:lag + 64] += sig_scale * sig_td[:64]
        return np.ascontiguousarray(np.fft.fft(d_td, axis=1), dtype=np.complex64)

    data_a = _make_data(20.0, 1, td0, 300)
    data_b = _make_data(22.0, 2, td1, 512)
    data_a2 = _make_data(18.0, 0, td0, 420)

    owner = _core.HMF(n, nd, nt, [128, 256], 4, n)
    owner.set_reference(ref_own)
    owner.set_template_batch(0, bank)

    child = _core.HMF(n, nd, nt, [128, 256], 4, n, owner)
    child.set_reference(ref_child)
    child.set_template_batch(0, bank)

    unshared = _core.HMF(n, nd, nt, [128, 256], 4, n)
    unshared.set_reference(ref_child)
    unshared.set_template_batch(0, bank)

    if q15:
        if not owner.set_q15(True):
            pytest.skip("no Q15 screen for this target")
        assert child.set_q15(True)
        assert unshared.set_q15(True)

    assert child.nbytes < 0.25 * owner.nbytes

    thrs = [2.2, 2.8]
    for pl in (owner, child, unshared):
        pl.set_thresholds(thrs)

    # Alternate owner -> child -> owner on distinct data rows (exercises hmf_claim_tier).
    owner.set_data_batch(0, data_a)
    _run_hmf_slice(owner, n, binsize, 4.0, nd=nd, nt=nt)

    child.set_data_batch(0, data_b)
    unshared.set_data_batch(0, data_b)
    got_c = _run_hmf_slice(child, n, binsize, 4.0, nd=nd, nt=nt)
    want_u = _run_hmf_slice(unshared, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_c[3] == want_u[3] and got_c[3] > 0
    np.testing.assert_array_equal(got_c[0], want_u[0])
    np.testing.assert_array_equal(got_c[2], want_u[2])
    np.testing.assert_allclose(got_c[1], want_u[1], rtol=1e-5, atol=1e-5)

    owner.set_data_batch(0, data_a2)
    got_o2 = _run_hmf_slice(owner, n, binsize, 4.0, nd=nd, nt=nt)
    owner_ref = _core.HMF(n, nd, nt, [128, 256], 4, n)
    owner_ref.set_reference(ref_own)
    owner_ref.set_template_batch(0, bank)
    if q15:
        owner_ref.set_q15(True)
    owner_ref.set_thresholds(thrs)
    owner_ref.set_data_batch(0, data_a2)
    want_o2 = _run_hmf_slice(owner_ref, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_o2[3] == want_o2[3]
    np.testing.assert_array_equal(got_o2[0], want_o2[0])
    np.testing.assert_allclose(got_o2[1], want_o2[1], rtol=1e-5, atol=1e-5)

    # Release unused tiers under Tier-0 clustering, then partially restore via subset run.
    off0 = np.arange(0, nt + 1, 2, dtype=np.int32)
    mem0 = np.arange(nt, dtype=np.int32)
    s0 = np.ascontiguousarray(bank[::2, :128], dtype=np.complex64)
    assert owner.set_tier0_clusters(s0, off0, mem0, 0)
    assert child.set_tier0_clusters(s0, off0, mem0, 0)
    owner.release_unused()
    child.release_unused()
    got_part = _run_hmf_slice(child, n, binsize, 4.0, nd=nd, t0=4, nt=7)
    want_part = _run_hmf_slice(unshared, n, binsize, 4.0, nd=nd, t0=4, nt=7)
    assert got_part[3] == want_part[3]
    np.testing.assert_array_equal(got_part[0], want_part[0])
    np.testing.assert_allclose(got_part[1], want_part[1], rtol=1e-5, atol=1e-5)

    # Band offset divergence unshares cleanly without losing accuracy.
    child.set_band_offsets([32, 64])
    child.set_reference(ref_child)
    child.set_template_batch(0, bank)
    unshared.set_band_offsets([32, 64])
    unshared.set_reference(ref_child)
    unshared.set_template_batch(0, bank)
    got_div = _run_hmf_slice(child, n, binsize, 4.0, nd=nd, nt=nt)
    want_div = _run_hmf_slice(unshared, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_div[3] == want_div[3]
    np.testing.assert_array_equal(got_div[0], want_div[0])
    np.testing.assert_allclose(got_div[1], want_div[1], rtol=1e-5, atol=1e-5)

    # Mismatched chain (child tier 0 == 256) must NOT borrow owner's sparse-only tier 1.
    mismatch = _core.HMF(n, nd, nt, [256], 4, n, owner)
    mismatch.set_reference(ref_child)
    mismatch.set_template_batch(0, bank)
    mismatch.set_thresholds([2.5])
    mismatch.set_data_batch(0, data_b)
    mismatch_ref = _core.HMF(n, nd, nt, [256], 4, n)
    mismatch_ref.set_reference(ref_child)
    mismatch_ref.set_template_batch(0, bank)
    mismatch_ref.set_thresholds([2.5])
    mismatch_ref.set_data_batch(0, data_b)
    got_mm = _run_hmf_slice(mismatch, n, binsize, 4.0, nd=nd, nt=nt)
    want_mm = _run_hmf_slice(mismatch_ref, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_mm[3] == want_mm[3]
    np.testing.assert_array_equal(got_mm[0], want_mm[0])
    np.testing.assert_allclose(got_mm[1], want_mm[1], rtol=1e-5, atol=1e-5)

    # Child tier 1 == 128 sharing owner's tier 0 == 128 when BOTH have Q15 on, or when
    # owner has Q15 off and child has Q15 on (explicit unclustered + Tier-1 clustered parity, A1/A2).
    owner_noq15 = _core.HMF(n, nd, nt, [128, 256], 4, n)
    owner_noq15.set_reference(ref_own)
    owner_noq15.set_template_batch(0, bank)

    child_t1 = _core.HMF(n, nd, nt, [64, 128], 4, n, owner_noq15)
    child_t1.set_reference(ref_child)
    child_t1.set_template_batch(0, bank)
    child_t1_ref = _core.HMF(n, nd, nt, [64, 128], 4, n)
    child_t1_ref.set_reference(ref_child)
    child_t1_ref.set_template_batch(0, bank)
    if q15 and child_t1.set_q15(True):
        assert child_t1_ref.set_q15(True)
    child_t1.set_thresholds([1.8, 2.2])
    child_t1_ref.set_thresholds([1.8, 2.2])
    child_t1.set_data_batch(0, data_b)
    child_t1_ref.set_data_batch(0, data_b)
    got_ct1 = _run_hmf_slice(child_t1, n, binsize, 4.0, nd=nd, nt=nt)
    want_ct1 = _run_hmf_slice(child_t1_ref, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_ct1[3] == want_ct1[3] and got_ct1[3] > 0
    np.testing.assert_array_equal(got_ct1[0], want_ct1[0])
    np.testing.assert_allclose(got_ct1[1], want_ct1[1], rtol=1e-5, atol=1e-5)

    # A1 regression: shared Tier-1 clustered Q15 borrowing owner's Tier-0 (j == 0, qrows == 0)
    # and subsequent unclustered Tier-1 Q15 on a shared tier with qrows == 1.
    off0 = np.arange(0, nt + 1, 2, dtype=np.int32)
    mem0 = np.arange(nt, dtype=np.int32)
    s0_64 = np.ascontiguousarray(bank[::2, :64], dtype=np.complex64)
    s1_128 = np.ascontiguousarray(bank[::2, :128], dtype=np.complex64)
    assert child_t1.set_tier0_clusters(s0_64, off0, mem0, 0)
    assert child_t1.set_tier1_clusters(s1_128, off0, mem0, 0)
    assert child_t1_ref.set_tier0_clusters(s0_64, off0, mem0, 0)
    assert child_t1_ref.set_tier1_clusters(s1_128, off0, mem0, 0)
    child_t1.set_data_batch(0, data_a)
    child_t1_ref.set_data_batch(0, data_a)
    got_c1q = _run_hmf_slice(child_t1, n, binsize, 4.0, nd=nd, nt=nt)
    want_c1q = _run_hmf_slice(child_t1_ref, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_c1q[3] == want_c1q[3] and got_c1q[3] > 0
    np.testing.assert_array_equal(got_c1q[0], want_c1q[0])
    np.testing.assert_allclose(got_c1q[1], want_c1q[1], rtol=1e-5, atol=1e-5)

    # Stale t_exec->qdm check on qrows == 1 shared tier (child->tier[1] == owner->tier[1] = 256):
    if q15:
        off1 = np.arange(0, nt + 1, 2, dtype=np.int32)
        s0_128 = np.ascontiguousarray(bank[::2, :128], dtype=np.complex64)
        s1_256 = np.ascontiguousarray(bank[::2, :256], dtype=np.complex64)
        ch_3 = _core.HMF(n, nd, nt, [128, 256], 4, n, owner_noq15)
        ch_3.set_reference(ref_child)
        ch_3.set_template_batch(0, bank)
        ch_3.set_q15(True)
        ch_3.set_thresholds([1.8, 2.2])
        ch_3.set_data_batch(0, data_a)
        _run_hmf_slice(ch_3, n, binsize, 4.0, nd=nd, nt=nt)  # claims t_exec
        assert ch_3.set_tier0_clusters(s0_128, off1, mem0, 0)
        assert ch_3.set_tier1_clusters(s1_256, off1, mem0, 0)
        ch_3.set_data_batch(0, data_b)
        _run_hmf_slice(ch_3, n, binsize, 4.0, nd=nd, nt=nt)  # clustered Tier-1 Q15 on data_b
        ch_3.clear_tier1_clusters()
        ch_3.set_data_batch(0, data_a2)
        got_after_cl = _run_hmf_slice(ch_3, n, binsize, 4.0, nd=nd, nt=nt)
        ref_3 = _core.HMF(n, nd, nt, [128, 256], 4, n)
        ref_3.set_reference(ref_child)
        ref_3.set_template_batch(0, bank)
        ref_3.set_q15(True)
        ref_3.set_thresholds([1.8, 2.2])
        assert ref_3.set_tier0_clusters(s0_128, off1, mem0, 0)
        ref_3.set_data_batch(0, data_a2)
        want_after_cl = _run_hmf_slice(ref_3, n, binsize, 4.0, nd=nd, nt=nt)
        assert got_after_cl[3] == want_after_cl[3]
        np.testing.assert_array_equal(got_after_cl[0], want_after_cl[0])

    # Dynamic owner.set_reference forces child unshare on next execution once owner reloads.
    owner.set_reference(ref_child)
    owner.set_template_batch(0, bank)
    child.set_data_batch(0, data_b)
    got_after_re = _run_hmf_slice(child, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_after_re[3] == want_div[3]
    np.testing.assert_array_equal(got_after_re[0], want_div[0])

    # DIF (k = n // 2, hermitian=True) cross-profile shared tier accuracy & reduced nbytes.
    bank_half = np.ascontiguousarray(bank[:, :n // 2], dtype=np.complex64)
    dif_own = _core.HMF(n, nd, nt, [128, 256], 4, n // 2)
    dif_own.set_hermitian(True)
    dif_own.set_reference(ref_own)
    dif_own.set_template_batch(0, bank_half)
    dif_ch = _core.HMF(n, nd, nt, [128, 256], 4, n // 2, dif_own)
    dif_ch.set_hermitian(True)
    dif_ch.set_reference(ref_child)
    dif_ch.set_template_batch(0, bank_half)
    assert dif_ch.nbytes < 0.25 * dif_own.nbytes
    dif_ref = _core.HMF(n, nd, nt, [128, 256], 4, n // 2)
    dif_ref.set_hermitian(True)
    dif_ref.set_reference(ref_child)
    dif_ref.set_template_batch(0, bank_half)
    dif_ch.set_thresholds(thrs)
    dif_ref.set_thresholds(thrs)
    dif_ch.set_data_batch(0, data_b)
    dif_ref.set_data_batch(0, data_b)
    got_d = _run_hmf_slice(dif_ch, n, binsize, 4.0, nd=nd, nt=nt)
    want_d = _run_hmf_slice(dif_ref, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_d[3] == want_d[3]
    np.testing.assert_array_equal(got_d[0], want_d[0])
    np.testing.assert_allclose(got_d[1], want_d[1], rtol=1e-5, atol=1e-5)


@pytest.mark.parametrize("use_q15", [False, True])
def test_sparse_only_pairbatch_tier1_accuracy_and_direct_refine(monkeypatch, use_q15):
    """Sparse-only pair-batched tier 1 supports FP32/Q15 screening and multi-bin direct refine."""
    monkeypatch.setenv("MF_GATE16", "0")
    n, nt, nd, binsize = 2048, 64, 4, 128
    rng = np.random.default_rng(731 + int(use_q15))
    counts = np.full(nt, 96, dtype=np.int64)
    taps = np.zeros((nt, 96), dtype=np.complex64)
    for i in range(nt):
        r = (rng.standard_normal(96) + 1j * rng.standard_normal(96)).astype(np.complex64)
        taps[i] = r / np.linalg.norm(r)
    specs = _spec_from_taps(taps, counts, n)

    pl = _core.HMF(n, nd, nt, [128, 256], 4, n)
    pl.set_reference(np.ones(n, dtype=np.float32))
    pl.set_template_batch(0, specs)
    if use_q15 and not pl.set_q15(True):
        pytest.skip("no Q15 screen for this target")
    pl.set_taps(_core.Taps(taps, counts))
    pl.set_direct(True, 4)
    pl.set_thresholds([1.0, 1.5])

    flat = mf.MatchedFilter(n, ndata=nd, ntemplates=nt, valid=(256, n - 256), device="cpu")
    flat.set_templates(specs)

    x = (rng.standard_normal(n * 3) + 1j * rng.standard_normal(n * 3)).astype(np.complex64) * 0.03
    x[n + 350:n + 350 + 96] += 15.0 * taps[17]
    starts = np.array([0, n - 256, n], dtype=np.uintp)
    ws = np.full(3, 256, dtype=np.uintp)
    we = np.full(3, 768, dtype=np.uintp)
    nb = pl.nbins(binsize, 256, 768)
    idx = np.zeros(3 * nt * nb, dtype=np.int64)
    val = np.zeros(3 * nt * nb, dtype=np.complex64)
    mag = np.zeros(3 * nt * nb, dtype=np.float32)
    cnt = np.zeros(3 * nt, dtype=np.int32)
    pl.run_series(x, starts, ws, we, 0, nt, binsize, 5.0, idx, val, mag, cnt)

    # Compare strongest injected window against flat engine across multi-bin direct refine.
    flat_all = flat.run_series(x, binsize=binsize, threshold=5.0,
                               starts=starts, win_start=ws, win_end=we)
    got_mag = mag.reshape(3, nt, nb)[2, 17]
    want_abs = np.abs(flat_all["value"][2, 17])
    b_best = int(np.argmax(want_abs))
    assert float(want_abs[b_best]) > 8.0
    assert int(idx.reshape(3, nt, nb)[2, 17, b_best]) == int(flat_all["index"][2, 17, b_best])
    np.testing.assert_allclose(float(got_mag[b_best]), float(want_abs[b_best]), rtol=2e-3, atol=2e-3)


def test_tls_workspace_multithread_run_series(monkeypatch):
    """Concurrent threads executing separate HierarchicalFilter plans isolate TLS workspaces."""
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_DIRECT_REFINE", "1")
    n, nt, binsize = 2048, 32, 256
    rng = np.random.default_rng(741)
    counts = np.full(nt, 64, dtype=np.int64)
    taps = np.zeros((nt, 64), dtype=np.complex64)
    for i in range(nt):
        r = (rng.standard_normal(64) + 1j * rng.standard_normal(64)).astype(np.complex64)
        taps[i] = r / np.linalg.norm(r)
    specs = _spec_from_taps(taps, counts, n)
    power = np.ones(n, dtype=np.float32)

    flat = mf.MatchedFilter(n, ndata=4, ntemplates=nt, valid=(256, n - 256), device="cpu")
    flat.set_templates(specs)

    series_list = []
    targets = []
    for wid in range(4):
        wrng = np.random.default_rng(800 + wid)
        x = (wrng.standard_normal(n * 3) + 1j * wrng.standard_normal(n * 3)).astype(np.complex64) * 0.04
        t_idx = 3 + wid * 5
        pos = n + 320 + wid * 111
        x[pos:pos + 64] += 16.0 * taps[t_idx]
        series_list.append((t_idx, x))
        ref = flat.run_series(x, binsize=binsize, threshold=6.0)
        ref_abs = np.abs(ref["value"][:, t_idx, :])
        w_b, b_b = np.unravel_index(int(np.argmax(ref_abs)), ref_abs.shape)
        targets.append((w_b, b_b, int(ref["index"][w_b, t_idx, b_b]), float(ref_abs[w_b, b_b])))

    def _worker(wid):
        hf = mf.HierarchicalFilter(n, ndata=4, ntemplates=nt, snr=6.0, fd=1e-2,
                                   valid=(256, n - 256), device="cpu")
        hf.set_reference(power)
        hf.set_templates(specs)
        hf.set_taps(taps, counts)
        t_idx, x = series_list[wid]
        res = hf.run_series(x, binsize=binsize, threshold=6.0)
        w_b, b_b, _, _ = targets[wid]
        return int(res["index"][w_b, t_idx, b_b]), abs(complex(res["value"][w_b, t_idx, b_b]))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, range(4)))

    for (got_idx, got_snr), (_, _, want_idx, want_snr) in zip(results, targets):
        assert want_snr > 8.0
        assert got_idx == want_idx
        np.testing.assert_allclose(got_snr, want_snr, rtol=2e-3, atol=2e-3)


def test_skip_tier0_on_set_template_batch_restores_cleanly(monkeypatch):
    """``set_template_batch(..., skip_tier0=True)`` skips initial Tier-0 load and restores on demand."""
    monkeypatch.setenv("MF_GATE16", "0")
    n, nt, nd, binsize = 2048, 32, 2, 256
    power, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=751)
    rng = np.random.default_rng(752)
    data = (rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))).astype(np.complex64) * 0.1
    td = np.fft.ifft(bank[9]) * math.sqrt(n)
    d_td = np.fft.ifft(data, axis=1)
    d_td[1, 400:464] += 18.0 * td[:64]
    data = np.ascontiguousarray(np.fft.fft(d_td, axis=1), dtype=np.complex64)

    off0 = np.arange(0, nt + 1, 2, dtype=np.int32)
    mem0 = np.arange(nt, dtype=np.int32)
    s0 = np.ascontiguousarray(bank[::2, :128], dtype=np.complex64)

    p_skip = _core.HMF(n, nd, nt, [128, 256], 2, n)
    p_skip.set_reference(power)
    p_skip.set_template_batch(0, bank, True)
    assert "tier0" in p_skip.released()
    p_skip.set_thresholds([2.0, 2.5])
    assert p_skip.set_tier0_clusters(s0, off0, mem0, 0)
    p_skip.set_data_batch(0, data)

    p_full = _core.HMF(n, nd, nt, [128, 256], 2, n)
    p_full.set_reference(power)
    p_full.set_template_batch(0, bank, False)
    p_full.set_thresholds([2.0, 2.5])
    assert p_full.set_tier0_clusters(s0, off0, mem0, 0)
    p_full.set_data_batch(0, data)

    got_full = _run_hmf_slice(p_skip, n, binsize, 4.0, nd=nd, nt=nt)
    want_full = _run_hmf_slice(p_full, n, binsize, 4.0, nd=nd, nt=nt)
    assert got_full[3] == want_full[3] and got_full[3] > 0
    np.testing.assert_array_equal(got_full[0], want_full[0])
    np.testing.assert_allclose(got_full[1], want_full[1], rtol=1e-6, atol=1e-6)

    # Partial template slice triggers lazy hmf_tier_restore(0) and matches unskipped run.
    got_sub = _run_hmf_slice(p_skip, n, binsize, 4.0, nd=nd, t0=5, nt=9)
    want_sub = _run_hmf_slice(p_full, n, binsize, 4.0, nd=nd, t0=5, nt=9)
    assert got_sub[3] == want_sub[3]
    np.testing.assert_array_equal(got_sub[0], want_sub[0])
    np.testing.assert_allclose(got_sub[1], want_sub[1], rtol=1e-6, atol=1e-6)


def test_hierarchical_filter_skip_tier0_and_search_cache_guard(monkeypatch):
    """``HierarchicalFilter`` wires ``skip_tier0`` and ``HierarchicalSearch`` preserves root caches."""
    monkeypatch.setenv("MF_GATE16", "0")
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_DIRECT_REFINE", "0")
    n, nt, binsize = 2048, 32, 256
    power, bank = _make_chirp_bank(n, nt, 256, "aligo_o4_inspiral", seed=761)
    rng = np.random.default_rng(762)
    x = (rng.standard_normal(n * 2) + 1j * rng.standard_normal(n * 2)).astype(np.complex64) * 0.08
    td = np.fft.ifft(bank[11]) * n
    x[:n] += 18.0 * np.roll(td, 600)

    hf = mf.HierarchicalFilter(
        n, ndata=2, ntemplates=nt, snr=6.0, fd=1e-2,
        valid=(256, n - 256), device="cpu",
    )
    released_at_sync = []
    orig_sync = hf._sync_tier0_clusters

    def _capture_sync(plan):
        released_at_sync.append(plan.released())
        return orig_sync(plan)

    monkeypatch.setattr(hf, "_sync_tier0_clusters", _capture_sync)
    hf.set_reference(power)
    hf.set_templates(bank)
    hf._ensure()
    b0_chosen = int(hf.config[0])
    assert hf._tier0_clusters.get(b0_chosen) is not None
    assert released_at_sync and "tier0" in released_at_sync[0]

    flat = mf.MatchedFilter(n, ndata=2, ntemplates=nt, valid=(256, n - 256), device="cpu")
    flat.set_templates(bank)
    got = hf.run_series(x, binsize=binsize, threshold=6.0)
    want = flat.run_series(x, binsize=binsize, threshold=6.0)
    want_abs = np.abs(want["value"][:, 11, :])
    w_b, b_b = np.unravel_index(int(np.argmax(want_abs)), want_abs.shape)
    assert float(want_abs[w_b, b_b]) > 8.0
    assert int(got["index"][w_b, 11, b_b]) == int(want["index"][w_b, 11, b_b])
    np.testing.assert_allclose(abs(complex(got["value"][w_b, 11, b_b])),
                               float(want_abs[w_b, b_b]), rtol=2e-3, atol=2e-3)

    # Exercise HierarchicalSearch cache-thrash guard across non-final multi-unit blocks.
    from test_memory_budget import _roomy_budget, _roomy_tree, _inputs, _search

    root_rng = np.random.default_rng(17)
    root = _roomy_tree(root_rng, ("A", "B"), three_levels=False)
    inputs = _inputs(root_rng, ("A", "B"))
    for spare in (0, 1 << 20):
        search = _search(root, _roomy_budget(root, inputs) + spare)
        kept = []
        search.run(inputs, on_peaks=lambda ctx, s=search, r=root, k=kept: k.append(
            (len(s._blocks[id(r)]), s._inner[id(r)].bank.kept_series_bytes)
        ))
        nblocks = len(search._blocks[id(root)])
        assert nblocks > 1
        start = min(i for i, b in kept if b > 0)
        first = max(b for i, b in kept if i == start)
        assert all(b == first for i, b in kept if start < i < nblocks)


def test_hmf_dif_lazy_template_storage_and_hermitian_roundtrip(monkeypatch):
    """DIF plans avoid allocating both p->full and tmpls_half, support toggles, sharing, and restore."""
    monkeypatch.setenv("MF_GATE16", "0")
    n, nt, nd, binsize = 512, 16, 2, 128
    half = n // 2
    rng = np.random.default_rng(901)
    k = np.arange(n, dtype=np.float64)

    # Real time-domain chirps (Hermitian spectra) for round-trip parity checks.
    real_tmpls = np.zeros((nt, n), dtype=np.float32)
    for t in range(nt):
        real_tmpls[t, :96] = rng.standard_normal(96).astype(np.float32)
    # Packed half-spectrum convention: bin 0 real = DC, imag = Nyquist; k=1..n/2-1 positive bins.
    specs_cplx = np.ascontiguousarray(np.fft.fft(real_tmpls, axis=1)[:, :half], dtype=np.complex64)
    nyq = np.sum(real_tmpls * ((-1.0) ** np.arange(n)[None, :]), axis=1)
    specs_herm = specs_cplx.copy()
    specs_herm[:, 0] = specs_cplx[:, 0].real + 1j * nyq

    power = np.ones(half, dtype=np.float32)
    p_non = _core.HMF(n, nd, nt, [64, 128], 8, half)
    base_bytes = p_non.nbytes
    p_non.set_reference(power)
    p_non.set_template_batch(0, specs_cplx, True)
    bytes_loaded_non = p_non.nbytes
    # Non-Hermitian DIF holds p->full without allocating duplicate tmpls_half; toggling adds tmpls_half.
    p_non.set_hermitian(True)
    bytes_toggled = p_non.nbytes
    assert bytes_toggled - bytes_loaded_non >= nt * 2 * half * 4

    # Plan put into Hermitian mode before loading templates drops p->full template storage cleanly.
    p_herm = _core.HMF(n, nd, nt, [64, 128], 8, half)
    p_herm.set_hermitian(True)
    p_herm.set_reference(power)
    p_herm.set_template_batch(0, specs_herm, False)
    assert p_herm.nbytes < bytes_toggled

    # Compare Hermitian run_series_sparse against flat reference on counts, indices, and SNRs.
    sig = rng.standard_normal(n * 2).astype(np.float32) * 0.05
    sig[200:296] += 8.0 * real_tmpls[5, :96]
    starts = np.array([0], dtype=np.uint64)
    wstart = np.array([64], dtype=np.uint64)
    wend = np.array([n - 64], dtype=np.uint64)
    p_herm.set_real_series(True, 1)
    p_herm.set_thresholds([0.5, 0.5])
    rs_herm = p_herm.run_series_sparse(sig, starts, wstart, wend, 0, nt, binsize, 3.0, None)
    assert int(rs_herm[-1]) > 0
    flat_h = np.frombuffer(rs_herm[0], dtype=np.int64)
    idx_h = np.frombuffer(rs_herm[1], dtype=np.int64)
    val_h = np.frombuffer(rs_herm[2], dtype=np.complex64)

    # Shared child inherits owner's tmpls_half before/after set_hermitian(True) without crashing or leaking.
    child_shared = _core.HMF(n, nd, nt, [64, 128], 8, half, p_herm)
    child_shared.set_hermitian(True)
    assert child_shared.nbytes < p_herm.nbytes
    child_shared.set_reference(power)
    child_shared.set_template_batch(0, specs_herm, False)
    child_shared.set_real_series(True, 1)
    child_shared.set_thresholds([0.5, 0.5])
    rs_child = child_shared.run_series_sparse(sig, starts, wstart, wend, 0, nt, binsize, 3.0, None)
    assert int(rs_child[-1]) == int(rs_herm[-1])
    np.testing.assert_array_equal(np.frombuffer(rs_child[0], dtype=np.int64), flat_h)
    np.testing.assert_array_equal(np.frombuffer(rs_child[1], dtype=np.int64), idx_h)
    np.testing.assert_allclose(np.frombuffer(rs_child[2], dtype=np.complex64), val_h, rtol=1e-6, atol=1e-6)

    # Toggle p_herm 1 -> 0, reload complex templates, drop Tier-0, and verify hmf_tier_restore from p->full.
    p_herm.set_hermitian(False)
    p_herm.set_real_series(False, 1)
    p_herm.set_template_batch(0, specs_cplx, True)
    assert "tier0" in p_herm.released()
    p_herm.set_thresholds([0.5, 0.5])
    off0 = np.arange(0, nt + 1, 2, dtype=np.int32)
    mem0 = np.arange(nt, dtype=np.int32)
    s0 = np.ascontiguousarray(specs_cplx[::2, :64], dtype=np.complex64)
    assert p_herm.set_tier0_clusters(s0, off0, mem0, 0)
    data_td = rng.standard_normal((nd, n)).astype(np.float32) * 0.05
    data = np.ascontiguousarray(np.fft.fft(data_td, axis=1), dtype=np.complex64)
    full_t7 = np.zeros(n, dtype=np.complex64)
    full_t7[:half] = specs_cplx[7]
    data[0] += (12.0 * full_t7.astype(np.complex128) * np.exp((-2j * np.pi * 140 / n) * k)).astype(np.complex64)
    p_herm.set_data_batch(0, data)
    got_sub = _run_hmf_slice(p_herm, n, binsize, 3.0, nd=nd, t0=3, nt=6)
    p_ref = _core.HMF(n, nd, nt, [64, 128], 8, half)
    p_ref.set_reference(power)
    p_ref.set_template_batch(0, specs_cplx, False)
    p_ref.set_thresholds([0.5, 0.5])
    assert p_ref.set_tier0_clusters(s0, off0, mem0, 0)
    p_ref.set_data_batch(0, data)
    want_sub = _run_hmf_slice(p_ref, n, binsize, 3.0, nd=nd, t0=3, nt=6)
    np.testing.assert_array_equal(got_sub[0], want_sub[0])
    np.testing.assert_allclose(got_sub[1], want_sub[1], rtol=1e-6, atol=1e-6)

    # Edge case 1: child sets hermitian=True BEFORE owner; child's tmpls_half stays populated.
    owner_late = _core.HMF(n, nd, nt, [64, 128], 8, half)
    child_early = _core.HMF(n, nd, nt, [64, 128], 8, half, owner_late)
    child_early.set_hermitian(True)
    owner_late.set_hermitian(True)
    owner_late.set_reference(power)
    owner_late.set_template_batch(0, specs_herm, False)
    child_early.set_reference(power)
    child_early.set_template_batch(0, specs_herm, False)
    child_early.set_real_series(True, 1)
    child_early.set_thresholds([0.5, 0.5])
    rs_late = child_early.run_series_sparse(sig, starts, wstart, wend, 0, nt, binsize, 3.0, None)
    assert int(rs_late[-1]) == int(rs_herm[-1])
    np.testing.assert_array_equal(np.frombuffer(rs_late[0], dtype=np.int64), flat_h)
    np.testing.assert_array_equal(np.frombuffer(rs_late[1], dtype=np.int64), idx_h)
    np.testing.assert_allclose(np.frombuffer(rs_late[2], dtype=np.complex64), val_h, rtol=1e-6, atol=1e-6)

    # Edge case 2: unloaded owner switches hermitian=True while hermitian=0 child uses shared p->full.
    owner_keep = _core.HMF(n, nd, nt, [64, 128], 8, half)
    child_cplx = _core.HMF(n, nd, nt, [64, 128], 8, half, owner_keep)
    child_cplx.set_reference(power)
    child_cplx.set_template_batch(0, specs_cplx, False)
    owner_keep.set_hermitian(True)
    child_cplx.set_thresholds([0.5, 0.5])
    child_cplx.set_data_batch(0, data)
    got_child_cplx = _run_hmf_slice(child_cplx, n, binsize, 3.0, nd=nd, t0=3, nt=6)
    np.testing.assert_array_equal(got_child_cplx[0], want_sub[0])
    np.testing.assert_allclose(got_child_cplx[1], want_sub[1], rtol=1e-6, atol=1e-6)
    assert base_bytes > 0


def test_audit_regression_sparse_ws_recal_map_stats_and_nan(monkeypatch):
    """Regression coverage for A3 (sparse continuous), A4 (_ep_real leak), A5 (dspec), A6 (map_stats), A7 (donor_whole), A9 (NaN)."""
    import ctypes

    # A3: ap_mf_correlate_series_continuous must not segfault on sparse_only plans (no tre/tmre NULL deref).
    lib = ctypes.CDLL(_core.__file__)
    lib.ap_mf_create_borrowing.argtypes = [ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.ap_mf_create_borrowing.restype = ctypes.c_void_p
    lib.ap_mf_bind_rows.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.ap_mf_unbind_rows.argtypes = [ctypes.c_void_p]
    lib.ap_mf_destroy.argtypes = [ctypes.c_void_p]
    lib.ap_mf_set_template.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    lib.ap_mf_set_template.restype = ctypes.c_int
    lib.ap_mf_correlate_series_continuous.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    lib.ap_mf_correlate_series_continuous.restype = ctypes.c_int
    sparse = 2                      # AP_MF_PAIRBATCH_SPARSE (src/transform.h)
    sp_plan = lib.ap_mf_create_borrowing(256, 2, 16, sparse)
    assert sp_plan and lib.ap_mf_bind_rows(sp_plan, 0) == 1
    try:
        tmpls_sp = np.ones((16, 256), dtype=np.complex64)
        for ti in range(16):
            assert lib.ap_mf_set_template(sp_plan, ti, tmpls_sp[ti].ctypes.data) == 0
        ser_sp = np.ones(512, dtype=np.complex64)
        starts_sp = np.array([0], dtype=np.uint64)
        out_sp = np.zeros((16, 512), dtype=np.complex64)
        rc_sp = lib.ap_mf_correlate_series_continuous(
            sp_plan, ser_sp.ctypes.data, 512, starts_sp.ctypes.data, 1, 0, 256, 0, 16,
            out_sp.ctypes.data, None,
        )
        assert rc_sp == 0
    finally:
        lib.ap_mf_unbind_rows(sp_plan)
        lib.ap_mf_destroy(sp_plan)

    # A4: _recalibrate_other_profiles() releases _ep_real compiled HMF plan references.
    from matchedfilter import _prices

    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_DIRECT_REFINE", "1")
    monkeypatch.setattr(_prices, "_direct_lagtap", lambda *a, **kw: 0.05)
    monkeypatch.setattr(_prices, "_direct_pair_prices", lambda *a, **kw: (0.01, 1.0e9))
    power_h1, bank_r = _make_chirp_bank(2048, 32, 256, "aligo_o4_inspiral", seed=7701)
    rng_a4 = np.random.default_rng(7709)
    taps_a4 = rng_a4.standard_normal((32, 64)).astype(np.float32)
    taps_a4 /= np.linalg.norm(taps_a4, axis=1, keepdims=True)
    counts_a4 = np.full(32, 64, dtype=np.int64)
    hf_rec = mf.HierarchicalFilter(2048, ndata=2, ntemplates=32, snr=6.0, fd=1e-2,
                                   chain=(256, 512), valid=(256, 1792),
                                   search_window=(256, 1792), device="cpu")
    hf_rec.set_reference(power_h1)
    hf_rec.set_templates(bank_r)
    hf_rec.set_taps(taps_a4, counts_a4)
    starts_a4 = np.array([0, 1536], dtype=np.uint64)
    ws_a4 = np.array([256, 256], dtype=np.uint64)
    we_a4 = np.array([1792, 1792], dtype=np.uint64)
    ser_a4 = (rng_a4.standard_normal(4096) * 0.05).astype(np.float32)
    hf_rec.run_series(ser_a4, starts_a4, ws_a4, we_a4, binsize=2048, threshold=7.0)
    hf_rec.use_profile("L1_other")
    hf_rec.set_reference((power_h1 * 1.05).astype(np.float32))
    hf_rec._execution_plan()
    assert "_ep_real" in hf_rec._profiles[None]
    _, bank_r2 = _make_chirp_bank(2048, 32, 256, "aligo_o4_inspiral", seed=7702)
    hf_rec.set_templates(bank_r2)
    gc.collect()
    assert "_ep_real" not in hf_rec._profiles[None]
    assert hf_rec._profiles[None]["_mf"] is None
    del hf_rec

    # A5 & A6: mixed-size run_series_batch_sparse leaves no dangling dspec and keeps map_stats invariant.
    _core.trim_caches()
    _core.map_keep(0)
    before_maps = _core.map_stats()[:2]
    rng = np.random.default_rng(7703)
    p_small = _core.HMF(1024, 4, 8, [128, 256], 2, 1024)
    p_big = _core.HMF(2048, 4, 8, [128, 256], 8, 2048)
    s_small = (rng.standard_normal((8, 1024)) + 1j * rng.standard_normal((8, 1024))).astype(np.complex64)
    s_big = (rng.standard_normal((8, 2048)) + 1j * rng.standard_normal((8, 2048))).astype(np.complex64)
    for pl, sz, sp in ((p_small, 1024, s_small), (p_big, 2048, s_big)):
        pl.set_reference(np.ones(sz, dtype=np.float32))
        pl.set_template_batch(0, sp, False)
        pl.set_thresholds([1.0, 1.5])
    ser_m = (rng.standard_normal(4096 * 4) + 1j * rng.standard_normal(4096 * 4)).astype(np.complex64)
    st_s = np.array([0, 512, 1024], dtype=np.uint64)
    ws_s = np.array([128, 128, 128], dtype=np.uint64)
    we_s = np.array([896, 896, 896], dtype=np.uint64)
    st_b = np.array([0, 1024], dtype=np.uint64)
    ws_b = np.array([256, 256], dtype=np.uint64)
    we_b = np.array([1792, 1792], dtype=np.uint64)
    out_batch = _core.HMF.run_series_batch_sparse([
        (p_small, ser_m, st_s, ws_s, we_s, 0, 8, 256, 3.0, None, None, 0),
        (p_big, ser_m, st_b, ws_b, we_b, 0, 8, 256, 3.0, None, None, 0),
    ])
    assert len(out_batch) == 2
    del out_batch, p_small, p_big, pl
    gc.collect()
    _core.trim_caches()
    _core.map_keep(0)
    assert _core.map_stats()[:2] == before_maps

    # A7: _tier0_donors preserves donor_whole and donor_min_ratio, and reuses cached donors on Profile L1.
    from matchedfilter._hierarchical import _Tier0Donor, _narrower_bands_floor

    n_a7, nt_a7 = 2048, 96
    power_a7, bank_a7 = _make_chirp_bank(n_a7, nt_a7, 256, "aligo_o4_inspiral", seed=7707)
    hf_a7 = mf.HierarchicalFilter(n_a7, ndata=2, ntemplates=nt_a7, snr=6.0, fd=1e-2, device="cpu")
    hf_a7.set_reference(power_a7)
    hf_a7.set_templates(bank_a7)
    hf_a7._execution_plan()
    assert hf_a7._tier0_donors, "expected at least one cached Tier-0 donor entry"
    for entry in hf_a7._tier0_donors.values():
        assert isinstance(entry, _Tier0Donor)
        assert entry.profile is None
        assert float(entry.min_ratio) <= float(entry.cluster.ratio) + 1e-12
        if float(entry.cluster.ratio) > float(entry.min_ratio) + 1e-12:
            assert entry.whole is False

    cached_keys = set(hf_a7._tier0_donors.keys())
    b0_sample, k0_sample = next(iter(cached_keys))
    donor_entry = hf_a7._tier0_donors[(b0_sample, k0_sample)]
    synth_min = float(donor_entry.cluster.ratio) * 0.5
    hf_a7._tier0_donors[(b0_sample, k0_sample)] = donor_entry._replace(whole=False, min_ratio=synth_min)

    clustered_bands_l1 = []
    orig_cluster_fn = _screeners.cluster_tier0_candidates

    def spy_cluster(t_arg, r_arg, n_arg, band_arg, *a, **kw):
        clustered_bands_l1.append(int(band_arg))
        return orig_cluster_fn(t_arg, r_arg, n_arg, band_arg, *a, **kw)

    monkeypatch.setattr(_screeners, "cluster_tier0_candidates", spy_cluster)
    hf_a7.use_profile("L1_donor")
    hf_a7.set_reference((power_a7 * 1.05).astype(np.float32))
    rep_cl, rep_whole, rep_min = hf_a7._reuse_tier0_donor(b0_sample, k0_sample, hf_a7._templates_for_clustering())
    assert rep_cl is not None
    assert rep_whole is False
    assert rep_min == pytest.approx(synth_min, rel=1e-12)
    assert _narrower_bands_floor({b0_sample: rep_min}, set(), b0_sample * 2) == pytest.approx(synth_min, rel=1e-12)
    hf_a7._execution_plan()
    assert all((b_seen, int(hf_a7._profile_class.reference_offset(b_seen))) not in cached_keys for b_seen in clustered_bands_l1)

    # A9: NaN propagation in tier0_retention (both all-NaN and lag-0-only NaN) and finite sorting in tier0_pair_scores.
    bvecs_nan = np.full((1, 16), np.nan, dtype=np.complex64)
    wc_nan = np.ones((2, 16), dtype=np.complex64)
    ex_nan = np.ones((3, 16), dtype=np.complex64)
    got_nan = np.zeros(2, dtype=np.float64)
    _core.tier0_retention(bvecs_nan, wc_nan, ex_nan, np.array([0, 2], np.int32), np.array([0, 1], np.int32), 1, 1, got_nan)
    assert np.all(np.isnan(got_nan))
    bvecs_ok = np.ones((1, 16), dtype=np.complex64)
    ex_lag0 = np.ones((3, 16), dtype=np.complex64)
    ex_lag0[0] = np.nan
    got_nan2 = np.zeros(2, dtype=np.float64)
    _core.tier0_retention(bvecs_ok, wc_nan, ex_lag0, np.array([0, 2], np.int32), np.array([0, 1], np.int32), 1, 1, got_nan2)
    assert np.all(np.isnan(got_nan2))
    ur_nan = np.ones((4, 32), dtype=np.float32)
    ur_nan[0, 3] = np.nan
    ui_nan = np.zeros((4, 32), dtype=np.float32)
    sr_nan = np.ones((2, 32), dtype=np.float32)
    si_nan = np.zeros((2, 32), dtype=np.float32)
    r2_nan = np.empty((4, 4), dtype=np.float32)
    bs_nan = np.empty((4, 4), dtype=np.int32)
    _core.tier0_pair_scores(ur_nan, ui_nan, sr_nan, si_nan, np.ones(4), 0.5, r2_nan, bs_nan)
    assert np.isfinite(r2_nan[1, 2])





