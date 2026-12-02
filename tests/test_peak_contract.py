"""What a peak promises a caller, checked on every peak of a call.

A caller that follows a peak up (a signal-consistency test, a refined time) asks the bank
for the template's block length and filter and correlates the series block again. For that
to be the peak's own correlation:

* the bank's block length for the template is the peak's ``block_lengths``;
* the peak's offset in its block lies where the template's output is valid (no wrap-around);
* the filter times the block's transform, transformed back, is the peak's ``snr`` at that
  offset, the block read as zeros past the end of the series;
* the peak lies inside the call's windows.

Each case below is one engine, one kind of taps and one way of calling."""
import numpy as np
import pytest

from matchedfilter.time_domain import TimeDomainFilterBank, template_valid

RATE = 2048.0
LENGTH = 1 << 16
COUNTS = [301, 333, 420, 512, 640, 777, 850, 900]


def _bank(engine, complex_taps, seed=11):
    """Eight inspiral-like filters (real, or their analytic versions), as one bank."""
    rng = np.random.default_rng(seed)
    df = 1.0 / 16
    f = np.arange(int(RATE / 2 / df) + 1) * df
    power = np.where((f > 20) & (f < 900), np.maximum(f, 1.0) ** (-7.0 / 3), 0.0)
    taps = []
    for count in COUNTS:
        ff = np.fft.rfftfreq(count, 1 / RATE)
        spectrum = np.sqrt(np.interp(ff, f, power)) * np.exp(2j * np.pi * rng.random(ff.size))
        if complex_taps:
            full = np.zeros(count, np.complex128)
            full[:ff.size] = 2 * spectrum
            h = np.fft.ifft(full)
            taps.append((h / np.linalg.norm(h)).astype(np.complex64))
        else:
            h = np.fft.irfft(spectrum, count)
            taps.append((h / np.linalg.norm(h)).astype(np.float32))
    options = dict(engine=engine, threshold=5.5, binsize=256)
    if engine == "hier":
        options["false_dismissal"] = 0.001
    bank = TimeDomainFilterBank(taps, tap_counts=COUNTS, **options)
    if engine == "hier":
        bank.set_reference(power, delta_f=df)
    return bank, rng


def _series(rng, complex_series):
    """Noise with loud bursts in the middle and at both ends, so peaks exist everywhere a
    window can reach."""
    if complex_series:
        x = ((rng.standard_normal(LENGTH) + 1j * rng.standard_normal(LENGTH)) / np.sqrt(2))
        x = x.astype(np.complex64)
    else:
        x = rng.standard_normal(LENGTH).astype(np.float32)
    for at in (700, 30000, LENGTH - 700):
        burst = 40 * np.exp(1j * np.linspace(0, 30, 400))
        x[at - 200:at + 200] += burst.astype(x.dtype) if complex_series else burst.real.astype(x.dtype)
    return x


def _assert_peaks_describe_their_blocks(bank, series, results, windows):
    assert len(results.snr) > 0
    series = np.asarray(series)
    for i, t, start, n, snr in zip(results.template_indices.tolist(), results.sample_indices.tolist(),
                                   results.block_starts.tolist(), results.block_lengths.tolist(),
                                   results.snr):
        assert bank.get_block_length(i) == n
        first, last = template_valid([bank.tap_counts[i]], n, tap_sample_rate=bank.tap_sample_rate,
                                     data_sample_rate=bank.data_sample_rate)[0]
        assert first <= t - start < last
        block = np.zeros(n, np.complex128)
        part = series[max(start, 0):start + n]
        block[max(start, 0) - start:max(start, 0) - start + len(part)] = part
        again = np.fft.ifft(np.fft.fft(block) * bank.get_filter_f(i))[t - start]
        assert abs(again - snr) <= 2e-4 * abs(snr)
        assert any(a <= t < b for a, b in windows)


WHOLE = [(0, LENGTH)]
SPLIT = [(0, 9000), (20000, 41000), (60000, LENGTH)]         # touching both ends of the series


@pytest.mark.parametrize("windows", [WHOLE, SPLIT], ids=["whole", "split"])
@pytest.mark.parametrize("complex_taps", [False, True], ids=["real-taps", "complex-taps"])
@pytest.mark.parametrize("engine", ["flat", "hier"])
def test_every_peak_is_the_correlation_of_its_block(monkeypatch, engine, complex_taps, windows):
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    bank, rng = _bank(engine, complex_taps)
    series = _series(rng, complex_series=not complex_taps)
    results = bank.filter_series(series, windows=windows)
    _assert_peaks_describe_their_blocks(bank, series, results, windows)


