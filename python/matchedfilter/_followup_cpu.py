"""The CPU path of single-template (follow-up) calls: each call as its template group's
single-template step of a table (_core.HMFTable), one C call per batch.

A template group's step (_single_step) is made once and kept by the group; a call's arguments
are checked and normalised (_single_td_job) and bound to its group's step, a batch's calls in
one table (_cpu_single_td_batch, which filter_series_many's batches run) or one call on its
group's own table (_cpu_single_td_one, which TimeDomainFilterBank.filter_series runs). The
seconds the extension spends are added to _steps.STEP_COMPUTE_SECONDS.

What this module may import: the modules below the bank (_core, _filter, _results, _windows,
device), _steps, and time_domain's helpers, which it reads after time_domain's body has run
(time_domain imports this module last, with _batches). It never imports _batches, which calls
it through the module (_followup_cpu.<name>), as time_domain does; code here calls its own
names through the module's globals, so a test that patches a name on this module reaches
every caller.
"""
from collections import OrderedDict
import math
import numpy as np
import weakref

from . import _core
from . import _steps
from ._filter import MatchedFilter
from ._results import FilterResults, _EMPTY_FILTER_RESULTS
from ._windows import _normalize_windows
from .time_domain import _settle_device_writes
from .device import parse as _parse_device


def _single_step(bank, g):
    """Template group g as a single-template step takes it, made once and kept by the group:
    the tuple ``_core.HMFTable`` compiles a single-template step from.

    The group's own arrays (its template indices, taps and counts) are referenced, not copied.
    A template with taps (the bank's taps at the data's rate, as the group keeps them) has its
    spectrum made from them in the extension when a call needs it, into a slot of the group's
    store of template spectra (``_core.SpectrumStore``: up to ``min(T, 256)`` slots, each
    allocated when a template first takes it, the least recently used given up first), which
    every table compiled from the group shares; a template never asked for holds nothing. Any
    other template's spectrum (a resampled bank's, or one whose taps do not fit a block) is
    made here once, with the group's full spectra.

    Parameters
    ----------
    bank : TimeDomainFilterBank
        The bank that owns the group.
    g : _TemplateGroup
        The template group.

    Returns
    -------
    tuple
        ``(n, step, c_bad, template indices, taps, counts, spectra, spectrum rows, store)``:
        the group's block geometry and its templates' indices in the bank's input; its taps
        and their counts (or None); the spectra given (or None) and per template its row in
        them (-1: made from taps); the group's SpectrumStore (or None).
    """
    step = g.__dict__.get("_single_step")
    if step is not None:
        return step
    nt = len(g.template_indices)
    src = (g._row_source.__defaults__[0]
           if getattr(g._row_source, "__defaults__", None) else None)
    taps = counts = spectra = spectrum_rows = store = None
    given = np.arange(nt)
    if (bank.rate_ratio == 1.0 and isinstance(src, dict) and "taps" in src
            and "counts" in src):
        counts = np.ascontiguousarray(src["counts"], dtype=np.int64)
        taps = src["taps"]
        if taps.dtype not in (np.float32, np.complex64) or not taps.flags.c_contiguous:
            taps = np.ascontiguousarray(
                taps, dtype=np.complex64 if np.iscomplexobj(taps) else np.float32)
        # a template whose taps do not fit a block has its spectrum given
        given = np.flatnonzero((counts < 1) | (counts > g.n))
        store = _core.SpectrumStore(min(nt, 256), g.n)
    if given.size:
        spectra = np.array(g.full_spectra(given), dtype=np.complex64, copy=True, order="C")
        spectrum_rows = np.full(nt, -1, dtype=np.int64)
        spectrum_rows[given] = np.arange(given.size)
    step = g._single_step = (g.n, g.n_valid, g.c_bad,
                             np.ascontiguousarray(g.template_indices, dtype=np.int64), taps,
                             counts, spectra, spectrum_rows, store)
    return step


