"""The hierarchical engine reports the flat engine's loud peaks, however it is run.

The flat engine (``engine="flat"``) correlates every template with every block. The
hierarchical engine (``engine="hier"``) screens each (template, block) pair with cheap coarse
tiers calibrated on a reference profile and correlates fully only the pairs that pass. Near
its threshold it may lose a peak, with probability about ``false_dismissal`` for a signal
whose output spectrum the reference describes (docs/hierarchical.md). Well above the
threshold it may not: there it reports what the flat engine reports -- the same template,
the same sample, the same complex SNR to float32 rounding -- whatever execution choices the
library makes (block size, gate chain, Q15 screen, direct or transform refine, batch
composition, joint-trial state, noise profile) and however the caller calls it, and so do
the leaves of a ``HierarchicalSearch``. In detail (``_assert_owed``): every bin where the flat
engine has a loud peak holds a peak of the hierarchical one, at the same sample with the same
SNR; no hierarchical peak is louder than the flat engine's in its bin; and every injected
signal is in both. The one documented exception: the CPU direct refine searches near the
coarse maximum, so in a bin with two excursions it may report the smaller one
(docs/cpu-direct-refine.md); where a plan refines directly, a loud bin may then hold a
smaller peak, except a signal's own bins, which are always exact.

"Loud" is |SNR| >= 8.0 against thresholds of 5.0 to 6.0. The gates place their
``false_dismissal`` quantile at the threshold SNR; 2 to 3 SNR units louder a signal lies
several standard deviations of the coarse statistic above every tier's gate. 8.0 against 5.5
is also the floor of the suite's other equivalence checks (test_peak_contract,
test_joint_trials). The injected signals are 9 to 40 (one unit of noise above the floor).

The data are an analytic series for real taps (positive frequencies only; the bank is
told so, analytic=True) and a real one for analytic taps. Real taps on a real series, or on
a complex one with power at both signs of frequency, have a test of their own
(test_real_filters_find_their_own_signals). The series' first samples, before the longest template's centre, are not compared: a
bank searches a group of templates from the group's longest template's centre on, so how
far into the start a template is searched depends on the layout, which differs between the
engines.

Each test fixes every timed input the hierarchical engine would otherwise measure -- the tier
cost model and the direct-refine prices -- so that what it runs is decided by the test and not
by the machine's load or by what earlier tests measured, and takes the remaining execution
choices from its seed.
"""
import ctypes
import gc

import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import TimeDomainFilterBank, _banktrial, _calibration, _choice, _costmodel
from matchedfilter import _core, _prices, _trial
from matchedfilter.search import BlockInput, HierarchicalSearch, Inner, Leaf, Root

from conftest import bank_subset

RATE = 2048.0
DELTA_F = 1.0 / 16
FLOOR = 8.0
FREQS = np.arange(int(RATE / 2 / DELTA_F) + 1) * DELTA_F


def _inspiral_power(low=20.0, high=900.0, slope=-7.0 / 3):
    """An inspiral-like output power spectrum on the bank's fine grid."""
    return np.where((FREQS > low) & (FREQS < high), np.maximum(FREQS, 1.0) ** slope, 0.0)


# ---- a machine whose timings are fixed ---------------------------------------------------------

#: A Zen 5 core's tier costs at n = 2048 (ticks per pair or survivor; calibrate_costs on
#: 2026-12-02), doubled per band up to 4096 (the widest band of the largest block a bank
#: prices, 8192), the refine and per-block costs scaled by n.
#: Every cost model is a valid one: the promise holds for each chain and threshold split.
_DENSE = {64: 38.0, 128: 58.0, 256: 137.0, 512: 373.0, 1024: 828.0, 2048: 1800.0, 4096: 3900.0}
_SPARSE = {64: (254.0, 135.0), 128: (254.0, 135.0), 256: (450.0, 253.0), 512: (909.0, 537.0),
           1024: (1941.0, 1224.0), 2048: (4000.0, 2600.0), 4096: (8200.0, 5400.0)}
_SCREEN = {64: (18.6, 202.0, 69.0), 128: (33.8, 202.0, 69.0), 256: (73.7, 346.0, 136.0),
           512: (181.0, 579.0, 291.0), 1024: (398.0, 1212.0, 657.0), 2048: (860.0, 2500.0, 1400.0),
           4096: (1850.0, 5100.0, 2900.0)}


