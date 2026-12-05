"""A configured hierarchical plan frees the per-template copies of the gate tiers its shared
screeners run, and makes them again, the same values, for any call that reads them.

Where Tier-0 (and Tier-1) screeners run a tier, the tier's own template rows, and Tier 1's
Q15 rows, are read only by calls the screeners do not cover: a call on part of the templates,
a direct refine on that tier, or after the screeners are cleared (a plan writing a dump reads
them on every call and frees none). Before 2026-12-04 a
plan held them for its life: 1.6 KB of each fine filter's 14 KB per profile in a leaf bank of
the 171,828-template search (n = 1024, chain 64, 128, 256).
"""
import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import _core

N, NT, ND, CHAIN = 1024, 12, 8, (64, 128, 256)
BINSIZE = 256
I32 = lambda x: np.asarray(x, dtype=np.int32)
# Four Tier-0 screeners and eight nested Tier-1 ones over the twelve templates
OFF0, OFF1 = I32([0, 3, 6, 9, 12]), I32([0, 2, 3, 5, 6, 8, 9, 11, 12])
MEMBERS = I32([4, 0, 9, 1, 7, 2, 11, 3, 5, 10, 6, 8])


def _inputs(seed=7):
    rng = np.random.default_rng(seed)
    noise = lambda *shape: rng.standard_normal(shape) + 1j * rng.standard_normal(shape)
    templates = (noise(NT, N) / np.sqrt(2.0 * N)).astype(np.complex64)
    data = (noise(ND, N) * np.sqrt(N / 2.0)).astype(np.complex64)
    s0 = (noise(4, CHAIN[0]) / np.sqrt(2.0 * CHAIN[0])).astype(np.complex64)
    s1 = (noise(8, CHAIN[1]) / np.sqrt(2.0 * CHAIN[1])).astype(np.complex64)
    return templates, data, s0, s1


def _plan(tier1=True, q15=False, dif=False, shared=False):
    """A plan of the chain with its data, templates and screeners set and one call made, and
    its inputs. dif: templates of n/2 bins (the half-spectrum layout, k = n/2); shared: the
    plan reads its full-resolution templates from another plan of the same templates
    (HMF(..., share)), which it keeps as h_owner."""
    templates, data, s0, s1 = _inputs()
    k = N // 2 if dif else N
    templates = np.ascontiguousarray(templates[:, :k])
    owner = None
    if shared:
        owner = _core.HMF(N, ND, NT, list(CHAIN), 8, k)
        owner.set_reference(np.ones(N, dtype=np.float32))
        owner.set_template_batch(0, templates)
        h = _core.HMF(N, ND, NT, list(CHAIN), 8, k, owner)
    else:
        h = _core.HMF(N, ND, NT, list(CHAIN), 8, k)
    h.set_reference(np.ones(N, dtype=np.float32))
    h.set_template_batch(0, templates)
    if q15 and not h.set_q15(True):
        pytest.skip("no Q15 screen for this chain on this target")
    h.set_thresholds([2.0, 2.5, 3.0])
    assert h.set_tier0_clusters(s0, OFF0, MEMBERS, 0)
    if tier1:
        assert h.set_tier1_clusters(s1, OFF1, MEMBERS, 0)
    h.set_data_batch(0, data)
    _run(h)
    return (h, owner) if shared else h, templates, data, s0, s1


