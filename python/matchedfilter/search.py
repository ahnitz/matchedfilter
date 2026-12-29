"""A hierarchical search: a tree of filters run over transformed input blocks.

See docs/hierarchical-search-design.md. The caller describes the hierarchy (a root
filter, inner FIR filters below it, searched leaf banks below those), hands over its
input blocks per channel and, through hooks, sees each node's series while it is held
in memory. The library chooses how the work is laid out.

Phase 1 of the design: one chunk per input block, each block filtered on its own (its
valid span padded by the filters' reach, as a caller filtering block by block would).
On a GPU search the root runs on the device or the host, as measured (_gpuroot).
"""
from collections import OrderedDict
from typing import Callable, Dict, List, NamedTuple, Optional
import time

import numpy as np

from . import _banktrial, _batches, _core, _gatedraws, _gpuroot, _held, _hierarchical, _steps, gatechain
from ._choice import playing
from ._errors import UnsupportedSize
from .time_domain import (TimeDomainFilterBank, FilterResults, _EMPTY_FILTER_RESULTS,
                          _OwnedReference, _SAME_PROFILE, _mapped_zeros, _normalize_windows,
                          _settle_device_writes)
from .device import parse as _parse_device

__all__ = ["Root", "Inner", "Leaf", "BlockInput", "HierarchicalSearch", "SeriesContext",
           "PeaksContext", "ChunkContext"]


class Leaf:
    """A searched bank of FIR templates filtering its parent's output.

    The taps may be given as a loader, a callable the search calls when it builds the
    leaf's bank, so that a caller whose banks do not all fit in memory at once (a search
    with a ``memory_budget``) need not hold every leaf's taps either. The search keeps no
    reference to what the loader returns beyond what the bank holds, and calls it once for
    each bank it builds: once without a budget, where the bank is kept; once per run under
    a budget, where each bank is built for its block of middles and released after it.

    Parameters
    ----------
    taps : ndarray or callable
        (T, max_taps) float32 or complex64 rows. Row t's centre tap, ``counts[t] // 2``, is
        at lag 0, as :class:`TimeDomainFilterBank` takes them. Or a callable taking no
        arguments that returns those rows; ``complex_taps`` must then say which type they
        are.
    counts : array_like of int
        Taps used per row.
    lags : array_like of int, optional
        Per template, a sample offset subtracted from a peak's sample before the threshold
        envelope is evaluated there. Default None: 0.
    node_id : object, optional
        The caller's name for the group, handed back to hooks.
    complex_taps : bool, optional
        Whether the taps are complex64. Required when ``taps`` is a loader; with an array
        it may be omitted (default None: read from the array) and must agree with it.

    Raises
    ------
    ValueError
        If ``lags`` does not give one offset per template, if ``taps`` is a loader and
        ``complex_taps`` is not given, or if ``complex_taps`` contradicts the array.
    """

    def __init__(self, taps, counts, lags=None, node_id=None, complex_taps=None):
        self.taps = taps
        self.counts = np.asarray(counts, dtype=np.int64)
        self.lags = (np.zeros(len(self.counts), dtype=np.int64) if lags is None
                     else np.asarray(lags, dtype=np.int64))
        if self.lags.shape != self.counts.shape:
            raise ValueError("lags must give one offset per template")
        self.node_id = node_id
        if callable(taps):
            if complex_taps is None:
                raise ValueError("complex_taps must say whether a taps loader's rows are "
                                 "complex64 (True) or float32 (False)")
            self.complex_taps = bool(complex_taps)
        else:
            self.complex_taps = bool(np.iscomplexobj(taps))
            if complex_taps is not None and bool(complex_taps) != self.complex_taps:
                raise ValueError("complex_taps=%r contradicts the taps' type (%s)"
                                 % (complex_taps, "complex" if self.complex_taps else "real"))

    def read_taps(self):
        """The leaf's tap rows: the array given, or what the loader returns now.

        Returns
        -------
        ndarray
            (T, max_taps) rows, T being the number of templates.

        Raises
        ------
        ValueError
            If a loader returns anything but a 2-D array of one row per template, of the
            type ``complex_taps`` declared.
        """
        if not callable(self.taps):
            return self.taps
        taps = self.taps()
        if not (isinstance(taps, np.ndarray) and taps.ndim == 2
                and taps.shape[0] == len(self.counts)):
            raise ValueError("a leaf's taps loader must return a 2-D array of %d rows (one "
                             "per template); got %r" % (len(self.counts),
                                                        getattr(taps, "shape", type(taps))))
        if bool(np.iscomplexobj(taps)) != self.complex_taps:
            raise ValueError("a leaf's taps loader returned %s rows, but complex_taps=%r"
                             % (taps.dtype, self.complex_taps))
        return taps


class Inner:
    """An FIR filter on its parent's output, whose own output its children filter.

    Parameters
    ----------
    taps : ndarray
        1-D taps. The centre tap, ``count // 2``, is at lag 0.
    count : int, optional
        Taps used. Default None: all of them.
    children : sequence, optional
        The nodes that filter this one's output: :class:`Inner` or :class:`Leaf`.
    node_id : object, optional
        The caller's name for the node, handed back to hooks.

    Raises
    ------
    ValueError
        If ``taps`` is not one row or ``count`` is not in [1, len(taps)].
    """

    def __init__(self, taps, count=None, children=(), node_id=None):
        self.taps = np.asarray(taps)
        if self.taps.ndim != 1:
            raise ValueError("an inner filter's taps are one row")
        self.count = int(len(self.taps) if count is None else count)
        if not (1 <= self.count <= len(self.taps)):
            raise ValueError("inner filter count (%d) must be in [1, %d]"
                             % (self.count, len(self.taps)))
        self.children = list(children)
        self.node_id = node_id


class Root:
    """The root filter: a one-sided spectrum on the input blocks' frequency grid.

    Its output for an input block D is the real series ``scale * C2R(conj(spectrum) D)``
    over bins [band[0], band[1]) (twice the real part of the analytic series), with the
    scale given per block by the caller (:class:`BlockInput`).

    Parameters
    ----------
    spectrum : ndarray or callable
        The one-sided spectrum, complex64. Or a loader, a callable taking no arguments that
        returns it: a search calls it when a run reaches the root and keeps nothing of it
        after, so a search over thousands of roots need not have every root's spectrum in
        memory (8 MB each for 1024 s at 2048 Hz) where the caller can make one quickly.
    band : tuple of int
        ``(first, stop)`` bins the root filters.
    children : sequence, optional
        The nodes that filter the root's output: :class:`Inner` or :class:`Leaf`.
    profile : tuple or dict, optional
        ``(w, delta_f)``, the expected signal power spectrum the leaf banks' gates are
        calibrated with (:meth:`TimeDomainFilterBank.set_reference`), or a dict
        ``{channel: (w, delta_f)}`` where the channels' noise spectra differ (two
        detectors). Each leaf bank then holds a calibration for every channel's profile over
        one copy of its templates (on a GPU: a bank for each profile). A channel the dict
        does not name takes the first profile. A search reads a profile array once, when it
        calibrates the first leaf bank with it, and calibrates every leaf bank of the root
        and channel on that copy: an edit in place after that is seen by the next search.
        The copy is kept. The grid need be no finer than the leaf banks' blocks resolve (0.5
        Hz for blocks up to 4096 samples at 2048 Hz): summed onto one, a profile given at the
        input blocks' resolution takes kilobytes for its megabytes.
    node_id : object, optional
        The caller's name for the root, handed back to hooks.
    """

    def __init__(self, spectrum, band, children=(), profile=None, node_id=None):
        self.spectrum = (spectrum if callable(spectrum)
                         else np.ascontiguousarray(spectrum, dtype=np.complex64))
        self.band = (int(band[0]), int(band[1]))
        self.children = list(children)
        self.profile = profile
        self.node_id = node_id

    def read_spectrum(self):
        """The spectrum: the array given, or what the loader returns now."""
        if not callable(self.spectrum):
            return self.spectrum
        spectrum = np.ascontiguousarray(self.spectrum(), dtype=np.complex64)
        if spectrum.ndim != 1 or len(spectrum) < self.band[1]:
            raise ValueError("a root's spectrum loader must return a 1-D spectrum that covers "
                             "its band (%d bins); got shape %r" % (self.band[1], spectrum.shape))
        return spectrum


class BlockInput:
    """One channel's input: transformed blocks of a common length n.

    Parameters
    ----------
    spectra : sequence of ndarray
        One one-sided spectrum per block (n/2 + 1 bins, complex64), read, never written. A
        GPU search keeps a device copy of each block's array for as long as the array object
        lives, so that searches over the same blocks (one per root, as PyCBC builds them)
        upload each block once; it checks the array's contents before each use (one read of
        the array) and uploads it again where a caller rewrote it in place.
    valid : sequence of tuple of int
        Per block, the (start, stop) samples of its output that are searched (pycbc: a
        segment's analysis range).
    root_scale : callable
        ``root_scale(root, block)`` gives the root output's scale for a block.
    tags : sequence, optional
        Opaque per-block objects handed back to hooks.
    psds : sequence, optional
        Per-block real power spectral densities by which ``spectra`` are divided over
        ``root.band`` when computing root outputs (allowing callers to supply raw strain
        spectra without keeping overwhitened copies). ``None`` (or ``None`` entries) use
        ``spectra`` directly.

    Raises
    ------
    ValueError
        If ``valid``, ``tags``, or ``psds`` does not give one entry per block.
    """

    def __init__(self, spectra, valid, root_scale, tags=None, psds=None):
        self.spectra = list(spectra)
        self.valid = [(int(a), int(b)) for a, b in valid]
        if len(self.valid) != len(self.spectra):
            raise ValueError("one valid span per block")
        self.tags = list(tags) if tags is not None else [None] * len(self.spectra)
        if len(self.tags) != len(self.spectra):
            raise ValueError("one tag per block")
        self.psds = list(psds) if psds is not None else [None] * len(self.spectra)
        if len(self.psds) != len(self.spectra):
            raise ValueError("one psd per block")
        self.root_scale = root_scale


class ChunkContext(NamedTuple):
    """What an ``on_chunk`` hook is given after a chunk.

    Attributes
    ----------
    chunk : int
        The chunk's number.
    channels : list of str
        The channels active in the chunk.
    tags : dict
        Per channel, the chunk's tag from :class:`BlockInput`.
    """
    chunk: int
    channels: List[str]
    tags: Dict[str, object]


class SeriesContext(NamedTuple):
    """A node's output for one chunk, for every active channel, as ``on_series`` is given it.

    Attributes
    ----------
    node : Root
        The node.
    chunk : int
        The chunk's number.
    channels : list of str
        The channels active in the chunk.
    tags : dict
        Per channel, the chunk's tag.
    series : dict
        Per channel, the node's output series. The arrays are the search's own buffers,
        valid while the hook runs: a later chunk's output is written into them, and the
        stages below read them, so a hook copies what it keeps and does not write to them.
    """
    node: object
    chunk: int
    channels: List[str]
    tags: Dict[str, object]
    series: Dict[str, np.ndarray]


def _spans_cover(support, requested):
    for a, b in requested:
        if b <= a:
            continue
        if not any(sa <= a and b <= sb for sa, sb in support):
            return False
    return True


