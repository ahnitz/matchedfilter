"""The Q15 coarse screen (src/q15-inl.h): it may only reject pairs the float tier rejects."""
import numpy as np
import pytest

from matchedfilter import _core
import matchedfilter as mf
from matchedfilter import _calibration, _choice, _costmodel
from matchedfilter.benchmark import _inspiral_power


def _screen_case(n, nd, nt, rng, snr=0.0):
    d = (rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))).astype(np.complex64)
    t = (rng.standard_normal((nt, n)) + 1j * rng.standard_normal((nt, n))).astype(np.complex64)
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    if snr:
        lag = rng.integers(0, n, nd)
        d += (snr * t[0] * np.exp(-2j * np.pi * np.outer(lag, np.arange(n)) / n)).astype(np.complex64)
    m = _core.MF(n, nd, nt)
    m.set_data_batch(0, d.view(np.float32).tobytes())
    m.set_template_batch(0, t.view(np.float32).tobytes())
    return m


@pytest.mark.parametrize("n", [64, 128, 256, 512, 1024])
def test_screen_never_rejects_a_float_pass(n):
    rng = np.random.default_rng(n)
    nd, nt = 8, 70                         # a partial last lane group
    m = _screen_case(n, nd, nt, rng, snr=6.0)
    if m.q15_lanes() == 0:
        pytest.skip("no Q15 screen on this back end")
    rows = nd * nt
    idx = np.zeros(rows, np.int64); val = np.zeros(rows, np.complex64)
    mag = np.zeros(rows, np.float32); cnt = np.zeros(rows, np.int32)
    ws, we = n // 8, n
    m.run(0, nd, 0, nt, we - ws, 0.0, ws, we, idx, val, mag, cnt)
    for q in (0.5, 0.9, 0.99):
        thr = float(np.quantile(mag, q))
        ps = np.zeros(rows, np.uint8); st = np.zeros(rows, np.float32)
        npass = m.q15_screen(0, nd, 0, nt, thr, ws, we, ps, st)
        assert npass == int(ps.sum())
        assert np.all(ps[mag >= thr] == 1)
        assert ps.sum() < rows                 # it does reject
        np.testing.assert_allclose(st, mag, rtol=0.02, atol=0.05)


