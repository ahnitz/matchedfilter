"""The gate model's random draws and the simulations that reuse them.

The simulations' standard normals come from one counter-based stream per simulation kind
(src/gauss.cc); every reference reads it from its start. These tests pin what the reuse
depends on: a draw depends only on its stream and position, whatever the ISA or how a read
is split; the draws are normal out to the tails the block maxima live in; a simulation of
fewer noise blocks is the start of one of more; and the signal simulation's cached stream
gives what generating it afresh gives.
"""
import math
import os
import subprocess
import sys

import numpy as np
import pytest

from matchedfilter import _core
from matchedfilter import gatechain as gc
from matchedfilter import _gatedraws as gd

SEED = (2 << 32) | 29


def _fill(n, offset, seed=SEED):
    out = np.empty(n, np.float32)
    _core.gauss_fill(out, seed, offset)
    return out


def test_a_draw_depends_only_on_its_position():
    """Any read of the stream -- unaligned, inside a 2048-draw block, across blocks, a single
    draw -- returns exactly the same span of one long read."""
    whole = _fill(300_000, 0)
    for off, n in ((0, 1), (1, 1), (3, 2048), (2047, 3), (2048, 2048), (1000, 70_000), (123_457, 99_999)):
        np.testing.assert_array_equal(_fill(n, off), whole[off:off + n], err_msg="offset %d n %d" % (off, n))


def test_streams_are_distinct():
    a, b = _fill(10_000, 0), _fill(10_000, 0, seed=SEED + 1)
    assert abs(float(np.corrcoef(a, b)[0, 1])) < 0.05


def test_the_draws_are_normal_into_the_tails():
    """Moments, lag correlations and the 3-4.5 sigma tail rates of 40M draws against the
    normal's, each within 4 standard errors."""
    x = _fill(40_000_000, 0).astype(np.float64)
    n = x.size
    assert abs(x.mean()) < 4 / math.sqrt(n)
    assert abs(x.var() - 1) < 4 * math.sqrt(2 / n)
    assert abs(((x - x.mean()) ** 4).mean() / x.var() ** 2 - 3) < 4 * math.sqrt(24 / n)
    for lag in (1, 2, 8, 16, 2048):
        assert abs(float(np.corrcoef(x[:-lag], x[lag:])[0, 1])) < 4 / math.sqrt(n), lag
    a = np.abs(x)
    for t in (3.0, 3.5, 4.0, 4.5):
        e = n * math.erfc(t / math.sqrt(2))
        assert abs((a > t).sum() - e) < 4 * math.sqrt(e), (t, (a > t).sum(), e)
    assert a.max() < 5.8                 # u1 >= 2^-24: at most 5.77 sigma


