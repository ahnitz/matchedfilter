"""Batched single-template calls (a search's follow-ups) on a GPU backend: each call's
FilterResults must be its own, equal to the same call made alone."""
import numpy as np
import pytest

from conftest import assert_same_follow_up
from matchedfilter import TimeDomainFilterBank


def _banks(monkeypatch, device, nbanks=2, seed=91):
    from test_time_domain import _whitened_inspiral_bank
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(seed)
    banks = []
    for _ in range(nbanks):
        counts = list(rng.integers(200, 400, 33))
        taps, w, df = _whitened_inspiral_bank(rng, counts)
        b = TimeDomainFilterBank(taps, tap_counts=counts, engine='hier', threshold=4.5,
                                 false_dismissal=1e-3, device=device, fft_lengths=[2048],
                                 binsize=2048)
        b.set_reference(w, delta_f=df)
        banks.append(b)
    return rng, banks


def _device_followup_backends():
    """Every GPU backend the machine runs: CUDA where present, and the default GPU (a
    hardware Vulkan or Metal device that runs a filter, conftest.usable_gpu)."""
    out = []
    try:
        from matchedfilter import _cuda
        if _cuda.enumerate_devices()[0]:
            out.append("cuda:0")
    except Exception:                                  # noqa: BLE001
        pass
    from conftest import usable_gpu
    dev = usable_gpu()
    if dev is not None and dev not in out:
        out.append(dev)
    return out


