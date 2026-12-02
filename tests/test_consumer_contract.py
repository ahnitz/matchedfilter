"""The calls pycbc_inspiral_fir makes, as it makes them (pycbc-work/apogee, b4a5fa24d).

No pycbc dependency: each call below copies the consumer's names, keyword arguments and
shapes, citing where it makes them, so a rename or a changed field fails here and not in
a production search. The numbers each call returns are tested elsewhere (the search
against filters composed by hand in test_hierarchical_search, the bank against the flat
filter); this file pins only the interface.
"""
import numpy as np
import pytest

# pycbc/filter/matched_filter_ratio.py:12-14 and pycbc/vetoes/chisq_fir.py:17
import matchedfilter as _mf
from matchedfilter import search as mf_search
from matchedfilter.time_domain import reference_profile

from conftest import bank_subset
from test_hierarchical_search import BAND, N, VALID, _spec

RATE = 2048
IFOS = ("H1", "L1")


def _search(engine, rng, profile_band=None):
    """A search built as matched_filter_ratio.py:446-534 builds one, on real FIR taps."""
    b = bank_subset()
    taps, counts = b["fine_taps"][:24].astype(np.complex64), b["fine_counts"][:24]
    upper, upper_counts = b["upper_taps"][:2], b["upper_counts"][:2]
    inner = []
    for row in range(2):
        leaf = mf_search.Leaf(taps, counts, lags=np.arange(len(counts)) % 7, node_id=row)
        inner.append(mf_search.Inner(upper[row], count=int(upper_counts[row]), children=[leaf],
                                     node_id=row))
    top = _spec(rng)
    psd = np.ones(len(top))
    if profile_band is not None:                         # a degenerate PSD: a band of zeros
        psd[profile_band[0]:profile_band[1]] = 0.0
    delta_f = RATE / N
    profile = reference_profile(top, psd, 20.0, 900.0, delta_f)       # :495-501
    root = mf_search.Root(top, BAND, children=inner, profile=(profile, delta_f), node_id=11)
    search = mf_search.HierarchicalSearch(                            # :520-534
        [root], threshold=5.5,
        leaf_options=_leaf_options(engine),
        context=300, min_pad=4096)
    return search, root


def _leaf_options(engine):
    """The leaf options pycbc passes (matched_filter_ratio.py:167-172 at PR 5521): the two
    rates, the false dismissal and the bin size, and nothing else, so the leaf banks are
    hierarchical, choose their block size and take part in the joint trial as in a job.
    "flat" adds the flat engine, which pycbc does not ask for: the same calls with every
    peak computed. (Until 2026-12-01 this passed an engine, a first-stage SNR and a coarse
    band, which pinned the chain and kept the trial out of every test here.)"""
    options = dict(tap_sample_rate=RATE, data_sample_rate=RATE, false_dismissal=1e-3, binsize=512)
    if engine == "flat":
        options["engine"] = "flat"
    return options


def _inputs(rng):
    """matched_filter_ratio.py:1021-1028: spectra, (start, stop) analysis ranges, a root
    scale callable(root, segment) and one tag per segment."""
    return {ifo: mf_search.BlockInput([_spec(rng) for _ in range(2)], [VALID] * 2,
                                      lambda _root, s: 1.0 / N,
                                      tags=["%s-%d" % (ifo, s) for s in range(2)])
            for ifo in IFOS}