@pytest.mark.parametrize("offset, step, length, rows", [
    (0, 4096, 2048, 7),            # simulate's rows at n = 2048: one block each
    (0, 8192, 4096, 5),            # two blocks a row
    (0, 4096, 1024, 6),            # the start of each row's block
    (0, 4096, 1602, 7),            # n = 2048, kmax = 801 (a captured profile's): ends off a step
    (0, 8192, 3202, 5),            # n = 4096, kmax = 1601: a whole block, then one ending off a step
    (2048 * 3, 1024, 1000, 9),     # rows inside blocks, ends off the 16-draw steps
    (3072, 1024, 402, 9),          # n = 512, kmax = 201: two rows a block, ends off a step
    (17, 4096, 2048, 4),           # odd starts: every block read from inside
    (5, 300, 301, 11),             # rows overlapping in the stream
    (2 ** 40 + 4096, 4096, 2048, 3),
])
def test_rows_of_draws_are_spans_of_the_stream(offset, step, length, rows):
    """gauss_fill_rows (simulate's fill: rows in one call, blocks of different rows generated
    together, each pair of draws times its bin's scale) gives each row's span of one long read,
    times the scale, exactly."""
    span = (rows - 1) * step + length
    whole = _fill(span, offset)
    want = np.stack([whole[r * step:r * step + length] for r in range(rows)])
    got = np.full((rows, length), np.nan, np.float32)
    _core.gauss_fill_rows(got, SEED, offset, step)
    np.testing.assert_array_equal(got, want)
    scale = np.linspace(0.25, 3.0, (length + 1) // 2, dtype=np.float32)
    _core.gauss_fill_rows(got, SEED, offset, step, scale)
    np.testing.assert_array_equal(got, want * np.repeat(scale, 2)[:length])


@pytest.mark.parametrize("offset, step, length, rows", [
    (0, 4096, 256, 16),            # a retention's band at n = 2048: the start of each row's block
    (0, 2048, 128, 16),            # n = 1024
    (0, 8192, 4096, 7),            # two blocks a row
    (17, 4096, 1602, 9),           # read from inside a block, ends off a step
])
def test_rows_not_kept_are_not_drawn(offset, step, length, rows):
    """With keep (a retention's simulation draws only the rows the plain one kept), the
    kept rows hold what the fill without it gives them, whichever rows are kept beside them
    (they are generated in pairs), and the others are left as they were."""
    scale = np.linspace(0.25, 3.0, (length + 1) // 2, dtype=np.float32)
    want = np.empty((rows, length), np.float32)
    _core.gauss_fill_rows(want, SEED, offset, step, scale)
    rng = np.random.default_rng(rows + length)
    masks = [np.ones(rows, np.uint8), np.zeros(rows, np.uint8),
             (np.arange(rows) % 2).astype(np.uint8), (np.arange(rows) % 2 == 0).astype(np.uint8),
             (np.arange(rows) == rows - 1).astype(np.uint8)]          # the last row alone
    masks += [(rng.random(rows) < 0.56).astype(np.uint8) for _ in range(6)]
    for keep in masks:
        got = np.full((rows, length), -7.0, np.float32)
        _core.gauss_fill_rows(got, SEED, offset, step, scale, keep)
        kept = keep.astype(bool)
        np.testing.assert_array_equal(got[kept], want[kept])
        assert np.all(got[~kept] == -7.0)
    with pytest.raises(TypeError):
        _core.gauss_fill_rows(np.empty((rows, length), np.float32), SEED, offset, step, scale,
                              np.ones(rows + 1, np.uint8))


@pytest.mark.skipif(len(_core.targets()) < 2 if hasattr(_core, "targets") else True,
                    reason="one SIMD target in this build")
def test_every_isa_draws_the_same_integers():
    """The generators' integers are identical on every target; the float part (log, sincos)
    differs in the last ulp at most. AVX2 and AVX-512 share FMA arithmetic, while AVX and SSE4
    share non-FMA arithmetic, so each pair gives bit-for-bit identical draws."""
    code = ("import sys, numpy as np; from matchedfilter import _core; "
            "o = np.empty(100000, np.float32); _core.gauss_fill(o, %d, 12345); "
            "w = np.empty((5, 2048), np.float32); _core.gauss_fill_rows(w, %d, 4096, 4096); "
            "np.save(sys.argv[1], np.concatenate([o, w.ravel()]))" % (SEED, SEED))
    got = {}
    for isa in _core.targets():
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), "gauss_%s_%d.npy" % (isa, os.getpid()))
        env = dict(os.environ, MF_ISA=isa)
        r = subprocess.run([sys.executable, "-c", code, path], env=env, capture_output=True, text=True)
        assert r.returncode == 0, (isa, r.stderr[-500:])
        got[isa] = np.load(path)
        os.unlink(path)
    ref = next(iter(got.values()))
    for isa, v in got.items():
        np.testing.assert_allclose(v, ref, rtol=0, atol=1e-6, err_msg=isa)
    if "AVX3" in got and "AVX2" in got:
        np.testing.assert_array_equal(got["AVX3"], got["AVX2"])
    if "AVX" in got and "SSE4" in got:
        np.testing.assert_array_equal(got["AVX"], got["SSE4"])


def _records_one_at_a_time(a, e0, step, L, d0):
    best, pos, val = -1.0, [], []
    for i in range(L):
        x = a[e0 + step * i]
        if x > best:
            best = x
            pos.append(i + d0)
            val.append(np.sqrt(np.float32(x)))
    return np.array(pos, np.int32), np.array(val, np.float32)