def _run(h, t0=0, nt=NT):
    """Every data row against templates [t0, t0 + nt): peak index, value and count per row."""
    size = ND * nt * (N // BINSIZE)
    index, value = np.zeros(size, np.int64), np.zeros(size, np.complex64)
    counts = np.zeros(ND * nt, np.int32)
    total = h.run(0, ND, t0, nt, BINSIZE, 3.0, 0, N, index, value, np.zeros(size, np.float32),
                  counts)
    return index, value, counts, total


def _assert_same(got, want):
    for g, w in zip(got, want):
        np.testing.assert_array_equal(g, w)


def test_a_plan_frees_the_copies_of_the_tiers_its_screeners_run():
    h, _, _, _, _ = _plan()
    before = h.nbytes
    h.release_unused()
    assert h.released() == ("tier0", "tier1")
    # tier 0's and tier 1's template rows (float, split) and tier 1's Q15 rows at the least
    least = NT * (CHAIN[0] * 8 + CHAIN[1] * 8 + (2 * CHAIN[1] + 32) * 2)
    assert before - h.nbytes >= least, (before, h.nbytes)
    _run(h)                                           # a whole-bank call reads none of them
    assert h.released() == ("tier0", "tier1")


def test_a_tier_no_screener_runs_keeps_its_copies():
    h, _, _, _, _ = _plan(tier1=False)
    h.release_unused()
    assert h.released() == ("tier0",)                 # tier 1 runs on its own copies
    h.clear_tier0_clusters()
    _run(h)                                           # tier 0 runs on its own: made again
    h.release_unused()
    assert h.released() == ()


@pytest.mark.parametrize("q15", [False, True])
def test_a_call_on_part_of_the_templates_gets_the_same_peaks_after_the_release(q15):
    kept, _, _, _, _ = _plan(q15=q15)
    freed, _, _, _, _ = _plan(q15=q15)
    freed.release_unused()
    _assert_same(_run(freed), _run(kept))
    for t0, nt in ((3, 7), (0, 5)):
        _assert_same(_run(freed, t0, nt), _run(kept, t0, nt))
    assert freed.released() == ()                     # made again for the part call
    _assert_same(_run(freed), _run(kept))


def _run_series(h, t0=0, nt=NT, seed=8):
    """A series of ND blocks against templates [t0, t0 + nt) (run_series_sparse): the peaks'
    flat positions, bins and values."""
    rng = np.random.default_rng(seed)
    step = 768
    series = ((rng.standard_normal(ND * step + N) + 1j * rng.standard_normal(ND * step + N))
              * np.sqrt(N / 2.0)).astype(np.complex64)
    starts = (np.arange(ND) * step).astype(np.uintp)
    low, high = np.full(ND, 128, np.uintp), np.full(ND, N - 128, np.uintp)
    flat, index, value, _ = h.run_series_sparse(series, starts, low, high, t0, nt, BINSIZE, 3.0,
                                                None)
    return (np.frombuffer(flat, np.int64).copy(), np.frombuffer(index, np.int64).copy(),
            np.frombuffer(value, np.complex64).copy())


@pytest.mark.parametrize("q15", [False, True])
def test_a_series_call_on_part_of_the_templates_gets_the_same_peaks_after_the_release(q15):
    kept, _, _, _, _ = _plan(q15=q15)
    freed, _, _, _, _ = _plan(q15=q15)
    freed.release_unused()
    _assert_same(_run_series(freed), _run_series(kept))
    assert freed.released() == ("tier0", "tier1")
    for t0, nt in ((3, 7), (0, 5), (0, 2)):
        _assert_same(_run_series(freed, t0, nt), _run_series(kept, t0, nt))
    assert freed.released() == ()
    _assert_same(_run_series(freed, seed=9), _run_series(kept, seed=9))


@pytest.mark.parametrize("layout", ["half spectra (k = n/2)", "templates shared with a plan"])
def test_a_plan_makes_its_copies_again_from_where_it_holds_its_templates(layout):
    """A plan of half-spectrum templates makes its tier rows again from those; a plan that
    shares its templates, from the plan it shares them with. Both give the peaks of a plan
    that never freed them, bit for bit, on part of the templates and after."""
    options = dict(dif=True) if layout.startswith("half") else dict(shared=True)
    kept, _, data, _, _ = _plan(**options)
    freed, _, _, _, _ = _plan(**options)
    if "shared" in options:
        (kept, _kept_owner), (freed, _freed_owner) = kept, freed
    freed.release_unused()
    assert freed.released() == ("tier0", "tier1")
    for t0, nt in ((3, 7), (0, NT)):
        _assert_same(_run(freed, t0, nt), _run(kept, t0, nt))
        _assert_same(_run_series(freed, t0, nt), _run_series(kept, t0, nt))
        for h in (kept, freed):
            h.set_data_batch(0, data)            # a series call leaves no data for run()
    assert freed.released() == ()


def test_a_direct_refine_turned_on_after_the_release_gets_the_same_peaks():
    """On a one-tier chain whose screeners run tier 0, the tier's copies are freed while the
    direct refine is off; turned on, the refine elects lags on them, so the plan makes them
    again, and its peaks are those of a plan that never freed them."""
    rng = np.random.default_rng(12)
    taps = (rng.standard_normal((NT, 48)) + 1j * rng.standard_normal((NT, 48)))
    spectra = np.fft.fft(taps, n=N, axis=1)
    norm = np.linalg.norm(spectra, axis=1, keepdims=True)
    templates = (spectra / norm).astype(np.complex64)
    taps = (taps / norm).astype(np.complex64)
    _, _, s0, _ = _inputs()

    def plan():
        h = _core.HMF(N, ND, NT, [CHAIN[0]], 8, N)
        h.set_reference(np.ones(N, dtype=np.float32))
        h.set_template_batch(0, templates)
        h.set_thresholds([1.6])
        h.set_taps(taps, taps.shape[1], np.full(NT, taps.shape[1], np.int64), True)
        assert h.set_tier0_clusters(s0, OFF0, MEMBERS, 0)
        _run_series(h)
        return h
    kept, freed = plan(), plan()
    freed.release_unused()
    assert freed.released() == ("tier0",)
    for h in (kept, freed):
        assert h.set_direct(True, 2)
        h.set_direct_prices(1e-9, 1e9)          # every survivor priced for the direct refine
    _assert_same(_run_series(freed), _run_series(kept))
    assert freed.released() == ()
    assert freed.direct_stats()["pairs"] > 0     # the direct refine ran
    _assert_same(_run_series(freed, seed=9), _run_series(kept, seed=9))


def test_cleared_screeners_after_the_release_give_the_unclustered_peaks():
    kept, _, _, _, _ = _plan()
    freed, _, _, _, _ = _plan()
    freed.release_unused()
    for h in (kept, freed):
        h.clear_tier0_clusters()
    _assert_same(_run(freed), _run(kept))


def test_a_new_reference_and_templates_after_the_release_give_the_same_peaks():
    kept, templates, _, s0, s1 = _plan()
    freed, _, _, _, _ = _plan()
    freed.release_unused()
    power = np.linspace(2.0, 0.5, N).astype(np.float32)
    for h in (kept, freed):
        h.set_reference(power)                        # stale templates, screeners dropped
        h.set_template_batch(0, templates[::-1].copy())
        assert h.set_tier0_clusters(s0, OFF0, MEMBERS, 0)
        assert h.set_tier1_clusters(s1, OFF1, MEMBERS, 0)
    freed.release_unused()
    assert freed.released() == ("tier0", "tier1")
    _assert_same(_run(freed), _run(kept))
    _assert_same(_run(freed, 0, 5), _run(kept, 0, 5))


def test_a_direct_refine_on_the_last_tier_keeps_its_copies():
    """On a one-tier chain with the direct refine on, the refine elects lags on tier 0's own
    copies every call: they are not freed."""
    templates, _, s0, _ = _inputs()
    h = _core.HMF(N, ND, NT, [CHAIN[0]], 8, N)
    h.set_reference(np.ones(N, dtype=np.float32))
    h.set_template_batch(0, templates)
    h.set_thresholds([2.0])
    assert h.set_tier0_clusters(s0, OFF0, MEMBERS, 0)
    taps = np.fft.ifft(templates, axis=1)[:, :64].astype(np.complex64)
    h.set_taps(taps, 64, np.full(NT, 64, np.int64), True)
    assert h.set_direct(True, 2)
    h.release_unused()
    assert h.released() == ()


def _family_bank(seed=11, nt=32, nd=4):
    """Templates in families of four that differ by a small phase drift: a filter's model
    gives them Tier-0 and Tier-1 screeners on the chain 64, 128, 256."""
    rng = np.random.default_rng(seed)
    k = np.arange(N)
    power = np.where((k > 8) & (k < 400), np.maximum(k, 1.0) ** (-7.0 / 3.0), 0.0)
    rows = []
    for _ in range(nt // 4):
        base = np.sqrt(power) * np.exp(1j * rng.uniform(0.0, 2.0 * np.pi, N))
        rows += [base * np.exp(0.05j * m * np.sin(2.0 * np.pi * k / 128)) for m in range(4)]
    templates = np.array(rows, np.complex64)
    templates /= np.linalg.norm(templates, axis=1, keepdims=True)
    # unit-variance noise spectra, and template 5 at lag 300 in row 1 with an SNR of 9.5
    data = ((rng.standard_normal((nd, N)) + 1j * rng.standard_normal((nd, N))) / np.sqrt(2.0))
    data[1] += 9.5 * templates[5] * np.exp(-2j * np.pi * 300 * k / N)
    return power, templates, data.astype(np.complex64)


@pytest.fixture
def family_filters(monkeypatch):
    """Two filters of one family bank and chain, the second never releasing anything."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_CHAIN_FORCE", ",".join(map(str, CHAIN)))
    power, templates, data = _family_bank()

    def make():
        hf = mf.HierarchicalFilter(N, ndata=len(data), ntemplates=len(templates), snr=6.0,
                                   fd=1e-3, device="cpu")
        hf.set_reference(power)
        hf.set_templates(templates)
        hf.set_data(data)
        return hf
    freed = make()
    kept = make()
    monkeypatch.setattr(kept, "_release_unused", lambda plan: None)
    return freed, kept


def test_a_filter_frees_them_once_its_plan_is_configured(family_filters):
    freed, _ = family_filters
    plan = freed._execution_plan()
    assert plan.tier0_cluster_count() > 0 and plan.tier1_cluster_count() > 0
    assert plan.released() == ("tier0", "tier1")
    assert freed._tier0_cand_cache == {}


def test_a_filter_gives_the_same_peaks_after_the_release(family_filters):
    freed, kept = family_filters
    for args in (dict(), dict(templates=(5, 20))):
        got = freed.run(binsize=256, threshold=5.0, **args)
        want = kept.run(binsize=256, threshold=5.0, **args)
        np.testing.assert_array_equal(got["index"], want["index"])
        np.testing.assert_array_equal(got["value"], want["value"])


def test_a_filter_switched_to_another_chain_gives_the_same_peaks(family_filters):
    freed, kept = family_filters
    for hf in (freed, kept):
        hf.run(binsize=256, threshold=5.0)
        hf._switch_chain((64, 256))
    got = freed.run(binsize=256, threshold=5.0)
    want = kept.run(binsize=256, threshold=5.0)
    np.testing.assert_array_equal(got["index"], want["index"])
    np.testing.assert_array_equal(got["value"], want["value"])
    # the new plan runs the same screeners
    counts = [(hf._mf.tier0_cluster_count(), hf._mf.tier1_cluster_count()) for hf in (freed, kept)]
    assert counts[0] == counts[1] and counts[0][0] > 0, counts
