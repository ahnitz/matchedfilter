"""TimeDomainFilterBank: Ingest raw time-domain filters, dynamically partition by length,
automatically select optimal FFT block sizes, and filter continuous series."""

from collections import OrderedDict
import itertools
import collections.abc as _abc
from typing import Any, Optional, Sequence, Union, Tuple, List, Dict
import threading
import weakref
import sys
import time
import numpy as np
from . import _calibration, _config
from . import _settings, _trial
from ._choice import _autotune_enabled, playing, _log_autotune
from ._results import FilterResults, _EMPTY_FILTER_RESULTS  # noqa: F401  (public here)
from ._windows import MAX_BINSIZE, _SHORT_CALL, _fewest_blocks, _normalize_windows, _window_layout, _window_bin_phases
# The bank's layout planning lives in _layout.
from ._layout import _corr_partition, _partition_templates
from ._hierarchical import HOLDS
from ._taps import tap_rows, tap_spectra
from . import _core
from . import _held
# The bank's joint trial and its batches' device trials live in _banktrial.
from . import _banktrial
from ._results import _CallParts, _PeaksJob, _Deferred
from ._filter import _from_any, _automatic_series_layout
from ._shared import containing_samples, shared_buffer, shared_view
from . import _layout, gatechain
from ._gatedraws import ProfileClass
from . import device as _device


def reference_profile(template, psd, f_low, f_high, delta_f) -> np.ndarray:
    """The expected signal power spectrum |h|^2 / S (float64) on the template's frequency
    grid, zero below f_low, above f_high (when positive) and where S is not positive: the
    profile set_reference takes, for a template and a noise spectrum."""
    h = np.asarray(template)
    S = np.asarray(psd)
    m = min(len(h), len(S))
    w = np.zeros(m, dtype=np.float64)
    good = S[:m] > 0
    w[good] = (np.abs(h[:m][good]) ** 2) / S[:m][good]
    f = np.arange(m) * float(delta_f)
    w[f < float(f_low)] = 0.0
    if f_high and float(f_high) > 0:
        w[f > float(f_high)] = 0.0
    return w


def _settle_device_writes():
    """Wait for GPU writes left in flight (correlate_series(wait=False)) before a host
    read. Device consumers are ordered on the GPU, so only host readers wait."""
    for name in ('._mtlcompute', '._vkcompute', '._cudacompute'):
        mod = sys.modules.get(__package__ + name)
        if mod is not None and hasattr(mod, 'settle_all'):
            mod.settle_all()


def _page_aligned_empty(shape, dtype=np.complex64, page: int = 16384) -> np.ndarray:
    """np.empty, starting on a page boundary: unified-memory GPUs can then write into it
    in place (see _correlate_group). Costs at most one page."""
    dtype = np.dtype(dtype)
    nbytes = int(np.prod(shape)) * dtype.itemsize
    raw = np.empty(nbytes + page, dtype=np.uint8)
    off = (-raw.ctypes.data) % page
    return raw[off:off + nbytes].view(dtype).reshape(shape)


def _aligned_zeros(shape, dtype=np.complex64, align: int = 64) -> np.ndarray:
    """np.zeros starting on an align-byte boundary while keeping calloc zero-page backing."""
    dtype = np.dtype(dtype)
    nbytes = int(np.prod(shape)) * dtype.itemsize
    raw = np.zeros(nbytes + align, dtype=np.uint8)
    off = (-raw.ctypes.data) % align
    return raw[off:off + nbytes].view(dtype).reshape(shape)


#: Arrays of at least this many bytes that _mapped_zeros makes are mappings of their own (the
#: library's allocator, alloc.h's AP_MAP_MIN, which the plans' buffers use too).
_MAP_MIN = 128 << 10


def _mapped_zeros(shape, dtype=np.complex64) -> np.ndarray:
    """np.zeros, page aligned, and for _MAP_MIN bytes or more from the library's allocator
    (_core.Block): a mapping of its own, given back to the system when the last view of it
    dies -- or, during a budgeted run's blocks, kept for reuse with the plans' freed blocks
    (_core.map_keep).

    For the large buffers a search makes per run or per block (root outputs, the root batch's
    row slots, lane buffers). From the C library's heap, once glibc has raised its mapping
    threshold (to the size of any mapped block freed, up to 32 MiB), they would leave what
    they held resident and fragmented among the caller's allocations made meanwhile."""
    dtype = np.dtype(dtype)
    count = int(np.prod(shape))
    nbytes = count * dtype.itemsize
    if nbytes < _MAP_MIN:
        return _aligned_zeros(shape, dtype=dtype, align=16384)
    return np.frombuffer(_core.Block(nbytes), dtype=dtype, count=count).reshape(shape)


class _RecycledBuffer:
    """Array-interface owner keeping a backing uint8 buffer alive across all NumPy views."""
    __slots__ = ("__array_interface__", "_raw", "__weakref__")

    def __init__(self, raw: np.ndarray, off: int, shape: tuple, dtype: np.dtype):
        self._raw = raw
        self.__array_interface__ = {
            "shape": shape,
            "typestr": dtype.str,
            "data": (raw.ctypes.data + off, False),
            "version": 3,
        }


def _interval_runs(S: int, starts: np.ndarray, stops: np.ndarray) -> np.ndarray:
    """The union of [starts, stops) clipped to [0, S), as sorted disjoint (K, 2) runs.

    The set a boolean mask of length S would describe, without the S-long array: a
    2^20-sample mask costs a cumsum and a pass per use, and the middle stage needed three
    per group per call.
    """
    a = np.clip(np.asarray(starts, np.int64), 0, S)
    b = np.clip(np.asarray(stops, np.int64), 0, S)
    keep = b > a
    a, b = a[keep], b[keep]
    if a.size == 0:
        return np.empty((0, 2), np.int64)
    order = np.argsort(a, kind="stable")
    a, b = a[order], np.maximum.accumulate(b[order])
    # A run starts where a start lies beyond every earlier stop.
    new = np.ones(a.size, bool)
    new[1:] = a[1:] > b[:-1]
    first = np.flatnonzero(new)
    last = np.append(first[1:] - 1, a.size - 1)
    return np.stack([a[first], b[last]], axis=1)


def _intersect_runs(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Intersection of two sorted disjoint run lists (a merge walk: the lists are a few runs,
    where numpy's per-call cost exceeds the loop's)."""
    out = []
    i = j = 0
    while i < len(x) and j < len(y):
        a, b = max(x[i, 0], y[j, 0]), min(x[i, 1], y[j, 1])
        if a < b:
            out.append((a, b))
        if x[i, 1] < y[j, 1]:
            i += 1
        else:
            j += 1
    return np.asarray(out, np.int64).reshape(-1, 2)


#: Joint trials (_trial) of banks. A bank's arms: DEFAULT (its smallest single block size); the
#: whole bank at its next single size and at the model's priced layout ("n=4096", "n=model":
#: _BLOCK_TRIAL_RANKS candidate layouts in all); the Q15 screen both ways. (Each plan's chain is
#: its model's: see _trial.) Block
#: sizes are absolute candidates, smallest first: on a loaded Haswell node the model priced 4096
#: at 1.2x 2048 where it ran 1.6-1.95x, and fresh processes put 0-231 of test67's 323 banks on
#: 4096 (2026-10-25); ranked by its price, the candidates were its errors.
_BLOCK_TRIAL_RANKS = 3


def _small_blocks_fit(device):
    """Whether 1024-sample blocks are a candidate for a CPU bank above 1024 Hz: when a 2048
    block's pair working set -- its data and template spectra and the intermediate, 3 x 8n
    bytes, 48 KB -- fills the L1D. Then the valid-fraction rule takes 1024 wherever it keeps
    half of each block valid. Flat banks only: the hierarchical engine prices its own block
    sizes (_choose_layout). Measured 2026-10-24 on test27's fine banks (257-297 taps; 1024
    against 2048): Haswell and Zen 3 (32 KB) -10% / -11%, Ivy Bridge (32 KB) -15%, Zen 5
    (48 KB) -9%, an M2 (128 KB) +2.6%, which keeps 2048. Above 1024 Hz the candidates had started
    at 2048 since a decimation scheme removed on 2026-10-05; no measurement chose that. A
    GPU bank has no such rule: its block-size candidates are _gpu_small_blocks'."""
    try:
        if _device.parse(device).kind != "cpu":
            return False
    except (TypeError, ValueError):
        return False
    l1d = int(_core.l1d_bytes())
    return bool(l1d) and 3 * 8 * 2048 >= l1d


def _gpu_small_blocks(device, engine, binsize):
    """Whether 1024-sample blocks are a candidate for a GPU bank above 1024 Hz: for a
    hierarchical bank with a peak granularity, which measures its block size (the bank's
    joint trial, _choose_layout) rather than taking the valid-fraction rule. Excluding 1024
    there was no measurement's choice: offered it, the 8060S's trial took 1024 on the
    171,828-template BNS search (2026-11-25; 2048 and 1024 timed within 0.2% per call) and
    the pycbc job ran 98-102 s against 112-128 s at 2048, most of it the per-plan chain
    choice and clustering, which cost less at the smaller block."""
    try:
        if _device.parse(device).kind != "gpu":
            return False
    except (TypeError, ValueError):
        return False
    return engine == 'hier' and binsize is not None


def _default_block_sizes(data_sample_rate, analytic, engine, binsize, device):
    """The block sizes a bank built without fft_lengths may take: from 512 for a CPU
    hierarchical bank with a peak granularity; else from 1024 at or below 1024 Hz, for an
    analytic series, or where 1024-sample blocks fit the device (_small_blocks_fit,
    _gpu_small_blocks); else from 2048."""
    try:
        is_cpu = _device.parse(device).kind == "cpu"
    except (TypeError, ValueError):
        is_cpu = False
    if is_cpu and engine == 'hier' and binsize is not None:
        return (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536)
    if (data_sample_rate <= 1024.0 or analytic
            or (engine == 'flat' and _small_blocks_fit(device))
            or _gpu_small_blocks(device, engine, binsize)):
        return (1024, 2048, 4096, 8192, 16384, 32768, 65536)
    return (2048, 4096, 8192, 16384, 32768, 65536)


def _choice_sizes(candidate_ns, legacy_layout, max_block_length):
    """The candidates a bank may choose by cost: those up to max_block_length, or up to the
    largest size its valid-fraction layout (legacy_layout) already needs."""
    legacy_max = max(g[2] for g in legacy_layout[0]) if legacy_layout[0] else 0
    return tuple(n for n in candidate_ns if n <= max(int(max_block_length), legacy_max))


def _free_layouts(snapshots):
    """Free the plans of these candidate layouts (TimeDomainFilterBank snapshots no arm runs
    any more), on the device too: each group's plan is let go, and the GPU contexts they
    used drain and evict their caches, which LRU would evict only under pressure. A group
    whose plan was never made is left alone (reading its plan would make one)."""
    ctxs = {}
    released = False
    for snap in snapshots:
        for g in snap.get('_built') or []:
            plan = g.__dict__.get('_plan')
            ctx = getattr(plan, '_gpu', None)
            if ctx is not None:
                ctxs[id(ctx)] = ctx
            released = released or plan is not None
            g._plan = None
    for ctx in ctxs.values():
        ctx._drain()
        ctx._evict_all()
    if released:
        # compiled steps kept anywhere may still hold the plans let go here
        from . import _steps
        _steps.plans_released()


def _max_tiers(device) -> int:
    """Gate tiers the device's hierarchical engine executes (HierarchicalFilter._MAX_TIERS)."""
    from . import HierarchicalFilter
    return min(3, HierarchicalFilter._MAX_TIERS[_device.parse(device).kind])


#: "the profile in use": the default of the calls that take a profile (None is a profile's name).
_SAME_PROFILE = object()

#: The name the plans of a bank hold its profile named None under, when that is not the bank's
#: first profile (TimeDomainFilterBank._plan_profile).
_UNNAMED_PROFILE = "<profile None>"


class _OwnedReference(np.ndarray):
    """A read-only copy of a reference that the library made and alone holds: a search's copy
    of a root's profile, made once per root and channel (HierarchicalSearch.leaf_bank) and
    handed to every bank of that root and channel. Nothing can change it, so a reference cache
    takes it as it is, without a snapshot to compare it with."""


class _ReferenceCache:
    """Bounded derived profiles, invalidated when an input changes or dies.

    Setters compare an input with its saved values: an explicit setter must observe
    in-place edits. An input that cannot change (an _OwnedReference) has no saved values
    and is not compared. Filtering does no comparison or hashing. Weak references protect
    identity keys without retaining every PSD/template from a long search; the LRU
    also bounds snapshots and derived arrays while their inputs remain alive.
    """

    def __init__(self, max_entries=64, max_bytes=64 << 20):
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.entries = OrderedDict()
        self.nbytes = 0
        self._version = 0
        self._lock = threading.RLock()

    def _remove(self, key, version=None):
        with self._lock:
            entry = self.entries.get(key)
            if entry is not None and (version is None or entry[0] == version):
                self.nbytes -= entry[4]
                del self.entries[key]

    def get(self, key, sources):
        # array_equal releases the GIL; another bank's setter must not evict the
        # entry between its comparison and the LRU update.
        with self._lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            _, refs, snapshots, _, _ = entry
            if (len(sources) != len(refs)
                    or any(ref() is not source or (snapshot is not None
                                                   and not np.array_equal(np.asarray(source), snapshot))
                           for ref, source, snapshot in zip(refs, sources, snapshots))):
                self._remove(key)
                return None
            self.entries.move_to_end(key)
            return entry

    def put(self, key, sources, value):
        with self._lock:
            self._remove(key)
            self._version += 1
            version = self._version
            try:
                refs = tuple(weakref.ref(source, lambda _, k=key, v=version: self._remove(k, v))
                             for source in sources)
            except TypeError:
                return None         # non-weakrefable inputs (e.g. lists) work uncached
            # each input that can change is kept as a snapshot, to compare it with on a later get
            changeable = tuple(None if isinstance(source, _OwnedReference) else np.asarray(source)
                               for source in sources)
            values = value.values() if isinstance(value, dict) else (value,)
            nbytes = sum(a.nbytes for a in changeable if a is not None) + sum(
                a.nbytes for a in values if a is not None)
            if self.max_entries < 1 or nbytes > self.max_bytes:
                return None
            snapshots = tuple(None if a is None else a.copy() for a in changeable)
            while self.entries and (len(self.entries) >= self.max_entries
                                    or self.nbytes + nbytes > self.max_bytes):
                self._remove(next(iter(self.entries)))
            entry = (version, refs, snapshots, value, nbytes)
            self.entries[key] = entry
            self.nbytes += nbytes
            return entry


_REF_PROFILE_CACHE = _ReferenceCache()
#: id of a reference array found to hold power -> a weak reference to it (the entry goes
#: when the array does, so an id that is used again is not taken for it)
_REFERENCES_WITH_POWER = {}
_REF_BINNED_CACHE = _ReferenceCache()


#: The CPU's single-template plans, one per block length, shared by every group of that length
#: (_TemplateGroup.get_single_plan).
_SINGLE_CPU_PLANS: Dict[int, Any] = {}
_GROUP_SERIAL = itertools.count()