def test_the_records_are_those_of_a_scan_one_value_at_a_time():
    """simulate's running-maximum records (src/records.cc: 16 values at a time, every record of
    a block at once) are exactly a scan of one value at a time's, both ways, on white noise,
    on a rising run (every value a record), with ties, zeros and NaNs (never records), at any
    length; and arrays one entry too short report it."""
    rng = np.random.default_rng(3)
    smooth = np.convolve(rng.exponential(size=700), np.ones(40), "same")
    ties = np.round(rng.exponential(size=700) * 4) / 4
    rising = np.cumsum(rng.exponential(size=700))
    nan = rng.exponential(size=700)
    nan[rng.integers(0, 700, 60)] = np.nan
    zeros = np.where(rng.random(700) < 0.5, 0.0, rng.exponential(size=700))
    zeros[:20] = 0.0
    cases = [rng.exponential(size=700), smooth, ties, rising, nan, zeros, np.zeros(700)]
    for c, a in enumerate(cases):
        a = np.ascontiguousarray(a, np.float32)
        for L in (0, 1, 15, 16, 17, 31, 32, 33, 100, 511, 699):
            for e0, step, d0 in ((0, 1, 0), (3, 1, 5), (699, -1, 1), (L - 1, -1, 0)):
                if L == 0 or e0 < 0 or (step > 0 and e0 + L > a.size) or (step < 0 and e0 - L < -1):
                    continue
                pos, val = _records_one_at_a_time(a, e0, step, L, d0)
                gp, gv = np.empty(L + 1, np.int32), np.empty(L + 1, np.float32)
                k = _core.running_records(a, e0, step, L, d0, gp, gv)
                where = "case %d L %d e0 %d dir %d" % (c, L, e0, step)
                assert k == pos.size, where
                np.testing.assert_array_equal(gp[:k], pos, err_msg=where)
                np.testing.assert_array_equal(gv[:k].view(np.uint32), val.view(np.uint32), err_msg=where)
                if k:
                    short = k - 1
                    assert _core.running_records(a, e0, step, L, d0, gp[:short], gv[:short]) == -1, where