@pytest.mark.parametrize("n", [64, 128, 256, 512, 1024])
def test_screen_is_exact_at_the_top_of_its_range(n):
    """Data equal to a conjugated template, delayed: every product has the same phase, so the
    output peak is the whole L1 budget (q15.h) and the transform's intermediates reach the top
    of the int16 range. The statistic still tracks the float maximum -- an add that wrapped
    would be off by 2^16 LSB there -- and the screen passes every pair at its own maximum."""
    rng = np.random.default_rng(100 + n)
    nd, nt = 4, 40
    t = (rng.standard_normal((nt, n)) + 1j * rng.standard_normal((nt, n))).astype(np.complex64)
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    k = np.arange(n)
    d = np.stack([1e3 * t[3 * j] * np.exp(-2j * np.pi * k * (n // 2 + 5 * j) / n)
                  for j in range(nd)]).astype(np.complex64)
    m = _core.MF(n, nd, nt)
    if m.q15_lanes() == 0:
        pytest.skip("no Q15 screen on this back end")
    m.set_data_batch(0, d.view(np.float32).tobytes())
    m.set_template_batch(0, t.view(np.float32).tobytes())
    rows = nd * nt
    idx = np.zeros(rows, np.int64); val = np.zeros(rows, np.complex64)
    mag = np.zeros(rows, np.float32); cnt = np.zeros(rows, np.int32)
    m.run(0, nd, 0, nt, n, 0.0, 0, n, idx, val, mag, cnt)
    ps = np.zeros(rows, np.uint8); st = np.zeros(rows, np.float32)
    m.q15_screen(0, nd, 0, nt, 0.0, 0, n, ps, st)
    aligned = [j * nt + 3 * j for j in range(nd)]
    assert np.all(mag[aligned] > 0.99 * mag.max())      # the aligned pairs are the loudest
    np.testing.assert_allclose(st, mag, rtol=0.02, atol=0.05 * mag.max() / n)
    for r in aligned:
        one = np.zeros(rows, np.uint8)
        m.q15_screen(0, nd, 0, nt, float(mag[r]), 0, n, one, np.empty(0, np.float32))
        assert one[r] == 1


def test_screen_subrange_rows():
    rng = np.random.default_rng(5)
    m = _screen_case(256, 4, 50, rng)
    if m.q15_lanes() == 0:
        pytest.skip("no Q15 screen on this back end")
    full = np.zeros(4 * 50, np.uint8); fs = np.zeros(4 * 50, np.float32)
    m.q15_screen(0, 4, 0, 50, 0.0, 0, 256, full, fs)
    part = np.zeros(2 * 21, np.uint8); ps = np.zeros(2 * 21, np.float32)
    m.q15_screen(1, 2, 13, 21, 0.0, 0, 256, part, ps)
    np.testing.assert_array_equal(ps.reshape(2, 21), fs.reshape(4, 50)[1:3, 13:34])


@pytest.mark.parametrize("n", [64, 128, 256, 512, 1024])
def test_screen_window_maximum_matches_individual_samples(n):
    # Pass 2 stores row k2's sample k1 at time k2 + M2*k1. Fusing the
    # maximum must select the same samples across middle, wide, and edge windows.
    nd, nt = 2, 35
    m = _screen_case(n, nd, nt, np.random.default_rng(8751 + n))
    if m.q15_lanes() == 0:
        pytest.skip("no Q15 screen on this back end")
    ps = np.empty(nd * nt, np.uint8)
    samples = np.empty((n, nd * nt), np.float32)
    for k in range(n):
        m.q15_screen(0, nd, 0, nt, 0.0, k, k + 1, ps, samples[k])
    windows = [
        (0, n),
        (n // 4, n),
        (3, n - 2),
        (n // 8, n - n // 8),
        (n // 8 + 1, n - n // 8 - 1),
        (n // 4, n - n // 4),
        (n // 4 + 1, n - n // 4 - 1),
        (n // 16 - 1, n // 8 + 1),
        (n // 2 - 1, n // 2 + 1),
        (n - 1, n),
    ]
    for start, end in windows:
        stat = np.empty(nd * nt, np.float32)
        m.q15_screen(0, nd, 0, nt, 0.0, start, end, ps, stat)
        np.testing.assert_array_equal(stat, samples[start:end].max(axis=0))


@pytest.mark.parametrize("chain", [(256,), (512,), (128, 512)])
def test_hierarchical_results_with_screen_are_flat_peaks(chain, monkeypatch):
    # The screen is the first tier's gate on its own int16 maximum, so with it on the chain
    # may refine a few different pairs than with the FP32 first tier: pairs within its
    # rounding of the threshold go either way (here, on x86, chain (256,) passes two pairs
    # the FP32 tier rejects; one of them holds a peak above 4 that the FP32 tier dismissed).
    # What holds either way is that every reported peak is the flat filter's own.
    # MF_AUTOTUNE=0 keeps the Q15 trial from overriding set_q15; the FP16 first gate on ARM
    # reports a bound instead and is off here.
    monkeypatch.setenv("MF_GATE16", "0")
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, nd, nt = 4096, 8, 40
    power = _inspiral_power(n)
    h = np.sqrt(power).astype(np.complex64)
    rng = np.random.default_rng(2026)
    tm = (h * np.exp(2j * np.pi * rng.random((nt, n)) * 0.05)).astype(np.complex64)
    data = (rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))).astype(np.complex64)
    data[0] += 9.0 * np.conj(tm[3]) / np.linalg.norm(tm[3]) * np.sqrt(n)
    flat = mf.MatchedFilter(n, nd, nt)
    flat.set_templates(np.conj(tm))
    flat.set_data(data)
    ref = flat.run(binsize=n // 4, threshold=4.0)
    found = []
    for q in (False, True):
        hf = mf.HierarchicalFilter(n, nd, nt, chain=chain, snr=5.5, fd=1e-3)
        hf.set_reference(power)
        hf.set_templates(np.conj(tm))
        hf.set_data(data)
        hf._ensure()
        ok = hf._mf.set_q15(q)
        if q and (not ok or not hf._mf.q15_stats()[0]):
            pytest.skip("no Q15 screen for this band")
        assert ok
        res = hf.run(binsize=n // 4, threshold=4.0)
        if q:
            assert hf._mf.q15_stats()[1] > 0          # the screen ran and passed pairs
        got = res["index"] >= 0
        assert got.any()
        np.testing.assert_array_equal(res["index"][got], ref["index"][got])
        np.testing.assert_allclose(res["value"][got], ref["value"][got], rtol=1e-5, atol=1e-5)
        found.append(got)
    # The injection's loudest bin is found either way.
    loud = int(np.argmax(np.abs(ref["value"][0, 3])))
    assert found[0][0, 3, loud] and found[1][0, 3, loud]


@pytest.mark.real_costs      # what a calibration measures for the screen
def test_cost_model_prices_the_screen():
    cm = _calibration.calibrate_costs(2048, 64)
    if not cm.screen:
        pytest.skip("no Q15 screen on this back end")
    for b, ent in cm.screen.items():
        assert ent["dense"] > 0 and ent["recheck"] > 0
        assert all(q == f for f, q in ent["excess"])          # the screen is the tier: same passes
        assert ent.get("sparse") and all(v > 0 for _, v in ent["sparse"])
        # The screen is taken unless it is dearer than the float tier by more than TIE (a close
        # call takes the screen, as pick_stable takes the canonical chain).
        cq = ent["dense"] + cm.screen_reach(b, 0.01) * ent["recheck"]
        c, on = cm.first_tier(b, 0.01)
        assert on == (cq <= cm.dense[b] * (1.0 + _choice.TIE))
        assert c == (cq if on else cm.dense[b])
        assert cm.sparse_for(b, 0.05, False) == cm.sparse(b, 0.05)
        assert cm.sparse_for(b, 0.05, True) == cm._interp(ent["sparse"], 0.05)
        assert cm.unscreened().sparse_for(b, 0.05, True) == cm.sparse(b, 0.05)
    import json
    rt = _costmodel.CostModel.from_dict(json.loads(json.dumps(cm.to_dict())))
    assert rt.signature() == cm.signature()
    legacy = cm.to_dict()
    for ent in legacy["screen"].values():
        ent.pop("sparse", None)
    rt_legacy = _costmodel.CostModel.from_dict(legacy)
    assert rt_legacy.to_dict() == legacy


def test_avx1_exposes_vex_q15_screen():
    if "AVX" not in mf.targets():
        pytest.skip("AVX target not built on this platform")
    prev = mf.backend()
    try:
        mf.set_target("AVX")
        assert mf._core.MF(256, 1, 1).q15_lanes() in (8, 16)
    finally:
        mf.set_target(prev)


def test_q15_nomargin_restores_bound_under_out_of_window_glitch(monkeypatch):
    monkeypatch.setenv("MF_GATE16", "0")
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    n, band, nd, nt = 4096, 256, 4, 24
    if mf._core.MF(band, 1, 1).q15_lanes() == 0:
        pytest.skip("no Q15 screen on this back end")
    # Lag n // 2 (inside window [n//4, 3*n//4)) has correlation peak 8.0, while lag 16
    # (outside window) has impulse 5000.0, crushing qds so qds*qts/2^15 < 2*margin.
    k = np.arange(n, dtype=np.float64)
    D = np.zeros((nd, n), dtype=np.complex64)
    D[0] = (5000.0 * np.exp(-2j * np.pi * k * 16 / n)
            + 8.0 * np.exp(-2j * np.pi * k * (n // 2) / n)).astype(np.complex64)
    H = np.ones((nt, n), dtype=np.complex64) / np.float32(n)
    hf = mf.HierarchicalFilter(n, nd, nt, chain=(band,), snr=5.5, fd=1e-3)
    hf.set_reference(np.ones(n, dtype=np.float32))
    hf.set_templates(H)
    hf.set_data(D)
    hf._ensure()
    if not hf._mf.set_q15(True) or not hf._mf.q15_stats()[0]:
        pytest.skip("no Q15 screen for this band")
    res = hf.run(binsize=n // 2, threshold=7.5, window=(n // 4, 3 * n // 4))
    assert (res["index"][0, :, 0] == n // 2).all()
    np.testing.assert_allclose(np.abs(res["value"][0, :, 0]), 8.0, rtol=1e-3, atol=1e-2)


@pytest.mark.parametrize("n", [64, 128, 256, 512, 1024])
def test_screen_cross_target_agreement(n):
    """Dense and tiled-tail Q15 screens agree across all available Q15 SIMD targets
    (e.g. AVX3, AVX2, SSE4), up to 1-ULP float32 scale reduction differences in q15_sumsq."""
    rng = np.random.default_rng(4200 + n)
    nd, nt = 3, 37
    d = (rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))).astype(np.complex64)
    t = (rng.standard_normal((nt, n)) + 1j * rng.standard_normal((nt, n))).astype(np.complex64)
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    mf.set_target(None)
    results = []
    try:
        for tgt in list(mf.targets()):
            mf.set_target(tgt)
            m = _core.MF(n, nd, nt)
            if m.q15_lanes() == 0:
                continue
            m.set_data_batch(0, d.view(np.float32).tobytes())
            m.set_template_batch(0, t.view(np.float32).tobytes())
            ps = np.zeros(nd * nt, np.uint8)
            st = np.zeros(nd * nt, np.float32)
            m.q15_screen(0, nd, 0, nt, 3.5, n // 8, n - n // 8, ps, st)
            results.append((tgt, ps, st))
    finally:
        mf.set_target(None)
    if len(results) < 2:
        pytest.skip("fewer than two Q15 SIMD targets available")
    _, ref_ps, ref_st = results[0]
    for tgt, ps, st in results[1:]:
        np.testing.assert_array_equal(ps, ref_ps, err_msg=tgt)
        np.testing.assert_allclose(st, ref_st, rtol=1e-4, atol=1e-4, err_msg=tgt)