@pytest.mark.parametrize("engine", ["hier", "flat"])
def test_the_search_pycbc_runs(engine):
    rng = np.random.default_rng(3)
    search, root = _search(engine, rng)
    assert isinstance(search.pad(root), int) and search.pad(root) >= 4096     # :539
    seen = {"series": [], "peaks": [], "chunks": []}

    def on_series(ctx):                                  # :641-660: an envelope per channel
        assert list(ctx.channels) == list(IFOS)
        for ifo in ctx.channels:
            assert ctx.tags[ifo].startswith(ifo)
            assert isinstance(ctx.series[ifo], np.ndarray) and ctx.series[ifo].ndim == 1
        seen["series"].append(ctx.chunk)
        return {ifo: (lambda t: np.ones(np.shape(t))) for ifo in ctx.channels}

    def on_peaks(ctx):                                   # :662-700 and :904-905
        for ifo, res in ctx.peaks.items():
            assert res.template_indices.dtype.kind in "iu" and res.sample_indices.dtype.kind in "iu"
            assert len(res.template_indices) == len(res.sample_indices) == len(res.snr)
            assert np.iscomplexobj(res.snr)
            e = ctx.envelope(ifo)                        # :670-671: values at the peaks
            assert e is not None and len(e) == len(res.snr)
            np.testing.assert_array_equal(e, 1.0)        # on_series' envelope, evaluated
            again = ctx.refilter(ifo, windows=slice(10000, 11000), binsize=64, threshold=0.0,
                                 template_index=0)
            assert len(again.snr) > 0
            seen["peaks"].append((ctx.leaf.node_id, ctx.chunk, ifo, ctx.tags[ifo], len(res.snr)))

    def on_chunk(ctx):                                   # :964-990
        seen["chunks"].append((ctx.chunk, list(ctx.channels), ctx.tags[ctx.channels[0]]))

    search.run(_inputs(rng), windows=lambda leaf, s_num, ifo, extra: None,     # :614-638
               on_series=on_series, on_peaks=on_peaks, on_chunk=on_chunk)
    assert seen["series"] == [0, 1]
    assert seen["chunks"] == [(0, list(IFOS), "H1-0"), (1, list(IFOS), "H1-1")]
    assert {(leaf, chunk, ifo) for leaf, chunk, ifo, _, _ in seen["peaks"]} == {
        (leaf, chunk, ifo) for leaf in (0, 1) for chunk in (0, 1) for ifo in IFOS}
    assert all(n > 0 for *_, n in seen["peaks"])
    assert {"root", "inner", "leaf", "setup"} <= set(search.timings)           # :1036-1040


def test_a_degenerate_reference_still_runs():
    """A segment whose PSD is zero over a band (a notched line) gives a reference profile
    with a band of zeros; the search must run on it."""
    rng = np.random.default_rng(4)
    search, root = _search("hier", rng, profile_band=(4000, 6000))
    got = []
    search.run(_inputs(rng), on_peaks=lambda ctx: got.extend(
        np.abs(r.snr).max() for r in ctx.peaks.values() if len(r.snr)))
    assert got and np.all(np.isfinite(got))


def test_the_chisq_bank_calls():
    """pycbc/vetoes/chisq_fir.py:61-141: valid ranges and block spectra of real taps."""
    b = bank_subset()
    taps, counts = b["fine_taps"][:8], b["fine_counts"][:8]
    rates = dict(tap_sample_rate=RATE, data_sample_rate=RATE)
    n = 4096
    valid = _mf.template_valid(np.asarray(counts, dtype=np.int64), n, **rates)
    assert valid.shape == (8, 2) and np.all(valid[:, 0] < valid[:, 1])
    spectra, _ = _mf.template_spectra(taps, counts, n, **rates)
    assert spectra.shape[0] == 8 and np.iscomplexobj(spectra)
    m = int(counts.max())
    spec, _ = _mf.template_spectra(taps[:3, :m], counts[:3], int(n))          # :141
    np.testing.assert_array_equal(spec, spectra[:3])


