"""Batches of time-domain filtering calls: how several banks' jobs run as one.

TimeDomainFilterBank.filter_series_many runs its jobs through _run_batch, which hands each
kind of job to the path that takes many at once (follow-up windows, single-template calls,
sparse CPU jobs) and runs the rest in turn. TimeDomainFilterBank.correlate_and_filter_many
runs a hierarchical search's middle correlations and the leaf jobs that read them as one
table, or (with tile_bytes) in time tiles of multi-detector cohorts. The step tables these
run (their compiling, the tiled cascade's schedule, and their runs) are in _steps; the CPU
path of single-template calls is in _followup_cpu.

time_domain imports this module last and its batch methods call into it; this module reads
time_domain's helpers, and calls _steps and _followup_cpu through the modules
(_steps.<name>, _followup_cpu.<name>), which never import this module.
"""
from collections import OrderedDict
import numpy as np
import time

from . import _settings
from . import _trial
from ._choice import _AUTOTUNE_LOCK, _autotune_enabled, playing
from ._filter import MatchedFilter
from ._results import _Deferred, _EMPTY_FILTER_RESULTS, _PeaksBatch, _PeaksJob, _assemble_jobs
from ._windows import _normalize_windows, _window_bin_phases
from .time_domain import TimeDomainFilterBank, _SAME_PROFILE, _host_copy, _settle_device_writes
from . import _banktrial
from . import _followup_cpu
from . import _gpuhost
from . import _steps
from ._gpuexec import fused
from .device import parse as _parse_device


#: Identifies one filter_series_many batch to the plans it defers.
_BATCH_TOKEN = 0


def _fuse_close(jobs):
    """Fuse this batch's submissions (_gpuexec.fused) where it has GPU banks: the batch's
    close, or None. Always: pinned at production length, unfused batches were 3-17% slower on
    the 8060S, RENOIR and Iris Xe (2026-10-30; replays of a short run on an idle device had
    timed unfused faster, which the device trial that chose it locked)."""
    if not any(_parse_device(b.device).kind == "gpu" for b, _, _ in jobs
               if hasattr(b, "device")):
        return None
    return fused()


def _trials_decided(leaf_jobs):
    """Adopt the block sizes the leaf banks' joint trials have decided; False while a bank's
    trial is still playing (its calls must run one by one to be timed)."""
    if not leaf_jobs or playing() or not _autotune_enabled():
        return True
    for l_bank, _, l_kw in leaf_jobs:
        if (l_kw or {}).get("template_index") is not None or not getattr(l_bank, "_in_trial", False):
            continue
        if getattr(l_bank, "_readers", 0):
            return False                 # a hook is reading its last results: it stays as it is
        t_key = _banktrial._trial_key(l_bank)
        win = _banktrial._bank_lock(l_bank)
        if win is not None:
            l_bank._lock_arm(win)
            continue
        tr = _trial.trial(t_key, l_bank._joint_arms)
        if len(tr.live()) < 2:
            with _AUTOTUNE_LOCK:
                tr.choice.lock(_trial.DEFAULT)
        if tr.winner is not None:
            l_bank._lock_arm(tr.winner)
            continue
        return False
    return True


def _run_batch(jobs, wait, corr=None):
    """filter_series_many's batch, once, with the GPU settings in force (_settings). corr:
    correlation calls on CPU banks that the batch's CPU every-template calls follow in one
    table (_cpu_sparse_batch's ``corr``), run before any of the batch's calls; default none."""
    global _BATCH_TOKEN
    _BATCH_TOKEN += 1
    # The deferred submissions may also be fused where a GPU driver batches them (Vulkan:
    # one command buffer runs every job's forward transforms, then every job's first
    # tier, ..., one barrier per phase; _gpuexec.fused): the device trial's setting.
    close = _fuse_close(jobs)
    out = [None] * len(jobs)
    # Single-template (follow-up) calls on a GPU bank, per template group: one forward
    # dispatch and one submission for all of them instead of a few submissions each.
    done = _items_batch(jobs, out)
    done |= _cpu_sparse_batch(jobs, out, skip=done, corr=corr)
    done |= _followup_cpu._cpu_single_td_batch(jobs, out, skip=done)
    try:
        for j, (bank, series, kw) in enumerate(jobs):
            if j in done:
                continue
            bank._defer, bank._queue_offset = _BATCH_TOKEN, j
            try:
                out[j] = bank.filter_series(series, **(kw or {}))
            finally:
                bank._defer, bank._queue_offset = 0, 0
    finally:
        if close is not None:
            close()
    # The jobs whose peaks the extension assembles when asked: all in one call, by whichever
    # is asked first (_results._PeaksBatch).
    assembled = [r for r in out if isinstance(r, _PeaksJob)]
    if len(assembled) > 1:
        _PeaksBatch(assembled)
    if not wait:
        return [r if isinstance(r, _Deferred) else _Deferred(lambda r=r: r) for r in out]
    return [r.result() if isinstance(r, _Deferred) else r for r in out]