@pytest.mark.parametrize("engine", ["flat", "hier"])
def test_peaks_of_two_jobs_of_one_bank_and_of_a_single_template_call(monkeypatch, engine):
    """The same holds for each job of a batch that names one bank twice (two detectors), and
    for a call of one template (a follow-up)."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    bank, rng = _bank(engine, complex_taps=False)
    first, second = _series(rng, True), _series(rng, True)
    for series, results in zip((first, second), TimeDomainFilterBank.filter_series_many(
            [(bank, first, dict(windows=SPLIT)), (bank, second, dict(windows=WHOLE))])):
        _assert_peaks_describe_their_blocks(bank, series, results,
                                            SPLIT if series is first else WHOLE)
    single = bank.filter_series(first, windows=[(29000, 31000)], template_index=3)
    assert set(single.template_indices.tolist()) == {3}
    _assert_peaks_describe_their_blocks(bank, first, single, [(29000, 31000)])


CHAINS = ["64", "128", "256", "512", "64,128", "64,256", "128,256", "128,512", "256,512",
          "64,128,256", "64,256,512"]


@pytest.mark.parametrize("complex_taps", [False, True], ids=["real-taps", "complex-taps"])
@pytest.mark.parametrize("chain", CHAINS)
def test_every_gate_chain_gives_the_loud_peaks_of_the_flat_engine(monkeypatch, chain, complex_taps):
    """Which chain of screening tiers a hierarchical bank runs is chosen by cost, from
    timings, so it differs between machines and runs. Whatever the chain, the peaks well
    above threshold -- where no gate may dismiss -- are those of the flat engine, which
    computes everything: the same samples, the same SNR. Each chain is forced in turn, so
    every one is exercised on every machine the suite runs on."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    flat, rng = _bank("flat", complex_taps)
    series = _series(rng, complex_series=not complex_taps)
    want = flat.filter_series(series, windows=WHOLE)
    monkeypatch.setenv("MF_CHAIN_FORCE", chain)
    bank, _ = _bank("hier", complex_taps)
    got = bank.filter_series(series, windows=WHOLE)
    forced = tuple(int(b) for b in chain.split(","))
    assert all(tuple(g.plan._resolve().chain) == forced for g in bank._groups if g.is_hier)

    def loud(results):
        keep = np.abs(results.snr) >= 8.0
        order = np.lexsort((results.sample_indices[keep], results.template_indices[keep]))
        return (list(zip(results.template_indices[keep][order].tolist(),
                         results.sample_indices[keep][order].tolist())), results.snr[keep][order])

    (want_at, want_snr), (got_at, got_snr) = loud(want), loud(got)
    assert len(want_at) > 20
    assert got_at == want_at
    np.testing.assert_allclose(got_snr, want_snr, rtol=1e-4)
    _assert_peaks_describe_their_blocks(bank, series, got, WHOLE)


@pytest.mark.parametrize("count", [512, 511])
def test_a_peak_reads_half_the_template_to_each_side(count):
    """Which series samples a peak at sample t depends on: the template's centre tap is tap
    count // 2, so the peak reads the count // 2 samples before t and the
    count - 1 - count // 2 after it, and no others. A caller that pads or checks support
    around a window (a search's refilter) relies on exactly this, for even and odd lengths."""
    rng = np.random.default_rng(3)
    taps = rng.standard_normal(count).astype(np.float32)
    bank = TimeDomainFilterBank([taps], tap_counts=[count], engine="flat", threshold=0.0,
                                binsize=1)
    series = (rng.standard_normal(8192) + 0j).astype(np.complex64)
    t, before, after = 4000, count // 2, count - 1 - count // 2

    def value(changed):
        x = series.copy()
        x[changed] += 100.0
        return bank.filter_series(x, windows=[(t, t + 1)]).snr[0]

    base = bank.filter_series(series, windows=[(t, t + 1)]).snr[0]
    # a change of 100 at a sample the peak reads moves it by 100 times that sample's tap (the
    # first tap for the earliest sample read, the last for the latest); at a sample it does
    # not read, by the transform's rounding only
    assert abs(value(t - before) - base) == pytest.approx(100 * abs(taps[0]), abs=1e-3)
    assert abs(value(t + after) - base) == pytest.approx(100 * abs(taps[-1]), abs=1e-3)
    assert abs(value(t - before - 1) - base) < 1e-3 and abs(value(t + after + 1) - base) < 1e-3