def _single_plan_blocks(n):
    """Blocks a CPU single-template plan of block length n filters per kernel call. One block
    per call left the kernels' batching unused: a follow-up window of 51,000 samples at
    n = 1024 took 0.81 ms a block at a time and 0.27 ms in batches of 32 (Zen 5, replay of a
    search's refilter calls, tools/bench_refilter.py). The batch is held to about 256 KB of
    block spectra, so it stays in the second-level cache."""
    return int(max(4, min(32, (1 << 15) // int(n))))


class _TemplateGroup:
    """Internal container for a homogeneous batch of templates sharing an FFT size."""

    def __init__(self, plan, n, template_indices, c_bad, n_valid, orig_taps_max, device=None,
                 plan_factory=None, kind=None, spectra_source=None, row_source=None,
                 stored_bins=None, taps=None):
        # A hierarchical plan is made up front (references and templates load into it); a flat or
        # correlation plan only when something first filters with it, so a bank kept for its
        # spectra and layout alone costs no plan memory.
        self._plan = plan
        self._plan_factory = plan_factory
        self.is_hier = plan_factory is None and getattr(plan, '_is_hierarchical', False)
        self.kind = kind
        self._spectra_source = spectra_source
        self._row_source = row_source
        self.taps = taps
        self.n = int(n)
        self._stored_bins = int(n if stored_bins is None else stored_bins)
        self.template_indices = np.asarray(template_indices, dtype=np.int64)
        self.c_bad = int(c_bad)
        self.n_valid = int(n_valid)
        self.orig_taps_max = int(orig_taps_max)
        self.device = device
        self.templates_loaded = False
        self._cached_layout: Optional[Tuple[Tuple[int, int, int], np.ndarray, np.ndarray, np.ndarray]] = None
        self._cached_single_layout = None       # the same for single-template calls
        self._serial = next(_GROUP_SERIAL)       # this group's name in shared plans' records
        self._flat_plan: Optional[Any] = None
        self._corr_plan: Optional[Any] = None

    #: Attributes holding arrays, or containers of them: the group's taps and indices, its
    #: block layouts, bin phases and correlation window layouts, and its fast-call records.
    _HELD_ARRAYS = ("template_indices", "_cached_layout",
                    "_cached_single_layout", "_phase_memo", "_windows_layouts", "_fast_calls")
    #: Attributes holding the group's plans.
    _HELD_PLANS = ("_plan", "_flat_plan", "_corr_plan", "_single_gpu_plan")

    def _count_held(self, tally):
        """Add to tally (_held.Tally) what this group holds: its taps, the arrays of
        _HELD_ARRAYS, its plans (each counts its own), and its follow-up step: the arrays it names and the
        spectra store (_followup_cpu._single_step). The CPU single-template plans every group
        of one block length shares are the process's (_SINGLE_CPU_PLANS), not the group's."""
        d = self.__dict__
        tally.compiled(self.taps)
        for name in self._HELD_ARRAYS:
            tally.arrays(d.get(name))
        for name in self._HELD_PLANS:
            tally.owned(d.get(name))
        step = d.get("_single_step")
        if step is not None:
            tally.arrays(step)
            for item in step:
                tally.compiled(item)

    @property
    def spectra(self):
        """The spectra the group's plan holds, (T, stored bins): made from the group's taps
        whenever asked for (a plan loads them once; the group keeps none)."""
        return self._spectra_source()

    def full_spectra(self, rows=None):
        """Full n-bin spectra (not conjugated, not packed) of the group's templates, or of the
        local rows given: what an ungated plan is loaded with."""
        return self._row_source(rows)

    def load_templates(self, plan):
        """Load the group's spectra into plan, which reloads from the same source (rather than
        a copy of its own) if it is ever rebuilt."""
        if hasattr(plan, "set_template_source"):
            plan.set_template_source(self._spectra_source)
        plan.set_templates(self.spectra)

    @property
    def plan(self):
        if self._plan is None and self._plan_factory is not None:
            from . import CorrelationFilter
            plan = self._plan_factory()
            self.load_templates(plan)
            self.templates_loaded = True
            if isinstance(plan, CorrelationFilter):
                self._corr_plan = plan
            self._plan = plan
        return self._plan

    def get_flat_plan(self):
        from . import MatchedFilter, HierarchicalFilter
        if not isinstance(self.plan, HierarchicalFilter):
            return self.plan
        if self._flat_plan is None:
            fp = MatchedFilter(
                self.n, ndata=1, ntemplates=len(self.template_indices),
                device=self.device
            )
            fp.set_templates(self.full_spectra())
            self._flat_plan = fp
        return self._flat_plan

    def get_single_plan(self, ti: int, on_cpu: bool = False):
        """An ungated plan holding only local template ti: what a single-template call needs,
        without building the group's whole ungated bank. The plan is shared and the template
        loaded into it when it is not the one already there, so the caller runs the plan
        before asking for the next one.

        On the CPU every group of one block length shares one plan (_SINGLE_CPU_PLANS), which
        filters several blocks per kernel call (_single_plan_blocks). A GPU group keeps its
        own, since a plan there owns a device context (~10 ms to create).

        Parameters
        ----------
        ti : int
            The template, as its row in this group.
        on_cpu : bool, optional
            The CPU's plan even for a GPU group (TimeDomainFilterBank._single_device).
            Default False.

        Returns
        -------
        MatchedFilter
            A one-template plan of this group's block length with template ti loaded.
        """
        from . import MatchedFilter
        # Which plan: the group's own on a GPU, the block length's shared one on the CPU.
        if _device.parse(self.device).kind == 'gpu' and not on_cpu:
            plan = self.__dict__.get('_single_gpu_plan')
            if plan is None:
                plan = self._single_gpu_plan = MatchedFilter(self.n, ndata=1, ntemplates=1,
                                                             device=self.device)
        else:
            plan = _SINGLE_CPU_PLANS.get(self.n)
            if plan is None:
                # 'cpu', not None: None means MF_DEVICE, which would move the CPU's own plan
                # to a GPU.
                plan = _SINGLE_CPU_PLANS[self.n] = MatchedFilter(
                    self.n, ndata=_single_plan_blocks(self.n), ntemplates=1, device='cpu')
        # Load the template unless the plan holds it. The group's serial names the group: an
        # id() would be reused by a later group and leave another bank's template loaded.
        loaded = (self._serial, int(ti))
        if plan.__dict__.get('_single_loaded') != loaded:
            sp = self.full_spectra(slice(int(ti), int(ti) + 1))
            if hasattr(plan, '_settle_deferred'):
                # Calls deferred in a batch still read the current template: let them finish.
                plan._settle_deferred()
            plan.set_templates(np.ascontiguousarray(sp))
            plan._single_loaded = loaded
        return plan

    def get_correlation_plan(self):
        if self._corr_plan is None:
            from . import CorrelationFilter
            if self.kind == 'corr':
                self._corr_plan = self.plan
            else:
                cp = CorrelationFilter(
                    self.n, ndata=1, ntemplates=len(self.template_indices),
                    device=self.device, valid=(self.c_bad, self.n - self.c_bad)
                )
                cp.set_templates(self.full_spectra())
                self._corr_plan = cp
        return self._corr_plan


def _group_spectra(taps, counts, n, rate_ratio, analytic, rows=None, pack=False):
    """Spectra of a group's taps (_core.Taps) on n-sample blocks (T or len(rows), n), not
    conjugated; with pack, Hermitian-packed to n/2 bins with the Nyquist bin in DC's imaginary
    part (real taps)."""
    if rows is not None:
        if isinstance(rows, slice):
            rows = np.arange(*rows.indices(len(counts)), dtype=np.int64)
        rows = np.ascontiguousarray(rows, dtype=np.int64)
    if rate_ratio == 1.0:
        spectra = tap_spectra(taps, n, rows)
    else:
        if rows is not None:
            counts = np.ascontiguousarray(counts[rows])
        spectra = np.empty((len(counts), n), dtype=np.complex64)
        _tap_spectra(tap_rows(taps, max(int(counts.max(initial=1)), 1), rows), counts, n,
                     rate_ratio, analytic, spectra)
    if not pack:
        return spectra
    K = n // 2
    packed = np.ascontiguousarray(spectra[:, :K])
    packed[:, 0] = spectra[:, 0].real + 1j * spectra[:, K].real
    return packed


class _Filters(_abc.Sequence):
    """filters_f, made when read: each template's conjugated full spectrum from its group's
    taps, so a bank holds no spectra of its own."""

    def __init__(self, template_map):
        self._map = template_map

    def __len__(self):
        return len(self._map)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        # The last spectrum made, of any bank's filters, is kept: a consumer's signal-
        # consistency test asks for one template's filter twice in a row (pycbc's power chisq:
        # the trigger's correlation, then its template), and each is 18 us of Python and
        # transform in the 171,828-template pycbc job. A copy is returned, as a fresh spectrum
        # would be, so a caller that writes into its array leaves the kept one alone.
        last = _LAST_FILTER[0]
        if last is not None and last[1] == i and last[0]() is self:
            return last[2].copy()
        g, ti = self._map[i]
        spec = np.conj(g.full_spectra(slice(ti, ti + 1))[0])
        _LAST_FILTER[0] = (weakref.ref(self), i, spec.copy())
        return spec


#: (weak reference to a _Filters, template index, its spectrum): the last one _Filters made.
_LAST_FILTER = [None]


def _tap_spectra(taps: np.ndarray, counts: np.ndarray, n: int, rate_ratio: float,
                 analytic: bool, out: np.ndarray) -> None:
    """Spectra of FIR taps on an n-sample data block, written into out (T, n).

    taps is (T, m) float32 -- or complex64, a quadrature filter (the analytic version of a
    real one) that turns a real series into the complex SNR -- with each row's first
    counts[i] samples valid. The centre tap is rolled to lag 0; with taps at a higher rate
    than the data (rate_ratio > 1) the spectrum is cut at the data Nyquist, at a lower rate
    it is zero-padded. Not conjugated: filters_f is the conjugate of this.
    """
    T, m = taps.shape
    cplx = np.iscomplexobj(taps)
    if rate_ratio == 1.0:
        try:
            if cplx:
                _core.taps_to_spectra(np.ascontiguousarray(taps, np.complex64), counts, n, m, out, True)
            else:
                _core.taps_to_spectra(taps, counts, n, m, out)
            return
        except Exception:
            pass
    N_taps = int(round(n * rate_ratio))
    for row in range(T):
        cnt = int(counts[row])
        buf = np.zeros(N_taps, dtype=np.complex64 if cplx else np.float32)
        buf[:cnt] = taps[row, :cnt]
        # Center-tap circular roll alignment
        buf = np.roll(buf, -(cnt // 2))
        spec = np.fft.fft(buf).astype(np.complex64)
        if analytic and N_taps > n:
            # For an analytic series with positive-frequency support [f_low, f_high) < data Nyquist:
            # Positive-frequency bins [0, n) map directly to [0, f_Nyquist) without
            # negative-frequency mirroring.
            out[row] = spec[:n]
        elif N_taps > n:
            # Truncate frequencies above data Nyquist (preserving positive and negative bins)
            out[row] = 0
            out[row, :n // 2 + 1] = spec[:n // 2 + 1]
            neg_count = n - (n // 2 + 1)
            out[row, n // 2 + 1:] = spec[N_taps - neg_count:]
        elif N_taps < n:
            # Zero-pad frequencies above template Nyquist
            out[row] = 0
            half_taps = N_taps // 2
            out[row, :half_taps + 1] = spec[:half_taps + 1]
            neg_count = N_taps - (half_taps + 1)
            out[row, n - neg_count:] = spec[half_taps + 1:]
        else:
            out[row] = spec


def _host_copy(series, dtype):
    """np.ascontiguousarray(series, dtype), first waiting for GPU writes left in flight
    when it copies: the series may be a device row a correlation is still writing
    (correlate_series(wait=False)), read here by the host. No copy, no wait."""
    if not (isinstance(series, np.ndarray) and series.dtype == dtype
            and series.flags.c_contiguous):
        _settle_device_writes()
    return np.ascontiguousarray(series, dtype=dtype)


def _gpu_reads_real(gpu, n) -> bool:
    """Whether a GPU context's forward reads a real series at block length n."""
    return gpu is not None and n <= 65536


def _reads_real(plan) -> bool:
    """Whether the plan reads a real (float32) series itself: a hierarchical plan whose
    engine does (HierarchicalFilter._reads_real_series)."""
    from . import HierarchicalFilter
    return isinstance(plan, HierarchicalFilter) and plan._reads_real_series()


def _tap_dtype(taps) -> type:
    """complex64 for complex (quadrature) taps, float32 for real ones."""
    if isinstance(taps, (list, tuple)):
        return np.complex64 if any(np.iscomplexobj(t) for t in taps) else np.float32
    return np.complex64 if np.iscomplexobj(taps) else np.float32


def template_spectra(
    taps: np.ndarray,
    tap_counts: Optional[Sequence[int]],
    block_length: int,
    *,
    tap_sample_rate: float = 2048.0,
    data_sample_rate: float = 2048.0,
    analytic: bool = False,
    out: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """Each template's filter on one block length, and the lags where it is valid.

    The filters are those a :class:`TimeDomainFilterBank` holds for a block of
    ``block_length`` (conjugate spectrum, centre tap at lag 0). Nothing else is built.

    Parameters
    ----------
    taps : ndarray
        (T, m) float32 or complex64 taps.
    tap_counts : sequence of int or None
        Taps used per row. None: all m.
    block_length : int
        The FFT block length.
    tap_sample_rate : float, optional
        Sample rate of the taps in Hz (default 2048).
    data_sample_rate : float, optional
        Sample rate of the data in Hz (default 2048).
    analytic : bool, optional
        Whether the data is analytic (default False).
    out : ndarray, optional
        (T, block_length) complex64, C-contiguous: the filters are written there and nothing
        is allocated for them.

    Returns
    -------
    filters : ndarray
        (T, block_length) complex64.
    valid : ndarray
        (T, 2) int64: each template's [start, stop) of lags in a block whose correlation is
        not wrapped by its own taps.

    Raises
    ------
    ValueError
        If a template does not fit the block.
    """
    taps = np.ascontiguousarray(taps, dtype=_tap_dtype(taps))
    if taps.ndim == 1:
        taps = taps[None, :]
    T = taps.shape[0]
    counts = (np.full(T, taps.shape[1], dtype=np.int64) if tap_counts is None
              else np.ascontiguousarray(tap_counts, dtype=np.int64))
    if counts.shape != (T,):
        raise ValueError(f"tap_counts must have one entry per template ({T})")
    n = int(block_length)
    rate_ratio = float(tap_sample_rate) / float(data_sample_rate)
    valid = template_valid(counts, n, tap_sample_rate=tap_sample_rate,
                           data_sample_rate=data_sample_rate)
    if out is None:
        out = np.empty((T, n), dtype=np.complex64)
    elif (out.shape != (T, n) or out.dtype != np.complex64
          or not out.flags.c_contiguous):
        raise ValueError(f"out must be C-contiguous complex64 of shape ({T}, {n})")
    m = max(int(counts.max()), 1)
    _tap_spectra(taps[:, :m], counts, n, rate_ratio, analytic, out)
    np.conjugate(out, out=out)
    return out, valid


def template_valid(tap_counts, block_length, *, tap_sample_rate=2048.0,
                   data_sample_rate=2048.0):
    """The lags where each template's correlation on one block length is valid.

    The same ``valid`` as :func:`template_spectra` returns, from the tap counts alone.

    Parameters
    ----------
    tap_counts : sequence of int
        Taps per template.
    block_length : int
        The FFT block length.
    tap_sample_rate : float, optional
        Sample rate of the taps in Hz (default 2048).
    data_sample_rate : float, optional
        Sample rate of the data in Hz (default 2048).

    Returns
    -------
    ndarray
        (T, 2) int64: each template's [start, stop) of lags in a block whose correlation is
        not wrapped by its own taps.

    Raises
    ------
    ValueError
        If a template does not fit the block.
    """
    counts = np.ascontiguousarray(tap_counts, dtype=np.int64)
    n = int(block_length)
    rate_ratio = float(tap_sample_rate) / float(data_sample_rate)
    data_counts = np.ceil(counts / rate_ratio).astype(np.int64)
    start = np.ceil((counts // 2) / rate_ratio).astype(np.int64)
    stop = start + n - data_counts + 1
    if np.any(stop <= start):
        raise ValueError(f"block_length {n} is shorter than the longest filter "
                         f"({int(data_counts.max())} data samples)")
    return np.stack([start, stop], axis=1)


class TimeDomainFilterBank:
    """A bank of time-domain FIR templates filtered over continuous series.

    The bank takes each template's taps and sample rate, groups the templates by length,
    chooses an FFT block size per group, converts between the tap and data sample rates, and
    runs overlap-save filtering. Results are in the series' own sample coordinates.

    Parameters
    ----------
    taps : ndarray or sequence of ndarray
        The templates' taps: a (T, m) float32 or complex64 array, or a sequence of 1-D
        arrays. Row t's centre tap, ``tap_counts[t] // 2``, is lag 0. Real and complex taps
        both work on real and complex series with the engines ``"flat"``, ``"dif"`` and
        ``"corr"``. The ``"hier"`` engine's gates place their bands in the lower half of each
        block's spectrum (bins 0 to n / 2 - 1, the positive frequencies). A signal with most
        of its power in the upper half, as complex taps at negative frequencies give, is gated
        on the little of its power there: the gates pass most pairs, so the bank stays within
        its false-dismissal budget (when the reference describes every template) but runs
        slowly, and ``"flat"`` is the better engine.
    tap_counts : sequence of int, optional
        Taps used per row. Defaults to every column of the array, or each array's length.
    tap_sample_rate : float, optional
        Sample rate of the taps in Hz (default 2048).
    data_sample_rate : float, optional
        Sample rate of the series in Hz (default 2048).
    engine : str, optional
        ``"hier"`` (default) for gated hierarchical filtering, ``"flat"`` for a full
        search of every pair, or ``"corr"`` for full correlation output
        (:meth:`correlate_series`).
    threshold : float, optional
        The SNR threshold a peak must exceed (default 5.0). A call may raise it.
    false_dismissal : float, optional
        The hierarchical gates' false-dismissal budget per plan at ``threshold``
        (default 0.001).
    first_stage_snr : float, optional
        SNR the gates are calibrated at, if not ``threshold`` (default 0: ``threshold``).
    coarse_band_hz : float or tuple of float, optional
        The gate chain's bands in Hz, one or several, each tier's in turn. The bank runs that
        chain as it would its own choice: thresholds from the reference, the 16-bit screen
        where the cost model wants it, shared screeners. Default None: the cost model chooses
        the chain. With one ``fft_lengths`` size as well, nothing is left to a timed trial.
    device : str, optional
        Where the bank runs, as :meth:`matchedfilter.device.Device.parse` takes it.
        Default None: ``MF_DEVICE``, else the CPU.
    max_batch_size : int, optional
        The most templates one group holds. Default None: no limit.
    fft_lengths : sequence of int, optional
        The block sizes the bank may use: powers of two from 128, and no more than 65536
        for the hierarchical engine. Default None: powers of two from 1024 or 2048 up to
        65536.
    reference : ndarray or dict, optional
        A reference profile, set as :meth:`set_reference` sets it. Default None.
    analytic : bool, optional
        Whether the series is analytic (positive frequencies only). Default False: a bank
        with real taps then takes its output to have half its power at negative
        frequencies, which the hierarchical gates do not see, and calibrates them for the
        half they do. Real taps on an analytic series without this run correctly but
        slowly (the gates pass nearly every pair).
    bandlimited : bool, optional
        Run flat filtering as two-channel decimation in frequency (``engine`` becomes
        ``"dif"``). Default False.
    pack_templates : bool, optional
        Store real hierarchical templates Hermitian-packed, in half the memory. Exact, but
        slower to refine. Default False.
    hold : {"spectra", "screeners", "taps"}, optional
        What a hierarchical CPU bank keeps of its templates, for one too large to keep in
        memory whole. ``"spectra"`` (default): everything. ``"screeners"``: the taps and what
        the gates screen with, about a quarter of the memory; a survivor that needs its
        full-resolution spectrum has it made from its taps, which few do where templates are
        short beside their blocks (most are refined from the taps directly). ``"taps"``: the
        taps and the first gate's screeners, about a sixth; every template that survives that
        gate has its later gates' rows made from its taps, once for the blocks filtered
        together, which costs little over many blocks and about half the filtering again over a
        few dozen. Triggers are those of the default up to rounding, and to the later gates
        always screening in 16 bits, each template by itself.
    binsize : int, optional
        Samples per peak bin, fixing the bins on each window's grid. With the hierarchical
        engine, it also lets the bank choose block sizes by cost once a reference is set.
        Default None: one peak per block.
    max_block_length : int, optional
        The largest block size the bank may choose by cost (default 8192). The caller
        pads its series and guards its windows by the longest block.
    """

    def __init__(
        self,
        taps: Union[np.ndarray, Sequence[np.ndarray]],
        tap_counts: Optional[Sequence[int]] = None,
        *,
        tap_sample_rate: float = 2048.0,
        data_sample_rate: float = 2048.0,
        engine: str = 'hier',
        threshold: float = 5.0,
        false_dismissal: float = 0.001,
        first_stage_snr: float = 0.0,
        coarse_band_hz: Optional[float] = None,
        device: Optional[str] = None,
        max_batch_size: Optional[int] = None,
        fft_lengths: Optional[Sequence[int]] = None,
        reference: Optional[Any] = None,
        analytic: bool = False,
        bandlimited: bool = False,
        pack_templates: bool = False,
        hold: str = "spectra",
        binsize: Optional[int] = None,
        max_block_length: int = 8192,
    ):
        self.tap_sample_rate = float(tap_sample_rate)
        self.data_sample_rate = float(data_sample_rate)
        self.threshold = float(threshold)
        self.false_dismissal = float(false_dismissal)
        self.first_stage_snr = float(first_stage_snr)
        self.coarse_band_hz = coarse_band_hz
        # Arguments outside what the bank can run are refused here, by name, rather than
        # ignored or left to fail (or loop) deep in the planner.
        for name, rate in (("tap_sample_rate", self.tap_sample_rate),
                           ("data_sample_rate", self.data_sample_rate)):
            if not (np.isfinite(rate) and rate > 0.0):
                raise ValueError("%s must be positive and finite; got %r" % (name, rate))
        if not 0.0 < self.false_dismissal < 1.0:
            raise ValueError("false_dismissal must be between 0 and 1, exclusive; got %r"
                             % (false_dismissal,))
        if not (np.isfinite(self.first_stage_snr) and self.first_stage_snr >= 0.0):
            raise ValueError("first_stage_snr must be finite and >= 0 (0: the threshold); "
                             "got %r" % (first_stage_snr,))
        if coarse_band_hz is not None:
            bands = np.atleast_1d(np.asarray(coarse_band_hz, dtype=np.float64))
            if not (np.isfinite(bands).all() and (bands >= 0.0).all()):
                raise ValueError("coarse_band_hz must be finite and >= 0 (0 or None: the "
                                 "model's chain); got %r" % (coarse_band_hz,))
        if max_batch_size is not None and int(max_batch_size) < 1:
            raise ValueError("max_batch_size must be >= 1, or None for no limit; got %r"
                             % (max_batch_size,))
        if binsize is not None and (int(binsize) != binsize or int(binsize) < 0):
            raise ValueError("binsize must be a positive integer, or None for one peak per "
                             "block; got %r" % (binsize,))
        if binsize is not None and int(binsize) >= MAX_BINSIZE:
            raise ValueError("binsize must be below 2**24 samples; got %r" % (binsize,))
        self.device = device
        self.analytic = bool(analytic)
        # Off by default: halving the stored hierarchical templates (Hermitian
        # packing of real taps) is exact, but its refine builds the product in a
        # separate pass and measured slower than the fused full-template refine
        # (+14-25% refine cycles on Zen 5, +35-45% on Haswell, 2026-10-06).
        self.pack_templates = bool(pack_templates)
        if hold not in HOLDS:
            raise ValueError("hold must be one of %s; got %r" % (", ".join(HOLDS), hold))
        self.hold = hold
        self.max_batch_size = int(max_batch_size) if max_batch_size is not None else None

        mode = {'pycbc': 'flat', 'matchedfilter': 'flat',
                'matchedfilter-hierarchical': 'hier',
                'correlation': 'corr', 'corr': 'corr'}.get(engine, engine).lower()
        if bandlimited:
            mode = 'dif'
        if mode not in ('flat', 'hier', 'corr', 'dif'):
            raise ValueError("unknown engine %r: one of 'hier', 'flat', 'corr' (or their "
                             "aliases 'matchedfilter-hierarchical', 'matchedfilter', 'pycbc', "
                             "'correlation')" % (engine,))
        self.engine = mode

        if self.hold != "spectra":
            why = ("the %r engine" % self.engine if self.engine != 'hier' else
                   "a GPU" if _device.parse(device).kind != 'cpu' else
                   "taps at another rate than the data" if tap_sample_rate != data_sample_rate else
                   "pack_templates" if self.pack_templates else None)
            if why:
                raise ValueError("hold=%r is not available with %s: spectra are made from the "
                                 "taps by the CPU's hierarchical plan" % (self.hold, why))

        # Parse inputs. Complex taps (complex_taps) are correlated with a real or complex
        # series as real taps are, the series against the conjugate tap spectrum. A common
        # use is quadrature filters, the analytic version of a real filter, which turn a real
        # series into the complex SNR without an analytic series. The hierarchical gates use
        # the lower half of the spectrum only.
        self._raw_taps = None
        tdt = _tap_dtype(taps)
        self.complex_taps = tdt is np.complex64
        # Real taps on a series not declared analytic give an output with half its power at
        # the positive frequencies and half, mirrored, at the negative ones. The hierarchical
        # gates' bands lie in the positive half, so such a bank's reference profile and its
        # block-size prices describe both halves. Quadrature (complex) taps and an analytic
        # series put all the power in the positive half.
        self.two_sided_output = not self.complex_taps and not self.analytic
        if isinstance(taps, (list, tuple)):
            n_templates = len(taps)
            if tap_counts is None:
                tap_counts = np.array([len(t) for t in taps], dtype=np.int64)
            else:
                tap_counts = np.asarray(tap_counts, dtype=np.int64)
            taps_list = [np.asarray(t, dtype=tdt) for t in taps]
            held = np.array([len(t) for t in taps], dtype=np.int64)
        elif isinstance(taps, np.ndarray):
            if taps.ndim == 1:
                taps = taps[None, :]
            n_templates = taps.shape[0]
            if tap_counts is None:
                tap_counts = np.full(n_templates, taps.shape[1], dtype=np.int64)
            else:
                tap_counts = np.asarray(tap_counts, dtype=np.int64)
            # _build reads directly from _raw_taps, avoiding millions of per-row slice arrays
            taps_list = None
            held = np.full(n_templates, taps.shape[1], dtype=np.int64)
            self._raw_taps = np.ascontiguousarray(taps, dtype=tdt)
        else:
            self._raw_taps = None
            raise TypeError("taps must be a numpy array or sequence of arrays")

        if len(tap_counts) != n_templates:
            raise ValueError(f"tap_counts length ({len(tap_counts)}) does not match n_templates ({n_templates})")
        if np.any(tap_counts < 0) or np.any(tap_counts > held):
            bad = int(np.flatnonzero((tap_counts < 0) | (tap_counts > held))[0])
            raise ValueError("tap_counts[%d] = %d is outside its template's %d taps"
                             % (bad, int(tap_counts[bad]), int(held[bad])))

        self.n_templates = n_templates
        self.tap_counts = tap_counts
        self._taps_list = taps_list


        # Multi-rate scaling: ratio of tap sample rate to data sample rate
        self.rate_ratio = self.tap_sample_rate / self.data_sample_rate
        # Effective tap length in data samples
        self.effective_data_counts = np.ceil(self.tap_counts / self.rate_ratio).astype(np.int64)

        if fft_lengths is None:
            candidate_ns = _default_block_sizes(self.data_sample_rate, self.analytic, self.engine,
                                                binsize, device)
            if self.engine == 'hier' and (isinstance(coarse_band_hz, (tuple, list)) or (coarse_band_hz or 0) > 0):
                pinned_hz = (tuple(float(b) for b in coarse_band_hz)
                             if isinstance(coarse_band_hz, (tuple, list)) else (float(coarse_band_hz),))
                valid_for_pinned = tuple(
                    n for n in candidate_ns
                    if all(64 <= int(round(b * n / self.data_sample_rate)) < n for b in pinned_hz)
                )
                if valid_for_pinned:
                    candidate_ns = valid_for_pinned
        else:
            # Block sizes are powers of two from 128; the hierarchical engine's gates run up
            # to 65536. (Anything else failed later, in the kernel or the gate model.)
            largest = 65536 if self.engine == 'hier' else None
            if (len(fft_lengths) == 0 or any(n != int(n) for n in fft_lengths)
                    or any(n < 128 or int(n) & (int(n) - 1) or (largest and n > largest)
                           for n in fft_lengths)):
                raise ValueError("fft_lengths must be powers of two from 128%s; got %r"
                                 % (" to 65536 for engine 'hier'" if largest else "",
                                    fft_lengths))
            candidate_ns = tuple(sorted(int(n) for n in fft_lengths))

        # Peak granularity the caller asks for (samples); None keeps one peak per block.
        self.binsize = int(binsize) if binsize else None
        self._candidate_ns = candidate_ns
        self._legacy_layout = _partition_templates(
            self.effective_data_counts,
            max_batch=self.max_batch_size,
            candidate_ns=candidate_ns,
        )
        # Block size by cost. A stated peak granularity fixes the peak bins on each
        # window's grid, whatever the block size (bin phases). The first
        # fine-grid reference prices every candidate per length batch (gate model,
        # calibrated tier costs) and the groups are built at the cheapest. Without
        # one, or with lengths or a chain pinned, the valid-fraction rule stands.
        # max_block_length bounds the candidates: the caller pads its series and
        # guards its windows by the longest block, costs the model does not price.
        self._choose_n = (self.engine == 'hier' and self.binsize is not None and fft_lengths is None
                          and not (isinstance(coarse_band_hz, (tuple, list)) or (coarse_band_hz or 0) > 0))
        self._max_block_cap = int(max_block_length)
        self._choice_ns = _choice_sizes(candidate_ns, self._legacy_layout, self._max_block_cap)
        self._built: Optional[List[_TemplateGroup]] = None
        if self.engine == 'corr' and fft_lengths is None:
            self._legacy_layout = self._corr_bank_layout(candidate_ns)
        if not self._choose_n:
            self._build(*self._legacy_layout)
        if reference is not None:
            self.set_reference(reference)
            for g in self._groups:
                if g.is_hier and not g.templates_loaded:
                    g.load_templates(g.plan)
                    g.templates_loaded = True
        if not self._choose_n:
            self._taps_list = None
            self._raw_taps = None

    def _corr_bank_layout(self, candidate_ns: Sequence[int]):
        """Partition correlation templates by calibrated transform cost without L2 coarse-band caps.

        Parameters
        ----------
        candidate_ns : Sequence[int]
            Candidate power-of-two FFT block lengths to evaluate.

        Returns
        -------
        tuple
            ``(groups, order)`` matching ``_corr_partition``'s layout format.
        """
        counts = np.asarray(self.effective_data_counts, dtype=np.int64)
        M = len(counts)
        if M == 0:
            return _corr_partition(counts, candidate_ns, self.max_batch_size, self.device)
        order = np.argsort(counts, kind="stable")
        Ls = counts[order]
        ns = sorted(int(n) for n in candidate_ns)
        is_gpu = _device.parse(self.device).kind == "gpu"
        cap = int(self.max_batch_size) if self.max_batch_size is not None else M
        # On CPU, reconstruct s1 = b + w*(3n/4) to cancel 3rd-point w(n) calibration jitter and
        # the 8-block L3-vs-DRAM streaming step, subtracting a uniform write floor across n.
        # On GPU, w(n) is measured over ~512K samples in VRAM and captures LDS spill above 8192.
        group_per_samp = 0.0 if is_gpu else 6e-10
        raw_costs = [(n, *_layout._corr_block_costs(n, self.device)) for n in ns]
        if is_gpu:
            costs = raw_costs
        else:
            s1_list = [(n, a, b + w * (n - n // 4), n - n // 4) for n, a, b, w in raw_costs]
            w_floor = 0.5 * min(s1 / v0 for _, _, s1, v0 in s1_list) if s1_list else 0.0
            costs = [(n, a, max(0.0, s1 - w_floor * v0), 0.0) for n, a, s1, v0 in s1_list]
        best = np.full(M + 1, np.inf)
        best[0] = 0.0
        arg: List[Tuple[int, int]] = [(0, 0)] * (M + 1)
        for j in range(1, M + 1):
            L = int(Ls[j - 1])
            i0 = max(0, j - cap)
            i = np.arange(i0, j)
            span_count = j - i
            for n, a, b_eff, w_eff in costs:
                nv = n - L + 1
                if nv < 1:
                    continue
                c = best[i0:j] + (a + group_per_samp * nv + span_count * (b_eff + w_eff * nv)) / nv
                k = int(np.argmin(c))
                if c[k] < best[j]:
                    best[j] = c[k]
                    arg[j] = (int(i[k]), n)
        if not np.isfinite(best[M]):
            return _corr_partition(counts, candidate_ns, self.max_batch_size, self.device)
        groups = []
        j = M
        while j > 0:
            i_prev, n_chosen = arg[j]
            if is_gpu:
                # The model partitions; each group's size is then measured at its own shape.
                n_chosen = _layout._corr_group_size(ns, n_chosen, j - i_prev, int(Ls[j - 1]),
                                                    self.device)
            groups.append((i_prev, j, n_chosen, int(Ls[j - 1])))
            j = i_prev
        return groups[::-1], order

    def _build(self, raw_groups, order) -> None:
        """Groups, spectra and plans for one partition of the bank."""
        from . import MatchedFilter, HierarchicalFilter
        from ._hierarchical import _normalize_chain
        n_templates = self.n_templates
        self._built = []
        self._built_layout = list(raw_groups)
        self._block_lengths_arr = np.zeros(n_templates, dtype=np.int64)

        for start_idx, end_idx, chosen_N, _ in raw_groups:
            tmpl_indices = order[start_idx:end_idx]
            T = len(tmpl_indices)
            chosen_N = int(chosen_N)

            orig_taps_max = int(np.max(self.tap_counts[tmpl_indices]))
            l_data_max = int(np.max(self.effective_data_counts[tmpl_indices]))
            c_bad = int(np.ceil((orig_taps_max // 2) / self.rate_ratio))
            n_valid = int(chosen_N - l_data_max + 1)

            donor = getattr(self, '_tap_donor', None)
            taps_dtype = (self._raw_taps.dtype if self._raw_taps is not None else
                          (np.complex64 if self.complex_taps else np.float32))
            group_taps = _mapped_zeros((T, orig_taps_max), dtype=taps_dtype)
            if self._raw_taps is not None and self._raw_taps.shape[1] >= orig_taps_max:
                np.take(self._raw_taps[:, :orig_taps_max], tmpl_indices, axis=0, out=group_taps)
            else:
                for r, g_idx in enumerate(tmpl_indices):
                    cnt = min(int(self.tap_counts[g_idx]), orig_taps_max)
                    if self._taps_list is not None:
                        group_taps[r, :cnt] = self._taps_list[g_idx][:cnt]
                    elif donor is not None:
                        dg, dti = donor[int(g_idx)]
                        group_taps[r, :cnt] = tap_rows(dg.taps, cnt, np.array([dti]))[0]
            group_counts = np.ascontiguousarray(self.tap_counts[tmpl_indices], dtype=np.int64)
            # The group's taps, once: its plan refines with them, its follow-ups filter with
            # them, and its spectra are made from them.
            group_taps = _core.Taps(group_taps, group_counts)
            self._block_lengths_arr[tmpl_indices] = chosen_N

            # Create matchedfilter plan
            factory = None
            if self.engine == 'corr':
                from . import CorrelationFilter
                factory = (lambda n_=chosen_N, T_=T, v_=(c_bad, chosen_N - c_bad), dev=self.device:
                           CorrelationFilter(n_, ndata=1, ntemplates=T_, device=dev, valid=v_))
                plan = None
            elif self.engine == 'hier':
                # coarse_band_hz pins a chain (one band or a tuple of bands, in Hz);
                # otherwise the plan chooses its own from the reference.
                chain = None
                if isinstance(self.coarse_band_hz, (tuple, list)):
                    delta_f = self.data_sample_rate / chosen_N
                    chain = tuple(int(round(float(b) / delta_f)) for b in self.coarse_band_hz)
                elif self.coarse_band_hz is not None and self.coarse_band_hz > 0:
                    delta_f = self.data_sample_rate / chosen_N
                    chain = (int(round(self.coarse_band_hz / delta_f)),)
                plan = HierarchicalFilter(
                    chosen_N, ndata=1, ntemplates=T,
                    snr=self.threshold, fd=self.false_dismissal,
                    device=self.device,
                    # the lags each block's peak search covers: noise passes are priced over these.
                    # Rounded outward to n/32: the window only enters the cost model's noise pass
                    # rates (dismissal is set by the signal draws), it over-counts lags by <= ~3%,
                    # and groups of similar filter length then share one chain choice.
                    search_window=self._priced_window(c_bad, chosen_N),
                )
                # the bank's joint trial governs the plan (_use_arm, _lock_arm)
                plan._governed, plan._arm = True, getattr(self, '_bank_arm', _trial.DEFAULT)
                plan._holds = HOLDS.index(self.hold)
                if chain is not None:
                    plan._bands = _normalize_chain(chain, chosen_N)
                    if len(plan._bands) > plan._MAX_TIERS[plan.device.kind]:
                        raise ValueError("coarse_band_hz gives %d gate tiers; the device runs %d"
                                         % (len(plan._bands), plan._MAX_TIERS[plan.device.kind]))
                if self.first_stage_snr > 0:
                    plan.set_first_stage(self.first_stage_snr)
                if self.rate_ratio == 1.0 and hasattr(plan, "set_taps"):
                    # The taps themselves, for the CPU's direct refine (survivors refined at
                    # the few lags their coarse tier points to, by direct correlation, where
                    # that is priced cheaper than a whole-block transform). At other rate
                    # ratios the spectra are cut or padded and the taps are not the filter.
                    if self.binsize is not None:
                        # Fraction of blocks whose valid span touches at most max_bins output bins
                        # (4 on CPU multi-bin direct refine, 1 on GPU single-bin refine_td).
                        max_bins = 4 if plan.device.kind == "cpu" else 1
                        plan._one_bin_frac = min(
                            1.0, max(0.0, (max_bins * self.binsize - n_valid + 1) / float(self.binsize))
                        )
                        plan._unsplit_bin_frac = min(
                            1.0, max(0.0, (self.binsize - n_valid + 1) / float(self.binsize))
                        )
                    plan.set_taps(group_taps, group_counts)
            else:
                factory = (lambda n_=chosen_N, T_=T, dev=self.device:
                           MatchedFilter(n_, ndata=1, ntemplates=T_, device=dev))
                plan = None
            pack = (self.engine == 'hier' and self.pack_templates and chosen_N >= 1024
                    and not self.complex_taps)      # Hermitian packing: real taps only
            if pack and hasattr(plan, 'set_hermitian'):
                plan.set_hermitian(True)

            # The group keeps its taps, not their spectra (T x n complex): those are made again
            # from the taps whenever a plan is loaded or a filter is asked for.
            src = dict(taps=group_taps, counts=group_counts, n=chosen_N,
                       rate_ratio=self.rate_ratio, analytic=self.analytic)
            grp = _TemplateGroup(
                plan=plan,
                n=chosen_N,
                template_indices=tmpl_indices,
                c_bad=c_bad,
                n_valid=n_valid,
                orig_taps_max=orig_taps_max,
                device=self.device,
                plan_factory=factory,
                kind=self.engine,
                spectra_source=lambda s=src, p=pack: _group_spectra(pack=p, **s),
                row_source=lambda rows, s=src: _group_spectra(rows=rows, **s),
                stored_bins=chosen_N // 2 if pack else chosen_N,
                taps=group_taps,
            )
            grp.templates_loaded = False
            self._built.append(grp)

        self._template_map = [None] * n_templates
        for g in self._built:
            for ti_local, global_idx in enumerate(g.template_indices):
                self._template_map[int(global_idx)] = (g, int(ti_local))
        self._filters_f_list = _Filters(self._template_map)
        self._current_ref_key = None

    def _input_series(self, series) -> np.ndarray:
        """The series as this bank filters it. A real series with complex (quadrature) taps
        stays real -- the middle output of a real-real-complex hierarchy -- and a CPU
        hierarchical plan transforms its blocks at half size; anything else is complex64."""
        if (self.complex_taps and self.engine == 'hier' and isinstance(series, np.ndarray)
                and not np.iscomplexobj(series)):
            if series.dtype == np.float32 and series.ndim == 1 and series.strides == (8,):
                return series       # one lane of a complex series (a packed pair), in place
            return _host_copy(series, np.float32)
        return _host_copy(series, np.complex64)

    @staticmethod
    def _priced_window(c_bad: int, n: int) -> Tuple[int, int]:
        q = max(n // 32, 1)
        lo = (int(c_bad) // q) * q
        return lo, int(n) - lo

    @property
    def _groups(self) -> List[_TemplateGroup]:
        # Asked for before a reference has chosen the block sizes: build by the
        # valid-fraction rule; the first fine-grid reference may still rebuild.
        if self._built is None:
            self._build(*self._legacy_layout)
        return self._built

    @property
    def max_block_length(self) -> int:
        """The longest block the bank uses, or may choose before its first reference."""
        if self._choose_n:
            return int(max(self._choice_ns + tuple(g[2] for g in self._legacy_layout[0])))
        return int(max((g.n for g in self._groups), default=0))

    def _choose_layout(self, fine: np.ndarray, delta_f: float, single_n: Optional[int] = None):
        """Partition with each length batch at its cheapest modelled block size -- or, with
        single_n, every batch at that one size (a joint trial's "n=" arm, _trial), unpriced."""
        groups, order = self._legacy_layout
        counts = self.effective_data_counts[order]
        n_sorted = np.empty(len(order), dtype=np.int64)
        if single_n is not None:
            # every batch at one given size (a trial candidate, or a locked size): nothing to
            # price, the partition only
            n_sorted[:] = int(single_n)
            return _partition_templates(self.effective_data_counts, max_batch=self.max_batch_size,
                                        candidate_ns=self._candidate_ns, n_sorted=n_sorted)
        for i, j, n0, _ in groups:
            longest = int(counts[j - 1])
            taps_max = int(np.max(self.tap_counts[order[i:j]]))
            margin = int(np.ceil((taps_max // 2) / self.rate_ratio))
            ranked = _calibration.price_block_sizes(
                fine, delta_f, self.data_sample_rate, longest, margin, j - i,
                self.threshold, self.false_dismissal, [n for n in self._choice_ns if n > longest],
                max_tiers=_max_tiers(self.device), device=self.device,
                mirrored=self.two_sided_output)
            n_sorted[i:j] = ranked[0][1] if ranked else n0
            _log_autotune("BLOCK templates=%d longest=%d legacy n=%d -> n=%d  %s", j - i, longest, n0,
                          int(n_sorted[i]), " ".join("%d:%.3g" % (n, c) for c, n, _ in ranked))
        return _partition_templates(self.effective_data_counts, max_batch=self.max_batch_size,
                                    candidate_ns=self._candidate_ns, n_sorted=n_sorted)

    def _single_sizes(self, tap_counts=None, analytic=None):
        """The block sizes every batch of the bank can run at (keeping at least 3/8 of the
        block valid where possible, else above its longest data count), smallest first: the
        joint trial's block-size arms besides the model's layout.

        Parameters
        ----------
        tap_counts : array of int, optional
            Answer instead for a bank of the same options with these templates' tap counts
            (a search under a memory budget pricing its later leaves' trial,
            _banktrial.RunTrials): its candidates, layout and choice sizes are derived from
            these counts as its constructor derives them. Default: this bank's.
        analytic : bool, optional
            With tap_counts, whether that bank reads an analytic series.

        Returns
        -------
        list of int
            The sizes, smallest first.
        """
        legacy, counts, choice = self._legacy_layout, self.effective_data_counts, self._choice_ns
        if tap_counts is not None:
            counts = np.ceil(np.asarray(tap_counts, dtype=np.int64) / self.rate_ratio).astype(np.int64)
            candidate_ns = _default_block_sizes(self.data_sample_rate, bool(analytic), self.engine,
                                                self.binsize, self.device)
            legacy = _partition_templates(counts, max_batch=self.max_batch_size,
                                          candidate_ns=candidate_ns)
            choice = _choice_sizes(candidate_ns, legacy, self._max_block_cap)
        groups, order = legacy
        counts = counts[order]
        longest = max((int(counts[j - 1]) for _, j, _, _ in groups), default=0)
        good = sorted(int(n) for n in choice if int(n) - longest >= int(n) * 3 // 8)
        return good or sorted(int(n) for n in choice if int(n) > longest)

    #: Attributes holding arrays, or containers of them, a bank keeps: its tap counts and
    #: layout tables, its window memo, and the staging and output buffers it reuses.
    _HELD_ARRAYS = ("tap_counts", "effective_data_counts", "_block_lengths_arr", "_legacy_layout",
                    "_taps_list", "_window_memo", "_ser_stagings", "_corr_out_pool",
                    "_l3_tile_pool", "_l3_tile_state")

    def _count_held(self, tally):
        """Add to tally (_held.Tally) what this bank holds (see nbytes)."""
        d = self.__dict__
        # the references the caller gave, kept as given: the caller's (a search hands every
        # bank of a root the same one)
        for ref in d.get("_refs", {}).values():
            reference = ref[0] if isinstance(ref, tuple) else ref
            for a in (reference.values() if isinstance(reference, dict) else (reference,)):
                tally.array(a, count=False)
        for name in self._HELD_ARRAYS:
            tally.arrays(d.get(name))
        tally.array(d.get("_raw_taps"))
        lazy = d.get("_lazy_trial_ref")
        if lazy:
            tally.array(lazy[0])
        # the groups of the layout in use and of the trial's other layouts
        for g in d.get("_built") or ():
            tally.owned(g)
        for snap in d.get("_layouts") or ():
            if snap:
                tally.array(snap.get("_block_lengths_arr"))
                for g in snap.get("_built") or ():
                    tally.owned(g)
        # the compiled steps of the batches this bank was first in: their own arrays (the
        # groups and plans they name are their banks', counted there)
        for steps in (d.get("_compiled_steps") or {}).values():
            tally.arrays(steps.steps)
            tally.arrays(steps.merges)
            tally.arrays(steps.corr_work)

    @property
    def nbytes(self) -> int:
        """The bytes this bank holds now, counted by ownership.

        Each holder names what it holds: the bank its tap counts and layout tables, the
        buffers and memos it reuses, and its template groups (those of the layout in use and
        of a trial's other layouts); a group its taps, indices, layout and phase memos and
        follow-up step, and its plans; a plan its compiled plan (one per profile, with the one
        holding the templates every profile reads), the arrays it keeps (data, templates,
        taps, outputs, statistics) and each profile's shared screeners. A compiled object
        counts itself (``nbytes`` of each ``_core`` object: the allocator's size of every
        block it owns, buffers made on first use once they exist). Each buffer and compiled
        object is counted once. The compiled call steps of a batch of banks
        (``filter_series_many``, ``correlate_and_filter_many``, a search's chunk) are kept by
        the batch's first leaf bank (its first correlation bank when it has no leaf call),
        which counts their own arrays; the groups and plans the steps name are counted by
        their banks, so the banks of a batch add up to what they hold together.

        Not counted: the reference arrays the caller gave (set_reference) and the bank keeps as
        given, which are the caller's to count, so the reference a search hands every bank of
        a root is counted by none of them (a copy the bank made of one, in another dtype, is
        the bank's); taps and tap counts the bank was given are counted while it holds them;
        what the package's modules hold for every bank (the profile classes every plan given
        one reference shares, the CPU single-template plans of a block length, a device's
        context and pools); the Python objects' own overhead; the index arrays of compiled
        call tables; and device memory.

        The count names attributes and adds them up: it walks no object graph and evaluates
        no property, and it costs O(groups x profiles) plus the size of the memos it lists.

        Returns
        -------
        int
            Bytes.
        """
        tally = _held.Tally()
        self._count_held(tally)
        return tally.total

    @property
    def filters_f(self) -> Sequence[np.ndarray]:
        """Sequence of frequency-domain filters (conjugated n-bin spectra), one per template,
        each made from the template's taps when read."""
        self._groups
        return self._filters_f_list

    @property
    def block_lengths(self) -> np.ndarray:
        """The FFT block length each template is filtered with now.

        It describes the results of the bank's last filtering call. A bank that chooses its
        block size (no ``fft_lengths``) may be moved to another size by its trial between
        calls, so anything kept from one call to the next that depends on the block length
        is kept per block length; a peak's own is ``FilterResults.block_lengths``."""
        self._groups
        return self._block_lengths_arr

    @property
    def groups(self) -> List[Dict]:
        """Summary of template partitions."""
        return [
            {
                'n': g.n,
                'count': len(g.template_indices),
                'template_indices': g.template_indices,
                'c_bad': g.c_bad,
                'n_valid': g.n_valid,
                'orig_taps_max': g.orig_taps_max,
                'efficiency': g.n_valid / g.n
            }
            for g in self._groups
        ]

    def get_filter_f(self, template_index: int) -> np.ndarray:
        """The frequency-domain filter of one template.

        Parameters
        ----------
        template_index : int
            The template, as indexed in the bank's input.

        Returns
        -------
        ndarray
            The template's conjugate spectrum on its group's block length, complex64, with the
            centre tap at lag 0. A peak of the bank's last call is this spectrum times the
            transform of the series block the peak names (``block_starts``, ``block_lengths``;
            zeros past the end of the series), transformed back and read at the peak's offset
            in the block. The block length can differ in a later call (``block_lengths``).
        """
        return self.filters_f[template_index]

    def get_block_length(self, template_index: int) -> int:
        """The FFT block length one template is filtered with.

        Parameters
        ----------
        template_index : int
            The template, as indexed in the bank's input.

        Returns
        -------
        int
            The block length of the template's group, as of the bank's last filtering call
            (see ``block_lengths``).
        """
        return int(self.block_lengths[template_index])

    def set_reference(
        self,
        reference: Union[np.ndarray, Dict[int, np.ndarray]],
        delta_f: Optional[float] = None,
        profile=_SAME_PROFILE,
    ) -> None:
        """Set the reference profile the hierarchical gates are calibrated with.

        Parameters
        ----------
        reference : ndarray or dict
            One of: a dict mapping block length to a 1-D reference of that length; the power
            spectrum w(f) on a fine frequency grid of spacing ``delta_f``; or a 1-D reference
            when every group has one block length. w(f) covers the positive frequencies;
            for a bank with real taps on a series not declared analytic it is mirrored to
            the negative ones, where half of such a filter's output power lies. A reference
            of a block's length is used as given, bin for bin: it holds a template's power
            in each of the block's n bins, negative frequencies (bins above n/2) included.
        delta_f : float, optional
            The fine grid's frequency spacing in Hz. Required when ``reference`` is w(f).
        profile : hashable, optional
            The name of the noise profile this reference calibrates. A bank holds one
            calibration per name over one set of templates. The first reference also settles
            the block sizes; a reference under another name adds that profile's chain,
            thresholds and screeners. Default: the profile in use (the bank's only one unless
            :meth:`use_profile` or a named reference chose another).

        Raises
        ------
        ValueError
            If the reference holds no power or is not finite.
        """
        if not isinstance(reference, dict):
            # A profile with no power, or one that is not finite, is a noise spectrum that is
            # not positive anywhere or not finite (a detector with no data in the stretch):
            # said here, where the profile is named, and not as a chain that cannot be found.
            # (one sum finds both: a profile is not negative, so a sum that is positive and
            # finite has power and no value that is not finite; a top template's leaf banks
            # are given one array, which is summed once)
            w = np.asarray(reference)
            seen = _REFERENCES_WITH_POWER.get(id(reference))
            total = 1.0 if seen is not None and seen() is reference else float(w.sum())
            if not (total > 0.0 and np.isfinite(total)):
                which = "" if profile is _SAME_PROFILE else " for profile %r" % (profile,)
                raise ValueError(
                    "the reference%s holds no power or is not finite (%d of %d values positive, "
                    "%d not finite): the noise spectrum it was made from is not positive and "
                    "finite anywhere in the band, as for data that are absent or not finite"
                    % (which, int(np.count_nonzero(w > 0)), w.size,
                       int(np.count_nonzero(~np.isfinite(w)))))
            try:
                _REFERENCES_WITH_POWER[id(reference)] = weakref.ref(
                    reference, lambda _, key=id(reference): _REFERENCES_WITH_POWER.pop(key, None))
            except TypeError:
                pass                                 # not an array: checked each time
        if profile is not _SAME_PROFILE:
            if not self.__dict__.get("_refs"):
                self._first_profile = profile
            self.use_profile(profile)
        self.__dict__.setdefault("_refs", {})[self.__dict__.get("_profile")] = (reference, delta_f)
        if self._choose_n and not getattr(self, '_n_chosen', False):
            # The first reference settles the block sizes: by cost from a fine-grid
            # profile, else by the valid-fraction rule.
            if not isinstance(reference, dict) and delta_f is not None and float(delta_f) > 0:
                fine_ref = np.asarray(reference, dtype=np.float64)
                df = float(delta_f)
                # The bank's joint trial (_trial, _banktrial._joint_round) decides block size, chains and
                # screen together on real calls, its arms the same labels for every bank of the
                # key (_banktrial._trial_key). Its lock -- this process's or MF_COST_FILE's -- builds the
                # winner's layout alone, with no block-size pricing for an "n=" lock.
                on = _autotune_enabled()
                singles = self._single_sizes()[:_BLOCK_TRIAL_RANKS - 1] if on else []
                self._trial_cands = tuple(singles) + ("model",)
                w = _banktrial._bank_lock(self) if on else None
                self._bank_arm = w or _trial.DEFAULT
                self._in_trial = on and w is None
                v = _settings.moves(self._bank_arm).get("n")
                if w is not None:
                    # the lock's layout alone: its "n=" size, else the default (smallest) size
                    n = (None if v == "model" else v) if v is not None else (singles[0] if singles else None)
                    alt0 = self._choose_layout(fine_ref, df, single_n=n)
                    sig = [n or "model"]
                else:
                    sig = list(singles) + ["model"]
                    n0 = None if sig[0] == "model" else sig[0]
                    # the default layout's setup, as the trial weighs each arm's (_arm_setup)
                    began = time.thread_time()
                    alt0 = self._choose_layout(fine_ref, df, single_n=n0)
                self._candidate_sig = tuple(sig)
                # Build DEFAULT's layout (rank 0) up front; any further trial candidate layouts
                # are materialized lazily in _ensure_layout only on banks sampled by _banktrial._joint_round
                # (or if a non-default block-size arm wins the trial), avoiding block-size pricing
                # and duplicate plans across unsampled leaf banks while freeing raw taps now.
                if self._built is None or alt0[0] != self._built_layout:
                    self._build(*alt0)
                if w is None:
                    self._arm_setup = {0: time.thread_time() - began}
                self._layout_rank = 0
                self.chosen_layout = [(int(e - b), int(n)) for b, e, n, _ in self._built_layout]
                self._layout_ref = (reference, delta_f)
                self._arms_ready = False
                if len(sig) >= 2:
                    self._layouts = [self._snapshot()] + [None] * (len(sig) - 1)
                    self._lazy_trial_ref = (fine_ref, df)
                else:
                    self._layouts = None
                    self._lazy_trial_ref = None
            self._groups
            self._n_chosen = True
            self._taps_list = None
            self._raw_taps = None

        hier_ns = sorted({g.n for g in self._groups if g.is_hier})
        accepted = ("pass a dict {n: profile} with one length-n profile per block size, "
                    "or a fine-grid profile together with delta_f")
        if isinstance(reference, dict):
            missing = [n for n in hier_ns if n not in reference]
            if missing:
                raise ValueError(f"reference dict has no profile for hierarchical block size(s) "
                                 f"{missing} (bank block sizes: {hier_ns}); {accepted}")
            for g in self._groups:
                if g.is_hier:
                    g.plan.set_reference(reference[g.n])
            # Load templates as the other forms do; returning here left a bank
            # given its dict after construction with no templates at all.
            self._load_templates()
            self._current_ref_key = None
            self._state_version = getattr(self, '_state_version', 0) + 1
            return

        fine_df = float(delta_f) if delta_f is not None and float(delta_f) > 0 else None
        # All block sizes share one snapshot/comparison of the fine-grid input.
        # The sample rate matters: a frequency maps to different bins at another rate.
        # A fine-grid reference describes the positive frequencies; a bank whose output power
        # lies at both signs of frequency has it mirrored (two_sided_output).
        mirrored = self.two_sided_output
        cache_key = (id(reference), fine_df, self.data_sample_rate, tuple(hier_ns), mirrored)
        hit = _REF_BINNED_CACHE.get(cache_key, (reference,))
        ref_key = (cache_key, hit[0]) if hit is not None else None
        if (ref_key is not None and getattr(self, '_current_ref_key', None) == ref_key
                and all(g.templates_loaded for g in self._groups if g.is_hier)):
            return

        if hit is not None:
            profiles = hit[3]
        else:
            # one ProfileClass per block size, handed to every plan this reference reaches
            ref_arr = np.asarray(reference, dtype=np.float64)
            if fine_df is not None:
                profiles = {}
                for n in hier_ns:
                    ref_g = gatechain.rebin_profile(ref_arr, fine_df, self.data_sample_rate, n,
                                                    mirrored=mirrored)
                    if ref_g is None:
                        # no power, or not finite, on this block size's grid (an array that
                        # passed the check above and was then changed in place gets here):
                        # the calibration in force would silently stay
                        raise ValueError(
                            "the reference holds no power or is not finite on the grid of block "
                            "size %d: the noise spectrum it was made from is not positive and "
                            "finite anywhere in the band" % n)
                    profiles[n] = ProfileClass(ref_g.astype(np.float32), n)
            else:
                # A per-bin profile without delta_f must cover every block size.
                wrong = [n for n in hier_ns if n != len(ref_arr)]
                if wrong:
                    raise ValueError(f"1-D reference of length {len(ref_arr)} does not match hierarchical "
                                     f"block size(s) {wrong} (bank block sizes: {hier_ns}); {accepted}")
                profiles = {n: ProfileClass(ref_arr.astype(np.float32), n) for n in hier_ns}
            hit = _REF_BINNED_CACHE.put(cache_key, (reference,), profiles)
            ref_key = (cache_key, hit[0]) if hit is not None else None
        for g in self._groups:
            if g.is_hier:
                g.plan.set_reference(profiles[g.n])

        self._load_templates()
        self._current_ref_key = ref_key
        self._state_version = getattr(self, '_state_version', 0) + 1

    _LAYOUT_ATTRS = ('_built', '_built_layout', '_filters_f_list', '_block_lengths_arr',
                     '_template_map')

    def _snapshot(self):
        return {k: getattr(self, k, None) for k in self._LAYOUT_ATTRS}

    def _restore(self, snap):
        for k, v in snap.items():
            setattr(self, k, v)
        self._sync_plans()

    # ---- several noise profiles ----------------------------------------------------
    # A bank's templates are searched in more than one noise -- one detector's and
    # another's -- with one calibration each: set_reference(..., profile=name) adds a
    # profile, and a filtering call names the one it runs (profile=name). The templates,
    # their grouping into block sizes and the compiled plans' template storage are the
    # bank's, once (HierarchicalFilter.use_profile).
    def _plan_profile(self, profile):
        """The name a plan holds `profile` under: None for the bank's first, and for a profile
        named None that is not the first a name of its own (it would share the first's)."""
        if profile == self.__dict__.get("_first_profile"):
            return None
        return _UNNAMED_PROFILE if profile is None else profile

    def _sync_plans(self):
        """Every built plan of the layout in use on the bank's profile."""
        key = self._plan_profile(self.__dict__.get("_profile"))
        for g in self.__dict__.get("_built") or ():
            plan = getattr(g, "_plan", None)
            if g.is_hier and plan is not None and hasattr(plan, "use_profile"):
                plan.use_profile(key)

    def use_profile(self, profile) -> None:
        """Filter with one noise profile's calibration from the next call on.

        Parameters
        ----------
        profile : hashable or None
            A name a reference was set under. None is the bank's first profile when it was set
            without a name.
        """
        if profile != self.__dict__.get("_profile"):
            self._profile = profile
            self._sync_plans()

    @property
    def profiles(self):
        """The names of the profiles a reference has been set for, in the order set."""
        return tuple(self.__dict__.get("_refs", {}))

    @property
    def _current_ref_key(self):
        return self.__dict__.get("_ref_keys", {}).get(self.__dict__.get("_profile"))

    @_current_ref_key.setter
    def _current_ref_key(self, value):
        if value is None:
            self.__dict__["_ref_keys"] = {}          # every profile's reference is to be set again
        else:
            self.__dict__.setdefault("_ref_keys", {})[self.__dict__.get("_profile")] = value

    def _reapply_references(self):
        """Give the layout in use every profile's reference (a layout built after they were set)."""
        home = self.__dict__.get("_profile")
        self._current_ref_key = None
        try:
            for name, (ref, df) in list(self.__dict__.get("_refs", {}).items()):
                self.use_profile(name)
                self.set_reference(ref, delta_f=df)
        finally:
            self.use_profile(home)

    def _ensure_layout(self, rank: int):
        """Materialize the rank-th candidate layout on demand from rank 0's group taps."""
        layouts = getattr(self, '_layouts', None)
        if not layouts or rank < 0 or rank >= len(layouts):
            return None
        if layouts[rank] is not None:
            return layouts[rank]
        cur = getattr(self, '_layout_rank', 0)
        layouts[cur] = self._snapshot()
        want = self._candidate_sig[rank]
        fine_ref, df = self._lazy_trial_ref
        alt = self._choose_layout(fine_ref, df, single_n=None if want == "model" else want)
        same = next((i for i, s in enumerate(layouts)
                     if s is not None and s.get('_built_layout') == alt[0]), None)
        if same is not None:
            layouts[rank] = layouts[same]
            # built once for both here, but a lock on this rank builds it for every bank
            self.__dict__.setdefault("_arm_shares", {})[rank] = same
        else:
            prev_ref_key = getattr(self, '_current_ref_key', None)
            self._tap_donor = layouts[0]['_template_map']
            try:
                self._build(*alt)
                self._reapply_references()
                layouts[rank] = self._snapshot()
            finally:
                # back on the layout in use, also when the candidate's build fails part-way:
                # _build replaces the bank's groups at its first lines
                self._tap_donor = None
                self._restore(layouts[cur])
                self._current_ref_key = prev_ref_key
                self.chosen_layout = [(int(e - b), int(n)) for b, e, n, _ in self._built_layout]
        # _lazy_trial_ref stays until the lock: a layout released when its arm was dropped
        # (_release_layouts) is built again if a later pass of the trial offers that size
        return layouts[rank]

    def _use_layout(self, rank: int) -> None:
        """Run on the rank-th candidate layout (materialized lazily if needed). The plans differ,
        so the state version moves and recorded call plans are invalidated."""
        layouts = getattr(self, '_layouts', None)
        if not layouts or rank == getattr(self, '_layout_rank', 0) or rank >= len(layouts):
            return
        self._ensure_layout(rank)
        if layouts[rank].get('_built') is layouts[self._layout_rank].get('_built'):
            self._layout_rank = rank                  # the same partition: nothing to switch
            return
        self._layouts[self._layout_rank] = self._snapshot()
        self._restore(layouts[rank])
        self._layout_rank = rank
        self.chosen_layout = [(int(e - b), int(n)) for b, e, n, _ in self._built_layout]
        self._reapply_references()                   # this layout's groups get them, and templates
        self._state_version = getattr(self, '_state_version', 0) + 1

    def _lock_layout(self, rank: int) -> None:
        """Keep the rank-th layout and free the others, on the device too: the dropped
        layout's spectra and recordings sit in its GPU context's caches, which LRU evicts only
        under pressure -- on a small shared-memory GPU, after re-uploading live data."""
        layouts = self._layouts
        if layouts and 0 <= rank < len(layouts) and layouts[rank] is None:
            cur = getattr(self, '_layout_rank', 0)
            layouts[cur] = self._snapshot()
            want = self._candidate_sig[rank]
            fine_ref, df = self._lazy_trial_ref
            alt = self._choose_layout(fine_ref, df, single_n=None if want == "model" else want)
            same = next((i for i, s in enumerate(layouts)
                         if s is not None and s.get('_built_layout') == alt[0]), None)
            if same is None:
                # Release earlier layouts' plans before building the locked layout so peak RSS
                # never holds two layouts simultaneously on unsampled banks.
                donor_map = layouts[0]['_template_map']
                ctxs = {}
                released = False
                for snap in layouts:
                    if snap is None:
                        continue
                    for g in snap.get('_built') or []:
                        p = getattr(g, '_plan', None)
                        ctx = getattr(p, '_gpu', None)
                        if ctx is not None:
                            ctxs[id(ctx)] = ctx
                        released = released or p is not None
                        g._plan = None
                for ctx in ctxs.values():
                    ctx._drain()
                    ctx._evict_all()
                if released:
                    # compiled steps kept anywhere may still hold the plans let go here
                    from . import _steps
                    _steps.plans_released()
                self._layouts = None
                self._lazy_trial_ref = None
                self._built = None
                self._tap_donor = donor_map
                try:
                    self._build(*alt)
                except BaseException:
                    # The layout in use was freed to make room for this one. Put the first
                    # candidate's back, so the bank still filters after the failure (on the
                    # default size), and let the error through.
                    first = self._candidate_sig[0]
                    self._build(*self._choose_layout(fine_ref, df,
                                                     single_n=None if first == "model" else first))
                    self._layout_rank = 0
                    self.chosen_layout = [(int(e - b), int(n)) for b, e, n, _ in self._built_layout]
                    self._reapply_references()
                    self._state_version = getattr(self, '_state_version', 0) + 1
                    # its trial is over for this bank: it stays on the default, and does not
                    # try the winner's layout again or play further rounds
                    self._bank_arm, self._in_trial = _trial.DEFAULT, False
                    raise
                finally:
                    self._tap_donor = None
                self._layout_rank = rank
                self.chosen_layout = [(int(e - b), int(n)) for b, e, n, _ in self._built_layout]
                self._reapply_references()
                self._state_version = getattr(self, '_state_version', 0) + 1
                return
            layouts[rank] = layouts[same]
        self._ensure_layout(rank)
        self._use_layout(rank)
        # a layout another rank shares (the same partition) is the live one: compared by its
        # groups, which every snapshot of the partition holds (a snapshot is retaken on leaving)
        keep = self._layouts[rank].get('_built') if self._layouts else None
        dropped = [snap for snap in (self._layouts or [])
                   if snap is not None and snap.get('_built') is not keep]
        self._layouts = None
        self._lazy_trial_ref = None
        _free_layouts(dropped)               # live layouts re-upload once, on their next call

    def _release_layouts(self, keep) -> None:
        """Free the candidate layouts of the trial's ranks not in `keep` (the ranks its live
        arms run: an arm the trial dropped never runs again), as its lock frees the losers':
        their plans and what the device holds for them. Rank 0 stays (the other layouts are
        built from its templates), and so does a layout a kept rank shares."""
        layouts = getattr(self, '_layouts', None)
        if not layouts:
            return
        keep = set(keep) | {0, getattr(self, '_layout_rank', 0)}
        kept = {id(layouts[r].get('_built')) for r in keep if r < len(layouts) and layouts[r] is not None}
        kept.add(id(self.__dict__.get('_built')))
        gone = []
        for r, snap in enumerate(layouts):
            if r in keep or snap is None or id(snap.get('_built')) in kept:
                continue
            gone.append(snap)
            layouts[r] = None
        _free_layouts(gone)

    # ---- the bank's joint trial (_trial, _banktrial._joint_round) ----------------------
    def _arm_rank(self, label) -> int:
        """The candidate layout an arm runs: its own for "n=" (a size, or the model's priced
        layout), else the default -- the first candidate, the smallest size."""
        return _banktrial._rank_in(getattr(self, '_candidate_sig', ()), label)

    def _setup_of(self, rank, began) -> None:
        """Add the thread time since `began` to the rank-th layout's setup (_arm_setup)."""
        d = self.__dict__.setdefault("_arm_setup", {})
        d[rank] = d.get(rank, 0.0) + time.thread_time() - began

    def _layout_plans(self, rank):
        """The hierarchical plans of the rank-th candidate layout."""
        if self._layouts is None or rank == self._layout_rank:
            groups = self._built or ()
        else:
            snap = self._ensure_layout(rank)
            groups = (snap.get('_built') if snap is not None else None) or ()
        return [g._plan for g in groups if g.is_hier and getattr(g, '_plan', None) is not None]

    def _prepare_arms(self, afford=None, ranks=None) -> bool:
        """Before the first round: every candidate layout given its reference and every plan
        its model choice (arm_config resolves against it) -- of the ranks in `ranks` (the
        layouts the trial's live arms run; None: every one), since a layout no live arm runs
        is never played. afford(bank, rank), when given, is asked before each candidate layout
        not yet built (the trial's rule, _choice.Choice.afford): on False the preparation
        stops, on the default's layout, and this returns False."""
        if getattr(self, '_arms_ready', True):
            return True
        home = self._layout_rank
        for r in dict.fromkeys(range(len(self._layouts or [None]))):
            if r and ranks is not None and r not in ranks:
                continue
            if r and afford is not None and (self._layouts or [None])[r] is None \
                    and not afford(self, r):
                self._use_layout(home)
                return False
            # what a lock on this layout makes every bank pay: its partition (the model's
            # pricing), its build, its plans' references and chains (their clustering and gate
            # law) -- the trial weighs it (_banktrial._joint_round); thread time, so load on other cores
            # does not count
            began = time.thread_time()
            try:
                self._use_layout(r)
                for p in self._layout_plans(r):
                    p.arm_configs(_trial.DEFAULT)
            except BaseException:
                self._use_layout(home)               # the bank keeps running what it ran
                raise
            self._setup_of(r, began)
        self._use_layout(home)
        self._arms_ready = True
        return True

    def _joint_arms(self):
        """The arms this bank proposes for its trial (_BLOCK_TRIAL_RANKS block sizes, the screen)."""
        arms = [_trial.DEFAULT] + [_settings.arm("n", n) for n in self._trial_cands[1:]]
        rank = self._arm_rank(_trial.DEFAULT)
        plans = self._layout_plans(rank)
        began = time.thread_time()
        for p in plans:
            p.arm_configs(_trial.DEFAULT)
        self._setup_of(rank, began)
        if any(p._q15_ok(tuple(p._chain)) for p in plans if p._chain is not None):
            arms += [_settings.arm("q15", True), _settings.arm("q15", False)]
        return arms

    def _arm_config(self, label):
        """The configuration this bank runs for an arm: its layout (by partition) and what each
        of the layout's plans runs."""
        r = self._arm_rank(label)
        snap = self._ensure_layout(r) if self._layouts else None
        part = tuple((int(b), int(e), int(n)) for b, e, n, _ in
                     (snap.get('_built_layout') if snap is not None else self._built_layout))
        return part, tuple(p.arm_configs(label) for p in self._layout_plans(r))

    def _use_arm(self, label) -> None:
        """Run an arm from the next call on."""
        self._use_layout(self._arm_rank(label))
        for p in self._layout_plans(self._layout_rank):
            p.use_arm(label)
        self._bank_arm = str(label)

    def _lock_arm(self, label) -> None:
        """Run an arm from now on (the trial's lock): the other layouts and plans are freed."""
        if self._layouts is not None:
            self._lock_layout(self._arm_rank(label))
        for p in self._layout_plans(self._layout_rank):
            p.lock_arm(label)
        self._bank_arm, self._in_trial = str(label), False

    def _load_templates(self) -> None:
        for g in self._groups:
            if g.is_hier and not g.templates_loaded:
                g.load_templates(g.plan)
                g.templates_loaded = True
            elif (g.is_hier and g.plan.device.kind == "cpu" and g.plan._pending_ref is not None
                  and g.plan._mf is None):
                # a further profile of loaded templates: its compiled plan, which reads the
                # first one's templates
                g.plan._ensure()
            # Configure and cache direct prices, apply offsets/thresholds/clusters, and free
            # unused tier copies now so per-group setup finishes before filtering starts.
            if g.is_hier and g.plan.device.kind == "cpu" and g.plan._pending_ref is not None:
                if getattr(g.plan, "_taps", None) is not None and "_want_real" not in g.plan.__dict__:
                    g.plan._want_real = bool(g.plan._taps[2])
                g.plan._execution_plan()

    def set_reference_from_template(
        self,
        stilde,
        psd,
        ref_template,
        f_high: Optional[float] = None
    ) -> None:
        """Set the reference profile from a template and a noise spectrum.

        The profile is |h|^2 / S (:func:`reference_profile`) between the template's ``f_lower``
        and ``f_high``, on the frequency grid of ``stilde``.

        Parameters
        ----------
        stilde : FrequencySeries
            Supplies the frequency spacing ``delta_f``.
        psd : array_like
            The noise power spectral density S on that grid.
        ref_template : array_like
            The template's frequency-domain waveform h. Its ``f_lower`` attribute, where it has
            one, is the lower cutoff.
        f_high : float, optional
            Upper frequency cutoff in Hz. Default None: none.
        """
        flo = float(getattr(ref_template, 'f_lower', 0.0) or 0.0)
        fhi = float(f_high or 0.0)
        df = float(stilde.delta_f)
        p_key = (id(ref_template), id(psd), flo, fhi, df)
        hit = _REF_PROFILE_CACHE.get(p_key, (ref_template, psd))
        w = hit[3] if hit is not None else None
        if w is None:
            w = reference_profile(ref_template, psd, flo, fhi, df)
            _REF_PROFILE_CACHE.put(p_key, (ref_template, psd), w)
        self.set_reference(w, delta_f=df)

    _window_layout = staticmethod(_window_layout)   # _windows._window_layout
    #: Whether a correlation over short windows may lay its blocks from them (_windows_layout):
    #: a search's middle banks. Elsewhere it equals the whole correlation there bit for bit.
    _lays_short_calls = False

    def _call_windows(self, windows, S):
        """A call's windows over a series of S samples, normalised, with their cache key.

        A slice of a given series length normalises the same way every call (a search's
        windows recur every segment), so those are memoised.

        Returns
        -------
        W : ndarray
            (K, 2) int64 merged windows (`_normalize_windows`); read-only when memoised.
        cache_key : tuple
            (S, the windows' bytes): what a group's block layout is cached under.
        """
        wkey = ((S, windows.start, windows.stop, windows.step)
                if type(windows) is slice else None)
        wmemo = self.__dict__.setdefault('_window_memo', {})
        hit = wmemo.get(wkey) if wkey is not None else None
        if hit is not None:
            return hit
        W = _normalize_windows(windows, S)
        cache_key = (S, W.tobytes())
        if wkey is not None:
            if len(wmemo) >= 64:
                wmemo.clear()
            W.flags.writeable = False
            wmemo[wkey] = (W, cache_key)
        return W, cache_key

    def _group_blocks(self, g, W, S, cache_key, single=False, binned=False):
        """The blocks a template group filters for windows W of a series of S samples: each
        block's start and its searched lags (block starts, window starts, window ends), as
        `_window_layout` lays them out. The group keeps its last layout under cache_key, one
        for the bank's calls and one for single-template calls (single): a follow-up's
        windows replaced the bank calls' layout, and half the leaf calls of a pycbc GPU job
        (13,529 of 26,588) laid their blocks out again. binned: the call's peak bins are its
        windows', so its blocks may lie anywhere: a short CPU call's are laid from its window
        (without a bin size a block is a bin, and the series' own grid is the answer's)."""
        short = binned and not single and _device.parse(self.device).kind == "cpu"
        cache_key = (cache_key, short)
        name = "_cached_single_layout" if single else "_cached_layout"
        layout = getattr(g, name, None)
        if layout is None or layout[0] != cache_key:
            bstarts, bws, bwe = self._window_layout(g, W, S, short=short)
            setattr(g, name, (cache_key, bstarts, bws, bwe))
            return bstarts, bws, bwe
        return layout[1:]

    def filter_series(
        self,
        series: np.ndarray,
        windows=None,
        binsize: Optional[int] = None,
        threshold: Optional[float] = None,
        template_index: Optional[int] = None,
        profile=_SAME_PROFILE,
    ) -> FilterResults:
        """Filter a continuous series with every template, or one, and return the peaks.

        Parameters
        ----------
        series : ndarray
            The continuous series. The hierarchical gates of a bank with real taps are
            calibrated for a series with power at both signs of frequency (a real one), or
            for an analytic one when the bank was made with ``analytic=True``.
        windows : slice, sequence or ndarray, optional
            Analysis windows in series coordinates: None (the whole series), a slice, a
            sequence of slices or (start, stop) pairs, or a (K, 2) integer array. Python slice
            rules apply. Overlapping or touching windows merge, so the result depends only on
            the union of samples, and a block no window intersects is not computed. Each peak
            search stays inside its window. Padding for filter context is the caller's job.
        binsize : int, optional
            Samples per peak bin. Defaults to the bank's ``binsize``, else the block length (one
            bin per block).
        threshold : float, optional
            SNR threshold for this call. Default None: the bank's.
        template_index : int, optional
            Filter only this template. Default None: every template.
        profile : hashable, optional
            The noise profile whose calibration the call runs with. Default: the one in use.

        Returns
        -------
        FilterResults
            One entry per peak above the threshold: the template's index in the bank's input,
            the sample index in the series, the complex SNR, and the start and length of the
            block that found it.
        """
        if profile is not _SAME_PROFILE:
            self.use_profile(profile)
        # One template on the CPU (a search's follow-up, PeaksContext.refilter): the batched
        # follow-up path, as a batch of one. It reads the series in place (real, or one lane
        # of a packed pair), lays the blocks out and merges the bins in C, and keeps the
        # template's taps and spectrum on the group. The call-at-a-time path below did the
        # layout, the grouping and the bin merge in Python around a one-template plan: 1.2 ms
        # a call against 0.2 ms (Zen 5, replay of a search's refilter calls,
        # tools/bench_refilter.py). It remains for what the batch declines (a resampled
        # bank, a GPU group, a wrapped plan).
        if template_index is not None and not getattr(self, '_defer', False):
            res = _followup_cpu._cpu_single_td_one(self, series, windows, binsize, threshold,
                                                   template_index)
            if res is not None:
                return res
            res = self._single_locked_cpu(series, windows, binsize, threshold, template_index)
            if res is not None:
                return res

        ser = self._input_series(series)
        if ser.ndim != 1:
            raise ValueError("series must be a 1D array")
        S = len(ser)

        W, cache_key = self._call_windows(windows, S)
        if W.shape[0] == 0:
            return _EMPTY_FILTER_RESULTS

        if template_index is None and not playing():
            # a full call first takes the winner of a trial that has decided, as a batch does
            _banktrial.take_lock(self)

        if template_index is not None:
            if template_index < 0 or template_index >= self.n_templates:
                raise IndexError(f"template_index {template_index} out of range [0, {self.n_templates})")
            played = self._single_play(series, windows, binsize, threshold, template_index, W)
            if played is not None:
                return played
            if (self.engine == 'hier' and not getattr(self, '_defer', False)
                    and _device.parse(self.device).kind == 'gpu'):
                # A GPU bank's call that runs on the CPU side (its call shape's lock, or a
                # play's CPU arm) takes the CPU banks' batched follow-up path, as a batch of
                # one: 0.2 ms a call where the one-template plan below took 0.5-0.7.
                g, _ = self._template_map[template_index]
                if self._single_device(g, self._group_blocks(g, W, S, cache_key, True)[0].size)[0]:
                    res = _followup_cpu._cpu_single_td_one(self, series, windows, binsize, threshold,
                                                           template_index, force_cpu=True)
                    if res is not None:
                        return res

        eff_threshold = self.threshold if threshold is None else float(threshold)
        # Every template on the CPU: compiled leaf steps (gated, or flat for a flat bank and
        # a call below a hierarchical bank's threshold), peaks assembled in the extension.
        if template_index is None and not getattr(self, '_defer', False):
            single_out = [None]
            if _batches._cpu_sparse_batch(
                None, single_out,
                pre_jobs=[(0, self, ser, W, cache_key, binsize, eff_threshold)],
            ):
                return single_out[0]

        # Every call's peaks are assembled in the extension, as the step table assembles its
        # steps' (_results._PeaksJob, _core.assemble_peaks): per call the bank index of each
        # template of its result, the blocks' starts in output order, each block's bin count
        # where one ragged call computed several, the block length, and the call's result: its
        # parts (a hierarchical GPU call's readbacks, read where the device wrote them), a
        # deferred result, or a host result.
        calls = []
        # A bin size the caller (or the bank) gives is each window's: its bins start at the
        # window's start, wherever the blocks fall (_window_bin_phases). A bin a block edge
        # cuts comes back as two partial bins, merged in the assembly. Without one, a bin is
        # the block's span (the documented default, one bin per block).
        aligned = binsize is not None or self.binsize is not None
        merge_bs = []

        if template_index is not None:
            self._groups
            target_g, ti_local = self._template_map[template_index]
            work_items = [(target_g, (ti_local, 1))]
        else:
            work_items = [(g, None) for g in self._groups]

        # In a batch (filter_series_many): its token, and this job's compute queue offset.
        defer, queue_offset = getattr(self, '_defer', False), getattr(self, '_queue_offset', 0)
        for g, tmpl_arg in work_items:
            plan_templates = tmpl_arg
            timed = False
            if self.engine == 'hier' and tmpl_arg is not None:
                # one template ungated: a plan holding just it, not the group's whole ungated
                # bank -- on whichever device runs this call shape faster
                nblocks = self._group_blocks(g, W, S, cache_key, True)[0].size
                on_cpu, timed = self._single_device(g, nblocks)
                active_plan = g.get_single_plan(tmpl_arg[0], on_cpu=on_cpu)
                plan_templates = None
            elif self.engine == 'hier' and (eff_threshold < self.threshold or eff_threshold <= 0.0):
                active_plan = g.get_flat_plan()
            else:
                active_plan = g.plan
            # The plan's calls defer in a batch (_series_flags), except a timed one (a play's).
            call_defer = False if timed else defer
            if getattr(active_plan, '_gpu', None) is None:
                # A host plan reads the series on the host: device writes left in flight
                # to it (correlate_series(wait=False)) must land first.
                _settle_device_writes()

            N = g.n
            bstarts, bws, bwe = self._group_blocks(
                g, W, S, cache_key, tmpl_arg is not None,
                binned=binsize is not None or self.binsize is not None)
            if bstarts.size == 0:
                continue
            tmap = (np.array([template_index], np.int64) if tmpl_arg is not None
                    else g.template_indices)

            data_in = ser

            bs = int(binsize) if binsize is not None else (self.binsize or N)
            bph = None
            if aligned:
                bph = _bin_phases(g, active_plan, W, cache_key, bs, bstarts, bws, bwe)
                if bph is not None and bs not in merge_bs:
                    merge_bs.append(bs)
            # A repeat of a deferred call this group's plan has made before goes straight to
            # the plan's recorded call plan: no bin grouping, layout or key building. The
            # plan validates everything (layout identity, state, series memory, records);
            # on a miss the full call below runs and records again.
            fast_key = None
            if (self.engine == 'hier' and tmpl_arg is None and defer and not timed
                    and active_plan is g.plan and getattr(active_plan, '_gpu', None) is not None
                    and hasattr(active_plan, '_fast_series')):
                fast_key = (cache_key, bs, eff_threshold)
                fast = g.__dict__.get('_fast_calls')
                hit = fast.get(fast_key) if fast else None
                if hit is not None and hit[0] is active_plan:
                    with active_plan._series_flags(defer=call_defer, sparse=True,
                                                   queue_offset=queue_offset, readback=True):
                        res = active_plan._fast_series(data_in, hit[1], bs, eff_threshold)
                    if res is not None:
                        calls.append((tmap, bstarts, hit[2], N, res))
                        continue
            groups_bins = _blocks_by_bin_count(active_plan, N, bs, bstarts, bws, bwe, bph)

            # Every bin count in one GPU submission where the backend can, instead of a
            # submission and a wait per count (see MatchedFilter._run_series_ragged).
            if (len(groups_bins) > 1 and getattr(active_plan, '_gpu', None) is not None
                    and not getattr(active_plan, '_bandlimited', False)
                    and hasattr(active_plan, '_run_series_ragged')):
                # A hierarchical ragged call reads back sparse, as its per-count calls would.
                with active_plan._series_flags(
                        defer=call_defer, sparse=getattr(active_plan, '_is_hierarchical', False),
                        queue_offset=queue_offset, readback=True):
                    res = active_plan._run_series_ragged(
                        data_in, bstarts, bws, bwe, binsize=bs,
                        threshold=eff_threshold, templates=plan_templates,
                        **({} if bph is None else {'bin_phase': bph}))
                if res is not None:
                    # The assembly gives each bin count's blocks in turn, in increasing count,
                    # as per-count calls would (peak order included).
                    bc = ((bwe.astype(np.int64) - bws.astype(np.int64)
                           + (0 if bph is None else bph.astype(np.int64)) + bs - 1) // bs)
                    if fast_key is not None and isinstance(res, _CallParts):
                        g.__dict__.setdefault('_fast_calls', {})[fast_key] = (
                            active_plan, getattr(active_plan, '_last_layout', None), bc)
                    calls.append((tmap, bstarts, bc, N, res))
                    continue
            for sub_starts, sub_bws, sub_bwe, sub_ph in groups_bins:
                run_in, run_starts = data_in, sub_starts
                if data_in.dtype == np.float32 and not _reads_real(active_plan):
                    # A plan without a real-series path (the ungated single-template plan
                    # of a follow-up) widens to complex only the span its blocks read --
                    # not the whole series, which was 4.7 s of copies over a test27 job.
                    lo = int(sub_starts.min())
                    hi = min(S, int(sub_starts.max()) + N)
                    run_in = _host_copy(data_in[lo:hi], np.complex64)
                    run_starts = (sub_starts - lo).astype(sub_starts.dtype)
                with active_plan._series_flags(defer=call_defer, sparse=True,
                                               queue_offset=queue_offset, readback=True):
                    res = active_plan.run_series(
                        run_in, run_starts, sub_bws, sub_bwe, binsize=bs,
                        threshold=eff_threshold, templates=plan_templates, raw=True,
                        **({} if sub_ph is None else {'bin_phase': sub_ph})
                    )
                if (fast_key is not None and len(groups_bins) == 1
                        and isinstance(res, _CallParts)):
                    g.__dict__.setdefault('_fast_calls', {})[fast_key] = (
                        active_plan, getattr(active_plan, '_last_layout', None), None)
                if defer and isinstance(res, tuple):
                    # A synchronous result may be the plan's reused output buffers (_sbuf):
                    # held until the job is assembled, a later call of the same shape on this
                    # plan (the next follow-up of a batch) would overwrite it. Own a copy.
                    res = (np.array(res[0]), np.array(res[1]))
                calls.append((tmap, sub_starts, None, N, res))

        job = _PeaksJob(calls, np.ascontiguousarray(W[:, 0], np.int64) if merge_bs else None,
                        tuple(merge_bs))
        if defer and any(isinstance(c[4], (_CallParts, _Deferred)) for c in calls):
            return job
        return job.result()

    def empty_shared(self, shape, dtype=np.complex64, input=False):
        """An array in this bank's device memory that the host can read, for reused buffers.

        :meth:`correlate_series` writes such an array in place (``out=``), and a bank on the
        same device reads its rows in place. On a CPU bank it is ordinary page-aligned memory.

        Parameters
        ----------
        shape : tuple of int
            The array's shape.
        dtype : dtype, optional
            The array's dtype (default complex64).
        input : bool, optional
            True for an input series the host rewrites before every call: the backend may keep
            it in host memory the device maps, rather than moving it each call. Default False.

        Returns
        -------
        ndarray
            The array. Its contents are not initialised.
        """
        self._groups
        for g in self._groups:
            plan = g.get_correlation_plan() if self.engine == 'corr' else g.plan
            gpu = getattr(plan, '_gpu', None)
            if gpu is not None:
                if input:
                    return gpu.empty_shared(tuple(shape), dtype, host_input=True)
                return gpu.empty_shared(tuple(shape), dtype, readback=True)
        return _page_aligned_empty(tuple(shape), dtype)

    def _single_play(self, series, windows, binsize, threshold, template_index, W):
        """A single-template call on a GPU bank, played on both sides (the result), or None
        where it is not: the call runs as decided (_single_device).

        A follow-up filters one template over a few dozen blocks: a GPU call is then all
        fixed cost (submission, recording for its window, readback, the wake from idle),
        which a CPU core undercuts by far. Neither side is assumed: per call shape (device,
        block size, block count) a paired _choice.Choice plays the call on the GPU plan and on
        a CPU plan (Choice.play), synchronously, and its lock holds for every bank, and for
        later processes through MF_COST_FILE. A batch's single-template jobs follow the device
        trial instead (_settings "single", _items_batch): batched, the GPU call is another
        dispatch. MF_AUTOTUNE=0 or MF_SINGLE_DEVICE=bank keeps the bank's device.

        Each side's timed run is its first run of the call, with no untimed run before it
        (Choice.play's warm): production never repeats a follow-up -- each is another
        template over another window -- so what it pays is a first run (the template's
        upload, the window's recording, the wake from idle). A warmed repeat timed the 8060S
        at 0.31 ms a call against the CPU's 0.32 and kept the GPU, where its calls in the
        171,828-template pycbc job cost about 2 ms against the CPU's 0.22 (2026-11-25)."""
        if (self.engine != 'hier' or _device.parse(self.device).kind != 'gpu'
                or not _autotune_enabled() or _config.get("MF_SINGLE_DEVICE") == "bank"
                or "_single_force" in self.__dict__ or playing()):
            return None
        g, _ = self._template_map[template_index]
        nblocks = int(self._window_layout(g, W, len(series))[0].size)
        ch = _banktrial._single_choice(self.device, g.n, nblocks)
        if ch.winner is not None:
            return None

        def run(label):
            self._single_force, self._single_timed = _banktrial._side_of(label), True
            try:
                return self.filter_series(series, windows=windows, binsize=binsize,
                                          threshold=threshold, template_index=template_index)
            finally:
                del self._single_force, self._single_timed
        ran = self.__dict__.setdefault("_single_ran", {}).setdefault(ch.store_key, set())
        return ch.play(run, ran, warm=lambda label: None)

    def _single_locked_cpu(self, series, windows, binsize, threshold, template_index):
        """A GPU bank's single-template call whose call shape is locked to the CPU side, run
        there at once (the batched follow-up path), or None for every other call.

        The general path reaches the same run after laying out the window twice (for
        _single_play, which finds the lock and steps aside, and for _single_device) and
        trying the CPU batch twice: about 70 us a call of Python in the 171,828-template pycbc
        job on the 8060S (instrumented), against 170 us for the follow-up's filtering. Here a
        lone slice window's block count comes from its bounds; the choice, the lock and the
        run are the general path's."""
        if (self.engine != 'hier' or type(windows) is not slice
                or not (windows.step is None or windows.step == 1)
                or not (windows.start is None or type(windows.start) is int)
                or not (windows.stop is None or type(windows.stop) is int)
                or not isinstance(series, np.ndarray) or series.ndim != 1
                or "_single_force" in self.__dict__
                or _device.parse(self.device).kind != 'gpu' or not _autotune_enabled()
                or _config.get("MF_SINGLE_DEVICE") == "bank" or playing()):
            return None
        ti = int(template_index)
        if ti < 0 or ti >= self.n_templates:
            return None
        S = len(series)
        v0, v1, _ = windows.indices(S)
        if v1 <= v0:
            return None
        self._groups
        g, _ = self._template_map[ti]
        # the blocks _window_layout lays out for the one window [v0, v1)
        step, c_bad = g.n_valid, g.c_bad
        first = max(0, (v0 - c_bad) // step) * step
        lim = min(S, v1 - c_bad)
        nblocks = (lim - first + step - 1) // step if lim > first else 0
        w = _banktrial._single_choice(self.device, g.n, nblocks).winner
        if w is None or _banktrial._side_of(w) != "cpu":
            return None
        return _followup_cpu._cpu_single_td_one(self, series, windows, binsize, threshold, ti,
                                                force_cpu=True)

    def _single_device(self, g, nblocks):
        """(on_cpu, timed) for a single-template call on group g: the side a play runs
        (_single_play), else the locked choice for this call shape, else the bank's device;
        timed while a play runs it (the call is then waited on, not deferred)."""
        force = self.__dict__.get("_single_force")
        if force is not None:
            return force == "cpu", bool(self.__dict__.get("_single_timed"))
        if _device.parse(self.device).kind != 'gpu' or _config.get("MF_SINGLE_DEVICE") == "bank":
            return False, False
        w = _banktrial._single_choice(self.device, g.n, nblocks).winner
        return w is not None and _banktrial._side_of(w) == "cpu", False

    @staticmethod
    def filter_series_many(jobs, wait=True):
        """Run several :meth:`filter_series` calls as one batch.

        On a GPU every call is submitted before any is collected and each job's work has its own
        compute queue, so the device runs banks concurrently and the host waits once. On a CPU
        the calls run in order. The results equal those of calling each job in turn.

        Parameters
        ----------
        jobs : sequence of tuple
            ``(bank, series, kwargs)`` per call, kwargs as :meth:`filter_series` takes them.
        wait : bool, optional
            True (default) returns the results. False returns, per job, an object whose
            ``result()`` gives them, so the GPU keeps working while the caller prepares the next
            batch. The jobs' series must not be overwritten until then. A later batch on the
            same banks first finishes whatever of this one it would overwrite.

        Returns
        -------
        list
            Per job, its FilterResults, or with ``wait=False`` the object that gives them.
        """
        paired = _banktrial._joint_round(jobs)
        if paired is not None:
            return paired if wait else [_Deferred(lambda r=r: r) for r in paired]
        res = _banktrial._gpu_batch(jobs, lambda: _batches._run_batch(jobs, wait or playing()))
        if not wait:
            # a played batch ran waited (its arms are timed to their last result)
            res = [r if isinstance(r, _Deferred) else _Deferred(lambda r=r: r) for r in res]
        return res

    @staticmethod
    def correlate_and_filter_many(corr_jobs, leaf_jobs, wait=True, timings=None,
                                  tile_bytes=None, retain_radius=None,
                                  retain_threshold=None):
        """Correlate middle-stage banks and filter the leaf banks that read their outputs.

        By default the jobs run untiled: on the CPU the correlations and the leaf calls that
        read them are the steps of one table, run in one C call; elsewhere they are
        ``correlate_series`` calls followed by ``filter_series_many``.

        With a positive ``tile_bytes`` the CPU runs them tiled, as an explicit choice: the
        correlation jobs that share a middle bank and window layout form a multi-detector
        cohort, correlated per time tile and template batch into the middle bank's scratch
        rows, and the leaf blocks that are ready are filtered on those rows while they are in
        cache. Tiling is not the default because it did not pay on the shapes measured (a
        PyCBC search's full-data and injection-window chunks on one Zen 5 machine, 2026-11-28):
        the tiles re-read every leaf bank's templates, while what they save, the leaves' read
        of the middle output from memory, is 2-3% of a full-data pass there.
        ``tools/schedule_bench.py`` measures both schedules on another machine's shapes. GPU,
        deferred and trial-playing jobs always run untiled.

        Parameters
        ----------
        corr_jobs : sequence of tuple
            Sequence of ``(corr_bank, series, kwargs)`` items passed to ``correlate_series``.
            To couple with ``leaf_jobs``, ``kwargs["out"]`` must be the preallocated 2D
            C-contiguous ``complex64`` array whose rows or real/imag lanes appear in
            ``leaf_jobs``.
        leaf_jobs : sequence of tuple
            Sequence of ``(leaf_bank, series, kwargs)`` items passed to
            ``filter_series_many``.
        wait : bool, optional
            Whether to wait for device jobs before returning (default True). When False,
            executes untiled and returns deferred result handles.
        timings : dict, optional
            Mutable mapping populated in place with ``"correlate"`` (total correlation wall
            seconds), ``"correlate_per_job"`` (list of per-``corr_job`` wall seconds),
            ``"filter"`` (total leaf-filtering wall seconds), and ``"ephemeral_used"``
            (True when ``retain_radius == 0`` skipped writing ``out``).
        tile_bytes : int, optional
            The byte footprint of one time tile of a cohort's middle output (every detector,
            a template batch's rows): a positive value runs the cohorts tiled at that budget.
            Default None (or 0): untiled.
        retain_radius : int, optional
            Controls how much of each ``kwargs["out"]`` array is materialized in DRAM:
            ``None`` (default) writes every sample so ``out`` is byte-for-byte identical to
            ``correlate_series``; ``0`` treats ``out`` as an addressing descriptor only and
            writes nothing to DRAM; a positive integer ``R`` writes ``[c0 - R, c0 + R)``
            around every leaf peak with ``|snr| >= retain_threshold`` across the cohort. It
            applies to tiled cohorts; an untiled call writes every sample.
        retain_threshold : float, optional
            Minimum ``|snr|`` of leaf peaks that trigger ``retain_radius`` retention when
            ``retain_radius > 0`` (default ``0.0``).

        Returns
        -------
        list of FilterResults
            One ``FilterResults`` (or deferred handle when ``wait=False``) per entry in
            ``leaf_jobs``, bit-for-bit identical in order and content to calling
            ``correlate_series`` on each ``corr_jobs`` entry followed by
            ``filter_series_many(leaf_jobs, wait=wait)``.
        """
        return _batches.correlate_and_filter_many(
            corr_jobs, leaf_jobs, wait, timings, tile_bytes, retain_radius, retain_threshold)

    @staticmethod
    def _block_coverage(S: int, st: np.ndarray, lo: int, hi: int) -> np.ndarray:
        """Runs of samples written by blocks starting at st, each valid over [st+lo, st+hi)."""
        b0 = st.astype(np.int64) + lo
        return _interval_runs(S, b0, np.minimum(b0 + (hi - lo), S))

    def _correlate_group(self, g: "_TemplateGroup", ser: np.ndarray, st: np.ndarray,
                         t0: int, nt: int, dest: np.ndarray) -> None:
        """Correlate rows [t0, t0+nt) of group g over blocks st into dest (nt, S) on g's
        device.

        Writes only the samples the blocks cover; leaves the rest of dest alone. The device
        cannot write into caller memory unless it shares it, so otherwise it computes into a
        cached shared workspace and copies the covered samples out. Mirrors what
        CorrelationFilter.run_series does before touching the execution layer, so the plan's
        invariants hold without going through it. (A CPU group's correlation runs as
        correlation steps, _batches._cpu_correlate.)"""
        if st.size == 0:
            return
        cplan = g.get_correlation_plan()
        if cplan._gpu is None:
            raise RuntimeError("a CPU group's correlation runs as correlation steps")
        S = ser.size
        cplan._require_templates(t0, nt)
        cplan._dataset = False
        cplan._data_ready = set()
        lo, hi = cplan.valid
        if ser.dtype != np.complex64 and not _gpu_reads_real(cplan._gpu, g.n):
            ser = _host_copy(ser, np.complex64)   # this plan reads complex
        # Unified memory (Metal): write straight into dest, and read the series where it
        # is. A page-aligned destination needs no workspace and no copy-out.
        gpu = cplan._gpu
        out_owner = (gpu.host_view(dest) if gpu is not None and gpu.props.host_pointer_views
                     else None)
        if out_owner is not None:
            # The views' owners: shared_buffer() recognises an array only while its owner
            # lives, so both are held until the call returns, and dropped before the arrays.
            owners = [out_owner, gpu.host_view(ser) if ser.flags.writeable else None]
            del out_owner
            try:
                cplan._continuous_gpu(ser, st, t0, nt, dest)
            finally:
                owners.clear()
            return
        # A destination in device memory on this device (a caller's reused buffer) is
        # written in place: no workspace, no copy-out.
        in_place = shared_view(dest, cplan._gpu)
        if dest.flags.c_contiguous and in_place is not None:
            # A backend that zeroes on the device also finishes this work there
            # (zero_columns_done in _correlate_windows): leave it in flight meanwhile.
            cplan._continuous_gpu(ser, st, t0, nt, dest, defer=True)
            return
        shape = (nt, S)
        ws = getattr(g, '_corr_workspace', None)
        if ws is None or ws.shape != shape:
            nbytes = nt * S * np.dtype(np.complex64).itemsize
            if nbytes > cplan._max_auto_output_bytes:
                raise ValueError("continuous correlation needs %d bytes of output; "
                                 "select fewer templates or a shorter series" % nbytes)
            ws = cplan._gpu.empty_shared(shape, readback=True)
            g._corr_workspace = ws
        cplan._continuous_gpu(ser, st, t0, nt, ws)
        # Not dest[:, cover] = ws[:, cover]: boolean indexing along axis 1 walks the rows
        # column by column, and with rows a power of two apart (2^20 samples = 8 MiB) every
        # access lands in one cache set -- 16 rows fit, 17+ thrash it (16 -> 24 templates
        # took 70 ms -> 2.1 s). Copying the covered runs row by row is a plain memcpy per
        # row, 2.6x faster again than copyto with a broadcast mask (4.6 ms against 12.1 ms
        # for 27 rows on an M2), and builds no S-long mask.
        for a, b in self._block_coverage(S, st, lo, hi):
            dest[:, a:b] = ws[:, a:b]

    def _add_corr_work(self, n, d):
        """Middle-stage work counters (matchedfilter._roofline), per block length n."""
        wk = self.__dict__.setdefault('_corr_work', {}).setdefault(
            n, dict(blocks=0, pairs=0, out_samples=0, tmpl_values=0))
        for k, v in d.items():
            wk[k] += v

    def _add_corr_in(self, samples):
        self._corr_in_samples = getattr(self, '_corr_in_samples', 0) + samples

    def _windows_layout(self, g: "_TemplateGroup", S: int, W: np.ndarray, support):
        """What _correlate_windows does for group g, windows W and support over S samples:
        (block starts, per-block copy-out bounds or None, the runs it fills, the flat
        [a0, b0, a1, b1, ...] edges of the runs it clears). Cached per group for a few
        recent (S, W, support): a search asks the same each chunk."""
        short = self._lays_short_calls and not self.__dict__.get("_keeps_series", False)
        key = (S, W.tobytes(), None if support is None else support.tobytes(), short)
        cache = g.__dict__.setdefault('_windows_layouts', OrderedDict())
        hit_ = cache.get(key)
        if hit_ is not None:
            cache.move_to_end(key)
            return hit_
        st = np.empty(0, dtype=np.uintp)
        bounds = None
        keep = written = np.empty((0, 2), np.int64)
        if W.shape[0]:
            cplan = g.get_correlation_plan()
            lo, hi = cplan.valid
            st, _, _ = _automatic_series_layout(S, cplan.valid)
            st = np.asarray(st, dtype=np.uintp)
            if st.size:
                b0 = st.astype(np.int64) + lo
                b1 = np.minimum(st.astype(np.int64) + hi, S)
                j = np.searchsorted(W[:, 1], b0, side='right')   # first window ending after b0
                hit = j < W.shape[0]
                hit[hit] = W[j[hit], 0] < b1[hit]
                st = st[hit]
                # The series' own grid of blocks, from its first sample, meets a short window
                # anywhere: the 8 s a low-latency update computes of a middle filter took three
                # 16384-sample blocks where two hold it. A search's short calls have theirs laid
                # from the windows where that takes fewer, unless they share the blocks of a kept
                # series.
                if cplan._gpu is None and 0 < st.size <= _SHORT_CALL and short:
                    fewest = _fewest_blocks(W, lo, hi)
                    if fewest.size < st.size:
                        st = fewest
                        b0 = st.astype(np.int64) + lo
                        b1 = np.minimum(st.astype(np.int64) + hi, S)
                        j = np.searchsorted(W[:, 1], b0, side='right')
                        hit = np.ones(st.size, dtype=bool)
                if st.size:
                    c0, c1 = b0[hit], b1[hit]
                    if cplan._gpu is None:
                        # Each block writes only from the first window it meets to the end
                        # of the last: no overhang computed into dest and then cleared.
                        jl = np.searchsorted(W[:, 0], c1, side='left') - 1
                        c0 = np.maximum(c0, W[j[hit], 0])
                        c1 = np.minimum(c1, W[jl, 1])
                        s64 = st.astype(np.int64)
                        bounds = np.ascontiguousarray(np.stack([c0 - s64, c1 - s64], axis=1),
                                                      dtype=np.uintp)
                    # the blocks are in order and disjoint: runs break where one ends short
                    brk = np.flatnonzero(c0[1:] > c1[:-1]) + 1
                    written = np.stack([c0[np.concatenate(([0], brk))],
                                        c1[np.concatenate((brk - 1, [c1.size - 1]))]], axis=1)
                    keep = _intersect_runs(W, written)      # W: sorted, disjoint
        # the complement of what is filled, as runs
        edges = np.concatenate(([0], keep.ravel(), [S]))
        if support is not None:
            dirty = _interval_runs(S, np.concatenate((support[:, 0], written[:, 0])),
                                   np.concatenate((support[:, 1], written[:, 1])))
            edges = _intersect_runs(edges.reshape(-1, 2), dirty).ravel()
        out = (st, bounds, keep, edges)
        cache[key] = out
        while len(cache) > 8:
            cache.popitem(last=False)
        return out

    def _correlate_windows(self, g: "_TemplateGroup", ser: np.ndarray, W: np.ndarray,
                           t0: int, nt: int, dest: np.ndarray, settle=None,
                           support=None) -> None:
        """Fill dest (nt, S) for group rows [t0, t0+nt): the correlation inside the
        union of W (where blocks compute it), exact zeros everywhere else. support:
        (K, 2) runs outside which dest is already zero (None: dest may hold anything);
        what is cleared is the complement of the result inside support and inside the
        blocks this call wrote.

        Only blocks whose valid span intersects a window are computed, each once
        even when several windows touch it."""
        S = ser.size
        st, bounds, keep, edges = self._windows_layout(g, S, W, support)
        if st.size:
            self._correlate_group(g, ser, st, t0, nt, dest)
            self._count_windows_work(g, st, keep, nt)
        self._clear_outside(g, W, dest, edges, settle)

    def _count_windows_work(self, g, st, keep, nt):
        """Work counters for matchedfilter._roofline: per block length, the blocks
        transformed, (block, template) products and inverses, the output samples the
        windows ask for, and template spectra read. (Stored bins per template without
        materialising a lazily planned group's spectra: that stacked every template's
        filter, ~1 ms a call.)"""
        self._add_corr_work(g.n, dict(
            blocks=int(st.size), pairs=int(st.size) * nt,
            out_samples=int((keep[:, 1] - keep[:, 0]).sum()) * nt,
            tmpl_values=nt * _stored_bins(g)))

    def _clear_outside(self, g, W, dest, edges, settle):
        """Zero dest's columns between the flat [a0, b0, a1, b1, ...] edges
        (_windows_layout): on the device where dest lies in its memory, else on the host."""
        # Clear by contiguous runs. Not dest[:, ~keep] = 0: boolean indexing along axis 1
        # thrashes one cache set once 17+ rows sit 2^20 samples apart (see _correlate_group);
        # 27 rows took ~400 ms against ~10 ms by runs.
        # A GPU-shared dest is zeroed on the device: host writes would pull its pages
        # back to the CPU (CUDA managed memory) only for the next kernel to fault them in.
        need_gpu = (W.shape[0] > 0 or getattr(g, '_corr_plan', None) is not None
                    or _device.parse(self.device).kind == 'gpu')
        gpu = getattr(g.get_correlation_plan(), '_gpu', None) if need_gpu else None
        if gpu is not None and settle and gpu.props.shared_queue:
            # Contexts submitting to one queue: zero in the earlier one's submission.
            for prev in settle:
                if prev.props is gpu.props:
                    gpu = prev
                    break
        zero = gpu.zero_columns if gpu is not None else None
        if zero is not None:
            held = shared_view(dest, gpu, align=4)
            if held is None:
                zero = None
        for a, b in zip(edges[::2], edges[1::2]):
            if b > a:
                if zero is not None:
                    zero(dest, int(a), int(b))
                else:
                    dest[:, a:b] = 0
        if zero is not None:
            # `settle` collects contexts to finish later, so groups on different
            # contexts run concurrently; the caller settles them before returning.
            if settle is not None:
                settle.append(gpu)
            else:
                gpu.zero_columns_done()

    def _correlate_windows_channels(self, g, items, t0, nt, settle):
        """_correlate_windows(g, ser, W, t0, nt, dest, settle, support) for every
        (ser, W, dest, support) of items -- the channels of a middle stage -- with every
        channel's blocks in one device submission (CorrelationFilter._continuous_gpu_parts)
        where each series is real and read as such and each dest has contiguous rows in this
        group's device memory, or in host memory the device writes in place (unified memory:
        host_view, its owner kept until the work is settled); else channel by channel."""
        cplan = g.get_correlation_plan()
        gpu = cplan._gpu
        # Host destinations the device can write where they are (Metal): their views live
        # with the context's in-flight work (hold_until_idle, released when it is settled).
        owners = []
        if gpu is not None and gpu.props.host_pointer_views:
            for _, _, dest, _ in items:
                if dest.flags.c_contiguous and shared_view(dest, gpu) is None:
                    owner = gpu.host_view(dest)
                    if owner is not None:
                        owners.append(owner)
        if gpu is None or not _gpu_reads_real(gpu, g.n) or any(
                ser.dtype != np.float32 or not dest.flags.c_contiguous
                or shared_view(dest, gpu) is None
                for ser, _, dest, _ in items):
            owners.clear()
            for ser, W, dest, support in items:
                self._correlate_windows(g, ser, W, t0, nt, dest, settle, support=support)
            return
        if owners:
            gpu.hold_until_idle(owners)
            owners.clear()
        layouts = [self._windows_layout(g, ser.size, W, support) for ser, W, _, support in items]
        cplan._require_templates(t0, nt)
        cplan._dataset = False
        cplan._data_ready = set()
        parts = [(ser, st, dest) for (ser, _, dest, _), (st, _, _, _) in zip(items, layouts)
                 if st.size]
        if parts:
            cplan._continuous_gpu_parts(parts, t0, nt)
        for (ser, W, dest, _), (st, _, keep, edges) in zip(items, layouts):
            if st.size:
                self._count_windows_work(g, st, keep, nt)
            self._clear_outside(g, W, dest, edges, settle)

    def correlate_series(
        self,
        series: np.ndarray,
        windows=None,
        scales: Optional[Union[np.ndarray, Sequence[float]]] = None,
        template_index: Optional[int] = None,
        out: Optional[np.ndarray] = None,
        wait: bool = True,
        templates: Optional[Sequence[int]] = None,
        out_support=None,
    ) -> np.ndarray:
        """Correlate a continuous series with every template, one, or a list of them.

        Templates are filtered at their groups' block lengths. Rows are in the bank's template
        order.

        Parameters
        ----------
        series : ndarray
            The continuous series, 1-D complex64.
        windows : slice, sequence or ndarray, optional
            Analysis windows in series coordinates, in the forms :meth:`filter_series` takes.
            Only blocks a window intersects are computed. The output holds the correlation
            inside the union of the windows and exact zeros everywhere else. Padding for filter
            context is the caller's job.
        scales : ndarray or sequence of float, optional
            Per-template scale factors: one per template, or one with ``template_index``.
        template_index : int, optional
            Correlate only this template; the result is then 1-D.
        out : ndarray, optional
            Preallocated complex64 output: ``(n_templates, len(series))``, or with
            ``template_index`` ``(len(series),)`` or ``(1, len(series))``. Every sample is
            written, so it need not be cleared. Default None: a new array.
        wait : bool, optional
            False, with ``out`` from :meth:`empty_shared` on a backend that can (Vulkan),
            returns once the work is submitted. Later work on the same device, such as
            :meth:`filter_series_many` reading ``out``, is ordered after it. Call :meth:`wait`
            before reading ``out`` on the host. Default True.
        templates : sequence of int, optional
            Distinct template indices: output row j is template ``templates[j]``. Templates
            adjacent both here and in a block-size group share one call, which transforms each
            block once for all of them, so list them in ascending order.
        out_support : optional
            With ``out``: where ``out`` may hold nonzero values on entry, in the forms
            ``windows`` takes. Elsewhere it is taken to be zero already and is not written. A
            caller reusing ``out`` passes the windows of the call that last filled it. Default
            None: all of ``out`` is written.

        Returns
        -------
        ndarray
            complex64, ``(n_templates, len(series))``, ``(len(templates), len(series))``, or with
            ``template_index`` ``(len(series),)``. It is ``out`` when that was given.
        """
        ser = self._series_input(series)
        W, _ = self._call_windows(windows, ser.size)
        rows, row_scales, result, ret, support = self._correlation_call(
            ser, W, scales, template_index, out,
            None if templates is None else self._template_selection(templates),
            None if out_support is None else _normalize_windows(out_support, ser.size))
        if self._correlates_on_cpu():
            # one C call: every group's correlation steps (_batches._cpu_correlate)
            _batches._cpu_correlate([(self, ser, W, support, rows, result)],
                                    None if row_scales is None else [row_scales])
            return ret
        # Input samples the windows read (matchedfilter._roofline), once per call.
        self._add_corr_in(int((W[:, 1] - W[:, 0]).sum()))
        if template_index is not None:
            target_g, ti_local = self._template_map[template_index]
            self._correlate_windows(target_g, ser, W, ti_local, 1, result, support=support)
            if row_scales is not None:
                np.multiply(result, row_scales[:, None], out=result)
            return ret
        if templates is not None:
            return self._correlate_selected(ser, W, rows, row_scales, result, support, wait=wait)
        settle = []
        ok = False
        try:
            self._correlate_bank(ser, W, row_scales, result, settle, support)
            ok = True
        finally:
            gpus = list({id(x): x for x in settle}.values())
            for gpu in gpus:
                gpu.zero_columns_done(wait=False)
            if not (ok and not wait):
                for gpu in gpus:
                    gpu.settle_writes()
                    gpu._x_idle()
        return result

    def _template_selection(self, templates):
        """correlate_series' templates as distinct int64 bank indices, checked."""
        sel = np.asarray(templates, dtype=np.int64).ravel()
        if sel.size and (sel.min() < 0 or sel.max() >= self.n_templates):
            raise IndexError(f"templates out of range [0, {self.n_templates})")
        if np.unique(sel).size != sel.size:
            raise ValueError("templates must be distinct")
        return sel

    def _correlation_call(self, ser, W, scales, template_index, out, selection, support):
        """A correlate_series call's other arguments checked, and its output.

        Parameters
        ----------
        ser : ndarray
            The series as :meth:`_series_input` returns it.
        W : ndarray
            The windows, normalised.
        scales, template_index, out
            As :meth:`correlate_series` takes them.
        selection : ndarray or None
            The ``templates`` argument as :meth:`_template_selection` returns it.
        support : ndarray or None
            The ``out_support`` argument normalised, or None.

        Returns
        -------
        tuple
            ``(rows, row_scales, result, returned, support)``: the bank templates of the
            output's rows (None: every template in the bank's order), one float32 scale per
            output row or None, the 2-D output the rows are written into (``out``, or a new
            array), what :meth:`correlate_series` returns, and the output's support (None
            where the output may hold anything).
        """
        S = ser.size
        nt = self.n_templates
        if support is not None and out is None:
            raise ValueError("out_support describes out; pass out")

        if template_index is not None:
            if template_index < 0 or template_index >= nt:
                raise IndexError(f"template_index {template_index} out of range [0, {nt})")
            row_scales = None
            if scales is not None:
                sc_arr = np.ascontiguousarray(_from_any(scales), dtype=np.float32)
                if sc_arr.size == nt:
                    row_scales = sc_arr[template_index:template_index + 1]
                elif sc_arr.size == 1:
                    row_scales = sc_arr.ravel()[:1]
                else:
                    raise ValueError(f"scales must have length {nt} or 1 for single template")
            if out is not None:
                if not isinstance(out, np.ndarray) or out.dtype != np.complex64 \
                   or not out.flags.c_contiguous or not out.flags.writeable:
                    raise ValueError("out must be a writable C-contiguous complex64 array")
                if out.shape == (S,):
                    result = out.reshape(1, S)
                elif out.shape == (1, S):
                    result = out
                else:
                    raise ValueError(f"out shape {out.shape} must match ({S},) or (1, {S})")
                returned = out
            else:
                result, support = self._alloc_corr_output(
                    (1, S), S, int((W[:, 1] - W[:, 0]).sum()))
                returned = result[0]
            return (np.array([template_index], dtype=np.int64), row_scales, result, returned,
                    support)

        if selection is not None:
            shape = (selection.size, S)
        else:
            shape = (nt, S)
        if out is not None:
            if not isinstance(out, np.ndarray) or out.dtype != np.complex64 \
               or out.shape != shape or not out.flags.c_contiguous or not out.flags.writeable:
                raise ValueError(f"out must be a writable C-contiguous complex64 array of shape {shape}")
            result = out
        else:
            result, support = self._alloc_corr_output(shape, S, int((W[:, 1] - W[:, 0]).sum()))
        row_scales = None
        if scales is not None:
            sc = np.ascontiguousarray(_from_any(scales), dtype=np.float32)
            if sc.ndim != 1 or sc.size != nt:
                if selection is not None:
                    raise ValueError(f"scales must be a 1D array of length {nt}")
                raise ValueError(f"scales must be a 1D array of length {nt}, got shape {sc.shape}")
            row_scales = sc if selection is None else sc[selection]
        return selection, row_scales, result, result, support

    def _series_input(self, series):
        """The series correlate_series correlates: 1-D, real where every group reads a real
        series, else complex64."""
        if (type(series) is np.ndarray and series.dtype == np.complex64 and series.ndim == 1
                and series.flags.c_contiguous):
            return series
        a = _from_any(series)
        # A real series stays real (a real-real-complex hierarchy's middle stage filtering
        # the real top output) where every group reads one: on the CPU, half-size block
        # transforms (correlate_series_continuous_real); on a GPU, a forward that reads
        # the real samples in place. Elsewhere it is widened to complex.
        if (isinstance(a, np.ndarray) and not np.iscomplexobj(a)
                and self._correlation_reads_real()):
            # A GPU forward reads one lane of a complex row (stride 2) in place; the CPU's
            # half-size transforms take a contiguous series.
            lane = (a.dtype == np.float32 and a.ndim == 1 and a.strides == (8,)
                    and _device.parse(self.device).kind != 'cpu')
            ser = a if lane else np.ascontiguousarray(a, np.float32)
        else:
            ser = _host_copy(a, np.complex64)
        if ser.ndim != 1:
            raise ValueError("series must be a 1D array")
        return ser

    def keep_series(self, series):
        """Keep the block spectra this bank's correlations compute of a series, for every later
        correlation of it, until :meth:`release_series`.

        A caller that correlates one series in several calls over different templates (a
        search under a memory budget correlates its root output once per block of middles)
        then transforms each of the series' blocks once, as a single call over every template
        does. The results are the same either way. Each kept block holds 8 bytes per sample of
        its group's block length (block length x 8 bytes per block the calls touched, per
        group), counted in :attr:`nbytes` and in :attr:`kept_series_bytes`. Only CPU
        correlation plans keep spectra.

        Parameters
        ----------
        series : ndarray
            The array the correlation calls are given: 1-D, C-contiguous, float32 or
            complex64. The bank holds a reference to it. The caller keeps a series after
            writing it and does not write it again while it is kept; keeping one already kept
            drops the spectra kept for it (its contents may have been rewritten since).
        """
        if not (isinstance(series, np.ndarray) and series.ndim == 1
                and series.dtype in (np.float32, np.complex64) and series.flags.c_contiguous):
            raise ValueError("keep_series takes a 1-D C-contiguous float32 or complex64 array")
        self._keeps_series = True               # its calls share blocks (_windows_layout)
        for g in self._groups:
            mf = getattr(g.get_correlation_plan(), "_mf", None)
            if mf is not None:
                mf.keep_series(series)

    def release_series(self, keep_templates=None, series=None):
        """Free the block spectra kept by :meth:`keep_series` and forget its series.

        Parameters
        ----------
        keep_templates : collection of int, optional
            When given, groups holding any of these template indices keep their kept
            spectra and all other groups release theirs. Default None: every group
            releases its kept spectra.
        series : ndarray, optional
            When given, releases only the kept spectra of ``series`` on the unkept
            groups. Default None: releases all kept series on those groups.
        """
        keep = None if keep_templates is None else {int(t) for t in keep_templates}
        if keep is None and series is None:
            self._keeps_series = False
        for g in self._groups:
            if keep is not None and any(int(t) in keep for t in g.template_indices):
                continue
            mf = getattr(g.__dict__.get("_corr_plan"), "_mf", None)
            if mf is not None:
                if series is None:
                    mf.release_series()
                else:
                    mf.release_series(series)

    @property
    def kept_series_bytes(self) -> int:
        """The bytes the spectra kept by :meth:`keep_series` hold."""
        return sum(int(mf.kept_bytes()) for mf in (
            getattr(g.__dict__.get("_corr_plan"), "_mf", None) for g in self._groups)
            if mf is not None)

    def correlate_series_channels(self, series, windows, out, out_support, templates=None,
                                  wait=True):
        """correlate_series(series[i], windows=windows[i], out=out[i],
        out_support=out_support[i], templates=templates, wait=wait) for every i: the
        channels (detectors) of one middle stage, which a search filters together.

        On a GPU each group's correlation of every channel is one submission whose
        dispatches the device runs together (_correlate_windows_channels): one channel's
        call fills the device for a few rounds of workgroups and ends on a partly filled
        one. The results are each call's.

        Parameters
        ----------
        series : sequence of ndarray
            One series per channel, as :meth:`correlate_series` takes it.
        windows : sequence
            One windows argument per channel.
        out : sequence of ndarray
            One output per channel: ``(n_templates, len(series[i]))``, or
            ``(len(templates), len(series[i]))``, C-contiguous complex64.
        out_support : sequence
            One ``out_support`` per channel (None: all of that output is written).
        templates : sequence of int, optional
            As :meth:`correlate_series`; the same for every channel. Default None: all.
        wait : bool, optional
            As :meth:`correlate_series`. Default True.

        Returns
        -------
        list of ndarray
            ``out``.
        """
        series, windows, out, out_support = (list(series), list(windows), list(out),
                                             list(out_support))
        if not (len(series) == len(windows) == len(out) == len(out_support)):
            raise ValueError("give one series, windows, out and out_support per channel")
        if self._correlates_on_cpu():
            # Every channel's every group: the correlation steps of one table, one C call.
            # Channels often share one windows or support object: each is normalised once.
            sel = None if templates is None else self._template_selection(templates)
            normalised, calls = {}, []
            for a, w, o, sup in zip(series, windows, out, out_support):
                ser = self._series_input(a)
                S = ser.size
                W = normalised.get((id(w), S))
                if W is None:
                    W = normalised[(id(w), S)] = self._call_windows(w, S)[0]
                support = None
                if sup is not None:
                    support = normalised.get((id(sup), S, "support"))
                    if support is None:
                        support = normalised[(id(sup), S, "support")] = _normalize_windows(sup, S)
                rows, _, result, _, support = self._correlation_call(ser, W, None, None, o, sel,
                                                                     support)
                calls.append((self, ser, W, support, rows, result))
            if calls:
                _batches._cpu_correlate(calls)
            return out
        self._groups
        sel = (np.arange(self.n_templates) if templates is None
               else np.asarray(templates, dtype=np.int64).ravel())
        sers = [self._series_input(a) for a in series]
        # runs of rows adjacent in the result and in one group: (group, first local, first row,
        # count), as _correlate_selected forms them
        runs = []
        for j, t in enumerate(sel):
            g, li = self._template_map[int(t)]
            if runs and runs[-1][0] is g and runs[-1][1] + runs[-1][3] == li:
                runs[-1][3] += 1
            else:
                runs.append([g, li, j, 1])
        shape_ok = all(isinstance(o, np.ndarray) and o.dtype == np.complex64
                       and o.shape == (sel.size, ser.size) and o.flags.c_contiguous
                       and o.flags.writeable for o, ser in zip(out, sers))
        if (len(sers) < 2 or not shape_ok or np.unique(sel).size != sel.size
                or sel.min(initial=0) < 0 or sel.max(initial=0) >= self.n_templates
                or any((containing_samples(ser, g.get_correlation_plan()._gpu)
                        if ser.dtype == np.float32 else None) is None
                       for ser in sers for g, _, _, _ in runs
                       if getattr(g.get_correlation_plan(), '_gpu', None) is not None)
                or any(getattr(g.get_correlation_plan(), '_gpu', None) is None
                       for g, _, _, _ in runs)):
            # Channel by channel (a series outside device memory, one channel, a group on the
            # CPU, or arguments correlate_series rejects with its own message).
            for a, w, o, sup in zip(series, windows, out, out_support):
                self.correlate_series(a, windows=w, out=o, out_support=sup, templates=templates,
                                      wait=wait)
            return out
        Ws = [_normalize_windows(w, ser.size) for w, ser in zip(windows, sers)]
        sups = [None if sup is None else _normalize_windows(sup, ser.size)
                for sup, ser in zip(out_support, sers)]
        for W in Ws:
            self._add_corr_in(int((W[:, 1] - W[:, 0]).sum()))
        settle = []
        ok = False
        try:
            for g, li, j, cnt in runs:
                self._correlate_windows_channels(
                    g, [(ser, W, o[j:j + cnt], sup) for ser, W, o, sup in zip(sers, Ws, out, sups)],
                    li, cnt, settle)
            ok = True
        finally:
            gpus = list({id(x): x for x in settle}.values())
            for gpu in gpus:
                gpu.zero_columns_done(wait=False)
            if not (ok and not wait):
                for gpu in gpus:
                    gpu.settle_writes()
                    gpu._x_idle()
        return out

    def wait(self) -> None:
        """Finish work this bank's devices left in flight (correlate_series(wait=False))."""
        for g in self._groups:
            for plan in (getattr(g, '_corr_plan', None), g.plan):
                settle = getattr(getattr(plan, '_gpu', None), 'settle_writes', None)
                if settle is not None:
                    settle()

    def _stage_series(self, ser):
        """ser in device-shared memory usable by every group's correlation plan: ser itself if
        it is, else one copy for the whole bank (each group copied the series into its own
        staging buffer, ~0.6 ms per group per call at 2^20 samples), else ser.

        Two staging buffers alternate per call. Each remembers, per device, the write its
        call left in flight (_staging_done): rewriting it waits for exactly that call (two
        back), not for every write on the device."""
        gpus = []
        for g in self._groups:
            gpu = getattr(g.get_correlation_plan(), '_gpu', None)
            if gpu is None:
                return ser
            gpus.append(gpu)
        if len(gpus) < 2 or gpus[0].props.host_pointer_views:
            return ser                       # one group, or unified memory read in place
        if all((containing_samples(ser, gpu) if ser.dtype == np.float32
                else shared_buffer(ser, gpu)) is not None for gpu in gpus):
            return ser                       # read in place (a real series by its layout)
        bufs = self.__dict__.setdefault('_ser_stagings', [])
        k = self.__dict__.get('_ser_staging_next', 0) % 2
        self._ser_staging_next = k + 1
        while len(bufs) <= k:
            bufs.append([None, []])
        slot = bufs[k]
        for gpu, token in slot[1]:
            gpu.settle_until(token)          # the call that read this buffer has finished
        slot[1] = []
        staged = slot[0]
        if staged is None or staged.shape != ser.shape or staged.dtype != ser.dtype or any(
                shared_buffer(staged, gpu) is None for gpu in gpus):
            staged = gpus[0].empty_shared(ser.shape, ser.dtype)
            if any(shared_buffer(staged, gpu) is None for gpu in gpus):
                return ser
            slot[0] = staged
        self._fill_staging(staged, ser)
        self._staging_slot = slot
        return staged

    def _staging_done(self):
        """Remember, per device, the write left in flight by the call that read the staging
        buffer just filled (see _stage_series)."""
        slot = self.__dict__.pop('_staging_slot', None)
        if slot is None:
            return
        devs = {id(g.get_correlation_plan()._gpu): g.get_correlation_plan()._gpu
                for g in self._groups}.values()
        slot[1] = [(gpu, gpu.write_token()) for gpu in devs]

    @staticmethod
    def _fill_staging(staged, ser):
        staged[:] = ser

    def _correlate_bank(self, ser, W, scales_arr, result, settle, support=None):
        ser = self._stage_series(ser)
        try:
            self._correlate_groups(ser, W, scales_arr, result, settle, support)
        finally:
            self._staging_done()

    def _correlates_on_cpu(self) -> bool:
        """Whether every group's correlation plan is a CPU plan: the bank's correlation calls
        then run as correlation steps (_batches._cpu_correlate). Kept per set of groups."""
        built = self._groups
        known = self.__dict__.get('_corr_on_cpu')
        if known is None or known[0] is not built:
            known = (built, all(getattr(g.get_correlation_plan(), '_gpu', None) is None
                                for g in built))
            self._corr_on_cpu = known
        return known[1]

    def _correlation_reads_real(self) -> bool:
        """Whether every group's correlation plan reads a real series itself: the CPU's, or a
        GPU's whose forward takes real samples (one-stage, n <= 65536)."""
        if _device.parse(self.device).kind == 'cpu':
            return True
        self._groups
        return all(_gpu_reads_real(g.get_correlation_plan()._gpu, g.n) for g in self._groups)

    def _alloc_corr_output(self, shape, S: int, w_span: int):
        """Allocate a correlation output array and its initial dirty-region support.

        On CPU when windows cover more than half of S, uninitialized page-aligned memory backed
        by a 1-slot weakref-finalized pool avoids both user-space zero-fill and >32 MiB glibc
        mmap/munmap kernel page-fault zeroing once an earlier result and all views over it are
        freed, while _correlate_windows clears only unwritten margins. Sparse windows and GPU
        outputs retain calloc zero-page backing so untouched pages are never faulted.
        """
        dtype = np.dtype(np.complex64)
        nbytes = int(np.prod(shape)) * dtype.itemsize
        if nbytes > 0 and _device.parse(self.device).kind == 'cpu' and w_span > S // 2:
            page = 16384
            need = nbytes + page
            pool = self.__dict__.setdefault('_corr_out_pool', [])
            raw = None
            while pool:
                try:
                    cand = pool.pop()
                except IndexError:
                    break
                if cand.size >= need:
                    raw = cand
                    break
            if raw is None:
                raw = np.empty(need, dtype=np.uint8)
            off = (-raw.ctypes.data) % page
            owner = _RecycledBuffer(raw, off, shape, dtype)
            wself = weakref.ref(self)

            def _return_raw(buf=raw, bank_ref=wself):
                bank = bank_ref()
                if bank is not None:
                    free_list = bank.__dict__.get('_corr_out_pool')
                    if free_list is not None and len(free_list) < 1:
                        free_list.append(buf)

            weakref.finalize(owner, _return_raw)
            return np.asarray(owner), None
        return (_aligned_zeros(shape, dtype=dtype, align=16384),
                np.empty((0, 2), dtype=np.int64))

    def _correlate_selected(self, ser, W, sel, row_scales, result, support=None, wait=True):
        """correlate_series(templates=...) on a device: row j of result is template sel[j],
        scaled by row_scales[j] when given (arguments checked by _correlation_call)."""
        self._groups
        # runs of rows adjacent in the result and in one group: (group, first local, first row, count)
        runs = []
        for j, t in enumerate(sel):
            g, li = self._template_map[int(t)]
            if runs and runs[-1][0] is g and runs[-1][1] + runs[-1][3] == li:
                runs[-1][3] += 1
            else:
                runs.append([g, li, j, 1])
        settle = []
        ok = False
        try:
            ser = self._stage_series(ser)
            try:
                for g, li, j, cnt in runs:
                    self._correlate_windows(g, ser, W, li, cnt, result[j:j + cnt], settle,
                                            support=support)
            finally:
                self._staging_done()
            ok = True
        finally:
            # Scales are applied on the host below, so a scaled call finishes its work here.
            gpus = list({id(x): x for x in settle}.values())
            for gpu in gpus:
                gpu.zero_columns_done(wait=False)
            if not (ok and not wait and row_scales is None):
                for gpu in gpus:
                    gpu.settle_writes()
                    gpu._x_idle()
        if row_scales is not None:
            np.multiply(result, row_scales[:, None], out=result)
        return result

    def _correlate_groups(self, ser, W, scales_arr, result, settle, support=None):
        S = ser.size
        for g in self._groups:
            g_indices = g.template_indices
            g_cnt = len(g_indices)
            if g_cnt == 0:
                continue
            is_contiguous_slice = (
                (g_indices[-1] - g_indices[0] + 1 == g_cnt) and
                np.array_equal(g_indices, np.arange(g_indices[0], g_indices[0] + g_cnt))
            )
            if is_contiguous_slice:
                g_dest = result[g_indices[0] : g_indices[0] + g_cnt]
            else:
                # Interleaved templates: compute into a group-sized array, then scatter.
                g_dest = _page_aligned_empty((g_cnt, S), dtype=np.complex64)
            # Only a group written in place with nothing to do after may stay in flight.
            late = is_contiguous_slice and scales_arr is None
            # a scratch destination holds anything: all of it is written
            self._correlate_windows(g, ser, W, 0, g_cnt, g_dest, settle if late else None,
                                    support=support if is_contiguous_slice else None)
            if scales_arr is not None:
                np.multiply(g_dest, scales_arr[g_indices][:, None], out=g_dest)
            if not is_contiguous_slice:
                result[g_indices] = g_dest


def _stored_bins(g):
    """Bins stored per template spectrum of group g (n, or n/2 when Hermitian-packed)."""
    return g._stored_bins


def _dif_plan(plan):
    """Whether plan is a band-limited flat plan (two-channel decimation in frequency), whose
    windows and bins are counted on its half-rate grid."""
    return (getattr(plan, '_bandlimited', False)
            and not getattr(plan, '_is_hierarchical', False))


def _bin_phases(g, plan, W, cache_key, bs, bstarts, bws, bwe):
    """Each block's bin phase for windows W at bin size bs, or None where every window's
    bins already start at its blocks' window starts (`_window_bin_phases`).

    Every entry is padded to the call's largest bin count: an entry with fewer bins starts
    its numbering whole bins earlier (empty bins before its window), so the group is one
    call rather than one per bin count; each call pays its setup and the Q15 screen's
    preparation again. The group memoises the phases under (cache_key, bs)."""
    pkey = ('_bin_phase', cache_key, bs)
    memo = g.__dict__.setdefault('_phase_memo', {})
    if pkey not in memo:
        if len(memo) >= 16:
            memo.clear()
        ph = _window_bin_phases(W, bstarts, bws, bs)
        if ph is not None:
            w_end = (np.minimum(bwe, g.n) if _dif_plan(plan) else bwe).astype(np.int64)
            counts = (w_end - bws.astype(np.int64) + ph.astype(np.int64) + bs - 1) // bs
            ph = (ph.astype(np.int64) + bs * (counts.max() - counts)).astype(np.uint32)
        memo[pkey] = ph
    return memo[pkey]


def _blocks_by_bin_count(plan, N, bs, bstarts, bws, bwe, bph):
    """A group's blocks as the calls that filter them: [(starts, window starts, window
    ends, bin phases or None)], the blocks of one call having one bin count. With bin
    phases the blocks are one call (the phases pad every block to the same count); so are
    they when a bin is at least a block."""
    if bph is not None:
        return [(bstarts, bws, bwe, bph)]
    if _dif_plan(plan):
        bs_k = max(1, bs // 2) if bs < N else N // 2
        wk_s = (bws // 2).astype(np.int64)
        wk_e = ((np.minimum(bwe, N) + 1) // 2).astype(np.int64)
        return _bin_count_groups(
            bstarts, bws, bwe, np.maximum(1, (wk_e - wk_s + bs_k - 1) // bs_k))
    if bs >= N:
        return [(bstarts, bws, bwe, None)]
    return _bin_count_groups(bstarts, bws, bwe, ((bwe - bws + bs - 1) // bs).astype(np.int64))


def _bin_count_groups(bstarts, bws, bwe, bin_counts):
    """Returns the blocks split into run_series calls of one bin count each: a list of
    (starts, window starts, window ends, None), one per bin count in increasing order, or
    one entry holding every block when they all have the same count."""
    if len(bstarts) <= 1 or np.all(bin_counts == bin_counts[0]):
        return [(bstarts, bws, bwe, None)]
    groups = []
    for u in np.unique(bin_counts):
        m = bin_counts == u
        groups.append((bstarts[m], bws[m], bwe[m], None))
    return groups


# The batch machinery (_batches, and the _steps and _followup_cpu it calls) reads this
# module's helpers, so it is imported last; the class's batch methods reach it when they are
# called.
from . import _batches, _followup_cpu