@pytest.mark.parametrize("device", _device_followup_backends() or ["none"])
def test_batched_single_template_calls_own_their_results(device, monkeypatch):
    """Single-template calls batched by filter_series_many equal the same calls made one by
    one. A call whose window splits into bin-count groups defers its first group and may run
    a later one synchronously (a grouped flat call over more blocks than one batch); that
    result is held until the batch is built, so it must not be the plan's reused output
    buffers (_sbuf), which the next call of the same shape on the plan overwrites. The
    aliasing returned a later follow-up's peaks for an earlier one (the intermittent
    test_device_followups_equal_the_host_rule failure: the batch size there comes from a
    measured policy). Here a small batch budget forces the synchronous group every call."""
    if device == "none":
        pytest.skip("no GPU backend")
    # the per-call path, not the items batch
    from matchedfilter import _batches
    monkeypatch.setattr(_batches, "_items_batch", lambda jobs, out: set())
    rng, banks = _banks(monkeypatch, device, nbanks=1)
    bank = banks[0]
    g = bank._groups[0]
    plan = g.get_single_plan(0)
    if getattr(plan, "_gpu", None) is None:
        pytest.skip("single-template calls run on the host")
    # Four blocks per batch: a follow-up window's middle blocks (two window groups, one bin
    # count) exceed it and run synchronously; its edge blocks (other bin counts) defer.
    plan._series_batch_bytes = 4 * (8 * g.n + 4 + 12 * 64)
    S = 1 << 17
    rows = bank.empty_shared((2, S))
    for r in rows:
        r[:] = (rng.standard_normal(S) + 1j * rng.standard_normal(S)).astype(np.complex64)
    # Windows whose layout is an edge block (its own bin count) then seven blocks of one bin
    # count over two window groups: the edge block defers, the seven run synchronously.
    from matchedfilter.time_domain import _normalize_windows
    centres = []
    for c0 in range(10000, S - 10000, 7):
        st, ws, we = TimeDomainFilterBank._window_layout(
            g, _normalize_windows(slice(c0 - 6000, c0 + 6000), S), S)
        bc = (we - ws + 60) // 61
        last = bc == bc.max()
        if (len(np.unique(bc)) == 2 and int(last.sum()) == 7
                and len(set(zip(ws[last].tolist(), we[last].tolist()))) == 2):
            centres.append(c0)
    assert len(centres) >= 8
    centres = centres[::max(1, len(centres) // 8)][:8]
    jobs = [(bank, rows[k % 2], dict(windows=slice(c0 - 6000, c0 + 6000), binsize=61,
                                     threshold=0.0, template_index=(5 * k) % 33))
            for k, c0 in enumerate(centres)]
    got = TimeDomainFilterBank.filter_series_many(jobs)
    for (b, x, kw), r in zip(jobs, got):
        want = b.filter_series(x, **kw)
        for f in want._fields:
            np.testing.assert_array_equal(getattr(want, f), getattr(r, f))


@pytest.mark.parametrize("layout", ["floats", "lane"])
@pytest.mark.parametrize("device", _device_followup_backends() or ["none"])
def test_device_followups_read_a_real_series_in_place(device, layout, monkeypatch):
    """Device follow-ups on a real series lying in device memory -- contiguous floats, or one
    lane of a complex row (a real-real-complex hierarchy's middle output) -- read it in
    place through the forward's sample layout and equal the same calls made one by one."""
    if device == "none":
        pytest.skip("no GPU backend")
    from matchedfilter import _gpuhost
    rng, banks = _banks(monkeypatch, device, nbanks=1, seed=95)
    bank = banks[0]
    S = 1 << 17
    if layout == "floats":
        buf = bank.empty_shared((2 * S,)).view(np.float32).reshape(4, S)
        rows = [buf[1], buf[2]]
    else:
        buf = bank.empty_shared((2, S))
        rows = [buf[0].real, buf[1].imag]
    for r in rows:
        r[:] = rng.standard_normal(S).astype(np.float32)
    taken = []
    orig = _gpuhost.submit_followups
    monkeypatch.setattr(_gpuhost, "submit_followups",
                        lambda js: (lambda c: taken.append(c is not None) or c)(orig(js)))
    jobs = []
    for k in range(6):
        c0 = int(rng.integers(20000, S - 20000))
        jobs.append((bank, rows[k % 2], dict(windows=slice(c0 - 3000, c0 + 3100), binsize=61,
                                             threshold=0.0, template_index=(7 * k) % 33)))
    got = TimeDomainFilterBank.filter_series_many(jobs)
    assert taken == [True], "the device follow-up path was not taken"
    for (b, x, kw), r in zip(jobs, got):
        want = b.filter_series(np.array(x), **kw)
        assert_same_follow_up(want, r)


@pytest.mark.parametrize("device", _device_followup_backends() or ["none"])
def test_batched_follow_ups_choose_their_device_by_batch(device, monkeypatch, tmp_path):
    """With autotuning, where a batch's single-template jobs run is a dimension of the device
    trial (_banktrial._gpu_batch), played on the batches: both the device (batched
    follow-ups) and per-call CPU plans run the first batches, and one is kept. The per-call
    choice times a lone call, which a batch never makes, and consulted a shape it never
    recorded, so it once kept every batch off the device."""
    if device == "none":
        pytest.skip("no GPU backend")
    from matchedfilter import time_domain as td
    rng, banks = _banks(monkeypatch, device, nbanks=1, seed=97)
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    monkeypatch.delenv("MF_SINGLE_DEVICE", raising=False)
    monkeypatch.setenv("MF_COST_FILE", str(tmp_path / "costs.json"))
    from matchedfilter import _choice
    monkeypatch.setattr(_choice, "_CHOICES", {})     # this test's choices only
    bank = banks[0]
    S = 1 << 17
    rows = bank.empty_shared((2, S))
    for r in rows:
        r[:] = (rng.standard_normal(S) + 1j * rng.standard_normal(S)).astype(np.complex64)
    sides = []
    orig = td._settings.setting
    monkeypatch.setattr(td._settings, "setting", lambda name, device=None, default=None: (lambda r: (
        sides.append(r) if name == "single" else None) or r)(orig(name, device, default)))
    # Batches until the device trial locks, at most its own limit (Choice.limit: its rounds'
    # cap) and a confirmation, however noisy the timings.
    batches = 0
    while True:
        trial = next(iter(_choice.of_kind("gpu-single").values()), None)
        if trial is not None and (trial.winner is not None or batches > 2 * trial.limit + 4):
            break
        assert batches < 100, "the device trial was never made"
        batches += 1
        jobs = []
        for k in range(6):
            c0 = int(rng.integers(20000, S - 20000))
            jobs.append((bank, rows[k % 2], dict(windows=slice(c0 - 3000, c0 + 3100),
                                                 binsize=61, threshold=0.0,
                                                 template_index=int(rng.integers(0, 33)))))
        got = TimeDomainFilterBank.filter_series_many(jobs)
        for (b, x, kw), r in zip(jobs, got):
            want = b.filter_series(x, **kw)
            np.testing.assert_array_equal(want.sample_indices, r.sample_indices)
            np.testing.assert_allclose(r.snr, want.snr, rtol=1e-4,
                                       atol=1e-4 * np.abs(want.snr).max())
    assert {"gpu", "cpu"} <= set(sides), sides                  # both played
    assert trial.winner in trial.candidates and "single=cpu" in trial.candidates
    assert len(trial.samples["default"]) >= trial.minimum or trial.winner == "default"


@pytest.mark.parametrize("device", _device_followup_backends() or ["none"])
def test_a_follow_up_leaves_the_bank_call_layout_kept(device, monkeypatch):
    """A follow-up's windows are laid out without replacing the layout the group keeps for
    the bank's own calls: the next bank call over the same windows lays nothing out again.
    Through the kept layout, half the leaf calls of a pycbc GPU job laid their blocks out
    again after each follow-up."""
    if device == "none":
        pytest.skip("no GPU backend")
    rng, banks = _banks(monkeypatch, device, nbanks=1)
    bank = banks[0]
    x = (rng.standard_normal(40000) + 1j * rng.standard_normal(40000)).astype(np.complex64)
    lay = []
    real = TimeDomainFilterBank._window_layout
    monkeypatch.setattr(TimeDomainFilterBank, "_window_layout",
                        staticmethod(lambda g, W, S, **kw: lay.append(W.tobytes())
                                     or real(g, W, S, **kw)))
    W = slice(3000, 37000)
    first = bank.filter_series(x, windows=W)
    bank.filter_series(x, windows=slice(10000, 12000), template_index=3)
    n = len(lay)
    again = bank.filter_series(x, windows=W)
    assert len(lay) == n
    np.testing.assert_array_equal(again.sample_indices, first.sample_indices)