def test_a_hook_reads_the_bank_that_made_its_peaks_across_a_block_size_change(monkeypatch):
    """What pycbc's hook does with a peak (matched_filter_ratio.py fine_correlation): it asks
    the leaf's bank for the template's block length and filter and correlates the parent's
    series block again. For every peak of every chunk, before, at and after the joint trial
    moves the leaf banks to another block size, the bank's block length is the peak's and
    the correlation reproduces the peak's SNR.

    A search lost loud signals without this (reported 2026-12-01): the chunk whose round
    decided the trial handed the hook peaks found in 1024-sample blocks from a bank that
    already answered 2048."""
    from matchedfilter import _choice, _trial
    from matchedfilter import _banktrial
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    _mf.clear_autotune_cache()
    rng = np.random.default_rng(3)
    search, root = _search("hier", rng)
    real_cost = _banktrial._arm_cost
    other = []

    def cost(tr, label, seconds, calls, life, templates):
        # the first other block size always wins, whatever the clock says
        real_cost(tr, label, seconds, calls, life, templates)
        if not other and label.startswith("n="):
            other.append(label)
        return 0.4 if other and label == other[0] else 1.0

    monkeypatch.setattr(_banktrial, "_arm_cost", cost)
    # a search this short cannot repay a trial, so the rule that weighs one is set aside
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    sizes, checked = [], [0]

    def on_peaks(ctx):
        for ifo, res in ctx.peaks.items():
            bank = search.leaf_bank(root, ctx.leaf, ifo)
            parent = ctx.series(ifo)
            # a follow-up of the whole leaf from inside the hook (pycbc's are of one
            # template; a full one is allowed): the bank must not move under the peaks
            # the hook still holds
            assert len(ctx.refilter(ifo, windows=slice(10000, 11000), binsize=512,
                                    threshold=0.0).snr) > 0
            for i, t, start, n, snr in zip(res.template_indices, res.sample_indices,
                                           res.block_starts, res.block_lengths, res.snr):
                assert bank.get_block_length(int(i)) == n
                again = np.fft.ifft(bank.get_filter_f(int(i)) * np.fft.fft(parent[start:start + n]))
                assert abs(again[t - start] - snr) < 1e-5 * abs(snr)
                checked[0] += 1
            sizes.extend(set(res.block_lengths.tolist()))

    leaf = root.children[0].children[0]
    after = 0
    for _ in range(30):
        search.run(_inputs(rng), on_peaks=on_peaks)
        if _trial.winner(_banktrial._trial_key(search.leaf_bank(root, leaf, "H1"))) is not None:
            after += 1
            if after == 2:                               # two more runs on the locked size
                break
    assert after == 2 and len(set(sizes)) == 2 and sizes[0] != sizes[-1]   # the size changed
    assert checked[0] > 1000
    # every leaf bank has taken the winner and let its other layouts go
    banks = [search.leaf_bank(root, lf, ifo) for lf in search._leaves_below(root) for ifo in IFOS]
    assert all(not b._in_trial and b._layouts is None for b in banks)
    _mf.clear_autotune_cache()


@pytest.mark.parametrize("starved", [0, 1])
def test_a_leaf_with_no_window_left_takes_the_trials_winner_too(monkeypatch, starved):
    """A bank takes its trial's winner at its next call. A leaf whose windows end with the
    chunk that decided the trial is never called again, so its search takes the winner for
    it before the next chunk: it leaves its trial and frees its other layouts. (It kept
    them, and kept the search off its one-table path, for the rest of the run.)"""
    from matchedfilter import _banktrial, _choice, _trial
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    _mf.clear_autotune_cache()
    rng = np.random.default_rng(3)
    search, root = _search("hier", rng)
    real_cost = _banktrial._arm_cost
    other = []

    def cost(tr, label, seconds, calls, life, templates):
        real_cost(tr, label, seconds, calls, life, templates)
        if not other and label.startswith("n="):
            other.append(label)
        return 0.4 if other and label == other[0] else 1.0

    monkeypatch.setattr(_banktrial, "_arm_cost", cost)
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    leaves = list(search._leaves_below(root))

    def one_chunk():
        # a run of a single chunk, so that the trial decides on a run's last call
        return {ifo: mf_search.BlockInput([_spec(rng)], [VALID], lambda _root, s: 1.0 / N,
                                          tags=[ifo]) for ifo in IFOS}

    key = None
    for _ in range(60):
        search.run(one_chunk())
        key = _banktrial._trial_key(search.leaf_bank(root, leaves[0], "H1"))
        if _trial.winner(key) is not None:
            break
    assert _trial.winner(key) is not None
    waiting = [b for lf in leaves for ifo in IFOS
               for b in [search.leaf_bank(root, lf, ifo)] if b._in_trial]
    assert waiting                    # banks of the deciding round, still as it left them
    # from now on one leaf has no window; the other is still searched
    search.run(one_chunk(), windows=lambda leaf, chunk, ifo, extra:
               [] if leaf is leaves[starved] else None)
    banks = [search.leaf_bank(root, lf, ifo) for lf in leaves for ifo in IFOS]
    assert all(not b._in_trial and b._layouts is None for b in banks)
    _mf.clear_autotune_cache()