def _single_td_job(bank, series, windows, binsize, threshold, ti, force_cpu):
    """One single-template call as a single-template step binds it: the call's arguments,
    checked and normalised; nothing is compiled.

    Parameters
    ----------
    bank : TimeDomainFilterBank
        The bank.
    series : ndarray
        The series, as the caller passed it.
    windows, binsize, threshold
        As :meth:`TimeDomainFilterBank.filter_series` takes them.
    ti : int
        The template, as indexed in the bank's input.
    force_cpu : bool
        True runs a GPU bank's call too (its call shape's lock chose the CPU side).

    Returns
    -------
    tuple or FilterResults or None
        ``(g, call)``: the template's group and the call's bound arguments ``(series, row,
        windows, binsize, aligned, threshold)``, which ``_core.HMFTable.run`` takes after the
        step's index; the empty result when the window holds no sample; None when a
        single-template step does not run this call.
    """
    if bank.engine not in ("hier", "flat"):
        return None
    if not force_cpu and _parse_device(bank.device).kind != "cpu":
        return None
    ti = int(ti)
    if ti < 0 or ti >= bank.n_templates:
        return None
    thr = float(bank.threshold if threshold is None else threshold)
    if not math.isfinite(thr):
        return None

    bank._groups
    g, row = bank._template_map[ti]
    if bank.engine == "flat":
        p_flat = g._plan
        if p_flat is not None and (
            "run_series" in p_flat.__dict__
            or getattr(type(p_flat).run_series, "__qualname__", "") != "MatchedFilter.run_series"
        ):
            return None
    aligned = binsize is not None or bank.binsize is not None
    bs = int(binsize) if binsize is not None else (bank.binsize or g.n)
    if bs < 1:
        return None

    # A float32 series (contiguous, or one lane of a complex one) and a contiguous complex64
    # one are read in place; anything else as the bank reads it.
    if not (isinstance(series, np.ndarray) and series.ndim == 1
            and ((series.dtype == np.float32 and series.strides in ((4,), (8,)))
                 or (series.dtype == np.complex64 and series.flags.c_contiguous))):
        series = bank._input_series(series)
        if series.ndim != 1:
            return None
        if not (series.flags.c_contiguous
                or (series.dtype == np.float32 and series.strides == (8,))):
            series = np.ascontiguousarray(series)

    S = int(series.size)
    if windows is None:
        if S <= 0:
            return _EMPTY_FILTER_RESULTS
        W = (0, S)
    elif (type(windows) is slice and (windows.step is None or windows.step == 1)
          and (windows.start is None or type(windows.start) is int)
          and (windows.stop is None or type(windows.stop) is int)):
        v0, v1, _ = windows.indices(S)
        if v1 <= v0:
            return _EMPTY_FILTER_RESULTS
        W = (v0, v1)
    else:
        W = _normalize_windows(windows, S)
        if W.shape[0] == 0:
            return _EMPTY_FILTER_RESULTS
    return g, (series, row, W, bs, aligned, thr)


