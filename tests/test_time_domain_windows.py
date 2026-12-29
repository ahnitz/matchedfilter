"""Analysis windows on TimeDomainFilterBank.filter_series / correlate_series.

The contract: the output depends only on the union of the windows, taken as a
set of samples; one call equals one single-window call per normalised window;
a block that intersects no window is never computed; correlate_series is exact
zero outside the union.

Fixture rules: analytic series (what pycbc passes), a reference profile that
matches the taps, MF_AUTOTUNE=0 so the hierarchical configuration cannot change
between the calls being compared, and every equivalence test asserts a
non-trivial trigger count, because empty == empty proves nothing.
"""
import numpy as np
import pytest
from conftest import usable_gpu_reason

from matchedfilter import TimeDomainFilterBank
from matchedfilter.time_domain import _normalize_windows


@pytest.fixture(autouse=True)
def _pinned_configuration(monkeypatch):
    monkeypatch.setenv("MF_AUTOTUNE", "0")


S = 24 * 4096
NT, C = 12, 451


def _analytic(seed, scale=2.0, n=S):
    r = np.random.default_rng(seed)
    x = scale * (r.standard_normal(n) + 1j * r.standard_normal(n)) / np.sqrt(2)
    F = np.fft.fft(x)
    F[n // 2:] = 0
    return (np.fft.ifft(F) * np.sqrt(2)).astype(np.complex64)


def _white_taps(rng, counts):
    return [rng.standard_normal(c).astype(np.float32) / np.sqrt(c) for c in counts]


def _flat_profile(n):
    p = np.zeros(n, np.float32)
    p[:n // 2 + 1] = 1.0
    return p / p.sum()


def _bank(engine, device=None, hetero=False, seed=1):
    rng = np.random.default_rng(seed)
    if hetero:
        counts = [251, 1151] * (NT // 2)          # two block sizes, interleaved templates
        return TimeDomainFilterBank(_white_taps(rng, counts), counts, engine=engine,
                                    threshold=5.0, device=device)
    kw = dict(engine=engine, threshold=5.0, device=device, fft_lengths=[4096])
    if engine == "hier":
        kw["reference"] = _flat_profile(4096)
    return TimeDomainFilterBank(_white_taps(rng, [C] * NT), [C] * NT, **kw)


def _sorted(r):
    o = np.lexsort((r.sample_indices, r.template_indices))
    return r.template_indices[o], r.sample_indices[o], r.snr[o]


def _concat(results):
    keys = ("template_indices", "sample_indices", "snr")
    cat = {k: np.concatenate([getattr(r, k) for r in results]) if results else np.empty(0)
           for k in keys}
    o = np.lexsort((cat["sample_indices"], cat["template_indices"]))
    return tuple(cat[k][o] for k in keys)


def _gpu():
    from conftest import usable_gpu
    return usable_gpu()


# --------------------------------------------------------------------- 1. normalisation

@pytest.mark.parametrize("windows, expected", [
    (None, [[0, 100]]),
    (slice(10, 20), [[10, 20]]),
    (slice(None, 20), [[0, 20]]),
    (slice(-30, None), [[70, 100]]),
    (slice(90, 500), [[90, 100]]),
    ([slice(50, 60), slice(10, 20)], [[10, 20], [50, 60]]),
    ([(50, 60), (10, 20)], [[10, 20], [50, 60]]),
    (np.array([[50, 60], [10, 20]], np.int32), [[10, 20], [50, 60]]),
    ([(10, 30), (20, 40)], [[10, 40]]),                 # overlapping
    ([(10, 20), (20, 40)], [[10, 40]]),                 # touching
    ([(10, 10), (30, 20), slice(200, 300)], []),        # empty, reversed, out of range
    ([], []),
    ([(np.int64(3), np.int64(9))], [[3, 9]]),
])
def test_normalize_windows(windows, expected):
    got = _normalize_windows(windows, 100)
    assert got.dtype == np.int64 and got.shape == (len(expected), 2)
    assert got.tolist() == expected


@pytest.mark.parametrize("bad, exc", [
    ([10, 20], ValueError),                              # ambiguous flat pair
    ((10, 20), ValueError),
    (slice(0, 10, 2), ValueError),
    (np.zeros((3,), np.int64), ValueError),
    (np.zeros((2, 3), np.int64), ValueError),
    (np.zeros((2, 2), np.float64), TypeError),
    ([(1.0, 5.0)], TypeError),
    ([(True, 5)], TypeError),
    ([(1, 2, 3)], TypeError),
    (5, TypeError),
])
def test_normalize_windows_rejects(bad, exc):
    with pytest.raises(exc):
        _normalize_windows(bad, 100)


def test_run_intersection_and_array_windows_match_sample_masks():
    """_intersect_runs is the sample-wise AND of two run lists; an integer (K, 2) array of
    windows normalises as the same pairs given one by one."""
    from matchedfilter.time_domain import _intersect_runs, _interval_runs
    rng = np.random.default_rng(0)
    n = 3000
    for _ in range(1000):
        def runs():
            k = rng.integers(0, 12)
            a = rng.integers(0, n, k)
            return _interval_runs(n, a, a + rng.integers(0, 400, k))
        x, y = runs(), runs()
        mx, my = np.zeros(n, bool), np.zeros(n, bool)
        for a, b in x:
            mx[a:b] = True
        for a, b in y:
            my[a:b] = True
        got = np.zeros(n, bool)
        for a, b in _intersect_runs(x, y):
            assert a < b and not got[a:b].any()
            got[a:b] = True
        np.testing.assert_array_equal(got, mx & my)
        w = rng.integers(0, n + 200, (rng.integers(0, 6), 2))
        w[:, 1] = w[:, 0] + rng.integers(-5, 300, len(w))
        np.testing.assert_array_equal(_normalize_windows(w, n),
                                      _normalize_windows([tuple(r) for r in w.tolist()], n))


# ------------------------------------------------------- 2. K=1 layout is today's layout

def _old_narrow(S_, c_bad, N_valid, v_start, v_stop):
    """filter_series' former narrow-window layout, verbatim apart from packaging."""
    STEP = N_valid
    first_b = max(0, int((v_start - c_bad) // STEP))
    last_b = min(max(0, int((S_ - 1) // STEP)), int((v_stop - 1 - c_bad) // STEP))
    out = []
    if last_b < first_b:
        return out
    for b_idx in range(first_b, last_b + 1):
        t = b_idx * STEP
        if t >= S_:
            break
        bvt0 = t + c_bad
        rs = max(v_start, bvt0)
        re = min(v_stop, bvt0 + N_valid)
        if re > rs:
            out.append((t, rs - t, re - t))
    return out


def _old_wide(S_, c_bad, N_valid, v_start, v_stop):
    """filter_series' former vectorised layout, verbatim apart from packaging."""
    STEP = N_valid
    first_block_idx = max(0, int(np.floor((v_start - c_bad) / STEP)))
    loop_start = first_block_idx * STEP
    ts = np.arange(loop_start, S_, STEP, dtype=np.uintp)
    bvt0 = ts + c_bad
    keep = (bvt0 < v_stop) & (bvt0 + N_valid > v_start)
    if keep.any():
        last = np.flatnonzero(bvt0 < v_stop)
        keep &= np.arange(ts.size) <= last[-1]
    ts = ts[keep]
    if not ts.size:
        return []
    rs = np.maximum(v_start, bvt0[keep])
    re = np.minimum(v_stop, bvt0[keep] + N_valid)
    good = re > rs
    return list(zip(ts[good].tolist(), (rs - ts)[good].tolist(), (re - ts)[good].tolist()))


class _Geometry:
    def __init__(self, n, taps):
        self.n, self.c_bad, self.n_valid = n, taps - 1, n - taps + 1


def test_single_window_layout_matches_former_layouts():
    rng = np.random.default_rng(0)
    checked = 0
    for S_ in (4096 * 5, 512 * 2048, 512 * 2048 + 777):
        for n, taps in ((4096, 451), (4096, 1151), (2048, 251)):
            g = _Geometry(n, taps)
            for _ in range(700):
                a = int(rng.integers(0, S_))
                b = int(rng.integers(a + 1, S_ + 1))
                t, ws, we = TimeDomainFilterBank._window_layout(g, np.array([[a, b]], np.int64), S_)
                new = list(zip(t.tolist(), ws.tolist(), we.tolist()))
                ref = _old_wide(S_, g.c_bad, g.n_valid, a, b)
                assert new == ref, (S_, n, taps, a, b)
                assert new == _old_narrow(S_, g.c_bad, g.n_valid, a, b)
                checked += 1
    assert checked == 3 * 3 * 700


def test_window_layout_small_boundaries():
    """Every generated block intersects even at exact step/padding boundaries."""
    from types import SimpleNamespace

    S = 12
    for step in range(1, 6):
        for c_bad in range(0, 15):
            g = SimpleNamespace(n_valid=step, c_bad=c_bad)
            for a in range(S):
                for b in range(a + 1, S + 1):
                    actual = TimeDomainFilterBank._window_layout(
                        g, np.array([[a, b]], np.int64), S)
                    expected = []
                    for start in range(0, S, step):
                        lo, hi = max(a, start + c_bad), min(b, start + c_bad + step)
                        if lo < hi:
                            expected.append((start, lo - start, hi - start))
                    assert list(zip(*(v.tolist() for v in actual))) == expected
                    assert all(v.dtype == np.dtype(np.uintp) for v in actual)


# ------------------------------------------------------------ 3. K-window equivalence

GEOMETRIES = {
    # two windows inside one block, touching windows, a window narrower than a bin,
    # and windows at both series edges
    "two_in_one_block": [(9000, 9400), (9800, 10300)],
    "touching": [(20000, 26000), (26000, 31000), (40000, 47000)],
    "narrow": [(15000, 15050), (30000, 30010), (61000, 70000)],
    "edges": [(0, 3000), (S - 5000, S), (45000, 52000)],
}


def _plan_state(bank):
    """What each group's plan ran with: the chain, Q15 and the forward transform (a
    timed or priced choice can differ between machines and between calls)."""
    out = []
    for g in getattr(bank, "_groups", ()):
        for name in ("plan", "_flat_plan"):
            pl = getattr(g, name, None)
            if pl is not None:
                out.append("%s n=%d chain=%s q15=%s" % (
                    name, g.n, getattr(pl, "_chain", None), getattr(pl, "_q15", None)))
    return "; ".join(out)


def _equivalence(bank, ser, windows, snr_rtol=0.0, **kw):
    """The number of peaks of a call with several windows, which must be those of one call
    a window: the same templates and samples, and the same SNR bit for bit (snr_rtol=0) or
    to a relative tolerance."""
    W = _normalize_windows(windows, ser.size)
    before = _plan_state(bank)
    merged = _sorted(bank.filter_series(ser, windows=windows, **kw))
    mid = _plan_state(bank)
    separate = _concat([bank.filter_series(ser, windows=slice(int(a), int(b)), **kw) for a, b in W])
    if all(np.array_equal(m, s_) for m, s_ in zip(merged[:2], separate[:2])) and (
            np.array_equal(merged[2], separate[2]) if not snr_rtol
            else np.allclose(merged[2], separate[2], rtol=snr_rtol, atol=0.0)):
        return len(merged[0])
    # Report enough to tell a different computation from a different choice: the plans'
    # state around the calls, a repeat of the merged call, and the differing peaks.
    again = _sorted(bank.filter_series(ser, windows=windows, **kw))
    lines = ["windows %s kw %s" % (W.tolist(), kw),
             "plans before merged: " + before, "after merged: " + mid,
             "after separate: " + _plan_state(bank),
             "merged repeat equal to merged: %s, to separate: %s" % (
                 all(np.array_equal(a, b) for a, b in zip(again, merged)),
                 all(np.array_equal(a, b) for a, b in zip(again, separate)))]
    if merged[0].shape != separate[0].shape:
        lines.append("peak counts %d merged, %d separate" % (merged[0].size, separate[0].size))
    else:
        bad = np.flatnonzero((merged[0] != separate[0]) | (merged[1] != separate[1])
                             | (merged[2] != separate[2]))
        for i in bad[:12]:
            w = int(np.searchsorted(W[:, 0], merged[1][i], side="right") - 1)
            lines.append("  t=%d s=%s (window %d, +%s) merged %r separate %r" % (
                merged[0][i], merged[1][i], w, merged[1][i] - W[w, 0], complex(merged[2][i]),
                complex(separate[2][i])))
        lines.append("  %d of %d peaks differ" % (bad.size, merged[0].size))
    raise AssertionError("merged and separate calls differ\n" + "\n".join(lines))


@pytest.mark.parametrize("engine", ["matchedfilter", "hier"])
@pytest.mark.parametrize("binsize", [None, 256])
def test_merged_equals_separate_calls(engine, binsize):
    ser = _analytic(3)
    bank = _bank(engine)
    total = 0
    for windows in GEOMETRIES.values():
        total += _equivalence(bank, ser, windows, binsize=binsize)
    assert total > 30


def test_hier_counts_track_flat():
    ser = _analytic(3)
    w = list(GEOMETRIES["touching"]) + list(GEOMETRIES["edges"])
    nf = len(_bank("matchedfilter").filter_series(ser, windows=w).snr)
    nh = len(_bank("hier").filter_series(ser, windows=w).snr)
    assert nf > 30 and abs(nh - nf) <= max(2, 0.02 * nf)


def test_merged_equals_separate_template_index_and_threshold_fallback():
    ser = _analytic(4)
    w = GEOMETRIES["touching"] + GEOMETRIES["two_in_one_block"]
    bank = _bank("hier")
    n = _equivalence(bank, ser, w, template_index=3)
    n += _equivalence(bank, ser, w, threshold=4.0)          # below the bank's: flat fallback
    assert n > 20


def test_merged_equals_separate_heterogeneous_bank():
    ser = _analytic(5)
    bank = _bank("matchedfilter", hetero=True)
    n = sum(_equivalence(bank, ser, w, binsize=b) for w in GEOMETRIES.values() for b in (None, 256))
    assert n > 30


@pytest.mark.parametrize("engine", ["matchedfilter", "hier"])
def test_merged_equals_separate_on_gpu(engine):
    gpu = _gpu()
    if gpu is None:
        pytest.skip(usable_gpu_reason())
    ser = _analytic(3)
    bank = _bank(engine, device=gpu)
    # The peaks must be the same ones. Their SNRs are held to a few roundings, not bit for
    # bit: on CUDA (Quadro RTX 6000) one peak of 153 came out 1.2e-8 apart, relatively,
    # between the merged call and the separate ones.
    n = sum(_equivalence(bank, ser, w, binsize=256, snr_rtol=1e-6) for w in GEOMETRIES.values())
    assert n > 30


def test_union_not_partition_decides_the_result():
    ser = _analytic(6)
    bank = _bank("matchedfilter")
    a = _sorted(bank.filter_series(ser, windows=[(10000, 20000), (20000, 30000)]))
    b = _sorted(bank.filter_series(ser, windows=slice(10000, 30000)))
    c = _sorted(bank.filter_series(ser, windows=np.array([[15000, 30000], [10000, 16000]])))
    for x, y, z in zip(a, b, c):
        np.testing.assert_array_equal(x, y)
        np.testing.assert_array_equal(x, z)
    assert len(a[0]) > 0


def test_peaks_stay_inside_their_windows():
    ser = _analytic(7)
    bank = _bank("matchedfilter")
    w = GEOMETRIES["two_in_one_block"] + GEOMETRIES["narrow"]
    r = bank.filter_series(ser, windows=w, binsize=256, threshold=0.0)
    W = _normalize_windows(w, S)
    inside = np.zeros(S, bool)
    for a, b in W:
        inside[a:b] = True
    assert r.sample_indices.size > 0 and inside[r.sample_indices].all()


def test_empty_windows_return_empty_results():
    bank = _bank("hier")
    for w in ([], [(5, 5)], slice(S + 10, S + 20)):
        r = bank.filter_series(_analytic(8), windows=w)
        assert r.snr.size == 0


# ------------------------------------------------------------ 4. correlate_series

def _corr_bank(layout, device=None):
    rng = np.random.default_rng(9)
    counts = {"contiguous": [251] * 6 + [1151] * 6, "interleaved": [251, 1151] * 6}[layout]
    # The window geometries here are sized against 2048/4096 blocks, so pin those sizes rather
    # than let the bank price its own layout (test_time_domain covers that).
    return TimeDomainFilterBank(_white_taps(rng, counts), counts, engine="corr", device=device,
                                fft_lengths=[2048, 4096])


def _corr_check(bank, ser, windows, ref_bank=None, tol=0.0, **kw):
    W = _normalize_windows(windows, ser.size)
    got = bank.correlate_series(ser, windows=windows, **kw)
    ref_bank = ref_bank or bank
    got = got.reshape(-1, ser.size)
    inside = np.zeros(ser.size, bool)
    for a, b in W:
        inside[a:b] = True
        single = ref_bank.correlate_series(ser, windows=slice(int(a), int(b)), **kw).reshape(-1, ser.size)
        diff = np.max(np.abs(got[:, a:b] - single[:, a:b])) if b > a else 0.0
        assert diff <= tol * max(1.0, float(np.abs(single).max()))
    assert not np.any(got[:, ~inside])
    return got


@pytest.mark.parametrize("layout", ["contiguous", "interleaved"])
def test_correlate_union_values_and_exact_zeros(layout):
    ser = _analytic(10)
    bank = _corr_bank(layout)
    for w in GEOMETRIES.values():
        got = _corr_check(bank, ser, w, tol=2e-6)
        assert np.count_nonzero(got) > 0
    _corr_check(bank, ser, GEOMETRIES["touching"], tol=2e-6, template_index=4)
    sc = np.linspace(0.5, 2.0, bank.n_templates).astype(np.float32)
    _corr_check(bank, ser, GEOMETRIES["edges"], tol=2e-6, scales=sc)


def test_correlate_overwrites_garbage_out():
    ser = _analytic(11)
    bank = _corr_bank("interleaved")
    out = np.full((bank.n_templates, S), 7 + 7j, np.complex64)
    ref = bank.correlate_series(ser, windows=GEOMETRIES["narrow"])
    got = bank.correlate_series(ser, windows=GEOMETRIES["narrow"], out=out)
    assert got is out
    np.testing.assert_array_equal(out, ref)
    out1 = np.full(S, 3 + 0j, np.complex64)
    bank.correlate_series(ser, windows=GEOMETRIES["narrow"], template_index=2, out=out1)
    np.testing.assert_array_equal(out1, ref[2])


@pytest.mark.parametrize("layout", ["contiguous", "interleaved"])
def test_correlate_selected_templates_are_the_full_banks_rows(layout):
    """templates=[...]: row j is template templates[j] of the full-bank call, bit for bit, in
    any order, for runs inside a group and across groups, writing every sample of out."""
    ser = _analytic(12)
    bank = _corr_bank(layout)
    for w in (None, GEOMETRIES["narrow"], GEOMETRIES["edges"]):
        full = bank.correlate_series(ser, windows=w)
        for sel in ([0, 1, 2, 3], [3, 7, 8, 11], [11, 0, 5], [6]):
            out = np.full((len(sel), S), 7 + 7j, np.complex64)
            got = bank.correlate_series(ser, windows=w, templates=sel, out=out)
            assert got is out
            np.testing.assert_array_equal(got, full[sel])
        assert np.count_nonzero(full) > 0
    sc = np.linspace(0.5, 2.0, bank.n_templates).astype(np.float32)
    np.testing.assert_array_equal(bank.correlate_series(ser, templates=[2, 9], scales=sc),
                                  bank.correlate_series(ser, scales=sc)[[2, 9]])
    with pytest.raises(ValueError):
        bank.correlate_series(ser, templates=[1, 1])
    with pytest.raises(IndexError):
        bank.correlate_series(ser, templates=[bank.n_templates])


@pytest.mark.parametrize("layout", ["contiguous", "interleaved"])
def test_correlate_out_support_equals_a_fresh_call(layout):
    """out reused with out_support = the windows of the call that filled it gives exactly a
    fresh call's output: zero outside the new windows, block overhangs included."""
    ser = _analytic(14)
    bank = _corr_bank(layout)
    seq = [None, GEOMETRIES["narrow"], GEOMETRIES["edges"], [], GEOMETRIES["touching"],
           GEOMETRIES["narrow"]]
    for kw in (dict(), dict(templates=[1, 2, 3, 9]), dict(template_index=5)):
        out = None
        prev = None
        for w in seq:
            fresh = bank.correlate_series(ser, windows=w, **kw)
            if out is None:
                out = np.zeros_like(fresh)
                prev = []
            got = bank.correlate_series(ser, windows=w, out=out, out_support=prev, **kw)
            np.testing.assert_array_equal(got, fresh)
            prev = [(0, S)] if w is None else w
    with pytest.raises(ValueError):
        bank.correlate_series(ser, out_support=[(0, 10)])


def test_correlate_selected_real_series_on_cpu():
    """A real series stays real (half-size transforms) for a selection too."""
    r = np.random.default_rng(13)
    ser = r.standard_normal(S).astype(np.float32)
    bank = _corr_bank("contiguous")
    full = bank.correlate_series(ser, windows=GEOMETRIES["narrow"])
    np.testing.assert_array_equal(
        bank.correlate_series(ser, windows=GEOMETRIES["narrow"], templates=[4, 5, 9]), full[[4, 5, 9]])


@pytest.mark.parametrize("layout", ["contiguous", "interleaved"])
def test_correlate_a_real_series_on_gpu_as_its_complex_widening(layout):
    """A GPU bank given a real series -- contiguous, one lane of a host complex array, or one
    lane of a row of device memory at an offset (its blocks' reads shift, its output does
    not) -- correlates exactly what it does for the series widened to complex: the forward
    reads the same samples with zero imaginary parts."""
    gpu = _gpu()
    if gpu is None:
        pytest.skip(usable_gpu_reason())
    r = np.random.default_rng(14)
    a = r.standard_normal(S).astype(np.float32)
    b = r.standard_normal(S).astype(np.float32)
    bank = _corr_bank(layout, device=gpu)
    rows = bank.empty_shared((3, S))
    rows[1] = (b + 1j * a).astype(np.complex64)
    rows[2] = (a + 1j * b).astype(np.complex64)
    host = (a + 1j * b).astype(np.complex64)
    w = GEOMETRIES["narrow"]
    for ref, lanes in ((a, (a, host.real, rows[1].imag, rows[2].real)),
                       (b, (b, host.imag, rows[1].real, rows[2].imag))):
        want = bank.correlate_series(ref.astype(np.complex64), windows=w)
        for x in lanes:
            np.testing.assert_array_equal(bank.correlate_series(x, windows=w), want)
            np.testing.assert_array_equal(
                bank.correlate_series(x, windows=w, templates=[4, 5, 9]), want[[4, 5, 9]])


@pytest.mark.parametrize("layout", ["contiguous", "interleaved"])
def test_correlate_on_gpu_including_stale_workspace(layout):
    gpu = _gpu()
    if gpu is None:
        pytest.skip(usable_gpu_reason())
    ser = _analytic(12)
    cpu = _corr_bank(layout)
    gbank = _corr_bank(layout, device=gpu)
    for w in (GEOMETRIES["touching"], GEOMETRIES["narrow"], GEOMETRIES["edges"]):
        _corr_check(gbank, ser, w, ref_bank=cpu, tol=1e-5)    # second and third calls reuse the workspace


# ---------------------------------------------------------- 5. skipping is enforced

def _expected_filter_blocks(g, W):
    starts = set()
    for a, b in W:
        t, _, _ = TimeDomainFilterBank._window_layout(g, np.array([[a, b]], np.int64), S)
        starts.update(t.tolist())
    return starts


@pytest.mark.parametrize("engine", ["matchedfilter", "hier"])
def test_filter_series_computes_only_intersecting_blocks(engine, monkeypatch):
    bank = _bank(engine)
    g = bank._groups[0]
    seen = []
    plan_cls = type(g.plan)
    orig = plan_cls.run_series

    def spy(self, series, starts, *a, **k):
        seen.extend(np.asarray(starts).tolist())
        return orig(self, series, starts, *a, **k)

    monkeypatch.setattr(plan_cls, "run_series", spy)
    w = GEOMETRIES["narrow"]
    bank.filter_series(_analytic(13), windows=w)
    W = _normalize_windows(w, S)
    expected = _expected_filter_blocks(g, W)
    assert set(seen) == expected
    all_blocks = set(range(0, S, g.n_valid))
    assert len(expected) < len(all_blocks) // 2
    seen.clear()
    bank.filter_series(_analytic(13), windows=[])
    assert seen == []


@pytest.mark.parametrize("layout", ["contiguous", "interleaved"])
def test_correlate_series_computes_only_intersecting_blocks(layout, monkeypatch):
    bank = _corr_bank(layout)
    calls = []
    orig = TimeDomainFilterBank._windows_layout

    # the blocks each group's correlation steps compute (_steps._compile_steps)
    def spy(self, g, S_, W_, support):
        layout = orig(self, g, S_, W_, support)
        if layout[0].size:
            calls.append((id(g), np.asarray(layout[0]).tolist()))  # per group: several may share a size
        return layout

    monkeypatch.setattr(TimeDomainFilterBank, "_windows_layout", spy)
    w = GEOMETRIES["narrow"]
    W = _normalize_windows(w, S)
    bank.correlate_series(_analytic(14), windows=w)
    for g in bank._groups:
        cp = g.get_correlation_plan()
        lo, hi = cp.valid
        got = sorted(b for c in calls if c[0] == id(g) for b in c[1])
        # no more blocks than each window alone needs, every one of them meeting a window, and
        # every window sample a block can produce in one of them
        assert 0 < len(got) <= sum(-(-(b - a) // (hi - lo)) for a, b in W)
        covered = np.zeros(S + hi, bool)
        for s in got:
            assert any(s + lo < b and s + hi > a for a, b in W)
            assert not covered[s + lo:s + hi].any()
            covered[s + lo:s + hi] = True
        assert all(covered[max(a, lo):b].all() for a, b in W)
    calls.clear()
    assert not np.any(bank.correlate_series(_analytic(14), windows=[]))
    assert calls == []


# ---------------------------------------------------------------------- 6. cache

def test_layout_cache_reused_for_identical_windows(monkeypatch):
    bank = _bank("matchedfilter")
    count = {"n": 0}
    orig = TimeDomainFilterBank._window_layout

    def spy(g, W, S_, **kw):
        count["n"] += 1
        return orig(g, W, S_, **kw)

    monkeypatch.setattr(TimeDomainFilterBank, "_window_layout", staticmethod(spy))
    ser = _analytic(15)
    w = GEOMETRIES["touching"]
    bank.filter_series(ser, windows=w)
    first = count["n"]
    bank.filter_series(ser, windows=list(w))                 # same windows, new object
    assert count["n"] == first
    bank.filter_series(ser, windows=GEOMETRIES["edges"])
    assert count["n"] > first


def test_a_short_window_of_a_bank_takes_the_fewest_blocks():
    """A bank's call over one short window lays its blocks from the window where the series' own
    grid would take one more: the peaks are those of a whole search, up to rounding."""
    from matchedfilter._windows import _window_layout
    rng = np.random.default_rng(41)
    n, S = 1024, 1 << 15
    t = np.arange(400) / 2048.0
    taps = np.exp(2j * np.pi * (60 * t + np.outer(900 + 40 * np.arange(20), t * t))) * np.hanning(400)
    taps = (taps / np.linalg.norm(taps, axis=1)[:, None]).astype(np.complex64)
    x = (rng.standard_normal(S) + 1j * rng.standard_normal(S)).astype(np.complex64)
    x[9000:9400] += 9 * taps[7]
    bank = TimeDomainFilterBank(taps, engine="flat", fft_lengths=(n,), threshold=4.0, binsize=256)
    g, = bank._groups
    grid = len(_window_layout(g, np.array([[8192, 12288]]), S)[0])
    unbinned, _, _ = bank._group_blocks(g, np.array([[8192, 12288]]), S, "key")
    assert len(unbinned) == grid and (unbinned % g.n_valid == 0).all()
    starts, lo, hi = bank._group_blocks(g, np.array([[8192, 12288]]), S, "key", binned=True)
    assert len(starts) == -(-4096 // g.n_valid) <= grid
    assert starts[0] + lo[0] == 8192 and starts[-1] + hi[-1] == 12288
    got = bank.filter_series(x, windows=[(8192, 12288)])
    want = TimeDomainFilterBank(taps, engine="flat", fft_lengths=(4 * n,), threshold=4.0,
                                binsize=256).filter_series(x, windows=[(8192, 12288)])
    a, b = (np.lexsort((r.sample_indices, r.template_indices)) for r in (got, want))
    assert len(a) > 0
    np.testing.assert_array_equal(got.template_indices[a], want.template_indices[b])
    np.testing.assert_array_equal(got.sample_indices[a], want.sample_indices[b])
    np.testing.assert_allclose(got.snr[a], want.snr[b], atol=2e-4)


def test_bins_are_those_of_the_blocks_filtered():
    """A single-template call lays its blocks on the series' grid and the bank's from the window:
    after one, the other over the same windows still bins its peaks from its own blocks."""
    rng = np.random.default_rng(43)
    taps, x = rng.standard_normal((6, 300)).astype(np.float32), None
    taps /= np.linalg.norm(taps, axis=1)[:, None]
    x = (rng.standard_normal(S) + 1j * rng.standard_normal(S)).astype(np.complex64)
    kw = dict(windows=[(5000, 13000), (14001, 20000)], binsize=192, threshold=2.0)

    def bank():
        return TimeDomainFilterBank(taps, engine="flat", fft_lengths=(1024,), threshold=2.0)
    want_all, want_one = bank().filter_series(x, **kw), bank().filter_series(x, template_index=2, **kw)
    used = bank()
    for _ in range(2):
        for want, one in ((want_one, dict(template_index=2)), (want_all, {})):
            used._defer = -1                 # each group's own calls, as a batch's (not a step table)
            got = used.filter_series(x, **kw, **one)
            used._defer = 0
            got = got.result() if hasattr(got, "result") else got
            np.testing.assert_array_equal(got.template_indices, want.template_indices)
            np.testing.assert_array_equal(got.sample_indices, want.sample_indices)
            np.testing.assert_allclose(got.snr, want.snr, atol=2e-5)