class PeaksContext:
    """A leaf's peaks for one chunk, with read access to its ancestors' series.

    An ``on_peaks`` hook is given one per leaf per chunk. Its attributes ``root``,
    ``leaf``, ``chunk``, ``channels`` and ``tags`` say where it is, and ``peaks`` holds per
    channel the leaf's :class:`FilterResults` above the threshold envelope.
    """

    def __init__(self, search, root, leaf, chunk, channels, tags, peaks, held, scales,
                 support=None):
        self.root, self.leaf, self.chunk = root, leaf, chunk
        self.channels, self.tags, self.peaks = channels, tags, peaks
        self._search, self._held, self._scales = search, held, scales
        self._support = support or {}
        # The search's inner rows are settled at the first read: nothing writes them again
        # while the chunk's hooks run.
        self._settled = False

    def envelope(self, channel):
        """The threshold envelope's values at a channel's peaks.

        Parameters
        ----------
        channel : str
            The channel.

        Returns
        -------
        ndarray or None
            Aligned with ``peaks[channel]``: the envelope as the search evaluated it,
            ``e(sample - lag)``. None without an envelope.
        """
        return self._scales.get(channel)

    def _node_series(self, channel, node):
        """node's series in channel for this chunk, or a ValueError saying which nodes are
        readable: the chunk computes only the inner nodes its leaves need (under a memory
        budget, only those of the leaf's block of middles)."""
        try:
            return self._held[channel][id(node)]
        except KeyError:
            pass
        name = getattr(node, "node_id", node)
        if (self._search.memory_budget is not None
                and id(node) not in self._search._block_nodes):
            raise ValueError(
                "node %r has no series in this chunk: it is a middle of another block, and "
                "under a memory budget a hook reads the root's series and those of the inner "
                "nodes of the leaf's own block of middles (the leaf's ancestors among them)"
                % (name,))
        raise ValueError("node %r has no series in this chunk: none of its leaves has a window "
                         "in it (a chunk computes the inner nodes its leaves need: every "
                         "ancestor of a leaf with a window in the chunk)" % (name,))

    def support(self, channel, node=None):
        """The intervals of a node's output that were computed in a channel for this chunk.

        Parameters
        ----------
        channel : str
            The channel.
        node : Root or Inner, optional
            The node. Default None: this leaf's parent.

        Returns
        -------
        list of tuple of int
            (start, stop) intervals in the node's series.

        Raises
        ------
        ValueError
            If the chunk computed no series of the node (see :meth:`series`).
        """
        node = self._search._parent[id(self.leaf)] if node is None else node
        chan_sup = self._support.get(channel)
        if chan_sup is not None and id(node) in chan_sup:
            return list(chan_sup[id(node)])
        return [(0, len(self._node_series(channel, node)))]

    def series(self, channel, node=None, span=None):
        """The output of a node in a channel, for this chunk.

        Parameters
        ----------
        channel : str
            The channel.
        node : Root or Inner, optional
            The node. Default None: this leaf's parent.
        span : tuple of int, optional
            ``(start, stop)`` the caller will read; checked to lie within the computed support.

        Returns
        -------
        ndarray
            A view valid only during the hook; copy it to keep it.

        Raises
        ------
        ValueError
            If ``span`` lies outside the node's computed support, or the chunk computed no
            series of the node: it computes the root's and those of the inner nodes its
            leaves need -- every ancestor of a leaf with a window in it, and under a memory
            budget only those of the leaf's own block of middles.
        """
        search = self._search
        node = search._parent[id(self.leaf)] if node is None else node
        if not self._settled:
            search._settle(self.root)
            self._settled = True
        ser = self._node_series(channel, node)
        if span is not None:
            req = _clip([(int(span[0]), int(span[1]))], 0, len(ser))
            sup = self.support(channel, node)
            if not _spans_cover(sup, req):
                raise ValueError("requested series span %r in channel %r lies outside "
                                 "computed support %r" % (span, channel, sup))
        return ser

    def refilter(self, channel, windows, binsize, threshold, template_index=None):
        """Filter this leaf's parent series again, in other windows, bin size and threshold.

        No envelope applies.

        Parameters
        ----------
        channel : str
            The channel.
        windows : optional
            Windows in the forms :meth:`TimeDomainFilterBank.filter_series` takes.
        binsize : int
            Samples per peak bin.
        threshold : float
            SNR threshold.
        template_index : int, optional
            Filter only this template. Default None: every template of the leaf.

        Returns
        -------
        FilterResults
            The peaks, as :meth:`TimeDomainFilterBank.filter_series` returns them.

        Raises
        ------
        ValueError
            If the windows, widened by the samples a template reads around them (about half
            the longest template filtered, to each side), fall outside the parent series'
            computed support (:meth:`support`): the series holds zeros there, and peaks
            computed from them would be wrong.
        """
        ser = self.series(channel)
        # The bank's parser (time_domain._normalize_windows): the windows filter_series takes,
        # parsed as it parses them, so the support check and the call cannot disagree. A
        # lone slice with integer bounds (a search's follow-up) is what the parser makes of
        # it: its clipped span, if not empty.
        if (type(windows) is slice and (windows.step is None or windows.step == 1)
                and (windows.start is None or type(windows.start) is int)
                and (windows.stop is None or type(windows.stop) is int)):
            a, b, _ = windows.indices(len(ser))
            req = [(a, b)] if b > a else []
        else:
            req = [(int(a), int(b)) for a, b in _normalize_windows(windows, len(ser))]
        if not req and windows is not None:
            return _EMPTY_FILTER_RESULTS
        sup = self.support(channel)
        search = self._search
        bank = search.leaf_bank(self.root, self.leaf, channel)
        # A template reads the parent series around a sample -- its centre tap is tap
        # count // 2, so that many taps before the sample and the rest after, in data samples
        # -- and the series holds zeros where it was not computed: the windows and that reach
        # must lie in the support (the series' own ends are zeros for the bank too).
        which = slice(None) if template_index is None else [template_index]
        before = np.ceil((np.asarray(bank.tap_counts)[which] // 2) / bank.rate_ratio).astype(np.int64)
        after = np.asarray(bank.effective_data_counts)[which] - 1 - before
        before, after = int(before.max()), int(after.max())
        reach = [(max(a - before, 0), min(b + after, len(ser))) for a, b in req]
        if not _spans_cover(sup, reach):
            raise ValueError("refilter windows %r in channel %r, with the %d samples before "
                             "and %d after that a template reads around them, lie outside "
                             "computed series support %r" % (windows, channel, before, after, sup))
        return bank.filter_series(ser, windows=windows, binsize=binsize,
                                  threshold=threshold, template_index=template_index,
                                  profile=search._call_profile(self.root, channel))


def _held_bytes(owners):
    """The bytes these objects hold together (leaf banks, inner batches), each buffer and
    compiled object once (_held.Tally): what a search under a memory budget measures of a
    unit of its blocks of middles."""
    tally = _held.Tally()
    for owner in owners:
        tally.owned(owner)
    return tally.total


def _merge(spans):
    out = []
    for a, b in sorted(spans):
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _clip(spans, lo, hi):
    return [(max(lo, a), min(hi, b)) for a, b in spans if min(hi, b) > max(lo, a)]


class _Rows:
    """A channel's row slots and lane buffer, and where each may be nonzero: what an inner batch
    writes its outputs into. On the CPU the batches in one place of every root's tree use one
    (HierarchicalSearch._batches): roots run one after another, and whoever writes a slot next
    clears what it finds there."""

    __slots__ = ("slots", "support", "lane", "lane_support", "key")

    def __init__(self):
        self.slots = None           # (rows, length) complex64
        self.support = []           # per slot, the spans it was computed for: zero elsewhere
        self.lane = None            # (length,) float32
        self.lane_support = []
        self.key = None             # these, as a key (set_key)

    def set_key(self):
        self.key = (id(self.slots), tuple(tuple(w) for w in self.support),
                    tuple(self.lane_support))


class _InnerBatch:
    """The inner children of one node, filtered over the node's output.

    Real taps on a real series run as packed pairs: two filters as one complex filter
    h_a - i h_b, each placed so its own centre tap is the pair's centre, whose output is
    out_a + i out_b. Neighbours in tap count are paired. Other combinations run one row
    per child (complex output). The rows are a correlation bank (TimeDomainFilterBank,
    engine 'corr'), which chooses their block sizes.

    Rows are written into a channel's slots, reused across chunks. A slot reads as fresh:
    the correlation over the spans it was computed for and exact zero elsewhere. Each slot
    remembers those spans, and the bank clears only there (out_support), not the whole
    row every chunk.

    A real series that is a lane of a row its parent's batch writes later in a CPU chunk's
    table (prepare with a source) is read through the channel's lane buffer: a contiguous
    float32 series, filled by the table's lane copy before the rows are correlated, over the
    parent's spans and the spans the buffer held before, so that it equals the lane
    everywhere. The buffer remembers those spans as the slots remember theirs.

    options: more keyword arguments for the correlation bank (HierarchicalSearch's
    inner_options).

    rows: channel -> the _Rows its outputs go in, made where missing (default None: the
    batch's own).

    device: the device the rows are correlated on and stored in -- on a GPU search the
    leaves', so a leaf reads its parent's row (or its lane of a packed row) where the
    correlation wrote it, with no host round trip."""

    def __init__(self, children, length, real_input, device=None, rows=None, options=None):
        self.children = children
        self.length = int(length)
        counts = np.array([c.count for c in children], dtype=np.int64)
        order = np.argsort(counts)               # the pairing pycbc's middle stage used
        cplx = any(np.iscomplexobj(c.taps) for c in children)
        self.packed = bool(real_input) and not cplx
        self.real_input = bool(real_input)
        width = int(counts.max())
        if self.packed:
            npair = (len(children) + 1) // 2
            pc = np.array([int(max(counts[order[2 * q:2 * q + 2]])) for q in range(npair)],
                          dtype=np.int64)
            taps = np.zeros((npair, int(pc.max())), dtype=np.complex64)
            for r, ci in enumerate(order):
                q, lane = divmod(r, 2)
                c_i = int(counts[ci])
                o = int(pc[q]) // 2 - c_i // 2
                taps[q, o:o + c_i] += (1.0 if lane == 0 else -1j) * children[ci].taps[:c_i]
            rows_counts = pc
        else:
            dt = np.complex64 if cplx else np.float32
            taps = np.zeros((len(children), width), dtype=dt)
            for r, ci in enumerate(order):
                taps[r, :counts[ci]] = children[ci].taps[:counts[ci]]
            rows_counts = counts[order]
        self.n_rows = len(rows_counts)
        # child position -> (row, lane: 0 real part, 1 imaginary part, None the whole row)
        self.row_of = {}
        for r, ci in enumerate(order):
            self.row_of[int(ci)] = divmod(r, 2) if self.packed else (r, None)
        self.bank = TimeDomainFilterBank(taps, rows_counts, engine="corr", device=device,
                                         **(options or {}))
        self.bank._lays_short_calls = True
        for g in self.bank._groups:
            plan = g.get_correlation_plan()
            # what correlating the rows' series allocates on first use, allocated now
            # (_core.MF.reserve_series): the bank's bytes are what it holds while running
            if getattr(plan, "_gpu", None) is None:
                plan._continuous_plan().reserve_series(self.real_input)
        # An output depends on input within its filter's tap reach (centre tap to either end).
        self.tap_reach = int(rows_counts.max()) // 2
        self._chan = {}                          # channel -> rows, series and regions
        self._rows = {} if rows is None else rows
        self.in_flight = False                   # rows written on the device, not yet waited for
        self.reallocated = False                 # a channel's slots were replaced (prepare_job)
        self._alloc = self.bank.empty_shared if device is not None else None

    def _count_held(self, tally):
        """Count what the batch holds (_held.Tally): its correlation bank, and each channel's
        row slots and lane buffer. The series it is given are their writers'."""
        tally.owned(self.bank)
        for state in self._chan.values():
            tally.array(state["rows"].slots)
            tally.array(state["rows"].lane)

    def prepare(self, channel, series, regions, source=None):
        """Set channel's series and the merged (start, stop) spans its rows must hold this
        chunk.

        Parameters
        ----------
        channel : str
            The channel.
        series : ndarray
            The parent node's output in the channel.
        regions : list of tuple of int
            The spans the rows must hold.
        source : tuple, optional
            Where ``series`` lies when a CPU chunk's table writes it after this call: (the
            parent's batch, the slot of its row, the series' lane of the row: 0 the real
            part, 1 the imaginary part, None the whole row). A real series is then read
            through the channel's lane buffer, and ``lane_copy`` says what the table copies
            into it; a complex row is read in place. Default None: the series is written
            already, and a real lane of it is copied now. A batch with a real input given a
            whole complex row (a real filter whose batch writes complex rows because a
            sibling's taps are complex) reads the row's real part, the filter's output as
            _real_output defines it, both here and through the lane copy (part 0).
        """
        if len(series) != self.length:
            raise ValueError("an inner batch's input length changed between chunks")
        state = self._chan.get(channel)
        if state is None:
            state = self._chan[channel] = {"rows": self._rows.setdefault(channel, _Rows())}
        held = state["rows"]
        dt = np.float32 if self.real_input else np.complex64
        state["lane_copy"] = None
        # On a device a parent's row -- or its lane of a packed row (stride 2) -- is read
        # where it is; a host copy waits for the device's writes to it first.
        lane = (self._alloc is not None and isinstance(series, np.ndarray) and series.dtype == dt
                and series.ndim == 1 and series.strides in ((series.itemsize,), (8,)))
        if not lane and source is not None and (series.dtype != dt
                                                or not series.flags.c_contiguous):
            # the parent's row is written later in the table: its lane is copied there, over
            # the parent's spans and those the buffer held (zero elsewhere in both)
            parent, slot, part = source
            if held.lane is None:
                held.lane = _mapped_zeros((self.length,), dtype=np.float32)
            parent_regions = parent._chan[channel]["regions"]
            runs = _merge(list(parent_regions) + list(held.lane_support))
            state["lane_copy"] = (parent, slot, 0 if part is None else part,
                                  np.array(runs, dtype=np.int64).reshape(-1, 2), parent_regions)
            series = held.lane
        elif not lane:
            _settle_device_writes()
            # A real filter's output (_real_output: real taps on a real series) is the real
            # part of its row where its batch writes complex rows (a sibling has complex
            # taps); the lane copy takes the same part (part 0 for a whole row).
            if self.real_input and np.iscomplexobj(series):
                series = series.real
            series = np.ascontiguousarray(series, dtype=dt)
        state["series"] = series
        state["regions"] = regions

    def compute(self, channel, rows):
        """Rows (ascending) into channel's first len(rows) slots. Returns row -> slot."""
        return self.compute_channels([channel], rows)[channel]

    def compute_channels(self, channels, rows):
        """Rows (ascending) into each channel's first len(rows) slots, every channel in one
        bank call (TimeDomainFilterBank.correlate_series_channels: on a device, one
        submission per block-size group for all of them). Returns channel -> row -> slot."""
        for channel in channels:
            self._slots(channel, len(rows))
        # On a device the rows are left in flight: the leaves' forwards are ordered after them
        # on the GPU, and a host reader settles them first (HierarchicalSearch._settle).
        on_device = self._alloc is not None
        k = len(rows)
        sel = None if k == self.n_rows else rows
        states = [self._chan[c] for c in channels]
        supports = [_merge([w for j in range(k) for w in st["rows"].support[j]])
                    for st in states]
        self.bank.correlate_series_channels(
            [st["series"] for st in states], [st["regions"] for st in states],
            [st["rows"].slots[:k] for st in states], supports, templates=sel, wait=not on_device)
        self.in_flight = self.in_flight or on_device
        for st in states:
            st["rows"].support[:k] = [st["regions"]] * k
            st["rows"].set_key()
        return {c: {r: j for j, r in enumerate(rows)} for c in channels}

    def _slots(self, channel, k):
        """Make channel's slots hold at least k rows; returns its _Rows."""
        held = self._chan[channel]["rows"]
        if held.slots is None or held.slots.shape[0] < k:
            if self._alloc is None:
                held.slots = _mapped_zeros((k, self.length), dtype=np.complex64)
                held.support = [[] for _ in range(k)]
            else:
                # Device rows may hold anything (a recycled allocation): every sample is
                # support, so the bank clears what its windows do not write on the device.
                # A host fill of the rows wrote ~80 MB of device-visible memory per channel
                # for each search, 0.67 s of a pycbc job's 64 top templates.
                held.slots = self._alloc((k, self.length))
                held.support = [[(0, self.length)] for _ in range(k)]
            held.set_key()
            self.reallocated = True
        return held

    def support_key(self, channel):
        """What channel's slots and lane buffer hold, as a key: the slots' array, each slot's
        spans and the lane buffer's spans, or None before the channel has slots. A chunk's
        correlation steps clear by it (out_support) and its lane copies copy by it, so a
        search's compiled chunk is kept under it."""
        state = self._chan.get(channel)
        return None if state is None else state["rows"].key

    def prepare_job(self, channel, rows):
        """Prepare channel's first len(rows) slots and return (slot_of, (corr_job, self,
        channel, k)) for coupled CPU middle-to-leaf execution: the job correlates the first k
        slots; commit(channel, k) records it once it ran."""
        state = self._chan[channel]
        k = len(rows)
        held = self._slots(channel, k)
        regions = state["regions"]
        sel = None if k == self.n_rows else rows
        out_support = _merge([w for j in range(k) for w in held.support[j]])

        job = (self.bank, state["series"], dict(
            windows=regions,
            templates=sel,
            out=held.slots[:k],
            out_support=out_support,
        ))
        return {r: j for j, r in enumerate(rows)}, (job, self, channel, k)

    def commit(self, channel, k):
        """Record that channel's first k slots now hold the spans prepare gave, what the
        correlation job of prepare_job wrote, and that its lane buffer holds its parent's
        spans where the table copied a lane into it (lane_copy)."""
        state = self._chan[channel]
        held = state["rows"]
        held.support[:k] = [state["regions"]] * k
        if state["lane_copy"] is not None:
            held.lane_support = state["lane_copy"][4]
            state["lane_copy"] = None
        held.set_key()

    def drop_rows(self):
        """Give back the batch's own slots and lane buffers; its next chunk makes them again."""
        self._chan.clear()
        self._rows.clear()

    def view(self, channel, slot, pos):
        """Child pos's series in the slot its row was computed into."""
        row = self._chan[channel]["rows"].slots[slot]
        lane = self.row_of[pos][1]
        if lane is None:
            return row
        return row.real if lane == 0 else row.imag


class _Step(NamedTuple):
    """What one chunk of one root's walk carries."""
    root: object
    chunk: int
    active: list
    tags: dict
    held: dict          # channel -> node id -> series
    support: dict       # channel -> node id -> list of computed (start, stop) spans
    need: dict          # (leaf id, channel) -> spans its parent's series must hold
    win: dict           # (leaf id, channel) -> searched windows
    envelopes: dict
    pads: dict          # leaf id -> samples its parent's series holds past its windows
    live: set
    on_peaks: Optional[Callable]
    pending: list       # leaves in walk order, searched once the chunk's series exist
    corr_jobs: list     # CPU inner correlation jobs coupled with leaf filtering
    sources: dict       # (inner node id, channel) -> where its series lies in its parent's
    #                     slots, for a walk that defers every correlation: (batch, slot, lane)


class _ChunkPlan(NamedTuple):
    """A CPU chunk's inner correlations and leaf searches compiled into the steps of one table
    (_batches._chunk_steps), kept by the search under the chunk's key
    (HierarchicalSearch._cpu_chunk): what a run binds and what it leaves for the hooks."""
    steps: object       # _steps._Steps
    sources: list       # per series slot: the position of the channel whose root output it
    #                     is, or the array it is (a view of an inner node's slots)
    outs: list          # the correlation steps' outputs (inner nodes' slots)
    leaves: list        # the leaves searched, in walk order
    where: dict         # (leaf id, channel) -> the leaf call's position in the table
    lengths: list       # per leaf call, its series' length
    held: dict          # channel -> inner node id -> its series
    support: dict       # channel -> inner node id -> its computed spans
    commits: list       # (_Rows, slots written, their spans, the spans its lane buffer
    #                     holds after or None where the chunk copies no lane into it, the slot
    #                     state's key after)


#: A chunk shape whose jobs do not all run as one table (HierarchicalSearch._cpu_chunk).
_DECLINED = object()

#: Root transform plans by series length (HierarchicalSearch._root_plan).
_ROOT_PLANS: Dict[int, object] = {}


class HierarchicalSearch:
    """Run a forest of filter hierarchies over input blocks, delivering peaks through hooks.

    Parameters
    ----------
    roots : sequence of Root
        The hierarchies.
    threshold : float
        The leaf search threshold T.
    envelope_floor : float, optional
        The least value any threshold envelope a hook returns may take (default 1:
        envelopes only raise the threshold). Leaf banks are calibrated at
        T * envelope_floor, so no envelope can need a peak their gates dismissed. A channel
        given no envelope is held to T (an envelope of 1) when the floor is below 1; with a
        floor above 1 its peaks are those at or above T * envelope_floor, the least the
        banks find.
    leaf_options : dict, optional
        Keyword arguments for each leaf's :class:`TimeDomainFilterBank` (engine,
        false_dismissal, binsize, coarse_band_hz, first_stage_snr, device, fft_lengths,
        tap_sample_rate, data_sample_rate), not ``threshold``.
    inner_options : dict, optional
        Keyword arguments for the banks that compute the inner nodes' outputs: ``fft_lengths``,
        the block sizes they may use. Default None: each chooses by measured cost, for the
        longest series. Every middle filter's spectrum is held on its block, so a size fixes
        their memory, and a short one suits a search that computes little new output a run.
    context : int, optional
        Samples beyond a leaf's windows over which hooks may read or refilter its parent's
        series (default 0).
    min_pad : int, optional
        The fewest guard samples any leaf's parent series holds past its windows, for
        example for chi-squared blocks (default 0).
    memory_budget : int, optional
        Bytes the search's live leaf banks and inner series may hold. Default None: no
        budget; every leaf bank is built once, at its first use, and kept for the search's
        life, so later runs (a low-latency caller's next blocks) start at once. With a
        budget each root's direct children are searched in consecutive blocks (see
        :meth:`run`): a block's leaf banks are built just before it runs over every chunk
        and released after, before the next block's are built. A block is made of units --
        a child, or the two middles of a packed pair -- built one at a time. What the budget
        covers, measured at a block's end (each array and compiled object once): the block's
        leaf banks, the correlation banks and row slots of the inner batches below its
        middles, the root batch's row slots for its middles, and the root batch's own
        correlation bank (every middle's spectra and its correlation plans: about 0.75 MB a
        packed pair at 65536-sample blocks, 38 MB for a top of 100 middles of up to 3337
        taps), held by every block. A unit's leaf banks hold from their build what their runs
        read: each compiled plan allocates, when configured, the buffers its runs would make
        on first use (_core.HMF.reserve). What still grows while a block runs is sized by its
        calls -- peak tables, step tables and window layouts kept for the chunks' windows,
        the follow-up spectra -- and is learned per kind of unit as g, the most a block's
        units of the kind grew from their builds to its end over the run's blocks so far (1
        before any). Units are of two kinds, whose bytes differ: a leaf directly below the
        root, and a row of middles. After each build the block's bytes are measured; the next
        unit, predicted at the mean bytes a template of the units of its kind built so far,
        joins only if the block's units' bytes and its prediction, each times its kind's g,
        fit with the root batch's correlation bank (as it is when the block starts) and the
        rows. A unit of a kind not built yet in the run is built and measured, and given back
        to start the next block if it does not fit. So what a block holds at its end exceeds
        the budget only by: what its last unit's build exceeded its prediction (times its
        kind's g); each kind's growth beyond its g (in a run's first block, its call-sized
        caches: about 3% of what its units hold on the PyCBC BNS job, 10% on a subsolar
        one); the root batch's correlation bank's growth within the block (its plans
        allocate, when the batch is made, what correlating its rows reads,
        _core.MF.reserve_series, so this is its transforms' buffers sized by the calls, a few
        kilobytes); and the row slots' allocation beyond their rows (alignment, a few
        bytes) -- never because of its earlier units, which were measured before the last
        was admitted. A block of one unit holds
        that unit whatever the budget (a budget below the smallest unit runs one unit at a
        time rather than failing). The search keeps each block's bytes at its end and this
        bound (_block_held).
        Identical units make identical blocks: a decision changes only where a prediction lies
        within the units' measured spread of the budget. The budget bounds what a block holds
        at its end, not a process's peak: building a unit allocates temporaries (its layouts
        and calibration) that it does not keep, 15% to 45% of what it then holds on the
        shapes measured; and while a joint leaf trial is open (in a process's first runs,
        before the cost file holds a lock), the candidate layouts its first round builds for
        every bank of the block, until it settles (about 0.25 GiB above the settled peak on
        the PyCBC subsolar job at a 1 GiB budget, in its first block only). A process's peak
        exceeds the budget by those, plus what the budget does not cover. Cross-block caches
        (each chunk's root output and the block spectra ``TimeDomainFilterBank.keep_series``
        retains of it) are held only while they
        fit within the remaining headroom of ``memory_budget`` below the active block's need;
        otherwise chunks are streamed through a single per-channel root output buffer and
        recomputed as needed. Nor does the budget cover the search's read-only copies of the
        roots' profiles (one per root and profile: a fine-grid reference, about 4 MB each in
        production), the gate model's draw caches (process-wide and bounded by their own
        caps whatever the budget, 0.1 to 0.15 GB in production; kept from run to run as
        without a budget, since drawing them again for every root's run cost the PyCBC BNS
        job 20% of its search time) or the caller's own data. Between blocks the compiled plans' freed large
        blocks (each a mapping of its own) are kept for the next block's banks and row slots,
        up to the remaining headroom within ``memory_budget`` (``_core.map_keep``;
        ``_core.map_stats()`` counts them); what the next block's first chunk has not taken
        is given back to the system before its leaf hooks run, and all of it when the root's
        run ends. The results are those without a budget, bit for bit, when
        every call runs the same arm of its key's joint leaf trial (MF_AUTOTUNE=0, or the
        key's trial already settled), for ``windows`` and hooks whose answers do not depend
        on the order in which hooks have run. While a trial is open, the budgeted run may
        run another arm -- an equally valid configuration, whose peaks may differ slightly --
        on some chunks, as any two runs with an open trial may. :meth:`run` says what
        a ``windows`` that depends on earlier hooks sees under a budget (for example on
        ``on_chunk``: no call before the last block). CPU searches only.

    Raises
    ------
    ValueError
        For a threshold that is negative or not finite, an envelope floor below the
        minimum, a ``threshold`` in ``leaf_options``, a negative ``context`` or
        ``min_pad``, a ``memory_budget`` that is not a positive number of bytes, or a
        ``memory_budget`` on a GPU search.
    """

    _MIN_ENVELOPE_FLOOR = 1e-3

    def __init__(self, roots, threshold, envelope_floor=1.0, leaf_options=None, context=0,
                 min_pad=0, memory_budget=None, inner_options=None):
        self.roots = list(roots)
        self.threshold = float(threshold)
        if not (np.isfinite(self.threshold) and self.threshold >= 0.0):
            raise ValueError("threshold must be finite and non-negative")
        self.envelope_floor = float(envelope_floor)
        if not (np.isfinite(self.envelope_floor) and self.envelope_floor >= self._MIN_ENVELOPE_FLOOR):
            raise ValueError("envelope_floor (%g) must be finite and >= %g"
                             % (self.envelope_floor, self._MIN_ENVELOPE_FLOOR))
        self.leaf_options = dict(leaf_options or {})
        if "threshold" in self.leaf_options:
            raise ValueError("the leaf threshold is the search's (threshold, envelope_floor), "
                             "not a leaf option")
        self.inner_options = dict(inner_options or {})
        if set(self.inner_options) - {"fft_lengths"}:
            raise ValueError("inner_options takes fft_lengths only; got %s"
                             % sorted(self.inner_options))
        self.context = int(context)
        if self.context < 0:
            raise ValueError("context must be non-negative")
        self.min_pad = int(min_pad)
        if self.min_pad < 0:
            raise ValueError("min_pad must be non-negative")
        # inner_compute: of inner, the seconds the CPU correlation steps spent in the
        # extension; leaf_compute: of leaf, the seconds the CPU leaf steps spent there;
        # hooks_compute: of hooks, the seconds the steps their calls back into the library
        # ran (refilters: single-template and gated leaf steps) spent there
        self.timings = dict(root=0.0, inner=0.0, inner_compute=0.0, leaf=0.0, leaf_compute=0.0,
                            hooks=0.0, hooks_compute=0.0, setup=0.0)
        # The device every leaf bank and inner batch runs on: the leaf option, MF_DEVICE's
        # where None (device.parse), as a bank built with it reads it.
        self._device = _parse_device(self.leaf_options.get("device"))
        if memory_budget is not None:
            try:
                budget = float(memory_budget)
            except (TypeError, ValueError):
                budget = float("nan")
            if isinstance(memory_budget, bool) or not (np.isfinite(budget) and budget > 0):
                raise ValueError("memory_budget must be a positive number of bytes, or None "
                                 "for no budget; got %r" % (memory_budget,))
            memory_budget = budget
            if self._device.kind != "cpu":
                # A GPU search's root outputs are two device buffers per channel taken from
                # the device's pool, alternating by chunk, and its root placement trial
                # samples consecutive chunks: neither holds when every chunk's root output
                # is kept for later blocks of middles.
                raise ValueError("memory_budget runs on the CPU only; this search's leaves "
                                 "run on %s" % (self._device,))
        self.memory_budget = memory_budget
        # Roots run one after another. On the CPU they write the same rows and root outputs; on
        # a GPU both are the device pool's or a bank's, and a budget counts each root's own.
        self._shares_rows = self._device.kind == "cpu" and memory_budget is None
        # a GPU plan holds one calibration: there each profile has a leaf bank of its own
        self._bank_per_profile = self._device.kind == "gpu"
        self._parent = {}
        self._kids = {}                  # node -> (inner children, leaf children)
        self._leaf_banks = {}
        self._life_calls = {}            # leaf bank key -> the calls this run makes of it
        self._ready_banks = {}           # (leaf, channel) -> its bank, built and referenced
        self._references = {}            # (root, its profile's name) -> (w, delta_f) as its banks get it
        self._inner = {}
        self._chunk_plans = {}           # root -> its CPU chunks' keys -> _ChunkPlan, latest last
        self._rows = {}                  # a batch's place in its root's tree, and its length ->
        #                                  the _Rows every root's batch there writes (CPU)
        self._chunk_roots = {}              # root -> whether its chunks run as one table
        self._root_outs = {}             # (root, channel, n, parity) -> output buffer
        self._root_psd_buf = None        # reusable host scratch for BlockInput(..., psds=...)
        self._root_pos = {}              # channel -> its position (a GPU search's root buffers)
        self._root_placed = {}           # chunk -> where the current root's output was computed
        self._root_pooled = {}           # _root_outs keys taken from the device's pool -> pool
        self._root_spectrum = None       # the running root's spectrum (Root.read_spectrum)
        self._root_tmpl = set()          # (root, n) whose spectrum the device holds this run
        self._blocks = {}                # root -> its last run's blocks of children (a budget)
        self._running = False            # a run is in progress (a nested run is refused
        #                                  under a budget)
        self._block_nodes = set()        # the inner nodes of the block running (a budget)
        self._trial_run = None           # the leaf banks' joint trials of a run under a budget
        self._block_held = {}            # root -> per block of its last run, (bytes held at the
        #                                  block's end, the allowance over the budget)
        self._root_leaves = {}           # root -> the ids of the leaves below it
        self._place = {}                 # inner-holding node -> its place in its root's walk
        #: The root's work done so far, {n: [blocks, band bins]}: _roofline.root_work's count.
        self.root_counts = {}
        for root in self.roots:
            if not isinstance(root, Root):
                raise TypeError("roots must be Root nodes")
            self._index(root)
            for place, node in enumerate(self._inner_below(root)):
                self._place[id(node)] = place

    def _index(self, node):
        if id(node) in self._kids:
            raise ValueError("a node appears more than once in the hierarchy")
        self._kids[id(node)] = None
        inner, leaves = [], []
        for child in node.children:
            if id(child) in self._parent or id(child) in self._kids:
                raise ValueError("a child node is shared across multiple parents or forms a cycle")
            self._parent[id(child)] = node
            if isinstance(child, Inner):
                inner.append(child)
                self._index(child)
            elif isinstance(child, Leaf):
                leaves.append(child)
            else:
                raise TypeError("children are Inner or Leaf nodes")
        self._kids[id(node)] = (inner, leaves)

    def _channel_profile(self, root, channel):
        """The name of root's profile that channel is searched with (None where root has
        one profile for every channel, or none)."""
        prof = root.profile
        if not isinstance(prof, dict):
            return None
        return channel if channel in prof else next(iter(prof), None)

    def _call_profile(self, root, channel):
        """The profile a filtering call in channel names to its leaf bank: the channel's
        profile, or None where each profile has a bank of its own (a GPU search)."""
        return None if self._bank_per_profile else self._channel_profile(root, channel)

    def leaf_bank(self, root, leaf, channel=None):
        """The bank that searches a leaf below a root, built on first use.

        On the CPU one bank serves the leaf, holding a calibration for each of the root's
        profiles; its templates are stored once whatever the number of profiles. A channel's
        profile is set as its reference the first time that channel asks, and a filtering call
        names the profile it runs (``profile=``). On a GPU a plan holds one calibration, so
        each profile has a bank of its own, with its own copy of the templates.

        Parameters
        ----------
        root : Root
            The leaf's root.
        leaf : Leaf
            The leaf.
        channel : str, optional
            The channel whose profile the bank is to hold.

        Returns
        -------
        TimeDomainFilterBank
            The leaf's bank.
        """
        # Asked again for a bank it has handed out (every hook call asks): that bank.
        bank = self._ready_banks.get((id(leaf), channel))
        if bank is not None:
            return bank
        prof = root.profile
        which = self._channel_profile(root, channel)
        if isinstance(prof, dict):
            prof = prof.get(which)
        key = (id(leaf), which) if self._bank_per_profile else id(leaf)
        bank = self._leaf_banks.get(key)
        new = bank is None
        if new:
            t0 = time.perf_counter()
            opts = dict(self.leaf_options)
            opts["threshold"] = self.threshold * self.envelope_floor
            opts["analytic"] = self._leaf_analytic(leaf)
            # (a leaf given a loader has its taps read here, for the bank alone to hold)
            bank = self._leaf_banks[key] = TimeDomainFilterBank(leaf.read_taps(), leaf.counts,
                                                                **opts)
            bank._life_calls = self._life_calls.get(key)
            # under a memory budget, the run its joint trial decides for (RunTrials)
            bank._trial_run = self._trial_run
            self.timings["setup"] += time.perf_counter() - t0
        name = self._call_profile(root, channel)
        if prof is not None and (new if self._bank_per_profile else name not in bank.profiles):
            # the first reference settles the bank's block sizes; each calibrates its gates
            t0 = time.perf_counter()
            handed = self._references.get((id(root), which))
            if handed is None:
                # The root's profile is read once for the search: every bank of the root and
                # channel is handed the search's read-only copy, which nothing can change, so
                # a bank's reference cache does not compare it with a snapshot again
                # (comparing the caller's 4 MB fine-grid array was 0.25 ms a bank).
                w, df = prof
                if isinstance(w, np.ndarray):
                    w = np.array(w).view(_OwnedReference)
                    w.setflags(write=False)
                handed = self._references[(id(root), which)] = (w, df)
            bank.set_reference(handed[0], delta_f=handed[1], profile=name)
            self.timings["setup"] += time.perf_counter() - t0
        self._ready_banks[(id(leaf), channel)] = bank
        return bank

    def _leaf_block_length(self, root, leaf):
        """The longest block leaf's bank below root uses or may still choose, once it holds
        every one of root's profiles."""
        prof = root.profile
        chans = list(prof) if isinstance(prof, dict) and prof else [None]
        return max(int(self.leaf_bank(root, leaf, c).max_block_length) for c in chans)

    def _leaves_below(self, node):
        inner, leaves = self._kids[id(node)]
        yield from leaves
        for c in inner:
            yield from self._leaves_below(c)

    def pad(self, root):
        """The most samples any leaf's parent series holds past its windows, below a root.

        This builds and calibrates every leaf bank below the root. Under a memory budget
        they are all held at once, outside the budget, until each one's block of a run
        releases it.

        Parameters
        ----------
        root : Root
            The root.

        Returns
        -------
        int
            The longest block any of the root's leaf banks uses or may still choose, and at
            least ``min_pad``.
        """
        return max([self.min_pad] + [self._leaf_block_length(root, lf)
                                     for lf in self._leaves_below(root)])

    def _batches(self, node, length, below=None):
        """Build the inner batches of node's subtree for series of length samples (once).
        On a GPU search their rows live in the leaf banks' device memory (the search's leaf
        device). On a CPU search without a memory budget a batch writes the rows of its place
        in the tree, which it has to itself while its root runs, so a search over thousands of
        roots holds one root's rows, not every root's. below: the inner children of node whose subtrees' batches are built too
        (default None: every one)."""
        inner = self._kids[id(node)][0]
        if inner and id(node) not in self._inner:
            t0 = time.perf_counter()
            self._inner[id(node)] = _InnerBatch(
                inner, length, self._real_output(node),
                device=self._device if self._device.kind == "gpu" else None,
                rows=(self._rows.setdefault((self._place[id(node)], length), {})
                      if self._shares_rows else None),
                options=self.inner_options)
            self.timings["setup"] += time.perf_counter() - t0
        for c in (inner if below is None else below):
            self._batches(c, length)

    def release_setup(self):
        """Free what only building and calibrating leaf banks reads.

        For a search that runs over new data for as long as its process lives: called once
        its banks are built (after its first run), it gives back the calibration's simulated
        draws and plans, and the memory building left free, a few hundred megabytes whatever
        the bank's size. They are the process's, so other searches' too; a bank built or
        calibrated later computes what it needs again.
        """
        _gatedraws.release_draws()
        gatechain.release_plans()
        _core.trim_caches()

    def _settle(self, root):
        """Wait for root's inner rows still being written on a device: a host reader follows."""
        for batch in self._root_batches(root):
            if batch.in_flight:
                batch.bank.wait()
                batch.in_flight = False

    def _root_output(self, root, channel, n, chunk, slot=None):
        """Where root's output for a chunk goes. On a GPU search: two buffers per root and
        channel in the leaf device's memory, alternating by chunk, which the middle stage
        (and leaves directly below the root) read in place -- a hook reads it during its
        chunk, as it does the inner series. The next chunk's output is written while this
        chunk's leaves run (run); the buffer it reuses was read by the chunk before, whose
        leaves -- ordered after everything that read it -- have been collected. They are
        taken from the device's pool for the run (_gpuroot.DeviceRoot.take_output), so the
        search a caller builds for its next root writes the same ones, and whether the host
        or the device computes a root changes no buffer the middle stage reads. Elsewhere a
        host array of the search's own, the same for every root without a memory budget.

        Under a memory budget (a CPU search), ``slot`` selects either the chunk index for a
        cached host array across blocks or ``"transient"`` for a single reusable buffer."""
        which = (chunk if self.memory_budget is not None else chunk % 2) if slot is None else slot
        key = (None if self._shares_rows else id(root), channel, n, which)
        out = self._root_outs.get(key)
        if out is None:
            dev = self._device_root(root)
            if dev is not None:
                pos = self._root_pos.setdefault(channel, len(self._root_pos))
                out = dev.take_output(n, pos, chunk % 2)
                self._root_pooled[key] = (dev, n, pos, chunk % 2)
            elif self._device.kind == "gpu":
                bank = self.leaf_bank(root, next(self._leaves_below(root)))
                out = bank.empty_shared((n,), np.float32)
            else:
                out = _mapped_zeros((n,), np.float32)
            self._root_outs[key] = out
        return out

    def _device_root(self, root):
        """The root stage's device state (_gpuroot.DeviceRoot) on a GPU search, else None."""
        return _gpuroot.device_root(self._device) if self._device.kind == "gpu" else None

    def _give_root_outputs(self):
        """Return the pooled root buffers this run took (see _root_output), once nothing
        reads or writes them (after a normal run nothing does: this waits on finished work)."""
        if not self._root_pooled:
            return
        _settle_device_writes()
        devs = set()
        for key, (dev, n, pos, parity) in self._root_pooled.items():
            dev.give_output(n, pos, parity, self._root_outs.pop(key))
            devs.add(dev)
        self._root_pooled.clear()
        for dev in devs:
            dev.collect()                 # free the copies of blocks whose arrays died

    def _root_place(self, root, n, k):
        """Where root's output of length n for chunk k is computed: "device" or "host"
        (_gpuroot.Placement), "host" on a CPU search or a length the device cannot run."""
        dev = self._device_root(root)
        if dev is None or dev.kernels(n) is None:
            return "host"
        return _gpuroot.placement(dev, n).next(k)

    def _real_output(self, node):
        """Whether node's output series is real: the root's is, and an inner node's is when
        its input is and its taps are."""
        if isinstance(node, Root):
            return True
        return (not np.iscomplexobj(node.taps)) and self._real_output(self._parent[id(node)])

    def _root_plan(self, n):
        """The root transform's plan for series length n, shared by every search in the
        process: a caller that builds a search per root (pycbc builds one per top template)
        made the same plan, with its twiddle tables, for each."""
        p = _ROOT_PLANS.get(n)
        if p is None:
            p = _ROOT_PLANS[n] = _core.Root(n)
        return p

    def run(self, inputs: Dict[str, BlockInput], windows: Optional[Callable] = None,
            on_series: Optional[Callable] = None, on_peaks: Optional[Callable] = None,
            on_chunk: Optional[Callable] = None):
        """Filter every input block through each root's hierarchy and call the hooks.

        Parameters
        ----------
        inputs : dict
            ``{channel: BlockInput}``.
        windows : callable, optional
            ``windows(leaf, chunk, channel, extra)`` says where a leaf's peaks are searched,
            widened by ``extra`` samples: None (the block's valid span), a list of
            (start, stop), or empty (the leaf is skipped in this chunk and channel). Windows
            are clipped to the valid span.
        on_series : callable, optional
            ``on_series(SeriesContext)`` runs when a root's output for a chunk is ready (inner
            nodes' series are read through :meth:`PeaksContext.series`). It may return
            ``{channel: envelope}``, where ``envelope(samples)`` gives the threshold scale at
            those samples (at least ``envelope_floor``), applied to every leaf below the root.
        on_peaks : callable, optional
            ``on_peaks(PeaksContext)`` runs per leaf per chunk.
        on_chunk : callable, optional
            ``on_chunk(ChunkContext)`` runs after a chunk.

        A chunk in which no leaf has a window in any channel (``windows`` returned nothing
        for it) is not computed at all: none of the three hooks runs for it.

        Under a memory budget a hook may not run the same search again: ``run`` raises
        RuntimeError if called while a run of the search is in progress (its per-chunk state
        would be rewritten and released under it), and so it does for a search over
        several roots, which share the memory their series are computed in (on the CPU). A
        search over one root without a budget may.

        The order of the hooks. Roots are searched one after another, and within a chunk
        every channel together (a hook may read or refilter any channel's series of the
        chunk). Without a memory budget the work is chunk-major: for each chunk in turn,
        ``on_series``, then ``on_peaks`` for each leaf in walk order (the leaves directly
        below a node, then each inner child's subtree in turn, inner children in the order
        their batch computes their rows), then ``on_chunk``. Under a memory budget it is
        block-major: the root's direct children are taken in that walk order in consecutive
        blocks, and for each block in turn every chunk in turn runs ``on_peaks`` for the
        block's leaves in walk order. A chunk's ``on_series`` runs once, before the first
        ``on_peaks`` of the chunk (at the first block with a leaf searched in it), and its
        envelopes apply to every later block; a chunk's ``on_chunk`` runs once, after the
        last block has searched the chunk. Each hook is called as often as without a budget
        and with the same peaks; only the order of ``on_peaks`` across chunks differs, and
        a root's series given to ``on_series`` stays valid for the whole run of the root.
        Under a budget a hook reads the root's series and those of the inner nodes of its
        leaf's block of middles (the leaf's ancestors among them); asking for another block's
        middle raises ValueError (:meth:`PeaksContext.series`). ``windows`` is asked about a
        chunk when the first block reaches it -- after that block's hooks for earlier chunks,
        before its hooks for this one -- and its answers serve every later block. So a
        ``windows`` whose answers depend on what hooks did earlier gives other results under
        a budget, and the search cannot tell: about chunk k it sees the first block's
        ``on_peaks`` for earlier chunks only (not every block's, as without a budget), no
        ``on_chunk`` at all before the last block (``on_chunk`` runs after a chunk's last
        block, by which time every chunk has been asked about), and every ``on_series`` up
        to chunk k. The peaks equal those without a budget, bit for bit, when every call runs
        the same arm of its key's joint leaf trial (MF_AUTOTUNE=0, or the trial already
        settled), for ``windows`` and hooks whose answers do not depend on the order in which
        hooks have run; while a trial is open, some chunks may run another, equally valid
        arm (memory_budget).
        An inner series is computed where the leaves of the block need it, so its support
        (:meth:`PeaksContext.support`) holds what the leaf's own windows, widened by
        ``context`` and its bank's longest block, need in each channel, but may be smaller
        than without a budget, where every leaf's needs widen it.
        """
        # A GPU search's plans take their scratch from the device's arena while it runs
        # (_gpuhost.Arena, _gpuroot.device_arena); it keeps the arena between its runs, until
        # another search takes it and what its plans built on it is released.
        # Under a budget a run holds per-chunk state (the root outputs, the spectra kept of
        # them, the block's banks) that a run started from one of its hooks would rewrite and
        # release under it: refused. So is one over several roots, which would rewrite the rows
        # the outer root's series are in. A nested run over the one root is exact.
        if self.memory_budget is not None and self._running:
            raise RuntimeError("HierarchicalSearch.run called from a hook of a run of the same "
                               "search under a memory budget: the nested run would rewrite "
                               "and release the outer run's per-chunk state; use another "
                               "search for it")
        if self._shares_rows and self._running and len(self.roots) > 1:
            raise RuntimeError("HierarchicalSearch.run called from a hook of a run of the same "
                               "search over several roots: they share the memory their series "
                               "are computed in, so the nested run would rewrite the outer "
                               "root's; use another search for it")
        outer = self._running, self._root_spectrum
        device = _parse_device(self.leaf_options.get("device"))
        arena = _gpuroot.device_arena(device) if device.kind == "gpu" else None
        lease = arena.begin(self) if arena is not None else None
        leaf0, self._leaf_calls = self.timings["leaf"], 0
        self._running = True
        try:
            self._run(inputs, windows, on_series, on_peaks, on_chunk)
            # production's wall per leaf call, for a later joint trial's stake (_banktrial._PRODUCTION)
            if self._leaf_calls:
                _banktrial._note_production(self.leaf_options.get("device"),
                                     self.timings["leaf"] - leaf0, self._leaf_calls)
        finally:
            self._running, self._root_spectrum = outer
            self._root_psd_buf = None
            try:
                self._give_root_outputs()
            finally:
                if lease is not None:
                    lease.suspend()

    def _run(self, inputs, windows, on_series, on_peaks, on_chunk):
        channels = list(inputs)
        nchunks = max(len(inputs[c].spectra) for c in channels) if channels else 0
        for root in self.roots:
            self._root_spectrum = root.read_spectrum()
            leaves = list(self._leaves_below(root))
            # The calls the run makes of each leaf bank, one a chunk and channel, which its
            # joint trial weighs its arms' setup against (_banktrial._life): known where every
            # chunk is searched; with a windows callable a chunk may search nothing, and the
            # bank counts the calls it has had instead.
            self._life_calls = {}
            if windows is None:
                for lf in leaves:
                    for c in channels:
                        which = self._channel_profile(root, c)
                        key = (id(lf), which) if self._bank_per_profile else id(lf)
                        self._life_calls[key] = self._life_calls.get(key, 0) + len(inputs[c].spectra)
            for key, calls in self._life_calls.items():
                if key in self._leaf_banks:
                    self._leaf_banks[key]._life_calls = calls
            if self.memory_budget is not None:
                self._run_blocks(root, leaves, inputs, channels, nchunks, windows, on_series,
                                 on_peaks, on_chunk)
                continue
            pads = {id(lf): max(self.min_pad, self._leaf_block_length(root, lf))
                    for lf in leaves}
            ahead = None                        # (chunk, channels, held, support) computed early
            self._root_placed.clear()
            self._root_tmpl.clear()
            trial = self._root_trial(root, inputs, channels, nchunks)
            started = False                     # a chunk ran: later ones may be samples
            for k in range(nchunks):
                active = [c for c in channels if k < len(inputs[c].spectra)]
                if not active:
                    continue
                tags = {c: inputs[c].tags[k] for c in active}
                win, need = self._chunk_windows(leaves, inputs, k, active, windows)
                if not any(win.values()):
                    continue
                mark = self._root_mark(root) if trial is not None and started else None
                started = True
                if ahead is not None and ahead[:2] == (k, active):
                    held, support = ahead[2], ahead[3]
                else:
                    held, support = self._roots(root, inputs, k, active)
                ahead = None
                self._batches(root, len(held[active[0]][id(root)]))
                envelopes = {}
                if on_series is not None:
                    if self._root_placed.get(k) == "device":
                        _settle_device_writes()     # the hook reads the root's output
                    t0 = time.perf_counter()
                    envelopes = on_series(SeriesContext(
                        root, k, active, tags, {c: held[c][id(root)] for c in active})) or {}
                    self.timings["hooks"] += time.perf_counter() - t0
                step = _Step(root, k, active, tags, held, support, need, win, envelopes, pads,
                             self._live(root, leaves, win, active), on_peaks, [], [], {})
                submitted = self._search_chunk(step)
                # While the device searches this chunk's leaves, the next chunk's root outputs
                # on the host (into the other of two buffers: this chunk's are still read).
                nxt = [c for c in channels if k + 1 < len(inputs[c].spectra)]
                if submitted is not None and submitted[3] and nxt:
                    ahead = (k + 1, nxt) + self._roots(root, inputs, k + 1, nxt)
                self._finish_leaves(step, submitted)
                if on_chunk is not None:
                    on_chunk(ChunkContext(k, active, tags))
                if mark is not None:
                    self._root_sample(trial, root, mark, k, step)
            if trial is not None:
                trial.end_run()                 # the run's two halves are one round

    def _run_blocks(self, root, leaves, inputs, channels, nchunks, windows, on_series, on_peaks,
                    on_chunk):
        """Search root under the memory budget: its direct children in consecutive blocks,
        each block's leaf banks built, run over every chunk and released before the next
        block's are built (memory_budget; the hooks' order is run's).

        A block is made of whole units, in walk order: each leaf directly below the root
        alone, then each row of the root's inner batch (a packed pair of middles, or one
        middle), so every row is computed once per chunk and channel, paired as without a
        budget. A block's units are built one at a time and measured (_held_bytes of their
        leaf banks and the inner batches below their middles); memory_budget states the rule
        and its bound. The search keeps, per block, the bytes held at its end and the bound
        (_block_held).

        Each chunk's root output (and kept middle spectra) is cached across blocks only while
        it fits within the remaining ``memory_budget`` headroom below the active block's need;
        ``on_series`` envelopes are always kept once per chunk."""
        # A chunk's windows are asked for when the first block reaches it, as without a
        # budget a chunk's are before its hooks; later blocks reuse the answers. chunk ->
        # (active channels, windows, needs), or None where no leaf searches the chunk.
        chunks = {}
        first = next((k for k in range(nchunks)
                      if any(k < len(inputs[c].spectra) for c in channels)), None)
        if first is None:
            return
        length = 2 * (len(inputs[next(c for c in channels
                                      if first < len(inputs[c].spectra))].spectra[first]) - 1)
        # the units blocks are made of, in walk order, with their leaves, their templates and
        # an upper bound on their inner series: per channel a slot of the root's batch for
        # the unit's row, and for each batch below a middle a slot per child and its lane
        # buffer
        self._batches(root, length, below=())
        inner, direct = self._kids[id(root)]
        units = [[lf] for lf in direct]
        unit_row = [None] * len(direct)
        if inner:
            batch = self._inner[id(root)]
            by_row = {}
            for pos in sorted(range(len(inner)), key=lambda p: batch.row_of[p]):
                by_row.setdefault(batch.row_of[pos][0], []).append(inner[pos])
            for row in sorted(by_row):
                units.append(by_row[row])
                unit_row.append(row)
        unit_leaves = [[lf for child in unit
                        for lf in ([child] if isinstance(child, Leaf) else self._leaves_below(child))]
                       for unit in units]
        unit_templates = [sum(len(lf.counts) for lf in ul) for ul in unit_leaves]
        # per channel, the row a unit of middles takes in the root batch's slots
        row_bytes = length * np.dtype(np.complex64).itemsize * len(channels)
        unit_rows = [row_bytes if isinstance(unit[0], Inner) else 0 for unit in units]
        root_cache, envelopes = {}, {}
        root_batch = self._inner.get(id(root))

        def _root_mem():
            outs_b = sum(a.nbytes for key, a in self._root_outs.items() if key[0] == id(root))
            return outs_b + (root_batch.bank.kept_series_bytes if root_batch is not None else 0)

        def _drop_root_chunk(k, kept_only=False):
            entry = root_cache.get(k) if kept_only else root_cache.pop(k, None)
            if entry is None:
                return
            outs, is_kept = entry
            if is_kept and root_batch is not None:
                for out in outs.values():
                    root_batch.bank.release_series(series=out)
                entry[1] = False
            if not kept_only:
                for c, out in outs.items():
                    self._root_outs.pop((id(root), c, len(out), k), None)

        def _evict_cached(avail):
            limit = max(0, avail)
            while root_cache and _root_mem() > limit:
                ev_k = next(reversed(root_cache))
                if root_cache[ev_k][1]:
                    _drop_root_chunk(ev_k, kept_only=True)
                if _root_mem() > limit:
                    _drop_root_chunk(ev_k)

        # Per unit kind -- a leaf directly below the root (False), a row of middles (True),
        # whose bytes differ -- what its units measured so far held when built (bytes,
        # templates): the mean a template, by which a unit of the kind not built yet is
        # predicted; and g, the most a block's units of the kind grew from their builds to its
        # end, over the blocks finished so far (1 before any: a unit's plans hold at build what
        # their runs read, _core.HMF.reserve; what grows is the call-sized caches).
        unit_kind = [isinstance(unit[0], Inner) for unit in units]
        built_bytes, built_templates, g = {}, {}, {}
        # per block: (bytes at its end with the fixed overhead and the root batch's rows, the
        # bound memory_budget states for it)
        self._block_held[id(root)] = block_held = []
        self._blocks[id(root)] = blocks = []
        # A key's joint trial is one decision for the run, as without a budget: its stake
        # counts the later blocks' leaves, and what it settles holds for them (RunTrials).
        self._trial_run = _banktrial.RunTrials()
        start = 0
        # The compiled plans' freed blocks are kept for the next block's (_core.map_keep), up
        # to the budget's headroom above cached root outputs: its banks' buffers and row slots
        # then take pages already faulted in rather than new mappings. What is left before a
        # block's first chunk's leaf hooks is given back, and all of it when the run ends.
        keep_before = _core.map_keep(int(self.memory_budget))
        try:
            while start < len(units):
                # The block: its units built one at a time. After each build the block's bytes
                # are measured; the next unit, predicted at its kind's mean bytes a template so
                # far, joins only if the block's bytes and its own, each times its kind's g, fit
                # with the fixed overhead and the rows. A unit of a kind not built yet in this
                # run is built and measured, and given back to start the next block if the
                # block with it does not fit.
                # The root batch's correlation bank (every middle's spectra), held by every
                # block, as it is now (its first calls add their transforms' call-sized
                # buffers), less the root outputs' spectra kept within the budget's remaining
                # headroom.
                fixed = 0
                if root_batch is not None:
                    fixed = _held_bytes([root_batch.bank]) - root_batch.bank.kept_series_bytes
                pads = {}
                block_build = {}                # per kind, the bytes the block's units built
                measured = 0                    # the block's bytes, measured after its last build
                predicted = None                # the last unit's prediction when it was admitted
                stop = start
                while stop < len(units):
                    kind = unit_kind[stop]
                    rows = sum(unit_rows[start:stop + 1])
                    grown = sum(b * g.get(k, 1.0) for k, b in block_build.items())
                    known = built_templates.get(kind, 0) > 0
                    if known:
                        guess = unit_templates[stop] * built_bytes[kind] / built_templates[kind]
                        est_need = grown + guess * g.get(kind, 1.0) + fixed + rows
                    if stop > start and known:
                        if est_need > self.memory_budget:
                            break
                        root_mem = _root_mem()
                        if root_mem <= self.memory_budget // 2 and est_need + root_mem > self.memory_budget:
                            break
                        _evict_cached(self.memory_budget - est_need)
                        predicted = guess
                    elif known:
                        _evict_cached(self.memory_budget - est_need)
                    elif stop > start and grown + fixed + rows > self.memory_budget:
                        break                   # full without it: not built only to go
                    # the unit's inner batches and leaf banks (every profile), and their pads
                    self._batches(root, length,
                                  below=[c for c in units[stop] if isinstance(c, Inner)])
                    for lf in unit_leaves[stop]:
                        pads[id(lf)] = max(self.min_pad, self._leaf_block_length(root, lf))
                    t0 = time.perf_counter()
                    total = _held_bytes([o for u in range(start, stop + 1)
                                         for o in self._unit_owners(units[u], unit_leaves[u])])
                    self.timings["setup"] += time.perf_counter() - t0
                    unit_bytes = total - measured
                    built_bytes[kind] = built_bytes.get(kind, 0) + unit_bytes
                    built_templates[kind] = built_templates.get(kind, 0) + unit_templates[stop]
                    if (stop > start and not known
                            and grown + unit_bytes * g.get(kind, 1.0) + fixed + rows
                            > self.memory_budget):
                        # the first unit of its kind, measured: it does not fit, so it goes
                        # and starts the next block (built again there)
                        self._release_units([units[stop]], [unit_leaves[stop]])
                        for lf in unit_leaves[stop]:
                            del pads[id(lf)]
                        break
                    if not known:
                        predicted = None        # admitted as measured, not as predicted
                        _evict_cached(self.memory_budget - grown - unit_bytes * g.get(kind, 1.0)
                                      - fixed - rows)
                    measured, last_unit = total, unit_bytes
                    block_build[kind] = block_build.get(kind, 0) + unit_bytes
                    stop += 1
                    _core.map_keep(max(0, int(self.memory_budget) - measured - fixed - _root_mem()))
                # the leaves of later blocks, whose calls a trial of this block stakes
                self._trial_run.later = [
                    (lf.counts, self._leaf_analytic(lf), lf.complex_taps,
                     self._life_calls.get(id(lf), 0))
                    for ul in unit_leaves[stop:] for lf in ul]
                block = [child for unit in units[start:stop] for child in unit]
                block_leaves = [lf for ul in unit_leaves[start:stop] for lf in ul]
                blocks.append(block)
                self._block_nodes = {id(node) for c in block if isinstance(c, Inner)
                                     for node in self._inner_nodes(c)}
                last = stop == len(units)
                block_need = (max(measured, round(sum(b * g.get(k, 1.0) for k, b in block_build.items())))
                              + fixed + sum(unit_rows[start:stop]))
                _evict_cached(self.memory_budget - block_need)
                later_mid = any(unit_kind[u] for u in range(stop, len(units)))
                trimmed = False
                for k in range(nchunks):
                    if k not in chunks:
                        active = [c for c in channels if k < len(inputs[c].spectra)]
                        chunks[k] = None
                        if active:
                            win, need = self._chunk_windows(leaves, inputs, k, active, windows)
                            if any(win.values()):
                                chunks[k] = (active, win, need)
                    if chunks[k] is None:
                        continue
                    active, all_win, all_need = chunks[k]
                    tags = {c: inputs[c].tags[k] for c in active}
                    win = {key: w for key, w in all_win.items() if key[0] in pads}
                    if any(win.values()):
                        # Compute or reuse chunk k's root output within budget headroom
                        if k in root_cache:
                            cur_roots = root_cache[k][0]
                        else:
                            chunk_bytes = sum(2 * (len(inputs[c].spectra[k]) - 1) * 4 for c in active)
                            has_trans = any(key[0] == id(root) and key[3] == "transient"
                                            for key in self._root_outs)
                            rem_uncached = sum(1 for j in range(k, nchunks)
                                               if j not in root_cache and chunks.get(j, True) is not None)
                            all_fit = (block_need + _root_mem() + rem_uncached * chunk_bytes
                                       <= self.memory_budget)
                            trans_reserve = 0 if (all_fit or has_trans) else chunk_bytes
                            can_cache = ((not last) and (block_need + _root_mem() + chunk_bytes
                                                         + trans_reserve <= self.memory_budget))
                            if (not can_cache and not has_trans and root_cache
                                    and block_need + _root_mem() + chunk_bytes > self.memory_budget):
                                _evict_cached(self.memory_budget - block_need - chunk_bytes)
                            held_r, _ = self._roots(root, inputs, k, active,
                                                    slot=(k if can_cache else "transient"))
                            cur_roots = {c: held_r[c][id(root)] for c in active}
                            if can_cache:
                                is_kept = bool(inner and later_mid and root_batch is not None)
                                if is_kept:
                                    for c in active:
                                        root_batch.bank.keep_series(cur_roots[c])
                                root_cache[k] = [cur_roots, is_kept]
                        if k not in envelopes:
                            envelopes[k] = {}
                            if on_series is not None:
                                t0 = time.perf_counter()
                                envelopes[k] = on_series(SeriesContext(
                                    root, k, active, tags, dict(cur_roots))) or {}
                                self.timings["hooks"] += time.perf_counter() - t0
                        need = {key: w for key, w in all_need.items() if key[0] in pads}
                        held = {c: {id(root): cur_roots[c]} for c in active}
                        support = {c: {id(root): [(0, len(cur_roots[c]))]} for c in active}
                        step = _Step(root, k, active, tags, held, support, need, win, envelopes[k],
                                     pads, self._live(root, block_leaves, win, active), on_peaks,
                                     [], [], {})
                        ready = self._search_chunk(step)
                        if block_need + _root_mem() > self.memory_budget:
                            _drop_root_chunk(k, kept_only=True)
                        if not trimmed:
                            # Return unused kept mappings and idle scratch/heap buffers
                            # before running leaf peak callbacks.
                            _core.map_keep(0)
                            _core.trim_caches()
                            trimmed = True
                        self._finish_leaves(step, ready)
                        ready = step = held = cur_roots = None
                        if last:
                            _drop_root_chunk(k)
                    if last and on_chunk is not None:
                        on_chunk(ChunkContext(k, active, tags))
                self._trial_run.end_block()
                # What the block held at its end: one measurement of its units' banks and
                # batches with the root batch (its correlation bank, less the root outputs'
                # spectra it keeps, and its slots for the block's rows), and one of each kind's
                # units. These teach each kind's g and give the bound its terms. Then the root
                # batch's slots go (the next block takes its own rows), and so do the block's
                # banks, the batches below its middles and the chunk plans that name any of them.
                t0 = time.perf_counter()
                owners = {}
                for u in range(start, stop):
                    owners.setdefault(unit_kind[u], []).extend(
                        self._unit_owners(units[u], unit_leaves[u]))
                end = {k: _held_bytes(o) for k, o in owners.items()}
                held = _held_bytes([o for k in owners for o in owners[k]]
                                   + ([root_batch] if root_batch is not None else []))
                owners = None                   # (the block's banks are released below)
                fixed_end = slots = 0
                if root_batch is not None:
                    held -= root_batch.bank.kept_series_bytes
                    fixed_end = (_held_bytes([root_batch.bank])
                                 - root_batch.bank.kept_series_bytes)
                    tally = _held.Tally()
                    for state in root_batch._chan.values():
                        tally.array(state["rows"].slots)
                    slots = tally.total
                    # Re-enable mapping reuse (bounded by remaining budget headroom) before
                    # releasing the block's slots, unused middle groups, and leaf banks.
                    _core.map_keep(max(0, int(self.memory_budget) - _root_mem()))
                    root_batch.drop_rows()
                    later_rows = [unit_row[u] for u in range(stop, len(units))
                                  if unit_row[u] is not None]
                    root_batch.bank.release_series(keep_templates=later_rows)
                    if not later_rows:
                        for entry in root_cache.values():
                            entry[1] = False
                else:
                    _core.map_keep(max(0, int(self.memory_budget) - _root_mem()))
                # The bound (memory_budget): the budget, or a block of one unit above it as
                # admitted (the floor); plus what the last unit's build exceeded its prediction
                # by (times its kind's g), each kind's growth beyond its g, the correlation
                # bank's growth within the block (its transforms' call-sized buffers), and the
                # slots' allocation beyond their rows (alignment).
                excess = 0.0
                if predicted is not None:
                    excess += max(0.0, last_unit - predicted) * g.get(unit_kind[stop - 1], 1.0)
                excess += sum(max(0.0, end[k] - b * g.get(k, 1.0)) for k, b in block_build.items())
                excess += max(0.0, fixed_end - fixed)
                excess += max(0, slots - sum(unit_rows[start:stop]))
                grown_build = sum(b * g.get(k, 1.0) for k, b in block_build.items())
                bound = max(self.memory_budget, (grown_build + fixed + slots)
                            if stop - start == 1 else 0.0) + excess
                block_held.append((held, bound))
                for k, b in block_build.items():
                    g[k] = max(g.get(k, 1.0), end[k] / b if b else 1.0)
                self.timings["setup"] += time.perf_counter() - t0
                self._release_units(units[start:stop], unit_leaves[start:stop])
                _core.trim_heap()
                start = stop
        finally:
            # Whether the run ended or a hook, windows or an interrupt stopped it, nothing of
            # it is kept: the root's outputs and the spectra kept of them, its batch's slots,
            # every leaf bank below it (a hook may have built one outside its block), the
            # batches below its middles and the chunk plans that name any of them. A later
            # run starts as a fresh search would.
            below = {id(lf) for lf in leaves}
            for key in [key for key in self._leaf_banks
                        if (key[0] if isinstance(key, tuple) else key) in below]:
                del self._leaf_banks[key]
            for key in [key for key in self._ready_banks if key[0] in below]:
                del self._ready_banks[key]
            for child in self._kids[id(root)][0]:
                for node in self._inner_below(child):
                    self._inner.pop(id(node), None)
            for key in [key for key in self._root_outs if key[0] == id(root)]:
                del self._root_outs[key]
            if id(root) in self._inner:
                self._inner[id(root)].bank.release_series()
                self._inner[id(root)].drop_rows()
            self._chunk_plans.clear()
            self._block_nodes = set()
            self._trial_run = None
            _core.map_keep(0)
            _core.trim_caches()
            if keep_before:
                _core.map_keep(keep_before)

    def _root_banks(self, root):
        """The leaf banks below root built so far: all that a chunk of root runs. (A search
        over many roots holds thousands of others; nothing done per root may visit them.)"""
        ids = self._root_leaves.get(id(root))
        if ids is None:
            ids = self._root_leaves[id(root)] = {id(lf) for lf in self._leaves_below(root)}
        banks = self._leaf_banks
        if self._bank_per_profile:
            return [bank for key, bank in banks.items() if key[0] in ids]
        return [banks[key] for key in ids if key in banks]

    def _root_batches(self, root):
        """The inner batches of root's tree made so far, in walk order."""
        return [self._inner[id(node)] for node in self._inner_below(root)
                if id(node) in self._inner]

    def _inner_nodes(self, node):
        """node (an Inner) and every inner node below it."""
        yield node
        for c in self._kids[id(node)][0]:
            yield from self._inner_nodes(c)

    def _leaf_analytic(self, leaf):
        """Whether leaf's bank reads an analytic series: as leaf_options say (None counting
        as False, as the bank takes it), else True for a leaf with real taps below a
        quadrature filter, False otherwise."""
        if ("analytic" not in self.leaf_options and not leaf.complex_taps
                and not self._real_output(self._parent[id(leaf)])):
            return True
        return bool(self.leaf_options.get("analytic", False))

    def _release_units(self, units, unit_leaves):
        """Release what units of a root's children hold under a memory budget: their leaves'
        banks (every profile's), the batches below their middles, and the chunk plans that
        name any of them."""
        ids = {id(lf) for leaves in unit_leaves for lf in leaves}
        for key in [key for key in self._leaf_banks
                    if (key[0] if isinstance(key, tuple) else key) in ids]:
            del self._leaf_banks[key]
        for key in [key for key in self._ready_banks if key[0] in ids]:
            del self._ready_banks[key]
        for unit in units:
            for child in unit:
                if isinstance(child, Inner):
                    for node in self._inner_below(child):
                        del self._inner[id(node)]
        self._chunk_plans.clear()

    def _unit_owners(self, unit, leaves):
        """What a unit of a root's children holds memory through: its leaves' banks (every
        profile's) and the inner batches below its middles."""
        ids = {id(lf) for lf in leaves}
        owners = [bank for key, bank in self._leaf_banks.items()
                  if (key[0] if isinstance(key, tuple) else key) in ids]
        owners.extend(self._inner[id(node)] for child in unit if isinstance(child, Inner)
                      for node in self._inner_below(child) if id(node) in self._inner)
        return owners

    def _chunk_windows(self, leaves, inputs, k, active, windows):
        """Chunk k's leaf windows (searched) and the spans their parents must hold, per
        (leaf id, channel): (win, need)."""
        win, need = {}, {}
        for c in active:
            v0, v1 = inputs[c].valid[k]
            for lf in leaves:
                w = windows(lf, k, c, 0) if windows is not None else None
                w = [(v0, v1)] if w is None else _clip(_merge(w), v0, v1)
                win[(id(lf), c)] = w
                if w:
                    wx = windows(lf, k, c, self.context) if windows is not None else None
                    wx = [(v0, v1)] if wx is None else _clip(_merge(wx), v0, v1)
                    need[(id(lf), c)] = wx
        return win, need

    def _live(self, root, leaves, win, active):
        """The inner nodes below root a chunk produces: every ancestor of a leaf (of these)
        with a window in some channel. A node any channel needs is produced in every channel
        (where a channel's own windows are empty, its series is zero), so a hook can read it
        in another channel."""
        live = set()
        for lf in leaves:
            if any(win[(id(lf), c)] for c in active):
                node = self._parent[id(lf)]
                while node is not root:
                    live.add(id(node))
                    node = self._parent[id(node)]
        return live

    def _search_chunk(self, step):
        """Start a chunk's inner correlations and leaf searches: on the CPU as the steps of one
        table (_cpu_chunk) where the root's chunks run so, else as the walk makes them
        (_walk, _submit_leaves). Returns what _submit_leaves returns."""
        root, active, held = step.root, step.active, step.held
        if self._chunks_as_table(root):
            # the chunk's shape: its windows, what its parents' series must hold, and what
            # every inner node's slots hold
            key = (id(root), len(held[active[0]][id(root)]), tuple(active),
                   tuple(step.pads.values()), tuple(tuple(w) for w in step.win.values()),
                   tuple((kn, tuple(w)) for kn, w in step.need.items()),
                   tuple(b.support_key(c) for b in self._root_batches(root) for c in active))
            return self._cpu_chunk(step, key)
        self._walk(root, step)
        return self._submit_leaves(step)

    def _walk(self, node, step, defer=False):
        """Queue node's leaves for the chunk's leaf search, then produce its live inner
        children (every channel) and walk each. Every node has its own row slots, so all the
        chunk's series coexist until the next chunk: the leaves are searched together once the
        walk is done (_submit_leaves, then _finish_leaves), with their ancestors' series still
        held for the hooks.

        A CPU batch whose children are leaves only is not correlated here: its job joins the
        chunk's leaf search (step.corr_jobs). With defer (a CPU chunk compiled into one table,
        _cpu_chunk) no CPU batch is: a child's own batch reads the rows its parent's job will
        write (step.sources), in place or through its lane buffer."""
        inner, leaves = self._kids[id(node)]
        step.pending.extend(leaves)
        if not inner:
            return
        held = step.held
        L = len(held[step.active[0]][id(node)])
        batch = self._inner[id(node)]
        wanted = [pos for pos, ch in enumerate(batch.children) if id(ch) in step.live]
        if not wanted:
            return
        t0 = time.perf_counter()
        corr0 = _steps.CORR_COMPUTE_SECONDS
        rows = sorted({batch.row_of[pos][0] for pos in wanted})
        slot_of = {}
        regions_by_chan = {}
        couple_cpu = batch._alloc is None and (
            defer or all(not self._kids[id(batch.children[pos])][0] for pos in wanted))
        for c in step.active:
            spans = []
            for pos in wanted:
                self._span(batch.children[pos], c, step.need, step.pads, spans)
            regions = _clip(_merge(spans), 0, L)
            regions_by_chan[c] = regions
            batch.prepare(c, held[c][id(node)], regions, step.sources.get((id(node), c)))
            if couple_cpu:
                slot_of[c], job = batch.prepare_job(c, rows)
                step.corr_jobs.append(job)
        if not couple_cpu:
            slot_of.update(batch.compute_channels(step.active, rows))
        members = sorted(wanted, key=lambda p: batch.row_of[p])
        for pos in members:
            child = batch.children[pos]
            row, lane = batch.row_of[pos]
            for c in step.active:
                held[c][id(child)] = batch.view(c, slot_of[c][row], pos)
                step.support[c][id(child)] = regions_by_chan[c]
                if defer:
                    step.sources[(id(child), c)] = (batch, slot_of[c][row], lane)
        self.timings["inner"] += time.perf_counter() - t0
        self.timings["inner_compute"] += _steps.CORR_COMPUTE_SECONDS - corr0
        for pos in members:
            self._walk(batch.children[pos], step, defer)

    def _overwhiten_band(self, raw, psd, k0, k1, reuse):
        """Divide ``raw`` by ``psd`` over ``[k0, k1)`` into a mapped complex64 buffer."""
        s = np.asarray(raw, dtype=np.complex64)
        p = np.asarray(psd, dtype=np.float32)
        nbins = len(s)
        lo = min(max(int(k0), 0), nbins)
        hi = min(max(int(k1), lo), nbins)
        if len(p) < hi:
            raise ValueError("psd shorter than root band")
        if reuse:
            buf = self._root_psd_buf
            if buf is None or len(buf) != nbins:
                buf = self._root_psd_buf = _mapped_zeros((nbins,), dtype=np.complex64)
            buf[lo:hi] = 0
        else:
            buf = _mapped_zeros((nbins,), dtype=np.complex64)
        np.divide(s[lo:hi], p[lo:hi], out=buf[lo:hi], where=p[lo:hi] != 0)
        return buf

    def _roots(self, root, inputs, k, active, slot=None):
        """Root's output for chunk k in every active channel: (held, support). Computed on
        the device or the host as _root_place says (the same buffers either way); a device
        root is left in flight, ordered before the device's readers of it."""
        held = {c: {} for c in active}
        support = {c: {} for c in active}
        t0 = time.perf_counter()
        lengths = {2 * (len(inputs[c].spectra[k]) - 1) for c in active}
        outs = [self._root_output(root, c, 2 * (len(inputs[c].spectra[k]) - 1), k, slot=slot)
                for c in active]
        scales = [float(inputs[c].root_scale(root, k)) for c in active]
        k0, k1 = root.band
        place = self._root_place(root, next(iter(lengths)), k) if len(lengths) == 1 else "host"
        specs = None
        if place == "device":
            n = len(outs[0])
            dev = self._device_root(root)
            specs = [
                inputs[c].spectra[k] if inputs[c].psds[k] is None
                else self._overwhiten_band(inputs[c].spectra[k], inputs[c].psds[k], k0, k1, False)
                for c in active
            ]
            try:
                if (id(root), n) not in self._root_tmpl:
                    dev.set_template(n, self._root_spectrum)
                    self._root_tmpl.add((id(root), n))
                dev.run(n, k % 2, specs, outs, (k0, k1), scales)
            except UnsupportedSize:        # an input the device cannot hold: on the host
                place = "host"
        if place == "host":
            for idx, (c, out, scale) in enumerate(zip(active, outs, scales)):
                if specs is not None:
                    spec = specs[idx]
                else:
                    raw = inputs[c].spectra[k]
                    psd = inputs[c].psds[k]
                    spec = raw if psd is None else self._overwhiten_band(raw, psd, k0, k1, True)
                self._root_plan(len(out)).real(np.ascontiguousarray(spec, dtype=np.complex64),
                                               self._root_spectrum, k0, k1, scale, out)
        self._root_placed[k] = place
        for out in outs:
            cnt = self.root_counts.setdefault(len(out), [0, 0])
            cnt[0] += 1
            cnt[1] += max(0, min(k1, len(out) // 2 + 1) - k0)
        for c, out in zip(active, outs):
            held[c][id(root)] = out
            support[c][id(root)] = [(0, len(out))]
        self.timings["root"] += time.perf_counter() - t0
        return held, support

    def _root_trial(self, root, inputs, channels, nchunks):
        """The open placement trial (_gpuroot.Placement) of root's outputs in this run of
        nchunks chunks, or None: a CPU search, a length the device cannot run, or a
        placement already chosen."""
        spectra = [inputs[c].spectra[0] for c in channels if len(inputs[c].spectra)]
        if not spectra:
            return None
        n = 2 * (len(spectra[0]) - 1)
        dev = self._device_root(root)
        if dev is None or dev.kernels(n) is None:
            return None
        trial = _gpuroot.placement(dev, n)
        if trial.winner() is not None:
            return None
        trial.new_run(nchunks)
        return trial

    def _root_mark(self, root):
        """What a chunk's placement sample starts from: (time, setup time, device root
        setup count, host root plans, recordings the banks' GPU contexts built)."""
        return (time.perf_counter(), self.timings["setup"], self._device_root(root).built,
                len(_ROOT_PLANS), self._device_builds())

    def _device_builds(self):
        """Recordings built so far by the GPU contexts of this search's banks (leaf and
        middle: Executor.built): a chunk in which one was built ran setup."""
        total = 0
        banks = list(self._leaf_banks.values()) + [b.bank for b in self._inner.values()]
        for bank in banks:
            for g in getattr(bank, "_groups", ()) or ():
                for plan in {id(p): p for p in (g.__dict__.get("_plan"),
                                                g.__dict__.get("_corr_plan")) if p}.values():
                    ctx = getattr(plan, "_gpu", None)
                    if ctx is not None:
                        total += ctx.built()
        return total

    def _root_sample(self, trial, root, mark, k, step):
        """Chunk k's wall time and leaf work for the placement trial (_gpuroot.Placement):
        when both roots it used were computed at one place and no setup ran in it."""
        place = self._root_placed.get(k)
        if place is None or self._root_placed.get(k + 1, place) != place:
            return
        if (self.timings["setup"] != mark[1] or self._device_root(root).built != mark[2]
                or len(_ROOT_PLANS) != mark[3] or self._device_builds() != mark[4]):
            return
        work = sum(len(lf.counts) * sum(b - a for a, b in step.win[(id(lf), c)])
                   for lf in self._leaves_below(root) for c in step.active)
        if work:
            trial.sample(place, time.perf_counter() - mark[0], work)

    def _leaf_jobs(self, step):
        """The chunk's leaf searches as filter_series jobs: (the leaves searched, in walk
        order; per (leaf, channel) with windows a (bank, series, kwargs) job; (leaf id,
        channel) -> the job's position). A leaf the step gives no windows (under a memory
        budget, a leaf directly below the root outside the step's block) is not searched."""
        leaves = [lf for lf in step.pending
                  if any(step.win.get((id(lf), c)) for c in step.active)]
        jobs, where = [], {}
        for lf in leaves:
            for c in step.active:
                w = step.win[(id(lf), c)]
                if w:
                    bank = self.leaf_bank(step.root, lf, c)
                    series = step.held[c][id(self._parent[id(lf)])]
                    # one window as a slice: filter_series memoises a slice's layout
                    where[(id(lf), c)] = len(jobs)
                    jobs.append((bank, series, dict(windows=slice(*w[0]) if len(w) == 1 else w,
                                                    profile=self._call_profile(step.root, c))))
        return leaves, jobs, where

    def _chunks_as_table(self, root):
        """Whether root's chunks run as the steps of one table (_cpu_chunk): a CPU search,
        whose every inner correlation of a chunk is deferred to the chunk's table, and no
        trial of the leaf banks is open or playing (a trial takes its rounds on the leaf
        calls, through filter_series_many)."""
        ok = self._chunk_roots.get(id(root))
        if ok is None:
            # (a leaf bank's device is the search's leaf option, MF_DEVICE's where None, and
            # the inner batches' rows are on the host there)
            ok = self._chunk_roots[id(root)] = self._device.kind == "cpu"
        if not playing():
            # A bank of the round that decided its trial takes the winner at its next call,
            # which a leaf with no window left never makes: take it here, before the chunk,
            # when the last chunk's hooks have run (on any device).
            for b in self._root_banks(root):
                _banktrial.take_lock(b)
        return ok and not playing() and not any(
            getattr(b, "_in_trial", False) for b in self._root_banks(root))

    def _inner_below(self, node):
        """node and the inner nodes below it that have inner children (a batch)."""
        inner = self._kids[id(node)][0]
        if inner:
            yield node
            for c in inner:
                yield from self._inner_below(c)

    def _cpu_chunk(self, step, key):
        """Run a CPU chunk's inner correlations, at every level, and its leaf searches as the
        steps of one table, in one C call (_steps._run_steps): compiled from the chunk's walk
        (every correlation deferred) the first time its key is seen (_batches._chunk_steps)
        and kept, the eight most recent of each root, by the search. An inner node's correlation reads its
        parent's row in place where it is complex, and a real lane of it through its lane
        buffer, which a lane copy of the table fills after the parent's row is written.
        Returns what _submit_leaves returns. A chunk the table does not run (a job the steps
        do not take) runs as the walk and _submit_leaves make it, and its shape is kept as
        declined.

        A plan holds the inner nodes' slots and lane buffers it writes and reads; a chunk that
        replaces a node's slots (more rows than before) drops every kept plan."""
        t0 = time.perf_counter()
        plans = self._chunk_plans.setdefault(id(step.root), OrderedDict())
        batches = self._root_batches(step.root)
        plan = plans.get(key)
        if plan is _DECLINED:
            self._walk(step.root, step)
            return self._submit_leaves(step)
        if plan is not None and not _steps._steps_valid(plan.steps):
            plan = None
        compiled = None
        if plan is None:
            self._walk(step.root, step, defer=True)
            built = self._leaf_jobs(step)
            reallocated = any(b.reallocated for b in batches)
            if reallocated:
                self._chunk_plans = {id(step.root): plans}
                plans.clear()
                for b in batches:
                    b.reallocated = False
            corr_jobs = [cj[0] for cj in step.corr_jobs]
            # the lane copies: a job whose series is its lane buffer reads a lane of the row
            # its parent's job writes
            job_of = {(id(batch), c): i for i, (_, batch, c, _) in enumerate(step.corr_jobs)}
            lanes = []
            for i, (_, batch, c, _) in enumerate(step.corr_jobs):
                copy = batch._chan[c]["lane_copy"]
                if copy is not None:
                    parent, slot, part, runs, _ = copy
                    lanes.append((i, job_of[(id(parent), c)], slot, part, runs))
            t1 = time.perf_counter()
            compiled = _batches._chunk_steps(corr_jobs, built[1], lanes) if built[1] else None
            if compiled is None:
                # a shape the table does not run: not compiled again
                plans[key] = _DECLINED
                while len(plans) > 8:
                    plans.popitem(last=False)
                if any(node_id in self._inner for node_id, _ in step.sources):
                    # a child's correlation reads a row no job has written yet: the walk
                    # again, correlating parents before their children read them
                    step.pending.clear()
                    step.corr_jobs.clear()
                    step.sources.clear()
                    self._walk(step.root, step)
                    return self._submit_leaves(step)
                return self._submit_leaves(step, built)
            self.timings["setup"] += time.perf_counter() - t1
            t0 = time.perf_counter()
        corr0 = _steps.CORR_COMPUTE_SECONDS
        compute0 = _steps.STEP_COMPUTE_SECONDS
        if plan is not None:
            # the kept plan's banks in the profiles of its calls, as the calls left them
            for _, bank_ref, profile in plan.steps.calls:
                if profile is not _SAME_PROFILE:
                    bank_ref().use_profile(profile)
            for c in step.active:
                step.held[c].update(plan.held[c])
                step.support[c].update(plan.support[c])
            series = [step.held[step.active[src]][id(step.root)] if type(src) is int else src
                      for src in plan.sources]
            results, corr_seconds = _steps._run_steps(plan.steps, series, plan.outs)
            for held, k, regions, lane_support, after in plan.commits:
                held.support[:k] = [regions] * k
                if lane_support is not None:
                    held.lane_support = lane_support
                held.key = after
            leaves, lengths, where = plan.leaves, plan.lengths, plan.where
        else:
            steps, series, outs = compiled
            results, corr_seconds = _steps._run_steps(steps, series, outs)
            # the slots now hold what the correlations wrote
            commits = []
            for _, batch, c, k in step.corr_jobs:
                state = batch._chan[c]
                copied = state["lane_copy"] is not None
                batch.commit(c, k)
                held = state["rows"]
                commits.append((held, k, state["regions"],
                                held.lane_support if copied else None, held.key))
            leaves, jobs, where = built
            lengths = [len(series) for _, series, _ in jobs]
            # A series slot is a channel's root output, or a view of an inner node's slots or
            # lane buffer that the plan can keep; any other (a copy made for this call) is not
            # kept.
            roots = [step.held[c][id(step.root)] for c in step.active]
            slot_arrays = [a for b in batches for state in b._chan.values()
                           for a in (state["rows"].slots, state["rows"].lane) if a is not None]
            sources = []
            for a in series:
                src = next((i for i, r in enumerate(roots)
                            if a.ctypes.data == r.ctypes.data and a.dtype == r.dtype
                            and a.shape == r.shape and a.strides == r.strides), None)
                if src is None and any(np.may_share_memory(a, sl) for sl in slot_arrays):
                    src = a
                sources.append(src)
            # (a chunk that replaced slots is kept by the next chunk of its shape, whose key
            # names the new slots)
            if all(src is not None for src in sources) and not reallocated:
                inner_ids = {id(ch) for node in self._inner_below(step.root)
                             for ch in self._kids[id(node)][0]}
                plans[key] = _ChunkPlan(
                    steps, sources, outs, leaves, where, lengths,
                    {c: {nid: v for nid, v in step.held[c].items() if nid in inner_ids}
                     for c in step.active},
                    {c: {nid: v for nid, v in step.support[c].items() if nid in inner_ids}
                     for c in step.active},
                    commits)
                while len(plans) > 8:
                    plans.popitem(last=False)
        # the correlation steps' seconds are the inner stage's, the rest the leaves'
        wall = time.perf_counter() - t0
        self.timings["inner"] += corr_seconds
        self.timings["leaf"] += max(0.0, wall - corr_seconds)
        self._leaf_calls = getattr(self, "_leaf_calls", 0) + len(lengths)
        self.timings["inner_compute"] += _steps.CORR_COMPUTE_SECONDS - corr0
        self.timings["leaf_compute"] += _steps.STEP_COMPUTE_SECONDS - compute0
        return leaves, lengths, where, False, results

    def _submit_leaves(self, step, built=None):
        """Start the chunk's leaf searches, in every channel: (leaves, the series' lengths,
        where, deferred, results), or None when no leaf is searched. built: the chunk's
        _leaf_jobs, when made already.

        On a GPU the searches are one filter_series_many batch, submitted and left in flight
        (deferred): every call submitted before any is collected, so the device is not idle
        while the host prepares the next leaf -- or the next chunk's root. On the CPU the batch
        runs each in turn, as filter_series, and its banks' joint trial takes its rounds on it.
        The results are the same either way."""
        leaves, jobs, where = built if built is not None else self._leaf_jobs(step)
        # the inner correlations made here (deferred into correlate_and_filter_many) run as
        # correlation steps; their extension seconds are the inner stage's compute
        corr0 = _steps.CORR_COMPUTE_SECONDS
        if not leaves:
            if step.corr_jobs:
                cjobs = [cj[0] for cj in step.corr_jobs]
                t_info = {}
                TimeDomainFilterBank.correlate_and_filter_many(cjobs, [], timings=t_info)
                for _, batch, c, k in step.corr_jobs:
                    batch.commit(c, k)
                self.timings["inner"] += t_info["correlate"]
                self.timings["inner_compute"] += _steps.CORR_COMPUTE_SECONDS - corr0
            return None
        t0 = time.perf_counter()
        compute0 = _steps.STEP_COMPUTE_SECONDS
        setup0 = _hierarchical.PLAN_SETUP_SECONDS
        self._leaf_calls = getattr(self, "_leaf_calls", 0) + len(jobs)
        # A bank's device None is MF_DEVICE's (device.parse), as everywhere in the library.
        deferred = any(_parse_device(b.device).kind == "gpu" for b, _, _ in jobs)
        if step.corr_jobs and not deferred:
            cjobs = [cj[0] for cj in step.corr_jobs]
            t_info = {}
            results = TimeDomainFilterBank.correlate_and_filter_many(
                cjobs, jobs, wait=True, timings=t_info)
            for _, batch, c, k in step.corr_jobs:
                batch.commit(c, k)
            dt_total = time.perf_counter() - t0
            self.timings["inner"] += t_info["correlate"]
            self.timings["leaf"] += max(0.0, dt_total - t_info["correlate"])
        else:
            if step.corr_jobs:
                cjobs = [cj[0] for cj in step.corr_jobs]
                t_info = {}
                TimeDomainFilterBank.correlate_and_filter_many(cjobs, [], timings=t_info)
                for _, batch, c, k in step.corr_jobs:
                    batch.commit(c, k)
                self.timings["inner"] += t_info["correlate"]
                t0 = time.perf_counter()
            # On the CPU too as one batch (filter_series_many runs it in order), where the leaves'
            # joint trial takes its rounds on real calls (_banktrial._joint_round).
            results = TimeDomainFilterBank.filter_series_many(jobs, wait=not deferred)
            self.timings["leaf"] += time.perf_counter() - t0
        self.timings["leaf_compute"] += _steps.STEP_COMPUTE_SECONDS - compute0
        self.timings["inner_compute"] += _steps.CORR_COMPUTE_SECONDS - corr0
        # A GPU plan's first call resolves the plan (per-plan setup): setup, not leaf time.
        planned = _hierarchical.PLAN_SETUP_SECONDS - setup0
        self.timings["leaf"] -= planned
        self.timings["setup"] += planned
        return leaves, [len(series) for _, series, _ in jobs], where, deferred, results

    def _finish_leaves(self, step, submitted):
        """Collect what _submit_leaves started, apply the envelopes, and run each leaf's
        on_peaks in walk order."""
        if submitted is None:
            return
        leaves, lengths, where, deferred, results = submitted
        t0 = time.perf_counter()
        setup0 = _hierarchical.PLAN_SETUP_SECONDS
        if deferred:
            results = [r.result() for r in results]
        found = []
        for lf in leaves:
            peaks, scales = {}, {}
            for c in step.active:
                envelope = step.envelopes.get(c)
                j = where.get((id(lf), c))
                if j is None:
                    peaks[c] = _EMPTY_FILTER_RESULTS
                    if envelope is not None:
                        scales[c] = np.empty(0, dtype=np.float64)
                    continue
                peaks[c], e = self._apply_envelope(results[j], lf, envelope, lengths[j])
                if e is not None:
                    scales[c] = e
            found.append((lf, peaks, scales))
        planned = _hierarchical.PLAN_SETUP_SECONDS - setup0
        self.timings["leaf"] += time.perf_counter() - t0 - planned
        self.timings["setup"] += planned
        if step.on_peaks is not None:
            t0 = time.perf_counter()
            compute0 = _steps.STEP_COMPUTE_SECONDS
            # the leaf banks stay as these peaks were made while the hooks read them
            with _banktrial.reading(self._root_banks(step.root)):
                for lf, peaks, scales in found:
                    step.on_peaks(PeaksContext(self, step.root, lf, step.chunk, step.active,
                                               step.tags, peaks, step.held, scales,
                                               step.support))
            self.timings["hooks"] += time.perf_counter() - t0
            self.timings["hooks_compute"] += _steps.STEP_COMPUTE_SECONDS - compute0

    def _span(self, node, channel, need, pads, out):
        """Append to out where node's output must be valid in channel: each leaf's windows
        (with context) padded by that leaf bank's longest block, and its inner children's
        spans padded by the tap reach of the batch that filters them. Unmerged."""
        inner, leaves = self._kids[id(node)]
        for c in leaves:
            pad = pads[id(c)]
            for a, b in need.get((id(c), channel), ()):
                out.append((a - pad, b + pad))
        if inner:
            batch = self._inner[id(node)]
            sub = []
            for c in inner:
                self._span(c, channel, need, pads, sub)
            out.extend((a - batch.tap_reach, b + batch.tap_reach) for a, b in sub)

    def _apply_envelope(self, res, leaf, envelope, length):
        """Keep the peaks at or above T * envelope(sample - lag). Returns the kept peaks and
        the envelope's values at them (None without an envelope)."""
        if envelope is None:
            # No envelope is an envelope of 1. The banks' threshold is T * envelope_floor, so
            # with a floor below 1 they return peaks below T, which a channel without an
            # envelope must not report.
            if self.envelope_floor >= 1.0 or res.snr.size == 0:
                return res, None
            keep = np.abs(res.snr) >= self.threshold
            return (res if keep.all() else FilterResults(*(f[keep] for f in res))), None
        if res.snr.size == 0:
            return res, np.empty(0, dtype=np.float64)
        t = np.clip(res.sample_indices - leaf.lags[res.template_indices], 0, length - 1)
        e = np.asarray(envelope(t), dtype=np.float64)
        if e.shape != t.shape:
            raise ValueError("threshold envelope returned shape %s for %s samples"
                             % (e.shape, t.shape))
        if not np.isfinite(e).all():
            raise ValueError("threshold envelope returned non-finite values")
        if e.min() < self.envelope_floor * (1 - 1e-6):
            raise ValueError("a threshold envelope fell below envelope_floor (%g < %g)"
                             % (e.min(), self.envelope_floor))
        keep = np.abs(res.snr) >= self.threshold * e
        if keep.all():
            return res, e
        return FilterResults(*(f[keep] for f in res)), e[keep]