def _items_batch(jobs, out):
    """Run eligible single-template GPU jobs of a batch together; returns their indices."""
    cands = []
    side = device = None
    for j, (bank, series, kw) in enumerate(jobs):
        kw = kw or {}
        ti = kw.get("template_index")
        if (ti is None or bank.engine != 'hier' or _parse_device(bank.device).kind != 'gpu'
                or set(kw) - {"windows", "binsize", "threshold", "template_index"}):
            continue
        ti = int(ti)
        if ti < 0 or ti >= bank.n_templates:
            continue
        ser = series                     # widened only for the items path, below
        if getattr(ser, "ndim", 1) != 1:
            continue
        bank._groups
        g, ti_local = bank._template_map[ti]
        aligned = kw.get("binsize") is not None or bank.binsize is not None
        bs = int(kw["binsize"]) if kw.get("binsize") is not None else (bank.binsize or g.n)
        if bs < 1:
            continue
        thr = bank.threshold if kw.get("threshold") is None else float(kw["threshold"])
        if not np.isfinite(thr):
            continue
        # Where the batch runs: the device trial's side (_settings "single"); a batch's
        # jobs on another device run per call.
        if side is None:
            device = str(bank.device)
            side = _settings.setting("single", device)
        elif str(bank.device) != device:
            continue
        cands.append((j, bank, g, ser, kw, bs, thr, aligned, ti_local, ti))
    if not cands:
        return set()
    done = set()
    if side == "cpu":
        cpu_idx = {c[0] for c in cands}
        done |= _followup_cpu._cpu_single_td_batch(
            jobs, out, skip=set(range(len(jobs))) - cpu_idx, force_cpu=True)
        for j in sorted(cpu_idx - done):
            bank = jobs[j][0]
            bank._single_force = "cpu"
            try:
                out[j] = bank.filter_series(jobs[j][1], **(jobs[j][2] or {}))
            finally:
                del bank._single_force
            done.add(j)
        return done
    # Threshold-0 follow-ups: every group's items as listed entries, all in one
    # submission (_gpuhost.submit_followups). None (past what the device path takes):
    # the per-group path below.
    fast = [c[0] for c in cands if c[6] == 0.0]
    if fast:
        collect = _gpuhost.submit_followups([jobs[j] for j in fast])
        if collect is not None:
            # Submitted, not waited on: each job's result is read when asked for, so a
            # caller collecting later (filter_series_many(wait=False)) never waits here.
            for i, j in enumerate(fast):
                out[j] = _Deferred(lambda c=collect, i=i: c()[i])
                done.add(j)
            cands = [c for c in cands if c[0] not in done]
            if not cands:
                return done
    groups = {}
    for j, bank, g, ser, kw, bs, thr, aligned, ti_local, ti in cands:
        S = len(ser)
        W = _normalize_windows(kw.get("windows"), S)
        if W.shape[0] == 0:
            out[j] = _EMPTY_FILTER_RESULTS
            done.add(j)
            continue
        bstarts, bws, bwe = bank._window_layout(g, W, S)
        if bstarts.size == 0:
            out[j] = _EMPTY_FILTER_RESULTS
            done.add(j)
            continue
        # The window's bins (filter_series): each block's phase on its window's grid.
        ph = _window_bin_phases(W, bstarts, bws, bs) if aligned else None
        groups.setdefault((id(bank), id(g), bs, thr, aligned), []).append(
            (j, bank, g, ser, bstarts, bws, bwe, ti_local, ti, W, ph))
    if not groups:
        return done
    fast_ok = sorted(
        m[0] for (_, _, _, thr, _), members in groups.items() if thr == 0.0
        for m in members
        if _gpuhost._followup_job_ok(m[1], m[2], m[3], m[4])
    )
    if fast_ok:
        collect = _gpuhost.submit_followups([jobs[j] for j in fast_ok])
        if collect is not None:
            for i, j in enumerate(fast_ok):
                out[j] = _Deferred(lambda c=collect, i=i: c()[i])
                done.add(j)
            groups = {
                k: [m for m in v if m[0] not in done]
                for k, v in groups.items()
            }
            groups = {k: v for k, v in groups.items() if v}
    # Submit every template group's items, then collect: a backend that can leaves each
    # submission in flight (wait=False), so the device runs them back to back.
    submitted = []
    for (_, _, bs, thr, _), members in groups.items():
        g = members[0][2]
        if bs >= g.n:
            continue
        plan = g.get_flat_plan()
        res = plan._items_gpu([(_host_copy(ser, np.complex64), st, ws, we, tl, ph)
                               for _, _, _, ser, st, ws, we, tl, _, _, ph in members],
                              bs, thr, wait=False) if hasattr(plan, "_items_gpu") else None
        if res is not None:
            submitted.append((bs, members, res))
    # Every member's peaks assembled in one extension call (_core.assemble_peaks): a member
    # without bin phases as one call per bin count gives them (each count's blocks in turn,
    # in increasing count); a phased window as one filter_series call, peaks by block then
    # bin, its partial bins merged into their window bins.
    assembled = []
    for bs, members, res in submitted:
        res = res()
        for (j, bank, g, ser, st, ws, we, tl, ti, W, ph), (idx, val) in zip(members, res):
            counts = ((we - ws + bs - 1) // bs).astype(np.int64) if ph is None else None
            job = _PeaksJob([(np.array([ti], np.int64), st, counts, g.n,
                              (np.ascontiguousarray(idx), np.ascontiguousarray(val)))],
                            None if ph is None else np.ascontiguousarray(W[:, 0], np.int64),
                            () if ph is None else (bs,))
            assembled.append((j, job))
            done.add(j)
    if assembled:
        _assemble_jobs([job for _, job in assembled])
        for j, job in assembled:
            out[j] = job._value
    return done


def _cpu_sparse_batch(jobs, out, skip=None, pre_jobs=None, corr=None):
    """Run the CPU every-template calls of a batch as compiled leaf steps, in one C call: a
    hierarchical bank's at or above its threshold as gated steps, and a flat bank's or a call
    below a hierarchical bank's threshold as flat steps; with ``corr``, after correlation calls
    in the same table and the same C call.

    The calls' steps are compiled once per call shape (_compile_steps) and kept by the first
    call's bank under a key of every call's bank, layout, profile, series length, kind and
    stride, windows, bin size and threshold (and the correlation calls' key). A run binds the
    series, runs the steps (_core.HMFTable.run) and hands each call the slice of the peak arena
    that is its FilterResults.

    Parameters
    ----------
    jobs : sequence of tuple or None
        ``(bank, series, kwargs)`` batch items when ``pre_jobs`` is None.
    out : list
        Output results, written at each handled job's index.
    skip : set of int, optional
        Job indices already handled earlier in the batch.
    pre_jobs : list of tuple, optional
        ``(job_index, bank, ser, W, cache_key, binsize, eff_threshold)`` items normalised by
        ``filter_series``.
    corr : tuple, optional
        ``(calls, scales)``: correlation calls on CPU banks as _cpu_correlate takes them, run
        before any leaf call (the leaf series may be rows of their outputs). Default None.
        They always run, in the table or, where no leaf call compiles, on their own.

    Returns
    -------
    set of int
        Indices of the jobs whose FilterResults were written into ``out``.
    """
    done = set()
    calls = []
    if pre_jobs is not None:
        for j, bank, ser, W, cache_key, binsize, eff_threshold in pre_jobs:
            calls.append((j, bank, ser, W, cache_key, binsize, eff_threshold, _SAME_PROFILE))
    else:
        skip = skip or set()
        for j, (bank, series, kw) in enumerate(jobs):
            if j in skip:
                continue
            call = _steps._leaf_call(j, bank, series, kw)
            if call is _EMPTY_FILTER_RESULTS:
                out[j] = _EMPTY_FILTER_RESULTS
                done.add(j)
            elif call is not None:
                calls.append(call)
    corr_calls, corr_scales = corr if corr is not None else ((), None)
    # A leaf series the bank read through a copy made now, of memory a correlation call
    # writes, would be read stale: the correlation calls then run first, on their own.
    if corr_calls and jobs is not None and any(
            isinstance(jobs[c[0]][1], np.ndarray) and not np.may_share_memory(c[2], jobs[c[0]][1])
            and any(np.may_share_memory(jobs[c[0]][1], cc[5]) for cc in corr_calls)
            for c in calls):
        _cpu_correlate(corr_calls, corr_scales)
        return done | _cpu_sparse_batch(jobs, out, skip)
    if (not calls or getattr(MatchedFilter.run_series, '__qualname__', '')
            != 'MatchedFilter.run_series'):
        if corr_calls:
            _cpu_correlate(corr_calls, corr_scales)
        return done

    compiled = _steps._call_steps(calls, corr_calls, corr_scales)
    if compiled is None:
        if corr_calls:
            _cpu_correlate(corr_calls, corr_scales)
        return done
    slot_of = {c[0]: c[2] for c in calls}
    results, _ = _steps._run_steps(
        compiled, [c[1] for c in corr_calls] + [slot_of[j] for j, _, _ in compiled.calls],
        [c[5] for c in corr_calls] if corr_calls else None,
        None if corr_scales is None else [np.empty(0, np.float32) if s is None else s
                                          for s in corr_scales])
    for (j, _, _), res in zip(compiled.calls, results):
        out[j] = res
        done.add(j)
    return done


def _cpu_correlate(calls, scales=None):
    """Run correlation calls on CPU banks as correlation steps, in one C call.

    The steps of a call shape are compiled once (_compile_steps) and kept by the first call's
    bank under a key of every call's bank, layout, series length and kind, windows, support,
    rows and whether it is scaled; a run binds the series, outputs and scale vectors and runs
    every step (_core.HMFTable.run), which writes every output sample the calls' windows and
    supports ask for.

    Parameters
    ----------
    calls : sequence of tuple
        ``(bank, series, windows, support, rows, out)``: as _compile_steps takes them, with
        ``out`` the call's ``(rows, len(series))`` C-contiguous complex64 output.
    scales : sequence, optional
        Per call None or a float32 vector with one scale per output row. Default None: no
        call is scaled.

    Returns
    -------
    float
        The seconds the steps spent in the extension.
    """
    scaled = (False,) * len(calls) if scales is None else tuple(s is not None for s in scales)
    compiled = _steps._memo_steps(calls[0][0].__dict__.setdefault("_compiled_steps", OrderedDict()),
                                  (_steps._corr_key(calls, scaled), ()), ((), calls, scaled))
    _, seconds = _steps._run_steps(
        compiled, [c[1] for c in calls], [c[5] for c in calls],
        None if scales is None else [np.empty(0, np.float32) if s is None else s
                                     for s in scales])
    return seconds


def _correlate_jobs(corr_jobs, indices, corr_times):
    """``bank.correlate_series(series, **kwargs)`` for the (bank, series, kwargs) jobs at
    indices, in order: consecutive jobs on CPU banks as the correlation steps of one table
    (one C call, _cpu_correlate), any other job by its own call. A job whose series may lie in
    the output of an earlier job of the batch starts a new batch, so it reads that output
    written. Each job's wall seconds go into corr_times at its index; a batch's are shared
    evenly between its jobs."""
    batch, batch_scales, batch_index = [], [], []

    def flush():
        if batch:
            t0 = time.perf_counter()
            _cpu_correlate(batch, batch_scales if any(s is not None for s in batch_scales)
                           else None)
            share = (time.perf_counter() - t0) / len(batch)
            for ci in batch_index:
                corr_times[ci] += share
            batch.clear()
            batch_scales.clear()
            batch_index.clear()

    for ci in indices:
        bank, series, kw = corr_jobs[ci]
        kw = kw or {}
        if not (set(kw) <= _steps._CORR_KEYS) or not bank._correlates_on_cpu():
            flush()
            t0 = time.perf_counter()
            bank.correlate_series(series, **kw)
            corr_times[ci] += time.perf_counter() - t0
            continue
        if isinstance(series, np.ndarray) and any(np.may_share_memory(series, call[5])
                                                  for call in batch):
            flush()
        t0 = time.perf_counter()
        call, row_scales = _steps._corr_call(bank, series, kw)
        corr_times[ci] += time.perf_counter() - t0
        batch.append(call)
        batch_scales.append(row_scales)
        batch_index.append(ci)
    flush()


def _untiled_batch(corr_jobs, corr_indices, leaf_jobs, leaf_indices, corr_times):
    """The correlation jobs at corr_indices, in order, then the leaf jobs at leaf_indices as
    one filter_series_many batch: the results of the leaf jobs, in order. Where every
    correlation job is on a CPU bank, the leaf banks' trials are decided and every leaf job
    runs on the CPU, the correlation calls and the batch's every-template calls are the steps
    of one table, run by one C call (_run_batch with ``corr``); otherwise the jobs are
    correlated (_correlate_jobs), then filtered. The correlation jobs' seconds go into
    corr_times at their indices: their preparation, and the seconds the correlation steps
    spent in the extension shared evenly."""
    sub_jobs = [leaf_jobs[j] for j in leaf_indices]
    calls, scales = [], []
    t0 = time.perf_counter()
    for ci in corr_indices:
        bank, series, kw = corr_jobs[ci]
        kw = kw or {}
        # A job off the CPU, or whose series may lie in an earlier job's output (its copy
        # would be made before that output is written), is correlated by _correlate_jobs.
        if (not (set(kw) <= _steps._CORR_KEYS) or not bank._correlates_on_cpu()
                or (isinstance(series, np.ndarray)
                    and any(np.may_share_memory(series, call[5]) for call in calls))):
            calls = None
            break
        call, row_scales = _steps._corr_call(bank, series, kw)
        calls.append(call)
        scales.append(row_scales)
    if (calls is None or not _trials_decided(sub_jobs)
            or any(_parse_device(b.device).kind != "cpu" for b, _, _ in sub_jobs)):
        _correlate_jobs(corr_jobs, corr_indices, corr_times)
        return TimeDomainFilterBank.filter_series_many(sub_jobs, wait=True) if sub_jobs else []
    prepared = time.perf_counter() - t0
    corr0 = _steps.CORR_COMPUTE_SECONDS
    if not sub_jobs:
        _cpu_correlate(calls, scales if any(s is not None for s in scales) else None)
        results = []
    else:
        results = _run_batch(sub_jobs, True,
                             (calls, scales if any(s is not None for s in scales) else None))
    share = (prepared + _steps.CORR_COMPUTE_SECONDS - corr0) / max(1, len(calls))
    for ci in corr_indices:
        corr_times[ci] += share
    return results


def _chunk_steps(corr_jobs, leaf_jobs, lanes=()):
    """The steps of a search chunk's correlation jobs, their lane copies and the leaf jobs that
    read them, compiled into one table: (the compiled steps, the series they bind, the outputs
    they write), or None where not every job is in it (a job off the CPU, a trial undecided, a
    leaf job the leaf steps do not run or with no window, a series read through a copy of
    memory a correlation writes). The correlation jobs run in order, so a job may read an
    earlier job's output in place (an inner node's complex row, filtered by its own inner
    children), or a real lane of it through its series, which a lane copy fills first
    (``lanes``: ``(job, source job, source row, part, runs)`` as _compile_steps takes them).
    Running them (_run_steps) gives what correlating the jobs in order, filling each lane's
    series as the copy does, and then filtering the leaf jobs (filter_series_many) gives, in
    the order of leaf_jobs."""
    if not _trials_decided(leaf_jobs):
        return None
    corr_calls, corr_scales = [], []
    for bank, series, kw in corr_jobs:
        kw = kw or {}
        if not (set(kw) <= _steps._CORR_KEYS) or not bank._correlates_on_cpu():
            return None
        call, row_scales = _steps._corr_call(bank, series, kw)
        # a copy of an earlier job's output, made now, would be read stale
        if (isinstance(series, np.ndarray) and not np.may_share_memory(call[1], series)
                and any(np.may_share_memory(series, cc[5]) for cc in corr_calls)):
            return None
        corr_calls.append(call)
        corr_scales.append(row_scales)
    calls = []
    for j, (bank, series, kw) in enumerate(leaf_jobs):
        call = _steps._leaf_call(j, bank, series, kw)
        if (call is None or call is _EMPTY_FILTER_RESULTS
                or (isinstance(series, np.ndarray) and not np.may_share_memory(call[2], series)
                    and any(np.may_share_memory(series, cc[5]) for cc in corr_calls))):
            return None
        calls.append(call)
    if not calls or (getattr(MatchedFilter.run_series, '__qualname__', '')
                     != 'MatchedFilter.run_series'):
        return None
    scales = corr_scales if any(sc is not None for sc in corr_scales) else None
    compiled = _steps._call_steps(calls, corr_calls, scales, lanes)
    if compiled is None or len(compiled.calls) != len(calls):
        return None
    return (compiled, [c[1] for c in corr_calls] + [c[2] for c in calls],
            [c[5] for c in corr_calls])


def correlate_and_filter_many(corr_jobs, leaf_jobs, wait=True, timings=None,
                              tile_bytes=None, retain_radius=None,
                              retain_threshold=None):
    """TimeDomainFilterBank.correlate_and_filter_many, which documents it."""

    eff_tile_bytes = 0 if tile_bytes is None else int(tile_bytes)
    if retain_radius is not None:
        retain_radius = int(retain_radius)
        if retain_radius < 0:
            raise ValueError("retain_radius must be non-negative")
    eff_ret_thr = 0.0 if retain_threshold is None else float(retain_threshold)

    def _run_untiled():
        corr_times = [0.0] * len(corr_jobs)
        t_0 = time.perf_counter()
        if wait:
            res = _untiled_batch(corr_jobs, range(len(corr_jobs)), leaf_jobs,
                                 range(len(leaf_jobs)), corr_times)
        else:
            _correlate_jobs(corr_jobs, range(len(corr_jobs)), corr_times)
            res = (TimeDomainFilterBank.filter_series_many(leaf_jobs, wait=wait)
                   if leaf_jobs else [])
        if timings is not None:
            timings["correlate_per_job"] = corr_times
            timings["correlate"] = sum(corr_times)
            timings["filter"] = max(0.0, time.perf_counter() - t_0 - sum(corr_times))
            timings["ephemeral_used"] = False
        return res

    if not corr_jobs:
        return _run_untiled()

    # A leaf bank whose block-size trial is still playing runs untiled
    if not _trials_decided(leaf_jobs):
        return _run_untiled()

    if not wait or eff_tile_bytes <= 0:
        return _run_untiled()
    if any(_parse_device(b.device).kind != "cpu" for b, _, _ in corr_jobs):
        return _run_untiled()
    if any(_parse_device(b.device).kind != "cpu" for b, _, _ in leaf_jobs):
        return _run_untiled()

    leaf_by_corr, _ = _steps._leaves_by_producer(corr_jobs, leaf_jobs)
    screened_out, cohorts = _steps._tiling_cohorts(corr_jobs, leaf_by_corr)
    # No cohort can run tiled: every job untiled, the correlations and the leaves in one table.
    if not cohorts:
        return _run_untiled()
    _settle_device_writes()
    cascade = _steps._cascade_steps(corr_jobs, leaf_jobs, screened_out, cohorts, eff_tile_bytes,
                                    retain_radius, eff_ret_thr)
    if cascade is None:
        return _run_untiled()

    # The table: the untiled correlations, the cohorts' schedules, the untiled leaves.
    corr_times = [0.0] * len(corr_jobs)
    t_0 = time.perf_counter()
    if cascade.before:
        _correlate_jobs(corr_jobs, cascade.before, corr_times)
    results, corr_seconds = _steps._run_steps(cascade.steps, cascade.series, cascade.outs,
                                              cascade.scales, cascade.tiles)
    out_results = [None] * len(leaf_jobs)
    for j in cascade.empty:
        out_results[j] = _EMPTY_FILTER_RESULTS
    for (j, _, _), res in zip(cascade.steps.calls, results):
        out_results[j] = res
    # the leaf jobs the steps do not run, in leaf job order
    if cascade.leftover:
        for j, res in zip(cascade.leftover, TimeDomainFilterBank.filter_series_many(
                [leaf_jobs[j] for j in cascade.leftover], wait=True)):
            out_results[j] = res
    in_table = [ci for ci in range(len(corr_jobs)) if ci not in set(cascade.before)]
    for ci in in_table:
        corr_times[ci] += corr_seconds / len(in_table)
    if timings is not None:
        timings["correlate_per_job"] = corr_times
        timings["correlate"] = sum(corr_times)
        timings["filter"] = max(0.0, time.perf_counter() - t_0 - sum(corr_times))
        timings["ephemeral_used"] = cascade.ephemeral
    return out_results
