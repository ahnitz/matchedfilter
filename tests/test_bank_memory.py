"""What a bank holds: its templates once, in the forms its runs read. The working memory -- the
transforms, the data rows, the scratch -- is the running thread's, shared by every plan, so
sharing it may change no result; and a bank that holds no spectra (hold="screeners") finds
what one that does finds."""
import threading

import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import _core
from matchedfilter._taps import tap_rows, tap_spectra
from matchedfilter.search import BlockInput, HierarchicalSearch, Inner, Leaf, Root

N = 1024
RATE = 2048.0


def _chirps(rng, count, length=200, cplx=True):
    """Unit-norm band-limited taps of slightly different sweeps and lengths, and their counts."""
    counts = rng.integers(length // 2, length + 1, count)
    taps = np.zeros((count, length), np.complex64)
    for i, c in enumerate(counts):
        t = np.arange(c) / RATE
        phase = 2 * np.pi * (60 * t + (900 + 40 * i) * t * t)
        row = np.exp(1j * phase) * np.hanning(c)
        taps[i, :c] = row / np.linalg.norm(row)
    return (taps if cplx else taps.real.astype(np.float32) * np.float32(2 ** 0.5)), counts


def _reference(taps, counts, n=N):
    return (abs(tap_spectra(_core.Taps(taps, counts), n)) ** 2).mean(axis=0).astype(np.float32)


def _series(rng, taps, counts, size=20000, amp=9.0):
    """Unit complex noise with three of the templates in it."""
    x = (rng.standard_normal(size) + 1j * rng.standard_normal(size)).astype(np.complex64)
    for k, t in enumerate((0, len(counts) // 2, len(counts) - 1)):
        at = 3000 + 5000 * k
        x[at:at + counts[t]] += amp * taps[t, :counts[t]]
    return x


def _bank(taps, counts, **kw):
    opts = dict(threshold=5.0, false_dismissal=1e-3, binsize=2048, fft_lengths=(N,))
    opts.update(kw)
    bank = mf.TimeDomainFilterBank(taps, counts, **opts)
    bank.set_reference(_reference(taps, counts), delta_f=RATE / N)
    return bank


def _peaks(result):
    order = np.lexsort((result.sample_indices, result.template_indices))
    return (np.asarray(result.template_indices)[order], np.asarray(result.sample_indices)[order],
            np.asarray(result.snr)[order])


def _assert_same_peaks(got, want, tol=None):
    """The same peaks; to the bit, or with tol to rounding: values within tol, but for the few a
    survivor's coarse lag, elected in 16 bits, was too close to call for (they are found, near)."""
    assert len(want[0]) > 0
    np.testing.assert_array_equal(got[0], want[0])
    if tol is None:
        np.testing.assert_array_equal(got[1], want[1])
        np.testing.assert_array_equal(got[2], want[2])
        return
    same = got[1] == want[1]
    assert (~same).sum() <= 1 + 0.03 * len(same) and np.all(abs(got[1] - want[1]) < 16)
    np.testing.assert_allclose(got[2][same], want[2][same], atol=tol)
    np.testing.assert_allclose(abs(got[2][~same]), abs(want[2][~same]), rtol=0.1)


@pytest.fixture(autouse=True)
def _model_settings(monkeypatch):
    monkeypatch.setenv("MF_AUTOTUNE", "0")


# ---- the taps -------------------------------------------------------------------------

@pytest.mark.parametrize("cplx", [False, True])
def test_taps_read_back_as_given_and_their_spectra_are_their_transforms(cplx):
    taps, counts = _chirps(np.random.default_rng(1), 5, cplx=cplx)
    counts[2] = 0
    taps[np.arange(taps.shape[1])[None] >= counts[:, None]] = 0
    held = _core.Taps(taps, counts)
    assert len(held) == 5 and held.complex == cplx
    np.testing.assert_array_equal(tap_rows(held, taps.shape[1]), taps)
    rows = np.array([4, 0, 4])
    np.testing.assert_array_equal(tap_rows(held, 60, rows), taps[rows, :60])
    want = np.zeros((5, N), np.complex128)
    for i, c in enumerate(counts):
        want[i, :c] = taps[i, :c]
        want[i] = np.fft.fft(np.roll(want[i], -(c // 2)))
    np.testing.assert_allclose(tap_spectra(held, N), want, atol=2e-6)
    np.testing.assert_array_equal(tap_spectra(held, N, rows), tap_spectra(held, N)[rows])


def test_a_bank_holds_its_taps_once():
    taps, counts = _chirps(np.random.default_rng(2), 40)
    bank = _bank(taps, counts)
    bank.filter_series(_series(np.random.default_rng(3), taps, counts))
    group, = bank._groups
    assert group.plan._taps[0] is group.taps
    assert not any(isinstance(v, np.ndarray) and v.shape[:1] == (40,) and v.ndim == 2
                   for v in vars(group).values())


# ---- the working memory ---------------------------------------------------------------

def test_a_plan_holds_no_data_rows_or_transforms():
    """The bytes of a hierarchical plan follow its templates, not the blocks it filters
    together, and are below what one block row for each of those would add."""
    small, large = (_core.HMF(N, 1, 32, [64, 256], group).nbytes for group in (1, 64))
    assert large - small < 64 * 256
    assert large < 1.6 * 32 * 8 * (N + 64 + 256)


def _filter(seed, nt=24):
    rng = np.random.default_rng(seed)
    taps, counts = _chirps(rng, nt)
    spectra = tap_spectra(_core.Taps(taps, counts), N)
    hf = mf.HierarchicalFilter(N, ndata=3, ntemplates=nt, snr=5.0, fd=1e-3, chain=(64, 256))
    hf.set_reference(_reference(taps, counts))
    hf.set_templates(spectra)
    data = np.stack([np.fft.fft(_series(rng, taps, counts, size=16384)[s:s + N]) / N
                     for s in (2900, 7900, 12900)]).astype(np.complex64)
    return hf, data


def test_data_set_on_a_plan_survives_another_plan_of_its_shape_running():
    """Two plans of one shape run on the same rows. Data set once on each are what each finds
    its peaks in, however the runs alternate."""
    (a, da), (b, db) = _filter(4), _filter(5)
    want = []
    for hf, data in ((a, da), (b, db)):
        hf.set_data(data)
        want.append(hf.run(threshold=5.0).copy())
    assert (want[0]["index"] >= 0).any() and (want[1]["index"] >= 0).any()
    a.set_data(da)
    b.set_data(db)
    for hf, w in ((a, want[0]), (b, want[1]), (a, want[0]), (a, want[0]), (b, want[1])):
        np.testing.assert_array_equal(hf.run(threshold=5.0), w)


def test_threads_run_on_their_own_working_memory():
    rng = np.random.default_rng(6)
    jobs = []
    for _ in range(4):
        taps, counts = _chirps(rng, 24)
        jobs.append((_bank(taps, counts), _series(rng, taps, counts)))
    want = [_peaks(bank.filter_series(x)) for bank, x in jobs]
    got, start = [[] for _ in jobs], threading.Barrier(len(jobs))

    def work(i):
        start.wait()
        for _ in range(10):
            got[i].append(_peaks(jobs[i][0].filter_series(jobs[i][1])))
    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for runs, w in zip(got, want):
        assert len(runs) == 10
        for r in runs:
            _assert_same_peaks(r, w)


# ---- hold ---------------------------------------------------------------

@pytest.mark.parametrize("cplx", [False, True])
@pytest.mark.parametrize("bands", [(128, 256), (128, 256, 512), (256,)])
@pytest.mark.parametrize("binsize,direct", [(2048, "1"), (256, "1"), (64, "1"), (2048, "0")],
                         ids=["one-bin", "elects-again", "many-bins", "transforms"])
def test_a_bank_without_spectra_finds_the_same_peaks(monkeypatch, cplx, bands, binsize, direct):
    """However its survivors are refined: from the taps, with the coarse lag elected again for
    each output bin, or by the whole-block transform (more bins than the direct refine takes,
    or that refine switched off). (A bank without spectra shares no second-tier screeners,
    which decide some pairs at the gate differently, so neither does here.)"""
    monkeypatch.setattr(mf.HierarchicalFilter, "_tier1_usable", lambda self, chain: False)
    monkeypatch.setenv("MF_DIRECT_REFINE", direct)
    rng = np.random.default_rng(7)
    taps, counts = _chirps(rng, 48, cplx=cplx)
    x = _series(rng, taps, counts)
    want, got = (_peaks(_bank(taps, counts, coarse_band_hz=bands, binsize=binsize,
                              analytic=not cplx, hold=h).filter_series(x))
                 for h in ("spectra", "screeners"))
    _assert_same_peaks(got, want, tol=2e-5)


def test_a_bank_without_spectra_answers_every_kind_of_call(monkeypatch):
    """A second profile, a part of the templates (whose gates have no shared screeners), one
    template at a time, and a filter's spectrum: each reads something the bank does not hold."""
    monkeypatch.setattr(mf.HierarchicalFilter, "_tier1_usable", lambda self, chain: False)
    rng = np.random.default_rng(8)
    taps, counts = _chirps(rng, 48)
    x = _series(rng, taps, counts)
    banks = [_bank(taps, counts, hold=h) for h in ("spectra", "screeners")]
    other = _reference(taps, counts) * np.linspace(1.0, 0.5, N, dtype=np.float32)
    for bank in banks:
        bank.set_reference(other, delta_f=RATE / N, profile="other")
    for call in (dict(profile="other"), dict(profile=None), dict(template_index=24),
                 dict(profile="other", binsize=300)):
        want, got = (_peaks(bank.filter_series(x, **call)) for bank in banks)
        _assert_same_peaks(got, want, tol=2e-5)
    np.testing.assert_array_equal(banks[0].get_filter_f(5), banks[1].get_filter_f(5))
    plans = [bank._groups[0].plan for bank in banks]
    starts = np.arange(0, len(x) - N, 700)
    lo, hi = np.full(len(starts), 150), np.full(len(starts), 850)
    want, got = (p.run_series(x, starts=starts, win_start=lo, win_end=hi, templates=(20, 10),
                              threshold=5.0, binsize=N).copy() for p in plans)
    np.testing.assert_array_equal(got["index"], want["index"])
    assert (want["index"] >= 0).any()


def test_what_a_bank_holds_is_what_it_was_asked_to():
    """Without spectra, at least they are gone, and filtering adds nothing."""
    rng = np.random.default_rng(9)
    taps, counts = _chirps(rng, 200)
    x = _series(rng, taps, counts)
    sizes = {}
    for hold in ("spectra", "screeners"):
        bank = _bank(taps, counts, hold=hold, coarse_band_hz=(128, 256, 512))
        bank.filter_series(x)
        sizes[hold] = bank.nbytes
        for _ in range(3):
            bank.filter_series(x)
        assert bank.nbytes == sizes[hold]
    assert sizes["spectra"] - sizes["screeners"] >= 0.95 * 200 * 8 * N


@pytest.mark.parametrize("kw,why", [
    (dict(engine="flat"), "engine"), (dict(pack_templates=True), "pack_templates"),
    (dict(tap_sample_rate=4096.0), "rate")])
def test_a_bank_that_cannot_drop_its_spectra_says_so(kw, why):
    with pytest.raises(ValueError, match="hold must be one of"):
        mf.TimeDomainFilterBank(np.ones((1, 9), np.float32), hold="nothing")
    taps, counts = _chirps(np.random.default_rng(10), 4)
    with pytest.raises(ValueError, match="hold='screeners'.*" + why):
        mf.TimeDomainFilterBank(taps, counts, hold="screeners", **kw)


# ---- pinned settings ------------------------------------------------------------------

def test_pinned_bands_run_as_the_model_would_run_them(monkeypatch):
    """coarse_band_hz chooses the chain and nothing else: the bank has the screen, shared
    screeners, thresholds and peaks of one whose model chose that chain."""
    rng = np.random.default_rng(11)
    taps, counts = _chirps(rng, 48)
    x = _series(rng, taps, counts)
    pinned = _bank(taps, counts, coarse_band_hz=(128.0, 256.0, 512.0))
    got = _peaks(pinned.filter_series(x))
    monkeypatch.setenv("MF_CHAIN_FORCE", "64,128,256")
    forced = _bank(taps, counts)
    want = _peaks(forced.filter_series(x))
    a, b = (bank._groups[0].plan for bank in (pinned, forced))
    assert a.config == b.config == (64, 128, 256)
    assert a._q15 == b._q15
    assert a._mf.tier0_cluster_count() == b._mf.tier0_cluster_count()
    assert a._resolved.thresholds == b._resolved.thresholds
    _assert_same_peaks(got, want)


# ---- a search over many roots ---------------------------------------------------------

LENGTH = 16384


def _root(rng, nmiddles, name):
    band = (20, LENGTH // 4)
    spectrum = np.zeros(LENGTH // 2 + 1, np.complex64)
    spectrum[band[0]:band[1]] = np.exp(2j * np.pi * rng.random(band[1] - band[0]))
    middles = []
    for m in range(nmiddles):
        taps = np.zeros(101 + 20 * m, np.float32)
        taps[len(taps) // 2] = 1.0
        leaf_taps, counts = _chirps(rng, 12)
        middles.append(Inner(taps, children=[Leaf(leaf_taps, counts, node_id=(name, m))],
                             node_id=(name, m)))
    profile = np.zeros(LENGTH, np.float32)
    profile[band[0]:band[1]] = np.linspace(2.0, 0.5, band[1] - band[0])
    return Root(spectrum, band, children=middles, profile=(profile, RATE / LENGTH), node_id=name)


def _collect(search, inputs):
    found = {}

    def on_peaks(ctx):
        for c in ctx.channels:
            found[(ctx.leaf.node_id, ctx.chunk, c)] = _peaks(ctx.peaks[c])
    search.run(inputs, on_peaks=on_peaks)
    return found


def test_roots_share_their_rows_and_keep_their_chunk_plans():
    """One search over several roots finds what a search over each finds, run after run, on the
    rows of the largest root alone; from the second run on it compiles nothing."""
    options = dict(leaf_options=dict(fft_lengths=(N,), binsize=2048))
    inputs = {}
    rng = np.random.default_rng(12)
    for channel in ("A", "B"):
        spectra = [(rng.standard_normal(LENGTH // 2 + 1)
                    + 1j * rng.standard_normal(LENGTH // 2 + 1)).astype(np.complex64) / LENGTH ** 0.5
                   for _ in range(3)]
        inputs[channel] = BlockInput(spectra, [(2048, 14336)] * 3, lambda root, k: 1.0)

    def roots():
        rng = np.random.default_rng(13)
        return [_root(rng, m, "r%d" % m) for m in (2, 5, 3)]
    want = {}
    for root in roots():
        want.update(_collect(HierarchicalSearch([root], 3.0, **options), inputs))
    assert sum(len(p[0]) for p in want.values()) > 20
    together = roots()
    search = HierarchicalSearch(together, 3.0, **options)
    for _ in range(3):
        got = _collect(search, inputs)
        assert got.keys() == want.keys()
        for key, w in want.items():
            if len(w[0]):
                _assert_same_peaks(got[key], w)
            else:
                assert len(got[key][0]) == 0
    held = {id(batch._chan["A"]["rows"].slots) for batch in search._inner.values()}
    assert len(held) == 1 and len(search._root_outs) == 2 * 2      # a parity each, a channel
    kept = {root: list(plans.values()) for root, plans in search._chunk_plans.items()}
    assert set(kept) == {id(root) for root in together}
    _collect(search, inputs)
    for root, plans in kept.items():
        assert all(any(p is q for q in search._chunk_plans[root].values()) for p in plans)


def _noise_inputs(rng, blocks=1):
    spectra = [(rng.standard_normal(LENGTH // 2 + 1)
                + 1j * rng.standard_normal(LENGTH // 2 + 1)).astype(np.complex64) / LENGTH ** 0.5
               for _ in range(blocks)]
    return {"A": BlockInput(spectra, [(2048, 14336)] * blocks, lambda root, k: 1.0)}


def test_a_root_spectrum_loader_is_read_once_a_run_and_not_kept():
    """A root given a loader finds what one given the array does; a loader whose spectrum does
    not cover the band is refused."""
    options = dict(leaf_options=dict(fft_lengths=(N,), binsize=2048))
    inputs = _noise_inputs(np.random.default_rng(14), blocks=2)
    root = _root(np.random.default_rng(15), 3, "r")
    want = _collect(HierarchicalSearch([root], 3.0, **options), inputs)
    spectrum, reads = root.spectrum, []

    def load():
        reads.append(1)
        return spectrum.copy()
    loaded = _root(np.random.default_rng(15), 3, "r")
    loaded.spectrum = load
    search = HierarchicalSearch([loaded], 3.0, **options)
    for run in range(1, 3):
        got = _collect(search, inputs)
        assert len(reads) == run and search._root_spectrum is None
        for key, w in want.items():
            np.testing.assert_array_equal(got[key][2], w[2])
    loaded.spectrum = lambda: spectrum[:100]
    with pytest.raises(ValueError, match="cover its band"):
        search.run(inputs)
    with pytest.raises(ValueError, match="cover its band"):
        Root(spectrum[:100], root.band)


def test_a_search_runs_on_after_its_setup_memory_is_released():
    from matchedfilter import _gatedraws, gatechain
    options = dict(leaf_options=dict(fft_lengths=(N,), binsize=2048))
    inputs = _noise_inputs(np.random.default_rng(16))
    search = HierarchicalSearch([_root(np.random.default_rng(17), 3, "r")], 3.0, **options)
    want = _collect(search, inputs)
    assert _gatedraws._NOISE_RECORDS and gatechain._PLAN_CACHE
    search.release_setup()
    assert not _gatedraws._NOISE_RECORDS and not gatechain._PLAN_CACHE
    got = _collect(search, inputs)
    for key, w in want.items():
        for a, b in zip(got[key], w):
            np.testing.assert_array_equal(a, b)


def test_a_root_visits_its_own_banks_only():
    """The work of a run over many roots is each root's own: what is asked of the leaf banks
    before a chunk is asked of the running root's."""
    roots = [_root(np.random.default_rng(21 + i), 2, "r%d" % i) for i in range(3)]
    search = HierarchicalSearch(roots, 3.0, leaf_options=dict(fft_lengths=(N,), binsize=2048))
    search.run(_noise_inputs(np.random.default_rng(24)))
    for root in roots:
        want = {id(search.leaf_bank(root, leaf, "A")) for m in root.children for leaf in m.children}
        assert len(want) == 2 and {id(b) for b in search._root_banks(root)} == want


def test_thresholds_set_by_hand_on_pinned_bands():
    """A bank's plans with coarse_band_hz take thresholds set directly, as a pinned chain does,
    and go back to the model's."""
    rng = np.random.default_rng(25)
    taps, counts = _chirps(rng, 48)
    x = _series(rng, taps, counts)
    bank = _bank(taps, counts, coarse_band_hz=(256.0,))
    want = _peaks(bank.filter_series(x))
    plan = bank._groups[0].plan
    plan.set_coarse_threshold(1e30)
    assert len(bank.filter_series(x).template_indices) == 0
    plan.set_coarse_threshold(0.0)
    assert set(zip(*want[:2])) <= set(zip(*_peaks(bank.filter_series(x))[:2]))
    plan.set_coarse_threshold(None)
    _assert_same_peaks(_peaks(bank.filter_series(x)), want)


def test_inner_options_set_the_middle_filters_blocks():
    """The middles run on the block size asked for and give their leaves the same series, so
    the same peaks up to rounding; anything but a block size is refused."""
    inputs = _noise_inputs(np.random.default_rng(26))
    found = []
    for n in (1024, 4096):
        search = HierarchicalSearch([_root(np.random.default_rng(27), 3, "r")], 3.0,
                                    leaf_options=dict(fft_lengths=(N,), binsize=2048),
                                    inner_options=dict(fft_lengths=(n,)))
        found.append(_collect(search, inputs))
        batch, = search._inner.values()
        assert {g.n for g in batch.bank._groups} == {n}
    for key, w in found[0].items():
        np.testing.assert_array_equal(found[1][key][1], w[1])
        np.testing.assert_allclose(found[1][key][2], w[2], atol=2e-5)
    for bad, message in ((dict(engine="flat"), "fft_lengths only"),
                         (dict(fft_lengths=(1000,)), "powers of two")):
        with pytest.raises(ValueError, match=message):
            HierarchicalSearch([], 3.0, inner_options=bad)
    with pytest.raises(ValueError, match="hold must be one of"):
        HierarchicalSearch([], 3.0, leaf_options=dict(hold="nothing"))


def test_a_held_bank_stays_small_when_its_hits_are_filtered_again():
    """Filtering each template by itself, and the bank below its threshold, makes full spectra:
    a bank that holds none keeps a few of them at most, and finds what one that does finds."""
    rng = np.random.default_rng(33)
    taps, counts = _chirps(rng, 60)
    x = _series(rng, taps, counts, size=1 << 16)
    found, grown = [], []
    for hold in ("spectra", "screeners"):
        bank = _bank(taps, counts, hold=hold)
        bank.filter_series(x)
        before = bank.nbytes
        got = [_peaks(bank.filter_series(x, windows=[(2000, 40000)], template_index=t,
                                         threshold=4.5)) for t in range(len(counts))]
        got.append(_peaks(bank.filter_series(x, threshold=4.5)))
        found.append(got)
        grown.append(bank.nbytes - before)
    for a, b in zip(*found):
        np.testing.assert_array_equal(a[1], b[1])
        np.testing.assert_allclose(a[2], b[2], atol=2e-5)
    # one full spectrum of every template is 60 x 8 KB
    assert grown[1] < 0.5 * 60 * 8 * N < grown[0]


def test_a_search_holds_what_its_leaf_options_say():
    """hold reaches every leaf bank of a search, which is then a fraction of the size and finds
    the same peaks clear of the threshold, with the shared screeners a search runs by default."""
    inputs = _noise_inputs(np.random.default_rng(34), blocks=2)
    found, held = [], []
    for hold in ("spectra", "screeners"):
        search = HierarchicalSearch([_root(np.random.default_rng(35 + i), 3, "r%d" % i)
                                     for i in range(2)], 3.0,
                                    leaf_options=dict(fft_lengths=(N,), binsize=2048, hold=hold))
        found.append(_collect(search, inputs))
        banks = list(search._leaf_banks.values())
        assert len(banks) == 6 and {b.hold for b in banks} == {hold}
        held.append(sum(b.nbytes for b in banks))
    assert held[1] < 0.5 * held[0]
    clear = moved = 0
    for key, (t, s, v) in found[0].items():
        t2, s2, v2 = found[1][key]
        np.testing.assert_array_equal(t2, t)
        loud = (abs(v) > 3.3) & (abs(v2) > 3.3)
        same = s == s2
        moved += int((~same).sum())
        assert same[loud].all()
        np.testing.assert_allclose(v2[same], v[same], atol=2e-5)
        clear += int(loud.sum())
    assert clear > 20 and moved <= 0.02 * sum(len(f[0]) for f in found[0].values())


def test_a_run_from_another_thread_is_refused():
    search = HierarchicalSearch([_root(np.random.default_rng(37), 2, "r")], 3.0,
                                leaf_options=dict(fft_lengths=(N,), binsize=2048))
    inputs = _noise_inputs(np.random.default_rng(38))
    errors = []

    def other():
        try:
            search.run(inputs)
        except RuntimeError as e:
            errors.append(str(e))

    def on_peaks(ctx):
        if not errors:
            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
    search.run(inputs, on_peaks=on_peaks)
    assert errors and "already running" in errors[0]
    search.run(inputs)
