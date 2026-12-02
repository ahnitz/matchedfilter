"""Results in flight on a GPU context stay readable until their caller collects them.

Run on the simulated driver (tests/sim_driver.py)."""
import numpy as np
import pytest

import sim_driver
from matchedfilter import _gpu_cache, _gpuexec, _gpuhost


class _ItemsKernel:
    """Stands in for the follow-up kernel: writes 7 to every output."""

    def run(self, groups, places, words, listed):
        spec, tmpl, index, value, entries, args = places
        count = int(sim_driver._array(args, np.uint32, 1)[0])
        sim_driver._array(index, np.int32, count * words[3])[:] = 7
        sim_driver._array(value, np.complex64, count * words[3])[:] = 7 + 7j


class _Context(sim_driver.Context):
    def _x_has_kernel(self, name, n):
        return name == "items" or super()._x_has_kernel(name, n)

    def _x_kernel(self, name, n, consts=None):
        return _ItemsKernel() if name == "items" else super()._x_kernel(name, n, consts)


def test_followups_in_flight_survive_the_eviction_of_their_record(monkeypatch):
    """A follow-up submission is collected later by its caller. If its record is evicted in
    between (a cleared cache, memory pressure, a freed layout) and the memory is written by
    the next tenant, the caller still gets the follow-up's own results: the eviction
    collects them first. (The collector read the next tenant's bytes.)"""
    n, nbins, rows = 256, 4, 3
    ctx = _Context()
    series = ctx.empty_shared((4096,))
    series[:] = 1
    group = dict(n=n, nbins=nbins, rows=np.arange(rows, dtype=np.uint32),
                 entries=np.zeros((rows, 6), np.uint32), tstage=np.zeros((1, n), np.complex64),
                 alloc=series, bs=n, nser=series.size, code=0)
    monkeypatch.setattr(_gpuhost, "followup_layout", lambda jobs, c: ([group], "layout"))
    monkeypatch.setattr(_gpuexec, "assemble_followups", lambda layout, read: read(group))
    collect = ctx.submit_followups([None])
    ctx._evict_all()
    capacity = max(64, (1 << 19) // n)
    value_bytes = -(-capacity * nbins * 8 // 16) * 16
    tenant = ctx._x_alloc(value_bytes + capacity * nbins * 4, readback=True)
    tenant.write(np.full((value_bytes + capacity * nbins * 4) // 4, -5, np.int32))
    index, value = collect()
    assert np.all(index == 7) and np.all(value == 7 + 7j)
    assert collect()[0] is index                         # and again, the same results


def test_a_result_whose_run_failed_is_an_error_for_its_caller_too():
    """A result in flight can be collected early by someone else (a later call reusing its
    buffers, an eviction). If its run fails then, that collector gets the error, and the
    result's own caller gets an error when it asks -- not None."""
    ctx = sim_driver.Context()

    def failing():
        raise OSError("device lost")

    pending = ctx._track(failing)
    with pytest.raises(OSError):
        ctx._drain()                                     # the early collector
    with pytest.raises(RuntimeError, match="lost"):
        pending()
    assert isinstance(pending, _gpu_cache.Pending)


def test_one_failed_result_does_not_stop_the_others_being_collected():
    """Whatever frees or reuses device buffers first collects every result in flight
    (_drain). One whose run fails must not leave the later ones uncollected, reading
    buffers that are then freed: all are collected, and the first error is raised after."""
    ctx = sim_driver.Context()
    collected = []

    def failing():
        raise OSError("device lost")

    first = ctx._track(failing)
    second = ctx._track(lambda: collected.append("second") or "value")
    with pytest.raises(OSError):
        ctx._drain()
    assert collected == ["second"] and second() == "value"
    with pytest.raises(RuntimeError, match="lost"):
        first()


def test_a_readback_that_failed_when_taken_is_an_error_when_asked_for_again():
    """An assembly takes a result's readback directly (take). If waiting for it fails, the
    result raises when asked for again -- not None."""
    ctx = sim_driver.Context()

    def failing():
        raise OSError("device lost")

    pending = ctx._track(lambda: "unused", live=failing)
    with pytest.raises(OSError):
        pending.take()
    with pytest.raises(RuntimeError, match="lost"):
        pending()