def _profile(n):
    p = np.exp(-np.arange(n) / (n / 7.0)) + 1e-4
    p[: n // 100] = 0
    return gd._norm_profile(p, n)


@pytest.fixture
def fresh(monkeypatch):
    from collections import OrderedDict
    for c in ("_NOISE_CACHE", "_NOISE_RECORDS", "_SIGNAL_CACHE", "_SIGNAL_RECORDS"):
        monkeypatch.setattr(gd if hasattr(gd, c) else gc, c, OrderedDict())
    monkeypatch.setattr(gd, "_SIMILAR", {})


@pytest.mark.parametrize("order", [(20000,), (5000, 20000), (20000, 5000), (5000, 7000, 20000)])
def test_fewer_noise_blocks_are_a_prefix_of_more(fresh, order):
    """A noise simulation extended from a smaller one, or read as the prefix of a larger one,
    gives exactly the blocks a single full simulation gives."""
    n = 2048
    p, bands, win = _profile(n), gd.candidate_bands(n), (128, 1920)
    got = {ns: gd.noise_block_maxima(p, n, bands, nsim=ns, window=win).copy() for ns in order}
    for c in (gd._NOISE_CACHE, gd._NOISE_RECORDS):
        c.clear()
    gd._SIMILAR.clear()
    full = gd.noise_block_maxima(p, n, bands, nsim=20000, window=win)
    for ns, v in got.items():
        np.testing.assert_array_equal(v, full[:ns], err_msg=str(ns))


def test_noise_maxima_do_not_depend_on_which_simulation_ran_first(fresh):
    """noise_block_maxima reads the blocks of the one simulation signal_draws also runs: the
    same numbers whether a signal simulation ran first (and recorded its noise) or not."""
    n = 2048
    p, bands, win = _profile(n), gd.candidate_bands(n), (128, 1920)
    alone = gd.noise_block_maxima(p, n, bands, nsim=6000, window=win).copy()
    for c in (gd._NOISE_CACHE, gd._NOISE_RECORDS, gd._SIGNAL_CACHE, gd._SIGNAL_RECORDS):
        c.clear()
    gd._SIMILAR.clear()
    gd.signal_draws(p, n, bands, 6.0, 4000, window=win)
    assert gd._NOISE_RECORDS, "the signal simulation recorded no noise"
    np.testing.assert_array_equal(alone, gd.noise_block_maxima(p, n, bands, nsim=6000, window=win))


def test_every_window_reads_one_noise_simulation(fresh):
    """Windows of one profile share its simulation's running-maximum records: one simulation,
    each window's maxima what a simulation of that window alone gives."""
    n = 2048
    p, bands = _profile(n), gd.candidate_bands(n)
    wins = [(128, 1920), (192, 1856), (64, 1984), None]
    shared = [gd.noise_block_maxima(p, n, bands, window=w).copy() for w in wins]
    assert len(gd._NOISE_RECORDS) == 1
    for w, v in zip(wins, shared):
        for c in (gd._NOISE_CACHE, gd._NOISE_RECORDS):
            c.clear()
        gd._SIMILAR.clear()
        np.testing.assert_array_equal(v, gd.noise_block_maxima(p, n, bands, window=w), err_msg=str(w))


@pytest.mark.parametrize("cut", [None, 801])
def test_the_noise_statistics_are_the_transforms_of_the_stream(fresh, cut):
    """Each band's noise statistic in the simulation (rows of the stream times the profile's
    scale, one block's draws shared by all of a row's transforms) is the b-point transform of
    the row's first b bins, |.|^2's running-maximum records as NumPy finds them in float64:
    also where the profile ends at bin 800 (the captured references' kmax = 801), the rows'
    draws ending inside a 16-draw step and the bins past them empty."""
    n, rows = 2048, 24
    p = _profile(n)
    if cut is not None:
        p = p.copy()
        p[cut:] = 0
        p = gd._norm_profile(p, n)
    bands = gd.usable_bands(p, n)
    recs = gd._noise_records(p, n, bands, rows, 13)
    scale = (np.sqrt(p) / np.sqrt(2)).astype(np.float32)
    kfill = min(int(np.flatnonzero(p)[-1]) + 1, bands[-1])
    for r in range(rows):
        d = _fill(2 * kfill, 2 * r * n, seed=(gd._DOMAIN_SIGNAL << 32) | 13) * np.repeat(scale[:kfill], 2)
        x = d[0::2].astype(np.float64) + 1j * d[1::2]
        for b, (pos, val, off) in zip(bands, recs):
            # bins past kfill empty: x zero-padded to the band's b
            a = np.abs(np.fft.ifft(x[:b], b) * b * (gd._SIG / np.sqrt(p[:b].sum()))) ** 2
            want = np.flatnonzero(a > np.maximum.accumulate(np.concatenate(([-1.0], a[:-1]))))
            got = slice(off[r], off[r + 1])
            np.testing.assert_array_equal(pos[got], want, err_msg="row %d band %d" % (r, b))
            np.testing.assert_allclose(val[got], np.sqrt(a[want]), rtol=2e-5, err_msg="row %d band %d" % (r, b))


def _counting_calls(monkeypatch):
    """(rows asked, rows done) of every _core.simulate call from now on."""
    calls = []
    orig = _core.simulate

    def simulate(*a):
        r = orig(*a)
        calls.append((a[3], r[2]))
        return r
    monkeypatch.setattr(_core, "simulate", simulate)
    return calls


def test_a_simulation_out_of_room_continues_where_it_stopped(fresh, monkeypatch):
    """A simulation whose records outgrow their arrays stops at the row that did not fit and
    continues from there (_simulate): with the first call's room a hundredth of the usual and
    every later call's at the mean records a row so far, calls run out again and again, and the
    records are exactly those of a simulation with room."""
    n = 2048
    p = _profile(n)
    bands = gd.usable_bands(p, n)
    Fb = [p[:b].sum() for b in bands]
    calls = _counting_calls(monkeypatch)
    sim = gd._signal_records(p, n, bands, Fb, 6.0, 3000, 13)
    t, u, sig = sim["t"], sim["u"], sim["recs"]
    noise = gd._NOISE_RECORDS[gd._key(p, n, bands, 13)][1]
    roomy, calls[:] = list(calls), []
    for c in (gd._NOISE_RECORDS, gd._SIGNAL_RECORDS):
        c.clear()
    gd._SIMILAR.clear()
    monkeypatch.setattr(gd, "_ROOM", 0.02)
    monkeypatch.setattr(gd, "_PILOT", 500)
    monkeypatch.setattr(gd, "_ROOM_Z", 0.0)
    sim2 = gd._signal_records(p, n, bands, Fb, 6.0, 3000, 13)
    t2, u2, sig2 = sim2["t"], sim2["u"], sim2["recs"]
    noise2 = gd._NOISE_RECORDS[gd._key(p, n, bands, 13)][1]
    assert all(got == todo for todo, got in roomy), roomy
    assert sum(got < todo for todo, got in calls) >= 2, calls     # it did run out, and continued
    np.testing.assert_array_equal(t, t2)
    np.testing.assert_array_equal(u, u2)
    for a, b in zip(sig + noise, sig2 + noise2):
        for x, y in zip(a, b):
            np.testing.assert_array_equal(x, y)


def test_a_simulation_has_room_for_the_records_its_rows_have(fresh, monkeypatch):
    """The simulation's room comes from the records a row its first rows had (_simulate), not
    from a fixed allowance: for a steep inspiral profile, whose widest band's noise has more
    records a row (~1.1 (ln L + 3)) than such an allowance gave, no call runs out, and each
    band's arrays are within a quarter of the records they hold."""
    n = 2048
    k = np.arange(1, n // 2, dtype=np.float64)
    p = np.zeros(n)
    p[1:n // 2] = k ** (-7 / 3) / ((0.015 * n / k) ** 4 + 1)
    p = gd._norm_profile(p, n)
    bands = gd.usable_bands(p, n)
    calls = _counting_calls(monkeypatch)
    recs = gd._noise_records(p, n, bands, 20000, 13)
    assert len(calls) >= 2 and all(got == todo for todo, got in calls), calls
    for b, (pos, val, off) in zip(bands, recs):
        assert off[-1] == pos.size == val.size and off.size == 20001, b
        cap = pos.base.size if pos.base is not None else pos.size
        assert cap <= 1.25 * pos.size + 64 * len(calls), (b, cap, pos.size)
    # the premise: room for ln L + 3 records a row would not have held the widest band's
    rate = recs[-1][0].size / 20000
    assert rate > math.log(bands[-1]) + 3, rate


def test_signal_draws_depend_only_on_their_seed(fresh):
    """The signal simulation is a function of the profile, window and seed: drawn afresh (no
    cache) it gives the same numbers, a second seed others, and a window moved by whole steps
    of the coarsest band is the same search."""
    n = 2048
    p = _profile(n)
    bands = gd.usable_bands(p, n)
    C, F = gd.signal_draws(p, n, bands, 6.0, 4000, window=(128, 1920))
    gd._SIGNAL_CACHE.clear(); gd._SIMILAR.clear()
    C2, F2 = gd.signal_draws(p, n, bands, 6.0, 4000, window=(128, 1920))
    np.testing.assert_array_equal(C, C2)
    np.testing.assert_array_equal(F, F2)
    step = n // bands[0]
    gd._SIGNAL_CACHE.clear(); gd._SIMILAR.clear()
    C3, _ = gd.signal_draws(p, n, bands, 6.0, 4000, window=(128 + step, 1920 + step))
    np.testing.assert_array_equal(C, C3)
    C4, _ = gd.signal_draws(p, n, bands, 6.0, 4000, seed=14, window=(128, 1920))
    assert not np.array_equal(C, C4)


def test_the_c_plan_search_matches_the_python_one(fresh, monkeypatch):
    """_chain_candidates' C search returns the Python recursion's candidates, in order, with
    and without draws the direct refine's window misses (at several half-widths)."""
    n, fd = 2048, 0.01
    p = _profile(n)
    bands = gd.usable_bands(p, n)
    tried = 0
    for win in ((128, 1920), None):
        sig, lags = gd.signal_draws(p, n, bands, 6.0, gd.model_draws(fd)[0], window=win, lags_too=True)
        noise = gd.noise_block_maxima(p, n, bands, window=win)
        for chain in gd.enumerate_chains(n, 3, bands=bands):
            cols = [bands.index(b) for b in chain]
            S, _ = gc._halves(gc.kept_draws(sig, bands, chain, 6.0))
            dist, _ = gc._halves(gc._distances(sig, lags, bands, chain, 6.0, n))
            K = int(round(fd * (S.shape[0] + 1))) - 1
            dead = (np.empty(0, np.int64),) + tuple(np.flatnonzero(dist > h) for h in (1, 2, 4, 8))
            # windows missing a few detections, within the budget (a chain ending at band 64
            # localises too poorly for any of these)
            tried += any(0 < d.size <= K for d in dead[1:])
            for prune in (False, True):
                monkeypatch.setattr(gc, "_C_SEARCH", True)
                c = gc._chain_candidates(S, noise, cols, K, prune, dead)
                monkeypatch.setattr(gc, "_C_SEARCH", False)
                py = gc._chain_candidates(S, noise, cols, K, prune, dead)
                assert c == py and (c or prune), (chain, prune, win)
    assert tried >= 20, tried


def test_signal_draws_hold_exactly_the_detections_asked_for(fresh):
    """signal_draws' rows end at its ndet-th detection (a draw whose fine window maximum
    reaches snr), and a simulation extended in steps for a larger request draws what one run
    at once draws: a smaller request is the larger one's prefix, in any order of requests."""
    n, win = 2048, (192, 1856)
    p = _profile(n)
    bands = gd.usable_bands(p, n)
    small = gd.signal_draws(p, n, bands, 6.0, 3001, window=win, lags_too=True)
    big = gd.signal_draws(p, n, bands, 6.0, 20000, window=win, lags_too=True)
    for (C, F), at in (small, big):
        det = F[:, 0] >= 6.0
        assert det[-1] and C.shape[0] == F.shape[0] == at[0].shape[0] == at[1].shape[0]
    assert int((small[0][1][:, 0] >= 6.0).sum()) == 3001
    assert int((big[0][1][:, 0] >= 6.0).sum()) == 20000
    for c in (gd._SIGNAL_CACHE, gd._SIGNAL_RECORDS, gd._NOISE_RECORDS):
        c.clear()
    gd._SIMILAR.clear()
    once = gd.signal_draws(p, n, bands, 6.0, 20000, window=win, lags_too=True)
    m = small[0][0].shape[0]
    for a, b in zip(big[0] + big[1], once[0] + once[1]):
        np.testing.assert_array_equal(a, b)
    for a, b in zip(small[0] + small[1], once[0] + once[1]):
        np.testing.assert_array_equal(a, b[:m])


def test_signal_draws_place_their_maxima_as_the_engine_does(fresh):
    """lags_too's positions are block lags: every fine maximum lies in the searched window and
    every coarse one on its band's grid within the engine's coarse search (hmf.c: one coarse
    sample past each end); over the whole block both wrap into [0, n)."""
    n = 2048
    p = _profile(n)
    bands = gd.usable_bands(p, n)
    for win in ((192, 1856), None):
        (C, F), (fat, cat) = gd.signal_draws(p, n, bands, 6.0, 4000, window=win, lags_too=True)
        w0, w1 = win or (0, n)
        assert fat.min() >= w0 and fat.max() < w1, (win, fat.min(), fat.max())
        for i, b in enumerate(bands):
            R = n // b
            assert np.all(cat[:, i] % R == 0), b
            lo = max(w0 // R - 1, 0) * R if w0 > 0 else 0
            hi = min(-(-w1 // R) + 1, b) * R
            assert cat[:, i].min() >= lo and cat[:, i].max() < hi, (win, b)


def test_block_size_ranking_models_with_every_draw(fresh, monkeypatch):
    """price_block_sizes models each size with the plans' own draw counts: the noise blocks are
    the signal simulation's first, so ranking on fewer would save nothing."""
    from matchedfilter import _calibration as cal
    monkeypatch.setattr(gc, "_PRICE_CACHE", type(gc._PRICE_CACHE)())
    monkeypatch.setattr(gc, "_CHOICE_CACHE", type(gc._CHOICE_CACHE)())
    seen = []
    orig = gd._noise_records
    monkeypatch.setattr(gd, "_noise_records", lambda p, n, b, nsim, seed: seen.append(nsim) or orig(p, n, b, nsim, seed))
    fine = np.exp(-np.arange(4097) / 600.0); fine[:30] = 0
    cal.price_block_sizes(fine, 0.25, 2048.0, 300, 150, 64, 6.0, 0.01, [2048, 4096])
    assert seen and set(seen) == {gd.model_draws(0.01)[1]}, seen


@pytest.mark.parametrize("nrows", [1, 7, 8, 15, 16, 17, 33])
@pytest.mark.parametrize("n, cut", [(256, 113), (256, 200), (4096, 1901)])
def test_simulate_batch_boundaries_and_spectrum_modes(fresh, nrows, n, cut):
    """M_simulate produces identical records across batch boundaries (SIM_ROWS = 16, lane widths
    4/8/16), both with half-spectrum splitting (kmax <= n / 2) and full-spectrum transforms
    (kmax > n / 2), covering pairbatch (64, 128) and balanced (256..4096) sizes."""
    p = _profile(n).copy()
    p[cut:] = 0.0
    p = gd._norm_profile(p, n)
    bands = gd.candidate_bands(n)
    Fb = [float(p[:b].sum()) for b in bands]
    sim = dict(p=p, Fb=Fb, rows=0, t=np.empty(0, np.int64), u=np.empty(0), recs=None, tab=None)
    gd._extend_signal(sim, n, bands, 6.0, 1, 19)
    tab = sim["tab"]
    t, _ = gd._arrivals(19, n // bands[0], 0, nrows)
    fi = (np.arange(nrows) % gd._NF).astype(np.int32)
    srec, nrec = gd._simulate(p, n, bands, nrows, 0, 19, (tab, t, fi), True, keep_at=5.5)

    # Verify against NumPy float64 backward transforms row by row.
    scale = (np.sqrt(p) / np.sqrt(2)).astype(np.float32)
    kmax = int(np.flatnonzero(p)[-1]) + 1
    stream = (gd._DOMAIN_SIGNAL << 32) | 19
    for r in range(nrows):
        d = _fill(2 * kmax, 2 * r * n, seed=stream) * np.repeat(scale[:kmax], 2)
        x = d[0::2].astype(np.float64) + 1j * d[1::2]
        # Noise records per band
        for bi, (b, (pos, val, off)) in enumerate(zip(bands, nrec)):
            yb = np.fft.ifft(x[:b], b) * b * (gd._SIG / math.sqrt(Fb[bi]))
            ab = np.abs(yb) ** 2
            wp, wv = _records_one_at_a_time(ab.astype(np.float32), 0, 1, b, 0)
            sl = slice(off[r], off[r + 1])
            np.testing.assert_array_equal(pos[sl], wp)
            np.testing.assert_allclose(val[sl], wv, rtol=1e-5, atol=1e-5)
        # Signal records for fine (s = 0) and coarse bands (s = 1..nb)
        yf = np.fft.ifft(x, n) * n * gd._SIG
        tr = int(t[r])
        df = tab[int(fi[r]), 0].astype(np.complex128)
        af = np.empty(n, np.float64)
        af[:n - tr] = np.abs(yf[tr:] + df[:n - tr]) ** 2
        af[n - tr:] = np.abs(yf[:tr] + df[n - tr:]) ** 2
        kept = af.max() >= 5.5 ** 2
        sp0, sv0, so0 = srec[0]
        if not kept:
            for q in range(2 * (1 + len(bands))):
                assert srec[q][2][r] == srec[q][2][r + 1]
            continue
        wp, wv = _records_one_at_a_time(af.astype(np.float32), 0, 1, n, 0)
        sl = slice(so0[r], so0[r + 1])
        np.testing.assert_allclose(sv0[sl][-1], wv[-1], rtol=1e-5, atol=1e-5)


@pytest.mark.skipif(len(_core.targets()) < 2 if hasattr(_core, "targets") else True,
                    reason="one SIMD target in this build")
def test_simulate_numerical_equivalence_across_isas():
    """M_simulate agrees within float32 roundoff across all compiled SIMD targets (AVX3, AVX2,
    AVX, SSE4) across both pairbatch (64, 128) and balanced (256..4096) transforms."""
    code = (
        "import sys, numpy as np\n"
        "from matchedfilter import _gatedraws as gd\n"
        "out = {}\n"
        "for n in (2048, 4096):\n"
        "    p = np.exp(-np.arange(n) / (n / 7.0)) + 1e-4\n"
        "    p[:n // 100] = 0; p[int(0.46 * n):] = 0\n"
        "    p = gd._norm_profile(p, n)\n"
        "    bands = gd.usable_bands(p, n)\n"
        "    C, F = gd.signal_draws(p, n, bands, 6.0, 250, seed=31, window=(128, n - 128))\n"
        "    N = gd.noise_block_maxima(p, n, bands, nsim=250, seed=31, window=(128, n - 128))\n"
        "    out['C_%d' % n] = C; out['F_%d' % n] = F; out['N_%d' % n] = N\n"
        "np.savez(sys.argv[1], **out)\n"
    )
    got = {}
    for isa in _core.targets():
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), "sim_%s_%d.npz" % (isa, os.getpid()))
        env = dict(os.environ, MF_ISA=isa)
        r = subprocess.run([sys.executable, "-c", code, path], env=env, capture_output=True, text=True)
        assert r.returncode == 0, (isa, r.stderr[-500:])
        with np.load(path) as z:
            got[isa] = {k: z[k].copy() for k in z.files}
        os.unlink(path)
    ref_isa, ref = next(iter(got.items()))
    for isa, vals in got.items():
        for k in ref:
            assert vals[k].shape == ref[k].shape, (isa, ref_isa, k)
            np.testing.assert_allclose(vals[k], ref[k], rtol=1e-5, atol=1e-5, err_msg=f"{isa} vs {ref_isa} {k}")


def test_lazy_plan_does_not_pin_noise_arrays(monkeypatch):
    """_LazyPlan FIFO bounding and release_draws() unpin cached noise_block_maxima arrays."""
    from collections import deque
    import gc as py_gc
    import weakref
    from matchedfilter import _signal_law as sl
    from spectral_profiles import make_spectral_profile

    n = 2048
    k = np.arange(n, dtype=np.float64)
    base = make_spectral_profile("aligo_o4_inspiral", n).astype(np.float64)
    monkeypatch.setattr(gc, "_CHOICE_CACHE", type(gc._CHOICE_CACHE)())
    monkeypatch.setattr(gc, "_PENDING_PLANS", deque())
    monkeypatch.setattr(gd, "_NOISE_CACHE", type(gd._NOISE_CACHE)())
    monkeypatch.setattr(gd, "_SIGNAL_CACHE", type(gd._SIGNAL_CACHE)())
    monkeypatch.setattr(gd, "_SIGNAL_RECORDS", type(gd._SIGNAL_RECORDS)())
    monkeypatch.setattr(gd, "_NOISE_RECORDS", type(gd._NOISE_RECORDS)())
    monkeypatch.setattr(gd, "_SINGLE_NOISE_RECORDS", type(gd._SINGLE_NOISE_RECORDS)())
    monkeypatch.setattr(gd, "_SIMILAR", {})
    monkeypatch.setattr(gd, "_SIMILAR_COUNT", {})
    monkeypatch.setattr(sl, "_DRAWS", type(sl._DRAWS)())

    noise_refs = []
    orig_noise = gd.noise_block_maxima

    def spy_noise(*args, **kwargs):
        arr = orig_noise(*args, **kwargs)
        noise_refs.append(weakref.ref(arr))
        return arr

    monkeypatch.setattr(gd, "noise_block_maxima", spy_noise)

    for i in range(gc._PENDING_CHOICE_MAX + 6):
        # Distinct tilt beyond similarity tolerance forces fresh choose_chain entries.
        tilt = 1.0 + 0.8 * (i / 25.0) * (k / n) ** 2 + 0.35 * np.sin(0.5 * (i + 1) * k / n)
        prof = (base * tilt).astype(np.float32)
        best, ranked = gc.choose_chain(prof, n, 6.0, 1e-3, max_tiers=2, window=(192, n - 192))
        assert best is not None and ranked

    # Clear recent noise caches so only _PENDING_PLANS could still pin recent arrays; old ones are already dead.
    gd._NOISE_CACHE.clear()
    for key in [key for key in gd._SIMILAR if key[0] == "noise"]:
        del gd._SIMILAR[key]
    py_gc.collect()
    alive_mid = sum(1 for r in noise_refs if r() is not None)
    assert alive_mid <= gc._PENDING_CHOICE_MAX + 1

    gd.release_draws()
    py_gc.collect()
    alive_after = sum(1 for r in noise_refs if r() is not None)
    assert alive_after == 0

    # Materialized plans already stored in _CHOICE_CACHE retain exact thresholds and reach.
    for entry in gc._CHOICE_CACHE.values():
        if isinstance(entry, tuple) and len(entry) == 2 and entry[0] is not None:
            for p in entry[1]:
                assert len(p["thresholds"]) == len(p["chain"])
                assert len(p["reach"]) == len(p["chain"]) + 1


def test_single_band_noise_records_cache_isolation(monkeypatch):
    """Single-band retention noise records stay isolated in _SINGLE_NOISE_RECORDS and share _extend_signal."""
    from collections import OrderedDict

    monkeypatch.setattr(gd, "_NOISE_RECORDS", OrderedDict())
    monkeypatch.setattr(gd, "_SINGLE_NOISE_RECORDS", OrderedDict())
    monkeypatch.setattr(gd, "_SIGNAL_RECORDS", OrderedDict())
    monkeypatch.setattr(gd, "_SIGNAL_CACHE", OrderedDict())
    monkeypatch.setattr(gd, "_NOISE_CACHE", OrderedDict())
    monkeypatch.setattr(gd, "_SIMILAR", {})
    monkeypatch.setattr(gd, "_SIMILAR_COUNT", {})

    n = 1024
    f = np.arange(n, dtype=np.float64)
    power = np.where((f >= 16) & (f < n // 2), 1.0, 0.0).astype(np.float64)
    power /= power.sum()
    bands = [64, 128, 256, 512]
    base = gd._noise_records(power, n, bands, 2048, gd._SEED)
    base_key = gd._key(power, n, bands, gd._SEED)
    assert base_key in gd._NOISE_RECORDS

    # Probe more distinct single-band alphas than _RECORDS_MAX (= 8).
    alphas = np.linspace(0.85, 0.99, 12)
    for a in alphas:
        single = gd._noise_records(power, n, [128], 2048, gd._SEED, alphas=(float(a),))
        assert len(single) == 1
    assert base_key in gd._NOISE_RECORDS
    assert gd._NOISE_RECORDS[base_key][1] is base
    assert len(gd._SINGLE_NOISE_RECORDS) == 12

    # Single-band _signal_records with alpha < 1.0 must share _SINGLE_NOISE_RECORDS with _noise_records.
    sb_fb = np.array([power[:128].sum()], dtype=np.float64)
    gd._signal_records(power, n, [128], sb_fb, 6.0, 64, gd._SEED, alphas=(0.91,))
    assert len(gd._NOISE_RECORDS) == 1  # untouched
    assert gd._key(power, n, [128], gd._SEED, (0,), (0.91,)) in gd._SINGLE_NOISE_RECORDS

    gd.release_draws()
    assert len(gd._SINGLE_NOISE_RECORDS) == 0
    assert len(gd._NOISE_RECORDS) == 0