def _cpu_single_td_batch(jobs, out, skip=None, force_cpu=False):
    """Run a batch's single-template CPU calls as the single-template steps of one table, in
    one C call.

    The table has a step per template group the calls filter, compiled once per set of groups
    (a group's own table for one group, else kept by the first call's bank); each call binds
    its template, series, windows, bin size and threshold.

    Parameters
    ----------
    jobs : sequence of tuple
        Sequence of ``(bank, series, kwargs)`` batch items.
    out : list
        Output result list populated at each handled job index.
    skip : set of int, optional
        Job indices already handled earlier in the batch.
    force_cpu : bool, optional
        When True, run GPU-bank jobs whose batch trial selected the CPU side.

    Returns
    -------
    set of int
        Indices of jobs whose ``FilterResults`` were written into ``out``.
    """
    if getattr(MatchedFilter.run_series, "__qualname__", "") != "MatchedFilter.run_series":
        return set()

    done = set()
    skip = skip or set()
    calls, call_jobs, sources, step_of = [], [], [], {}

    # Each call's arguments, bound to its group's step.
    for j, (bank, series, kw) in enumerate(jobs):
        if j in skip:
            continue
        kw = kw or {}
        ti = kw.get("template_index")
        if ti is None or (set(kw) - {"windows", "binsize", "threshold", "template_index", "profile"}):
            continue
        job = _single_td_job(bank, series, kw.get("windows"), kw.get("binsize"),
                             kw.get("threshold"), ti, force_cpu)
        if job is None:
            continue
        if job is _EMPTY_FILTER_RESULTS:
            out[j] = job
            done.add(j)
            continue
        g, call = job
        step = step_of.get(id(g))
        if step is None:
            step = step_of[id(g)] = len(sources)
            sources.append((bank, g))
        calls.append((step,) + call)
        call_jobs.append(j)
    # One call is still a batch: a call at a time takes this path too (filter_series), so a
    # call gives the same peaks alone, among other kinds of call, or with others like it.
    if not calls:
        return done

    # The table: a lone group's own, else one kept by the first bank for this set of groups.
    if len(sources) == 1:
        bank, g = sources[0]
        table = g.__dict__.get("_single_table")
        if table is None:
            table = g._single_table = _core.HMFTable((), (), 0, (_single_step(bank, g),))
    else:
        key = tuple(step_of)
        memo = sources[0][0].__dict__.setdefault("_single_tables", OrderedDict())
        held = memo.get(key)
        if held is not None and all(ref() is g for ref, (_, g) in zip(held[1], sources)):
            memo.move_to_end(key)
            table = held[0]
        else:
            table = _core.HMFTable((), (), 0, tuple(_single_step(b, g) for b, g in sources))
            memo[key] = (table, [weakref.ref(g) for _, g in sources])
            while len(memo) > 8:
                memo.popitem(last=False)

    # Settle any pending device writes once before reading host/shared buffers in C.
    _settle_device_writes()
    offs_b, ti_b, si_b, snr_b, bs_b, bl_b, _, _, kernel, _ = table.run((), calls)
    _steps.STEP_COMPUTE_SECONDS += kernel
    offs = np.frombuffer(offs_b, dtype=np.int64)
    columns = (np.frombuffer(ti_b, dtype=np.int64), np.frombuffer(si_b, dtype=np.int64),
               np.frombuffer(snr_b, dtype=np.complex64), np.frombuffer(bs_b, dtype=np.int64),
               np.frombuffer(bl_b, dtype=np.int64))
    for k, j in enumerate(call_jobs):
        p0, p1 = int(offs[k]), int(offs[k + 1])
        out[j] = (_EMPTY_FILTER_RESULTS if p0 == p1
                  else FilterResults(*(c[p0:p1] for c in columns)))
        done.add(j)
    return done


def _cpu_single_td_one(bank, series, windows, binsize, threshold, ti, force_cpu=False):
    """One single-template call as its group's single-template step, without building a
    batch around it (a search's follow-ups come one call at a time: PeaksContext.refilter):
    what :func:`_cpu_single_td_batch` gives for the one call.

    The group's table is compiled at its first call and kept by the group; a call binds its
    template, series, windows, bin size and threshold and runs it.

    Parameters
    ----------
    bank : TimeDomainFilterBank
        The bank.
    series : ndarray
        The series.
    windows, binsize, threshold
        As :meth:`TimeDomainFilterBank.filter_series` takes them.
    ti : int
        The template, as indexed in the bank's input.
    force_cpu : bool, optional
        True runs a GPU bank's call too (its call shape's lock chose the CPU side). Default
        False.

    Returns
    -------
    FilterResults or None
        The peaks, or None when a single-template step does not run this call.
    """
    if getattr(MatchedFilter.run_series, "__qualname__", "") != "MatchedFilter.run_series":
        return None
    job = _single_td_job(bank, series, windows, binsize, threshold, ti, force_cpu)
    if job is None or job is _EMPTY_FILTER_RESULTS:
        return job
    g, (ser, row, W, bs, aligned, thr) = job
    table = g.__dict__.get("_single_table")
    if table is None:
        table = g._single_table = _core.HMFTable((), (), 0, (_single_step(bank, g),))
    _settle_device_writes()
    _, ti_b, si_b, snr_b, bs_b, bl_b, _, _, kernel, _ = table.run(
        (), ((0, ser, row, W, bs, aligned, thr),))
    _steps.STEP_COMPUTE_SECONDS += kernel
    if not si_b:
        return _EMPTY_FILTER_RESULTS
    return FilterResults(np.frombuffer(ti_b, dtype=np.int64), np.frombuffer(si_b, dtype=np.int64),
                         np.frombuffer(snr_b, dtype=np.complex64),
                         np.frombuffer(bs_b, dtype=np.int64), np.frombuffer(bl_b, dtype=np.int64))