def _fixed_cpu_costs(n, ntemplates=None, **kwargs):
    bands = [b for b in _DENSE if b <= n // 2]
    return _costmodel.CostModel(
        n, {b: _DENSE[b] for b in bands},
        {b: [(0.01, _SPARSE[b][0]), (0.1, _SPARSE[b][1])] for b in bands},
        [(0.01, 1.55 * n), (0.1, 1.55 * n)], block=1.66 * n,
        screen={b: {"dense": _SCREEN[b][0], "recheck": 0.144, "excess": [(0.105, 0.105)],
                    "sparse": [(0.01, _SCREEN[b][1]), (0.1, _SCREEN[b][2])]} for b in bands})


@pytest.fixture(autouse=True)
def _fixed_machine(monkeypatch):
    """Tier costs and direct-refine prices from constants, not from this process's timings.
    The direct refine is priced cheap, so that wherever its bin rules allow it, it runs."""
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    monkeypatch.setattr(_calibration, "calibrate_costs", _fixed_cpu_costs)
    monkeypatch.setattr(_prices, "_direct_lagtap", lambda *a, **kw: 0.05)
    monkeypatch.setattr(_prices, "_direct_pair_prices", lambda *a, **kw: (0.01, 1.0e9))
    mf.clear_autotune_cache()
    yield
    mf.clear_autotune_cache()


# ---- taps, banks and data ----------------------------------------------------------------------

def _synthetic_taps(rng, counts, complex_taps):
    """Unit-norm filters with the inspiral power spectrum and random phases: real, or their
    analytic (quadrature) versions."""
    power = _inspiral_power()
    taps = []
    for count in counts:
        ff = np.fft.rfftfreq(count, 1 / RATE)
        spectrum = np.sqrt(np.interp(ff, FREQS, power)) * np.exp(2j * np.pi * rng.random(ff.size))
        if complex_taps:
            full = np.zeros(count, np.complex128)
            full[:ff.size] = 2 * spectrum
            h = np.fft.ifft(full)
            taps.append((h / np.linalg.norm(h)).astype(np.complex64))
        else:
            h = np.fft.irfft(spectrum, count)
            taps.append((h / np.linalg.norm(h)).astype(np.float32))
    return taps


def _subset_taps(rng, ntemplates):
    """Real FIR taps of a production bank (tests/data), unit norm, and their mean power
    spectrum on the fine grid (what a white series filtered by them puts out) as the
    reference. One reference describes only templates of one spectral shape
    (docs/hierarchical.md, "Reference groups"), and the subset's spectra range from 10 Hz to
    430 Hz in centroid: the templates are neighbours in centroid order whose centroids lie
    within a factor of 1.5."""
    b = bank_subset()
    nfine = 2 * (FREQS.size - 1)
    taps = [(b["fine_taps"][r, :c] / np.linalg.norm(b["fine_taps"][r, :c])).astype(np.float32)
            for r, c in enumerate(b["fine_counts"])]
    power = [np.abs(np.fft.rfft(h, nfine)) ** 2 for h in taps]
    centroid = np.array([(p * FREQS).sum() / p.sum() for p in power])
    order = np.argsort(centroid)
    starts = [i for i in range(len(order) - ntemplates + 1)
              if centroid[order[i + ntemplates - 1]] <= 1.5 * centroid[order[i]]]
    rows = np.sort(order[int(rng.choice(starts)):][:ntemplates])
    return [taps[r] for r in rows], np.mean([power[r] for r in rows], axis=0)


def _bank(taps, engine, threshold, binsize, reference=None, fft_lengths=None, fd=1e-3,
          analytic=None):
    """A bank of `taps`. One with real taps is told its series is analytic, as this module's
    series for real taps are, unless `analytic` says otherwise."""
    if analytic is None:
        analytic = not np.iscomplexobj(taps[0])
    options = dict(engine=engine, threshold=threshold, binsize=binsize, fft_lengths=fft_lengths,
                   analytic=analytic)
    if engine == "hier":
        options["false_dismissal"] = fd
    bank = TimeDomainFilterBank(taps, tap_counts=[len(h) for h in taps], **options)
    if reference is not None:
        bank.set_reference(reference, delta_f=DELTA_F)
    return bank


def _analytic(x):
    """The analytic version of a real sequence (its positive frequencies, doubled), circular
    over its own length."""
    spectrum = np.fft.fft(x)
    spectrum[len(x) // 2 + 1:] = 0
    spectrum[1:(len(x) + 1) // 2] *= 2
    return np.fft.ifft(spectrum)


def _noise(rng, length, analytic):
    """White noise whose filter output, for a unit-norm filter, has unit variance: real, or
    analytic (complex, positive frequencies only), which a bank with real taps is told of
    (analytic=True)."""
    if analytic:
        return _analytic(rng.standard_normal(length)).astype(np.complex64)
    return rng.standard_normal(length).astype(np.float32)


def _inject(series, h, at, snr, phase):
    """Add template h so that its own filter output at sample `at` is about snr * e^(i phase):
    to an analytic series the analytic version of real taps (exactly), to a real series the
    real signal of analytic taps (up to their small negative-frequency leakage)."""
    c = len(h) // 2
    if np.iscomplexobj(series):
        signal = snr * np.exp(1j * phase) * (h if np.iscomplexobj(h) else _analytic(h))
    else:
        signal = 2 * snr * np.real(np.exp(1j * phase) * h)
    series[at - c:at - c + len(h)] += signal.astype(series.dtype)


def _signals(rng, taps, length, gap, count, analytic, ends=False, span=None):
    """Noise of `length` with `count` copies of the bank's own templates at SNR 9 to 40,
    `gap` or more apart (one signal per block, as in real data), inside `span` (default the
    whole series past the longest template's centre). With `ends`, the first is as near the
    start as every layout searches and the second as near the end as its template fits.
    Returns the series and the signals as (template, sample, SNR)."""
    series = _noise(rng, length, analytic)
    edge = _edge(taps)
    lo, hi = span if span is not None else (edge, length)
    places = []
    for t in rng.permutation(len(taps))[:count].tolist():
        c, rest = len(taps[t]) // 2, len(taps[t]) - len(taps[t]) // 2
        if ends and len(places) == 0:
            at = edge + int(rng.integers(0, 50))
        elif ends and len(places) == 1:
            at = length - rest - int(rng.integers(0, 50))
        else:
            free = [a for a in range(max(lo, c), min(hi, length - rest), 97)
                    if all(abs(a - p) >= gap for _, p, _ in places)]
            if not free:
                break
            at = int(rng.choice(free))
        snr = float(rng.uniform(9, 40))
        _inject(series, taps[t], at, snr, float(rng.uniform(0, 2 * np.pi)))
        places.append((t, at, snr))
    return series, places


# ---- what is owed ------------------------------------------------------------------------------

def _peaks(results, keep=slice(None)):
    return {(t, s): v for t, s, v in zip(results.template_indices[keep].tolist(),
                                         results.sample_indices[keep].tolist(), results.snr[keep])}


def _merged(windows):
    """Windows as the bank takes them: overlapping or touching ones merged, in order."""
    out = []
    for a, b in sorted(windows):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _by_bin(results, windows, binsize):
    """A call's peaks by (template, window start, bin): bins start at each merged window's
    first sample and are binsize long (TimeDomainFilterBank.filter_series), one peak each."""
    starts = np.array([a for a, _ in windows])
    out = {}
    for t, s, v in zip(results.template_indices.tolist(), results.sample_indices.tolist(),
                       results.snr):
        a = int(starts[np.searchsorted(starts, s, side="right") - 1])
        key = (t, a, (s - a) // binsize)
        assert key not in out, "two peaks in one bin: %s and %s" % ((t, out[key][0]), (t, s))
        out[key] = (s, v)
    return out


def _assert_owed(got, flat, signals, windows, binsize, first, exact, what=""):
    """What a hierarchical call (got) owes the flat engine's call on the same data (flat).

    * Every bin of every template where flat has a peak of |SNR| >= FLOOR (at a sample from
      `first` on) holds a peak in got: no loud pair is dismissed.
    * There got's peak is flat's, at the same sample with the same SNR -- for every such bin
      when `exact` (the transform refine searches the whole bin), and for the bins holding a
      signal when not (the direct refine searches near the coarse maximum: in a bin with two
      excursions it may report the smaller, docs/cpu-direct-refine.md).
    * got never reports a peak louder than flat's in its bin, nor a loud one where flat has
      none: a refined value is the full correlation, never more than the bin's maximum.
    * Each signal in the windows is in flat's peaks at about its SNR, in its own template's
      bins within three samples of it (the data hold what the test says they hold).
    """
    windows = _merged(windows)
    mine, theirs = _by_bin(got, windows, binsize), _by_bin(flat, windows, binsize)
    owed = set()
    for t, at, snr in signals:
        inside = [a for a, b in windows if a <= at < b]
        if inside:
            a = inside[0]
            bins = {(t, a, (s - a) // binsize) for s in range(max(at - 3, a), at + 4)}
            bins = {k for k in bins if k in theirs}
            assert bins and max(abs(theirs[k][1]) for k in bins) >= 0.7 * snr, \
                "%s: the flat engine misses the signal of template %d at %d" % (what, t, at)
            owed |= bins
    assert owed, "%s: no signal inside the windows" % what
    loud = {k for k, (s, v) in theirs.items() if abs(v) >= FLOOR and s >= first}
    lost = sorted(k for k in loud | owed if k not in mine)
    assert not lost, "%s: loud peaks dismissed (template, window, bin): %s" % (what, lost[:8])
    louder = sorted(k for k, (s, v) in mine.items() if abs(v) >= FLOOR and
                    (k not in theirs or abs(v) > abs(theirs[k][1]) * (1 + 1e-5)))
    assert not louder, "%s: peaks louder than the flat engine's: %s" % (what, louder[:8])
    same = sorted(loud | owed) if exact else sorted(owed)
    moved = [(k, mine[k][0], theirs[k][0]) for k in same if mine[k][0] != theirs[k][0]]
    assert not moved, "%s: peaks at other samples (bin, here, flat): %s" % (what, moved[:8])
    np.testing.assert_allclose([mine[k][1] for k in same], [theirs[k][1] for k in same],
                               rtol=1e-4, atol=0, err_msg=what)


def _exact(bank):
    """Whether every hierarchical plan of a bank refines by transform (no direct window)."""
    return not any(g.plan._resolve().direct_hw for g in bank._groups if g.is_hier)


def _edge(taps):
    """The first sample of a series every layout of a bank of these taps searches: the
    longest template's centre (a bank searches a group from its longest template's centre
    on; see the module docstring)."""
    return max(len(h) for h in taps) // 2


def _same_peaks(got, want, what="", rtol=1e-6):
    """Two calls that run the same computation report the same peaks, every one of them."""
    a, b = _peaks(got), _peaks(want)
    assert len(b) > 0, what
    assert sorted(a) == sorted(b), "%s: %d peaks against %d; only in the first %s, only in the second %s" % (
        what, len(a), len(b), sorted(set(a) - set(b))[:5], sorted(set(b) - set(a))[:5])
    keys = sorted(b)
    np.testing.assert_allclose([a[k] for k in keys], [b[k] for k in keys], rtol=rtol, atol=0,
                               err_msg=what)


# ---- 1. random banks ---------------------------------------------------------------------------

CHAINS = {1024: ["64", "128", "256", "64,128", "64,256", "128,256", "64,128,256"],
          2048: ["64", "128", "256", "512", "64,256", "128,256", "128,512", "256,512",
                 "64,128,256", "64,256,512", "128,256,1024"],
          4096: ["128", "256", "512", "128,512", "256,512", "256,1024", "64,256,1024",
                 "128,512,2048"]}


def _random_windows(rng, length, signals):
    """Whole, split into three touching both ends, one window a few samples to a few hundred
    wide over a signal, or the split windows and the short one together."""
    shape = str(rng.choice(["whole", "split", "short", "short-and-split"]))
    cuts = np.sort(rng.choice(np.arange(1000, length - 1000), 4, replace=False)).tolist()
    split = [(0, cuts[0]), (cuts[1], cuts[2]), (cuts[3], length)]
    at = signals[int(rng.integers(len(signals)))][1]
    width = int(rng.integers(40, 600))
    lo = max(0, at - int(rng.integers(0, width)))
    short = [(lo, min(length, lo + width))]
    return shape, {"whole": [(0, length)], "split": split, "short": short,
                   "short-and-split": split + short}[shape]


def _random_case(seed):
    """Taps, reference, execution choices, data and windows of one random case."""
    rng = np.random.default_rng(1000 + seed)
    kind = str(rng.choice(["real-taps", "complex-taps", "production-taps"]))
    ntemplates = int(rng.integers(4, 17))
    if kind == "production-taps":
        taps, reference = _subset_taps(rng, ntemplates)
    else:
        counts = sorted(int(c) for c in rng.integers(150, 900, ntemplates))
        taps, reference = _synthetic_taps(rng, counts, kind == "complex-taps"), _inspiral_power()
    # (the production taps' power lies mostly below 20 Hz: at n = 1024 their reference has
    # too few bins for a coarse tier to localise a peak, which the planner refuses)
    sizes = (2048, 4096) if kind == "production-taps" else (1024, 2048, 4096)
    n = int(rng.choice([m for m in sizes if m >= 2 * max(len(h) for h in taps)]))
    case = dict(seed=seed, kind=kind, taps=taps, reference=reference, n=n,
                chain=str(rng.choice(CHAINS[n])),
                binsize=int(rng.choice([b for b in (64, 128, 256, 512, 1024, 2048) if b <= n])),
                direct=bool(rng.integers(2)), threshold=float(rng.uniform(5.0, 6.0)),
                fd=float(rng.choice([1e-2, 1e-3])))
    length = int(rng.integers(40000, 70000))
    case["series"], case["signals"] = _signals(rng, taps, length, 2 * n, int(rng.integers(3, 7)),
                                               analytic=kind != "complex-taps", ends=True)
    case["shape"], case["windows"] = _random_windows(rng, length, case["signals"])
    return case


@pytest.mark.parametrize("seed", range(12))
def test_random_banks_find_every_loud_signal_as_the_flat_engine(monkeypatch, seed):
    """For a bank, data and windows drawn at random -- real, analytic or production taps of
    varied lengths; a random threshold, bin size, block size, chain, budget and refine;
    windows whole, split, touching the ends or a few samples wide; signals at both ends of
    the series -- every signal is reported by the hierarchical engine at the flat engine's
    samples and SNRs. It fails if a gate dismisses a loud signal's pair (a threshold, a
    band or a window miscalibrated for some chain, size or window shape), if a refine reports
    another lag or value than the full correlation (the direct refine looks only near the
    coarse maximum), or if the engines cut a window, bin or series end differently."""
    case = _random_case(seed)
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    monkeypatch.setenv("MF_CHAIN_FORCE", case["chain"])
    monkeypatch.setenv("MF_DIRECT_REFINE", "1" if case["direct"] else "0")
    what = "seed %d: %s, %d templates, n %d, chain %s, bins %d, direct %s, %s windows" % (
        seed, case["kind"], len(case["taps"]), case["n"], case["chain"], case["binsize"],
        case["direct"], case["shape"])
    hier = _bank(case["taps"], "hier", case["threshold"], case["binsize"], case["reference"],
                 fft_lengths=[case["n"]], fd=case["fd"])
    flat = _bank(case["taps"], "flat", case["threshold"], case["binsize"])
    got = hier.filter_series(case["series"], windows=case["windows"])
    want = flat.filter_series(case["series"], windows=case["windows"])
    forced = tuple(int(b) for b in case["chain"].split(","))
    assert all(tuple(g.plan._resolve().chain) == forced for g in hier._groups), what
    _assert_owed(got, want, case["signals"], case["windows"], case["binsize"],
                 _edge(case["taps"]), _exact(hier), what)


# ---- 2. calling forms --------------------------------------------------------------------------

def test_every_way_of_calling_a_bank_gives_the_same_peaks(monkeypatch):
    """A bank's peaks do not depend on how it is called: alone, in batches of several banks
    in either order, with the same bank and series twice, or with windows -- every peak of
    each job is that of the call made alone (as filter_series_many documents), and each owes
    the flat engine; a single-template call (a follow-up, ungated) is the flat engine's call
    of that template. It fails if a batch shares a buffer, a plan's state or a layout between
    its jobs, applies one job's windows or series to another, or if the batched and lone
    paths compute differently."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(7)
    binsize = 256
    taps = {"real": _synthetic_taps(rng, sorted(int(c) for c in rng.integers(200, 800, 10)), False),
            "complex": _synthetic_taps(rng, sorted(int(c) for c in rng.integers(200, 800, 7)), True)}
    taps["production"], production_reference = _subset_taps(rng, 6)
    references = {"real": _inspiral_power(), "complex": _inspiral_power(),
                  "production": production_reference}
    banks = {k: _bank(t, "hier", 5.5, binsize, references[k]) for k, t in taps.items()}
    flats = {k: _bank(t, "flat", 5.5, binsize) for k, t in taps.items()}
    # four jobs: two series for the real taps (one with split windows), one each for the others
    jobs = {}
    for name, kind, analytic in (("real-1", "real", True), ("real-2", "real", True),
                                 ("production", "production", True), ("complex", "complex", False)):
        series, signals = _signals(rng, taps[kind], 50000, 4096, 5, analytic=analytic)
        windows = [(0, 50000)] if name != "real-2" else [(0, 17000), (21000, 38000), (40000, 50000)]
        jobs[name] = (kind, series, windows, signals)

    def call(names):
        return TimeDomainFilterBank.filter_series_many(
            [(banks[jobs[j][0]], jobs[j][1], dict(windows=jobs[j][2])) for j in names])

    alone = {}
    for name, (kind, series, windows, signals) in jobs.items():
        alone[name] = banks[kind].filter_series(series, windows=windows)
        _assert_owed(alone[name], flats[kind].filter_series(series, windows=windows), signals,
                     windows, binsize, _edge(taps[kind]), _exact(banks[kind]), name)
    for names in (["real-1", "real-2", "production", "complex"],
                  ["complex", "production", "real-2", "real-1"],
                  ["real-1", "real-1"], ["production", "real-2"], ["real-2", "complex", "real-2"]):
        for name, got in zip(names, call(names)):
            _same_peaks(got, alone[name], "%s in a batch %s" % (name, names))
    # a single template, ungated, around each of its signals
    kind, series, _, signals = jobs["real-1"]
    for t, at, _ in signals:
        windows = [(max(at - 700, 0), at + 700)]
        want = flats[kind].filter_series(series, windows=windows)
        keep = want.template_indices == t
        got = banks[kind].filter_series(series, windows=windows, template_index=t)
        _same_peaks(got, type(want)(*(f[keep] for f in want)), "template %d alone" % t, rtol=1e-4)


# ---- 3. two noise profiles, renewed, through a block-size switch ------------------------------

def test_two_profiles_renewed_every_segment_owe_the_flat_engine_through_a_trial(monkeypatch):
    """One bank holding two detectors' noise profiles, each renewed every segment with a new
    array (as PyCBC sets each segment's reference), called alternately one profile at a time
    and with both in one batch, while its joint trial is forced to move it to another block
    size: every call owes the flat engine. It fails if a call runs another profile's
    calibration or templates scaled for an old reference (a stale plan after a renewal or a
    switch), if the switch drops or misplaces a call's peaks, or if a batch of two profiles
    of one bank mixes them up."""
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    # a test this short cannot repay a trial: the rule that weighs one is set aside
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    rng = np.random.default_rng(11)
    taps = _synthetic_taps(rng, sorted(int(c) for c in rng.integers(200, 800, 12)), False)
    binsize = 256
    shapes = {"H1": _inspiral_power(20.0, 900.0),
              "L1": _inspiral_power(30.0, 700.0, -2.0) * np.where(FREQS < 64, 4.0, 1.0)}
    bank = _bank(taps, "hier", 5.5, binsize, fd=1e-2)      # (fewer draws per calibration)
    for name, w in shapes.items():
        bank.set_reference(w.copy(), delta_f=DELTA_F, profile=name)
    flat = _bank(taps, "flat", 5.5, binsize)
    assert bank._layouts, "a bank with block sizes to choose holds its candidate layouts"
    other = next(a for a in bank._joint_arms() if a.startswith("n="))
    real_cost = _banktrial._arm_cost

    def cost(tr, label, seconds, calls, life, templates):
        real_cost(tr, label, seconds, calls, life, templates)       # keeps the record of the call
        return 0.4 if label == other else 1.0                        # the other size always wins

    monkeypatch.setattr(_banktrial, "_arm_cost", cost)
    sizes = []
    for segment in range(40):
        # each profile's reference for this segment: a new array, one of three a little
        # different shapes (a new shape is a new calibration; three keep the test short)
        for name, w in shapes.items():
            ripple = 1.0 + 0.05 * np.sin(FREQS / (40.0 + 7 * (segment % 3)) + segment % 3)
            bank.set_reference(w * ripple, delta_f=DELTA_F, profile=name)
        data = {name: _signals(rng, taps, 40000, 4096, 4, analytic=True) for name in shapes}
        if segment % 2:
            got = dict(zip(("L1", "H1"), TimeDomainFilterBank.filter_series_many(
                [(bank, data["L1"][0], dict(profile="L1")), (bank, data["H1"][0], dict(profile="H1"))])))
        else:
            got = {name: bank.filter_series(data[name][0], profile=name) for name in shapes}
        for name, (series, signals) in data.items():
            bank.use_profile(name)
            _assert_owed(got[name], flat.filter_series(series), signals, [(0, len(series))],
                         binsize, _edge(taps), _exact(bank), "segment %d, %s" % (segment, name))
            sizes.append(set(got[name].block_lengths.tolist()))
        if not bank._in_trial and segment >= 3 and len(sizes) >= 4 and sizes[-1] == sizes[-3]:
            break
    assert not bank._in_trial and _trial.winner(_banktrial._trial_key(bank)).startswith(other)
    assert sizes[0] != sizes[-1], "the trial did not change the block size: no test"


# ---- 4. many calls -----------------------------------------------------------------------------

def _heap_bytes():
    """The C heap in use (glibc mallinfo2, with the library's own mappings: its large
    blocks, _core.map_stats), or None without it."""
    class MallInfo2(ctypes.Structure):
        _fields_ = [(k, ctypes.c_size_t) for k in
                    "arena ordblks smblks hblks hblkhd usmblks fsmblks uordblks fordblks keepcost".split()]
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.mallinfo2.restype = MallInfo2
    except (OSError, AttributeError):
        return None
    gc.collect()
    m = libc.mallinfo2()
    return m.uordblks + m.hblkhd + _core.map_stats()[1]


def test_a_bank_called_hundreds_of_times_owes_what_a_new_bank_does(monkeypatch):
    """A bank called 300 times on changing data -- new arrays, and one array rewritten in place
    between calls, as a search reuses its buffers; windows whole, split and narrow -- owes the
    flat engine on every call it is checked on, on the last gives every peak a new bank gives
    on its first call, and holds no more memory after 300 calls than after 50 but for a
    little (2 MB; one series is 0.25 MB). It fails if a cache keyed by the series' memory or
    shape (a recorded call plan, a block layout, a pooled buffer) serves an earlier call's
    data or layout, if state a bank accumulates over its calls changes what it computes, or
    if a call keeps its data or results alive."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(13)
    taps = _synthetic_taps(rng, sorted(int(c) for c in rng.integers(200, 800, 8)), False)
    binsize, length = 512, 32768
    bank = _bank(taps, "hier", 5.5, binsize, _inspiral_power())
    flat = _bank(taps, "flat", 5.5, binsize)
    reused = np.zeros(length, np.complex64)
    shapes = [[(0, length)], [(0, 9000), (12000, 25000), (27000, length)], None]
    for call in range(300):
        series, signals = _signals(rng, taps, length, 4096, 3, analytic=True)
        if call % 2:
            reused[:] = series
            series = reused
        windows = shapes[call % 3] or [(signals[0][1] - 300, signals[0][1] + 300)]
        got = bank.filter_series(series, windows=windows)
        if call == 50:
            warm = _heap_bytes()
        if call % 10 == 0 or call == 299:
            _assert_owed(got, flat.filter_series(series, windows=windows), signals, windows,
                         binsize, _edge(taps), _exact(bank), "call %d" % call)
    if warm:                     # (a sanitizer's allocator answers mallinfo2 with zeros)
        assert _heap_bytes() - warm < 2 << 20, "the heap grew by %.1f MB over 250 calls" % (
            (_heap_bytes() - warm) / 2 ** 20)
    again = _bank(taps, "hier", 5.5, binsize, _inspiral_power()).filter_series(series, windows=windows)
    _same_peaks(got, again, "the 300th call against a new bank's first")


# ---- 5. a search -------------------------------------------------------------------------------

SEARCH_N = 1 << 15
SEARCH_VALID = (4096, SEARCH_N - 4096)


def _search_tree(rng, profiles):
    """A root passing 20-900 Hz of each block (spectrum one in that band) to two leaves of
    analytic taps, one below the root and one below an inner identity filter."""
    leaves = []
    for name, ntemplates in (("A", 8), ("B", 6)):
        counts = sorted(int(c) for c in rng.integers(200, 700, ntemplates))
        rows = _synthetic_taps(rng, counts, True)
        taps = np.zeros((ntemplates, max(counts)), np.complex64)
        for i, h in enumerate(rows):
            taps[i, :len(h)] = h
        leaves.append((Leaf(taps, counts, lags=rng.integers(0, 40, ntemplates), node_id=name), rows))
    band = (int(20.0 * SEARCH_N / RATE), int(900.0 * SEARCH_N / RATE))
    inner = Inner(np.ones(1, np.float32), children=[leaves[0][0]], node_id="identity")
    root = Root(np.ones(SEARCH_N // 2 + 1, np.complex64), band, children=[inner, leaves[1][0]],
                profile=profiles, node_id="root")
    return root, {leaf.node_id: rows for leaf, rows in leaves}


def _search_inputs(rng, taps):
    """Two channels of two blocks of real noise, each holding signals of both leaves' templates
    inside the valid span, one block apart or more. Returns the inputs and the signals by
    (leaf, block, channel)."""
    inputs, signals = {}, {}
    for channel in ("H1", "L1"):
        spectra = []
        for block in range(2):
            x = _noise(rng, SEARCH_N, analytic=False)
            taken = []
            for leaf, rows in taps.items():
                placed = []
                for t in rng.permutation(len(rows))[:2].tolist():
                    free = [a for a in range(SEARCH_VALID[0] + 500, SEARCH_VALID[1] - 500, 97)
                            if all(abs(a - p) >= 4096 for p in taken)]
                    at, snr = int(rng.choice(free)), float(rng.uniform(9, 40))
                    _inject(x, rows[t], at, snr, float(rng.uniform(0, 2 * np.pi)))
                    taken.append(at)
                    placed.append((t, at, snr))
                signals[(leaf, block, channel)] = placed
            spectra.append(np.fft.rfft(x).astype(np.complex64))
        inputs[channel] = BlockInput(spectra, [SEARCH_VALID] * 2, lambda root, block: 1.0 / SEARCH_N)
    return inputs, signals


def _search_windows(signals):
    """Where each leaf is searched: everywhere, except leaf A nowhere in block 1 of L1 and
    leaf B only around its signals in block 0."""
    def windows(leaf, block, channel, extra):
        if leaf.node_id == "A" and block == 1 and channel == "L1":
            return []
        if leaf.node_id == "B" and block == 0:
            return [(at - 400 - extra, at + 400 + extra) for _, at, _ in signals[("B", block, channel)]]
        return None
    return windows


def _run_search(search, inputs, windows):
    got = {}

    def on_peaks(ctx):
        for channel in ctx.channels:
            got[(ctx.leaf.node_id, ctx.chunk, channel)] = type(ctx.peaks[channel])(
                *(np.array(f, copy=True) for f in ctx.peaks[channel]))
    search.run(inputs, windows=windows, on_peaks=on_peaks)
    return got


def test_a_search_with_hierarchical_leaves_owes_the_flat_leaves_peaks(monkeypatch):
    """A HierarchicalSearch whose leaves are hierarchical banks -- two channels with their own
    noise profiles, leaves skipped or narrowed by a windows callable, per-template lags, one
    leaf below an inner node -- owes, for every leaf, block and channel, the peaks of the
    same search with flat leaves; run twice on one search and once on a new one, it gives
    the same peaks each time. It fails if a leaf runs another channel's profile, another
    leaf's or block's parent series, or windows not its own; if a buffer the search reuses
    across blocks or runs holds an earlier one's values; or if a skipped leaf reports."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(17)
    profiles = {"H1": (_inspiral_power(20.0, 900.0), DELTA_F),
                "L1": (_inspiral_power(30.0, 700.0, -2.0) * np.where(FREQS < 64, 4.0, 1.0), DELTA_F)}
    root, taps = _search_tree(rng, profiles)
    inputs, signals = _search_inputs(rng, taps)
    windows = _search_windows(signals)
    options = dict(false_dismissal=1e-3, binsize=512)
    hier = HierarchicalSearch([root], threshold=5.5, leaf_options=options)
    flat = _run_search(HierarchicalSearch([root], threshold=5.5,
                                          leaf_options=dict(options, engine="flat")), inputs, windows)
    first = _run_search(hier, inputs, windows)
    runs = [first, _run_search(hier, inputs, windows),
            _run_search(HierarchicalSearch([root], threshold=5.5, leaf_options=options), inputs, windows)]
    leaves = {leaf.node_id: leaf for leaf in hier._leaves_below(root)}
    assert sorted(flat) == sorted((leaf, block, channel) for leaf in "AB" for block in (0, 1)
                                  for channel in ("H1", "L1"))
    for key, want in sorted(flat.items()):
        leaf, block, channel = key
        what = "leaf %s, block %d, %s" % key
        for run in runs:
            assert sorted(run) == sorted(flat), what
        if windows(leaves[leaf], block, channel, 0) == []:
            assert all(len(run[key].snr) == 0 for run in runs) and len(want.snr) == 0, what
            continue
        spans = windows(leaves[leaf], block, channel, 0) or [SEARCH_VALID]
        bank = hier.leaf_bank(root, leaves[leaf], channel)
        bank.use_profile(channel)
        _assert_owed(first[key], want, signals[key], spans, 512, 0, _exact(bank), what)
        for run in runs[1:]:
            _same_peaks(run[key], first[key], what + ", run again")


# ---- 6. the reference ----------------------------------------------------------------------------

def test_a_loud_signal_does_not_depend_on_the_reference(monkeypatch):
    """The reference's amplitude cancels (docs/hierarchical.md): scaled by any factor it gives
    the same calibration (chain, tier thresholds, direct-refine window) and every peak it
    gave. And whichever reference shape a detector's noise gives -- another low-frequency
    cutoff, upper cutoff or slope, a notched line, a low-frequency excess -- the loud peaks
    are owed: a reference moves the gates, never past a loud signal. It fails if the
    calibration reads the reference's scale, or if some shape's chain or thresholds dismiss
    loud pairs."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(19)
    taps = _synthetic_taps(rng, sorted(int(c) for c in rng.integers(200, 800, 10)), False)
    binsize = 256
    series, signals = _signals(rng, taps, 60000, 4096, 6, analytic=True)
    flat = _bank(taps, "flat", 5.5, binsize).filter_series(series)
    # (one block size: a bank choosing its own prices every size, a calibration each)
    hier = lambda reference: _bank(taps, "hier", 5.5, binsize, reference, fft_lengths=[2048])
    calibration = lambda bank: [g.plan._resolve()[:2] + (g.plan._resolve().direct_hw,)
                                for g in bank._groups]
    base = hier(_inspiral_power())
    want = base.filter_series(series)
    for scale in (1e-30, 3.7, 1e12):
        scaled = hier(scale * _inspiral_power())
        assert calibration(scaled) == calibration(base), "reference times %g" % scale
        _same_peaks(scaled.filter_series(series), want, "reference times %g" % scale)
    notch = np.where((FREQS > 55) & (FREQS < 65), 0.0, 1.0)
    for name, reference in (("cutoff 15 Hz", _inspiral_power(15.0)),
                            ("cutoff 40 Hz", _inspiral_power(40.0)),
                            ("upper cutoff 500 Hz", _inspiral_power(high=500.0)),
                            ("slope -2", _inspiral_power(slope=-2.0)),
                            ("slope -3", _inspiral_power(slope=-3.0)),
                            ("a line notched", _inspiral_power() * notch),
                            ("4x below 64 Hz", _inspiral_power() * np.where(FREQS < 64, 4.0, 1.0))):
        bank = hier(reference)
        _assert_owed(bank.filter_series(series), flat, signals, [(0, len(series))], binsize,
                     _edge(taps), _exact(bank), name)


@pytest.mark.parametrize("fft_lengths", [[2048], None], ids=["n=2048", "priced-size"])
@pytest.mark.parametrize("series_kind", ["real", "two-sided", "analytic"])
def test_real_filters_find_their_own_signals(monkeypatch, series_kind, fft_lengths):
    """Real taps on a real series, or on a complex one with power at both signs of
    frequency: half of a signal's output power is at negative frequencies, where the gates
    do not look, so the gates are calibrated for the half they see. On an analytic series
    the bank was told of, they see all of it. Either way every signal of the bank's own
    templates at nearly twice the threshold is found as the flat engine finds it, at a
    given block size and at the size the bank prices as cheapest. At the given size the
    gates also dismiss most pairs (0.26 to 0.43 refined; a bank that expects half the
    power it gets finds everything by refining 0.99 of them). With a real bank's reference taken as lying wholly in the positive half,
    19 to 22 of these 120 signals were dismissed."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(5)
    taps = _synthetic_taps(rng, sorted(int(c) for c in rng.integers(300, 800, 8)), False)
    analytic = series_kind == "analytic"
    hier = _bank(taps, "hier", 5.5, 256, _inspiral_power(), fft_lengths=fft_lengths,
                 analytic=analytic)
    flat = _bank(taps, "flat", 5.5, 256, analytic=analytic)
    draw = np.random.default_rng(9)

    def near(results, t, at):
        keep = (results.template_indices == t) & (abs(results.sample_indices - at) <= 3)
        return np.abs(results.snr[keep]).max() if keep.any() else None

    found = 0
    for _ in range(6):
        x = draw.standard_normal(100000)
        if series_kind == "two-sided":
            x = (x + 1j * draw.standard_normal(100000)) / np.sqrt(2)
        signals = []
        for k in range(20):
            t, at, amplitude = int(draw.integers(8)), 2000 + 4800 * k, float(draw.uniform(10, 12))
            h = taps[t]
            phase = np.exp(2j * np.pi * draw.random()) if series_kind == "two-sided" else 1.0
            x[at - len(h) // 2:at - len(h) // 2 + len(h)] += amplitude * phase * h
            signals.append((t, at))
        if analytic:
            x = _analytic(x)
        x = x.astype(np.complex64 if np.iscomplexobj(x) else np.float32)
        got, want = hier.filter_series(x), flat.filter_series(x)
        for t, at in signals:
            loud = near(want, t, at)
            assert loud is not None and loud >= 8.0, (t, at, loud)
            assert near(got, t, at) == pytest.approx(loud, rel=1e-4), (t, at, loud)
            found += 1
    assert found == 120
    rates = [group.plan.refine_rate for group in hier._groups if group.is_hier]
    if fft_lengths:
        # (at the priced size the blocks are long enough that each holds a loud signal)
        rates = [group.plan.refine_rate for group in hier._groups if group.is_hier]
        assert rates and max(rates) < 0.6, rates
