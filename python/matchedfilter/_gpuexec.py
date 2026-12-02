"""GPU operations written once, over a thin per-API driver.

A backend Context (Vulkan, CUDA, Metal) inherits Executor and supplies only driver
primitives -- how to allocate, record, submit and read back on its API. Every decision an
operation makes uses what the driver reports about the hardware, never which API it is, so
a change made here reaches every GPU at once. The operations: full and continuous
correlation, the forward transform, flat peaks and follow-up items (here), the hierarchical
search (_gpuhier), and deferred work: a forward held for the next run on its slot, which runs
it first in the same submission or, a hierarchical call, claims it (_pending, _take,
_exec_claim).

Driver primitives (a Context provides each):

  _x_kernel(name, n, consts=None)
                            the compiled kernel `name` at transform length n, or raise
                            UnsupportedSize: an opaque handle the context's command lists take.
                            consts: build-time constants (twiddle.slang) -- stride (a data
                            row stride in elements, 0 the kernel's own length), scale (the
                            fp16 tier's data scale exponent), rowwin (per-row windows), and a
                            coarse kernel's layout (sg, ppg, tile, twt). Names: peaks/peaks1
                            (fusedTierB, one bin), gate (fusedTierB as a gate tier), coarse
                            (the fp16 role), tier/tier1 and refine/refine1 (the bounded
                            listed refine), compact, compactl, compact_peaks, mark, pack,
                            forward, fwd_tier0, fwd_bands, fwd_listed, full, series, and the
                            two-stage tc1/tc2/tcs2/tf1/tf2.
  _x_has_c16(band), _x_has_kernel(name, n)
                            whether an fp16 coarse build, or an optional kernel (tier1: a
                            one-bin build; fwd_tier0) was shipped for this target.
  _x_coarse_candidates(band)
                            the coarse layouts (sg, ppg, tile, twt[, driver kind]) the device
                            can run at this band, for the measured choice (_gpuhier).
  _x_time(native, binds, reps)
                            the least device time of reps runs, in seconds.
  _x_tierc(n)               (n1, n2): the two-stage transform's split at n (UnsupportedSize
                            if there is none).
  _x_alloc(nbytes, readback=False, upload=False)
                            a device buffer the context owns (write(array), read_into(out),
                            destroy(), nbytes). readback: the host reads it; upload: the host
                            writes it before every run, through _x_upload. Any of them, or a
                            section of one, may be a listed op's count.
  _x_section(buf, offset, nbytes)
                            a view of bytes [offset, offset + nbytes) of an _x_alloc buffer,
                            bound, filled, updated and counted like a buffer (offset: a
                            multiple of props.offset_alignment). A record's small words
                            share one buffer, so they move in one copy each way. A section
                            of a buffer without readback or upload is written by _x_upload as
                            the buffer is (a search's arena, _gpuhost.Arena, is such buffers
                            and their sections: a record's buffers there are sections, and
                            sections of them are made of the base, _exec_section); a section
                            has a serial of its own (_gpuhost.Section).
  _x_upload(buf, array, slot)
                            write an upload buffer, ordered before the next work on `slot`.
  _x_list(label, once=False)
                            a command list being recorded (once: run once, then freed):
                              dispatch(kernel, groups, buffers, words=(), offsets=None)
                                buffers are bound in order, each a device buffer or view or
                                an Arg (bound per run); offsets (bytes) add to each binding's.
                                words are the kernel's uniform parameters in declaration
                                order: a uint32 (a float or signed value as its bits), a
                                tuple of them for a vector parameter (a uint4), or an Arg
                                with words=k: k scalar parameters bound per run (binds[name]
                                is then a tuple of k uint32);
                              listed(kernel, count, max_groups, buffers, words=())
                                a bounded kernel over a list whose length a kernel wrote to
                                count[0]: indirect where the device dispatches that way,
                                else a resident grid striding over it; the driver appends
                                the kernel's gridSize word;
                              barrier()      all earlier work before all later work, memory
                                             and indirect arguments included;
                              stamp(name)    a phase boundary: the work since the previous
                                             stamp is phase `name` (fused batches interleave
                                             recordings phase by phase, a phase's commands
                                             unordered: dependent work needs its own phase;
                                             MF_GPU_PROFILE times it);
                              fill(buf, word, offset=0, nbytes=None, rows=1, pitch=0)
                                             set every 32-bit word of bytes [offset,
                                             offset + nbytes) of a buffer or view (nbytes
                                             None: to its end) to word (0 or 0xFFFFFFFF: a
                                             byte pattern), in each of `rows` rows `pitch`
                                             bytes apart (offset, nbytes, pitch: multiples
                                             of 4);
                              update(buf, words) write a few words, in order with the work;
                              readback(buf, nbytes)
                                             the host reads the first nbytes of `buf` after
                                             the run (a copy into host memory on a device
                                             that does not share it; nothing where it does);
                              end()          -> native: what _x_run runs and _x_release frees.
  _x_run(native, wait, binds=None, slot=None, pre=())
                            run a recorded list, binding each Arg to binds[name] (a view), on
                            pipelining slot `slot`, after `pre` ((native, binds) deferred for
                            it) in the same submission. wait=True: finished on return;
                            wait=False: left in flight as a pending write (see "Work in
                            flight" below).
  _x_submit(native, binds, slot, pre=(), pending=False)
                            the same run left in flight, returning wait(): a call that blocks
                            until it has finished and frees what it held (a result read
                            later). A pending write only with pending=True, which the caller
                            passes for an unslotted run other work may depend on (the device
                            root, whose series the middle stage and the host read; the
                            follow-up batches); a slotted pipelined call, whose result is
                            read through its wait(), passes none.
  _x_prefetch(view, offset, nbytes, slot)
                            start moving a span of a shared allocation to the device ahead of
                            the kernel that reads it (memory that migrates).
  _x_after_readers()        order the next run after every run on the device submitted before
                            this call, by any context, pending write or not: readers still in
                            flight of what it rewrites (another context's queue).
  _x_release(native, done=False)
                            free a recording (done: its runs are known to have finished;
                            otherwise its runs in flight are waited for first).
  _x_idle()                 wait for every run this context submitted, pending write or not,
                            on every slot (a driver may wait for more of the device).
  _x_free(buf)              free an _x_alloc buffer no run of this context still uses (a
                            driver whose frees synchronize the device keeps it for reuse).
  _x_read(buf, out, offset=0)
                            copy bytes of a readback buffer from `offset` into a host array,
                            after the run that wrote them has finished.
  _x_timings()              finish every measurement still outstanding into timing_log.
  _x_peaks(out)             the device's theoretical peaks for _roofline.gpu_peaks: out (the
                            device, name, backend) updated with flops per precision, bandwidth
                            and the formulas they come from.
  _x_view(buf, dtype, count)
                            the first count elements of a readback buffer as a host array,
                            read in place where the host sees that memory (valid until the
                            buffer's next run: gather from it, do not keep it), else a copy.

Work in flight, and its order. Every driver keeps these rules, whatever its API; the driver
conformance suite (tests/test_driver_conformance.py) checks them on each.
  * After _x_run(wait=True) returns, the run has finished. _x_run(wait=False) and _x_submit
    return with the run in flight.
  * A pending write is a run left in flight by _x_run(wait=False) or _x_submit(pending=True):
    a run other device work or the host will read the outputs of. It is the device's newest
    write token (write_token) until it is settled. settle_writes, on any context of the
    device, waits for every pending write of the device and frees what each held;
    settle_until(token) waits for that one and every older one. Every run any context
    submits to the device after it, on any slot, executes after it.
  * A run left in flight that is not a pending write (_x_submit without pending) is waited
    for by its wait(), by _x_idle and by _x_release of its recording, never by
    settle_writes, and other slots' and other contexts' runs are not ordered after it: it is
    for a result its caller reads itself, from outputs nothing else reads before its wait().
  * Work a context submits on a slot executes after the work it submitted on that slot
    before (where a barrier lies between them: a list that reads earlier work's outputs
    begins with barrier()), whether either is waited for or left in flight. Different slots
    may run concurrently, or in one order (Metal: one queue per context). A slot has one
    _x_submit in flight at a time: a pipelining caller waits for a slot's result before it
    submits there again.
  * `pre` runs first, in the run's own submission and slot. A one-off recording the run or
    its pre made (more bindings than the driver keeps) is freed once the run has finished:
    on return when waited for, when its pending write is settled, or by its wait().
  * _x_after_readers orders the context's next run after every run on the device submitted
    before the call; _x_release(native) without done waits for the recording's runs, after
    which the buffers they used may be freed (_x_free). Drivers may wait on the host for
    either.
  * The host's writes (_x_upload, a buffer's write) are not ordered after runs in flight
    that read the buffer: the caller writes an input only once no run in flight reads it (the
    executor settles first).

What a driver reports about its device is one record, ctx.props (_gpuhost.DeviceProps, whose
docstring lists the fields): among them max_dispatch_x (the most groups one dispatch takes),
offset_alignment (a bound buffer's offset must be a multiple of this), managed_inputs (shared
allocations migrate between host and device: kernels must not read small host-written inputs
from them, which are uploaded into device memory instead, and spans a kernel will read are
prefetched), subgroup_size and artifact_family (whose kernel identity stored measured choices
belong to). Every context also has _device_state, the state its device's contexts share (its
pending writes, among others). A driver attribute, not a property: inplace_feed (the
hierarchical tiers read the spectra in place at a stride and scale; else packed bands).
"""
import weakref

import numpy as np

from ._errors import UnsupportedSize
from ._gpuhier import HierOps
from ._gpuhost import Arg  # the drivers import it from here
from ._gpuhost import (
    MAX_BINS, bin_shift, plan_items, split_items, FollowupUnsupported, assemble_followups,
    ROWWIN_ON, grouped_row_windows, hier_peaks_grouped)
from ._shared import shared_view, sparse_from_dense, sparsified
from ._results import _SparsePeaks
from . import _gpuhost, _settings


#: Drivers whose devices batch submissions across contexts (register_fusion).
_FUSERS = []


def register_fusion(begin):
    """A driver's fused(): begin collecting on its devices; returns a close."""
    _FUSERS.append(begin)


def fused():
    """Begin a fused batch on every device of every loaded driver that batches submissions
    (filter_series_many); returns a callable that closes them."""
    closes = [begin() for begin in _FUSERS]

    def close():
        for c in closes:
            c()
    return close


def settle(pend):
    """Settle a device's writes left in flight (Executor._writes), oldest first."""
    while pend:
        pend.pop(0).settle()


def _allocation(buf):
    """The identity of the device allocation a buffer or view lies in."""
    owner = getattr(buf, "owner", None)
    return id(owner.buffer if owner is not None else buf)


class Record:
    """A cached recording of one operation shape: the buffers it binds (`owned` are the
    context's, freed with it; the rest are callers' shared allocations) and the driver's
    native recording, and the tuple naming the buffers its result is read from
    (`readback`, made by its first collection, _gpuhier.HierOps._readback, and dropped when
    the record is evicted, _exec_evict: its views read the record's buffers in place)."""
    __slots__ = ("buffers", "owned", "native", "readback")

    def __init__(self):
        self.buffers, self.owned, self.native, self.readback = {}, set(), None, None


_STARTS, _SERIES, _SPECTRA = Arg("starts"), Arg("series"), Arg("spectra")


#: How a sparse result can be read (flat peaks: compacted on the device or read dense and
#: scanned on the host; hierarchical: the survivors' rows gathered on the host, or the hits
#: compacted on the device), the first the preference.
SPARSE_WAYS = {"flat": ("compact", "dense"), "hier": ("rows", "compact")}



class _Records(dict):
    """The executor's records, counting every one built (Executor.built)."""
    __slots__ = ("built",)

    def __init__(self):
        super().__init__()
        self.built = 0

    def __setitem__(self, key, rec):
        self.built += 1
        super().__setitem__(key, rec)


class Executor(HierOps):
    """The operations every GPU backend runs, written once. See the module docstring for
    the driver primitives a backend supplies."""

    #: Working bytes one full-correlation dispatch may take before it is tiled.
    _FULL_BUDGET = 64 * 1024 * 1024
    #: Peak records a sparse result reads back with the count; more take a second read.
    _SPARSE_FIRST = 4096
    #: The most bins one grouped dispatch takes (_gpuhost.MAX_BINS, the same on every backend).
    max_grouped_bins = MAX_BINS
    #: The compute queue offset a plan's deferred calls set (MatchedFilter._series_flags):
    #: a driver with several compute queues (Vulkan) submits slot s to queue s + offset
    #: (modulo their count).
    _queue_offset = 0

    # ---- records ------------------------------------------------------------------------
    def _exec_table(self):
        table = self.__dict__.get("_exec_records")
        if table is None:
            table = self._exec_records = _Records()
        return table

    def built(self):
        """How many recordings this context has built (records, and a driver's own, e.g.
        CUDA graphs and Vulkan fused batches): a call that built one ran setup, not
        steady-state work, and a timing
        that is to stand for steady state (a joint trial's round) leaves it out."""
        return self._exec_table().built + self.__dict__.get("_x_built", 0)

    def _exec_buffer(self, rec, name, view=None, nbytes=0, readback=False, upload=False):
        """Bind `view` -- an array's place in device memory (a caller's shared allocation, or
        a view into one at an allowed offset; shared_view) -- or, without one, a buffer the
        record owns of nbytes: a section of the arena lease in force on the device, where
        one is and the arena holds that kind (_gpuhost.Arena), else a buffer of the
        context's own."""
        buf = view
        if buf is None:
            lease = getattr(self._device_state, "arena_lease", None)
            if lease is not None and lease.arena.holds(readback, upload):
                buf = lease.take(self, nbytes, readback=readback, upload=upload)
            else:
                buf = self._x_alloc(nbytes, readback=readback, upload=upload)
            rec.owned.add(name)
        rec.buffers[name] = buf
        return buf

    def _exec_section(self, buf, offset, nbytes):
        """Bytes [offset, offset + nbytes) of a record's buffer as a driver section
        (_x_section): of the buffer itself, or, where it is a section already (an arena's),
        of its base buffer at the sum of the offsets."""
        base = getattr(buf, "base", None)
        if base is not None:
            return self._x_section(base, buf.offset + offset, nbytes)
        return self._x_section(buf, offset, nbytes)

    def _free_owned(self, buf):
        """Free a buffer a record owned: an arena section goes back to its lease, anything
        else to the driver (_x_free)."""
        lease = getattr(buf, "lease", None)
        if lease is not None:
            lease.give(buf)
        else:
            self._x_free(buf)

    def _arena_end(self, lease):
        """Give back everything this context holds on an arena lease that is ending
        (_gpuhost.ArenaLease.end): every run of this context finished, the work it holds for
        later runs on its slots dropped (it could be claimed by address, _exec_claim, at a
        recycled section), and every record owning one of the lease's sections released with
        its recording (a CUDA graph or Vulkan command buffer bakes the sections' addresses)
        and its residency signatures."""
        self._drain()
        self._x_idle()
        self.cancel_forward()
        table = self._exec_table()
        order = getattr(self, "_cache_order", {})
        hold = self.__dict__.get("_exec_hold")
        for key in [k for k, rec in table.items()
                    if any(getattr(rec.buffers[name], "lease", None) is lease
                           for name in rec.owned)]:
            self._exec_evict(key, done=True)
            order.pop(key, None)
            if hold:
                hold.discard(key)

    # ---- deferred work ------------------------------------------------------------------
    def _pending(self):
        """slot -> [(native, binds, source)]: recorded work held for the next run on that slot
        (a deferred forward), which runs it first in the same submission -- or which a
        hierarchical call may claim and replace (_exec_claim)."""
        table = self.__dict__.get("_exec_pend")
        if table is None:
            table = self._exec_pend = {}
        return table

    def _defer(self, native, binds, slot, source):
        self._pending().setdefault(slot, []).append((native, binds, source))

    def _take(self, slot, reads=None):
        """The work held for `slot`, removed, for a run on `slot` to submit first. An
        unslotted run also needs other slots' work that writes what it reads (reads: the
        allocations it binds; None: unknown, so all of it): each such slot's work, up to its
        last item the run reads, runs now on its own slot -- where its staged inputs were
        written -- as pending writes the run is ordered after. The rest stays deferred for
        its own consumer (which may claim it): a middle-stage correlation once flushed every
        leaf forward, and its host reads then waited for them."""
        table = self._pending()
        if not table:
            return ()
        work = [(native, binds) for native, binds, _ in table.pop(slot, ())]
        if slot is None:
            for other in list(table):
                items = table[other]
                cut = len(items)
                if reads is not None:
                    hit = [i for i, (_, _, src) in enumerate(items)
                           if src is None or _allocation(src[7]) in reads]
                    if not hit:
                        continue
                    cut = hit[-1] + 1
                run, keep = items[:cut], items[cut:]
                if keep:
                    table[other] = keep
                else:
                    del table[other]
                *pre, (native, binds, _) = run
                self._x_run(native, False, binds, other, pre=[(n, b) for n, b, _ in pre])
        return work

    @staticmethod
    def _reads(rec, binds):
        """The allocations a run of `rec` binds (its buffers and the per-run ones)."""
        out = {_allocation(b) for b in rec.buffers.values()}
        out.update(_allocation(b) for b in (binds or {}).values() if not isinstance(b, tuple))
        return out

    def _take_items(self):
        """The work every follow-up item slot (("items", i)) holds, in item order."""
        table = self._pending()
        keys = sorted((k for k in table if isinstance(k, tuple) and k and k[0] == "items"),
                      key=lambda k: k[1:])
        return [(native, binds) for k in keys for native, binds, _ in table.pop(k)]

    def _exec_claim(self, slot, data, nd):
        """A hierarchical call taking the deferred forward that writes `data` (all nd rows,
        from row 0), to run its own feed in its place: (series, starts, row, count, nser,
        code) of that forward, or None. data None (a replay): drop the slot's forward, which
        the replayed record's own feed stands in for."""
        table = self._pending()
        key = slot if slot in table else (next(iter(table)) if slot is None and len(table) == 1
                                          else None)
        work = table.get(key)
        if not work:
            return None
        for i, (native, binds, source) in enumerate(work):
            if data is None:
                hit = True
            elif source is None:
                continue
            else:
                n, series, starts, row, count, nser, code, spectra, address = source[:9]
                hit = (address == data.ctypes.data and count == nd and row == 0)
            if hit:
                del work[i]
                if not work:
                    del table[key]
                if data is None:
                    return None
                # The claimer binds the forward record's staged starts: that record stays
                # until the claimer has run (_exec_hold; a tiny cache budget once evicted it
                # while the claimer was recorded, and its kernels read freed memory).
                if len(source) > 9:
                    self.__dict__.setdefault("_exec_hold", set()).add(source[9])
                return (series, starts, row, count, nser, code)
        return None

    def _exec_run_holding(self, native):
        """Run now, and wait for, the deferred work of every slot that holds a run of
        `native`: an input of that recording is about to be rewritten."""
        for slot, work in list(self._pending().items()):
            if any(nat is native for nat, _, _ in work):
                del self._pending()[slot]
                *pre, (nat, binds, _) = work
                self._x_run(nat, True, binds, slot, pre=[(n, b) for n, b, _ in pre])

    def cancel_forward(self, slot=None):
        """Drop deferred forwards that will not run: every slot's, or one slot's."""
        table = self._pending()
        if slot is None:
            table.clear()
        else:
            table.pop(slot, None)

    def _exec_run(self, native, wait, binds, slot, rec=None):
        """Run a recorded list on `slot`, after the work deferred for it (one submission).
        rec: the record it belongs to (what an unslotted run reads, _take)."""
        reads = None if rec is None or slot is not None else self._reads(rec, binds)
        self._x_run(native, wait, binds, slot, pre=self._take(slot, reads))

    def _exec_submit(self, native, binds, slot, rec=None):
        """_exec_run, left running: returns wait() (_x_submit). Unslotted it is a pending
        write; a call pipelined on a slot is read through its wait() and is not."""
        reads = None if rec is None or slot is not None else self._reads(rec, binds)
        return self._x_submit(native, binds, slot, pre=self._take(slot, reads),
                              pending=slot is None)

    def _exec_evict(self, key, done=False):
        """Drop one executor record: its in-flight results are collected first, then the
        driver frees its recording and the buffers it owns (done: this context is idle)."""
        self._drain()
        rec = self._exec_table().pop(key, None)
        if rec is None:
            return
        # Work still deferred from this record runs now: it writes spectra a caller reads.
        for slot, work in list(self._pending().items()):
            mine = [(nat, b) for nat, b, _ in work if nat is rec.native]
            if mine:
                self._pending()[slot] = [w for w in work if w[0] is not rec.native]
                if not self._pending()[slot]:
                    del self._pending()[slot]
                for nat, b in mine:
                    self._x_run(nat, True, b, slot)
        self._x_release(rec.native, done)        # waits for the record's runs unless done
        for name in rec.owned:
            self._free_owned(rec.buffers[name])
        # Its readback views name those bytes, which an arena gives to the next tenant (or a
        # pool to the next buffer): they go now, not when the last holder of the record (a
        # call plan's handle) lets it go.
        rec.readback = None
        for resident in self._uploaded.values():
            resident.pop(key, None)

    def _exec_room(self, estimate, incoming=()):
        """Room for a new record: at most cache_limit_entries records (the least recently
        used evicted first), then the byte budget (_cache_room)."""
        table, order = self._exec_table(), getattr(self, "_cache_order", {})
        hold = self.__dict__.get("_exec_hold", ())
        while len(table) >= self.cache_limit_entries:
            key = next((k for k in order if k not in hold), None)
            if key is None:
                break
            order.pop(key)
            self._exec_evict(key)
        self._cache_room(estimate, incoming=incoming)

    def _exec_clear(self):
        """Evict every executor record (clear_cache, a dropped layout): one wait for this
        context's work, then every record freed as finished. A wait per record was a
        device-wide synchronization each (CUDA's shared primary context, Vulkan's shared
        queues): a context of 300 records stalled every other plan's pipeline 300 times."""
        table = self._exec_table()
        if not table:
            return
        self._drain()
        self._x_idle()
        for key in list(table):
            # Deferred work of an evicted record runs (waited) before it is freed.
            self._exec_evict(key, done=True)

    def _exec_upload(self, rec, key, uploads, data, tmpl, slot):
        """Write the inputs _input_uploads found stale into the record's own buffers (a
        shared input is read in place: nothing to write), ordered on `slot`."""
        for i, (name, array) in enumerate((("data", data), ("tmpl", tmpl))):
            if uploads[i] and name in rec.owned:
                self._x_upload(rec.buffers[name], np.ascontiguousarray(array, np.complex64),
                               slot)
            if uploads[i]:
                self._uploaded[name][key] = uploads[2 + i]

    def _exec_owned_buffers(self):
        for rec in self.__dict__.get("_exec_records", {}).values():
            for name in rec.owned:
                yield rec.buffers[name]

    # ---- full correlation ---------------------------------------------------------------
    def correlate(self, n, data, tmpl, out, *, upload_data=True, upload_tmpl=True, wait=True):
        """Full circular correlation of every (data, template) pair, unnormalised, in natural
        lag order: out[d, t, lag]. Tiled when one dispatch would need more working storage
        than _FULL_BUDGET or more groups than the device takes.

        wait=False, with `out` in device memory and one tile: left in flight (a pending
        write: device consumers are ordered after it, a host reader settles first)."""
        nd, nt = data.shape[0], tmpl.shape[0]
        if out.shape != (nd, nt, n):
            raise ValueError('full output shape does not match the banks')
        limit = self.props.max_binding_bytes
        row = nt * n * 8
        if limit and out.nbytes > limit and nd > 1 and row <= limit:
            # One binding spans at most `limit` bytes (Vulkan's maxStorageBufferRange): runs
            # of whole data rows, each a contiguous slice of `out`.
            rows = max(1, limit // row)
            for d0 in range(0, nd, rows):
                d1 = min(d0 + rows, nd)
                self.correlate(n, data[d0:d1], tmpl, out[d0:d1], upload_data=upload_data,
                               upload_tmpl=upload_tmpl, wait=True)
            return out
        tierc = n > 65536
        split = self._x_tierc(n) if tierc else None
        groups = max(split) if tierc else 1
        ov = shared_view(out, self)
        direct = ov is not None
        working = nd * nt * 8 * n * ((1 if direct else 2) if tierc else (0 if direct else 1))
        if (working <= self._FULL_BUDGET and nd * nt * groups <= self.props.max_dispatch_x
                and not (limit and out.nbytes > limit)):
            self._correlate_tile(n, data, tmpl, out, upload_data, upload_tmpl, split,
                                 wait or not direct, ov)
            return out
        per_pair = 8 * n * (2 if tierc else 1)
        tile = min(nt, max(1, self._FULL_BUDGET // per_pair),
                   max(1, self.props.max_dispatch_x // groups),
                   max(1, limit // (8 * n)) if limit else nt)
        for d in range(nd):
            for t0 in range(0, nt, tile):
                t1 = min(t0 + tile, nt)
                o = out[d:d + 1, t0:t1]
                self._correlate_tile(n, data[d:d + 1], tmpl[t0:t1], o, upload_data, upload_tmpl,
                                     split, True, shared_view(o, self))
        return out

    def _correlate_tile(self, n, data, tmpl, out, upload_data, upload_tmpl, split, wait, ov):
        nd, nt = data.shape[0], tmpl.shape[0]
        dv, tv = shared_view(data, self), shared_view(tmpl, self)
        # Keyed on the bytes the recording binds in place (an array's address where it is
        # bound as a view), else None (the record's own buffer, written by upload).
        key = ("full", n, nd, nt, dv is not None and data.ctypes.data,
               tv is not None and tmpl.ctypes.data, ov is not None and out.ctypes.data)
        uploads = self._input_uploads(key, data, tmpl, upload_data, upload_tmpl)
        table = self._exec_table()
        rec = table.get(key)
        if rec is None:
            views = [v for v in (dv, tv, ov) if v is not None]
            estimate = (sum(a.nbytes for a, v in ((data, dv), (tmpl, tv), (out, ov)) if v is None)
                        + (nd * nt * n * 8 if split else 0))
            self._exec_room(estimate, incoming=views)
            rec = Record()
            bd = self._exec_buffer(rec, "data", dv, data.nbytes)
            bt = self._exec_buffer(rec, "tmpl", tv, tmpl.nbytes)
            bo = self._exec_buffer(rec, "out", ov, out.nbytes, readback=True)
            lst = self._x_list("full")
            if split:
                scratch = self._exec_buffer(rec, "scratch", nbytes=nd * nt * n * 8)
                lst.dispatch(self._x_kernel("tc1", n), nd * nt * split[0], [bd, bt, scratch], (nt,))
                lst.barrier()
                lst.dispatch(self._x_kernel("tc2", n), nd * nt * split[1], [scratch, bo])
            else:
                lst.dispatch(self._x_kernel("full", n), nd * nt, [bd, bt, bo], (nt,))
            lst.barrier()
            if "out" in rec.owned:
                lst.readback(bo, out.nbytes)
            rec.native = lst.end()
            table[key] = rec
            uploads = (True, True, *uploads[2:])
        self._cache_touch(key)
        if (uploads[0] and "data" in rec.owned) or (uploads[1] and "tmpl" in rec.owned):
            self.settle_writes()       # a call left in flight may still read these inputs
        self._write_uploads(key, uploads, rec.buffers["data"], data, rec.buffers["tmpl"], tmpl)
        self._exec_run(rec.native, wait, None, None, rec)
        if "out" in rec.owned:
            self._x_read(rec.buffers["out"], out)

    # ---- continuous correlation ---------------------------------------------------------
    def correlate_continuous(self, n, data, tmpl, starts, out, lo, hi, *, upload_data=True,
                             upload_tmpl=True, async_submit=False, rows=None):
        """Full correlation of each data block with every template, lags [lo, hi) written at
        the block's absolute series offset: out[t, starts[d] + lag] (template-major).

        out (templates, samples) and starts (one per data block) lie in device memory -- a
        shared allocation or a view inside one -- and are bound per call, so the record (and
        its uploaded templates) does not follow them. async_submit: left in flight, a pending
        write (device consumers are ordered after it, a host reader settles first).

        starts and out may also be sequences, one entry per part (the middle stage's
        channels): part i's blocks are len(starts[i]) rows of data from row rows[i] (default:
        each part's rows follow the last's), written into out[i] (templates, samples_i). The
        parts are one submission whose dispatches the device runs together, so each part's
        small grid does not wait for the last."""
        nd, nt = data.shape[0], tmpl.shape[0]
        multi = isinstance(out, (list, tuple))
        outs, startss = (list(out), list(starts)) if multi else ([out], [starts])
        counts = [st.shape[0] for st in startss]
        firsts = [int(f) for f in (rows if rows is not None else np.cumsum([0] + counts[:-1]))]
        if len(outs) != len(startss) or len(firsts) != len(outs) or any(
                f < 0 or f + c > nd for f, c in zip(firsts, counts)):
            raise ValueError("continuous parts must lie in the data rows")
        ovs, svs = [shared_view(o, self) for o in outs], [shared_view(s, self) for s in startss]
        for o, ov, st in zip(outs, ovs, startss):
            if ov is None or o.ndim != 2 or o.shape[0] != nt or st.ndim != 1:
                raise ValueError('continuous output must be a shared GPU buffer of every template')
        limit = self.props.max_binding_bytes
        split = self._x_tierc(n) if n > 65536 else None
        if len(outs) > 1 and (split or (limit and any(o.nbytes > limit for o in outs))):
            # Two-stage or past the binding limit: each part on its own (below).
            for o, st, f in zip(outs, startss, firsts):
                self.correlate_continuous(n, data[f:f + st.shape[0]], tmpl, st, o, lo, hi,
                                          upload_data=upload_data, upload_tmpl=upload_tmpl,
                                          async_submit=async_submit)
            return out
        length = outs[0].shape[1]
        if limit and outs[0].nbytes > limit and nt > 1 and length * 8 <= limit:
            # One binding spans at most `limit` bytes: groups of whole templates, each a
            # contiguous run of `out`'s rows (see correlate).
            group = max(1, limit // (length * 8))
            for t0 in range(0, nt, group):
                t1 = min(t0 + group, nt)
                self.correlate_continuous(n, data, tmpl[t0:t1], starts, out[t0:t1], lo, hi,
                                          upload_data=upload_data, upload_tmpl=upload_tmpl,
                                          async_submit=False)
            return out
        if limit and outs[0].nbytes > limit:
            raise ValueError("continuous output of %d bytes per template exceeds this device's "
                             "%d-byte binding limit: correlate a shorter series" % (length * 8, limit))
        # The two-stage form needs per-pair scratch: runs of whole data rows bound it (a row
        # past the budget is one run). Each run's starts are its own uploaded copy. Otherwise
        # one run per part: (first data row, end row, part).
        rows = max(1, min(nd, self._FULL_BUDGET // (nt * n * 8))) if split else max(nd, 1)
        runs = []
        for p, (f, c) in enumerate(zip(firsts, counts)):
            runs.extend((d0, min(d0 + rows, f + c), p) for d0 in range(f, f + c, rows))
        # Block starts are uploaded where they lie outside device memory, where the device
        # stages host-written inputs, or per run of a part split in runs (each run's starts
        # from its first row).
        staged = self.props.managed_inputs or any(v is None for v in svs) or len(runs) > len(outs)
        dv, tv = shared_view(data, self), shared_view(tmpl, self)
        lengths = tuple(o.shape[1] for o in outs)
        key = ("series", n, nd, nt, lengths, tuple(counts), tuple(firsts), lo, hi,
               dv is not None and data.ctypes.data, tv is not None and tmpl.ctypes.data, staged)
        uploads = self._input_uploads(key, data, tmpl, upload_data, upload_tmpl)
        table = self._exec_table()
        rec = table.get(key)
        if rec is None:
            estimate = (sum(a.nbytes for a, v in ((data, dv), (tmpl, tv)) if v is None)
                        + (rows * nt * n * 8 if split else 0))
            self._exec_room(estimate, incoming=[v for v in (dv, tv) if v is not None])
            rec = Record()
            bd = self._exec_buffer(rec, "data", dv, data.nbytes)
            bt = self._exec_buffer(rec, "tmpl", tv, tmpl.nbytes)
            scratch = (self._exec_buffer(rec, "scratch", nbytes=rows * nt * n * 8)
                       if split else None)
            lst = self._x_list("continuous")
            lst.barrier()                 # earlier readers of `out` finish first
            for i, (d0, d1, p) in enumerate(runs):
                words = (nt, lengths[p], lo, hi)
                bo = Arg("out%d" % p)
                bs = (self._exec_buffer(rec, "starts%d" % i, nbytes=(d1 - d0) * 4, upload=True)
                      if staged else Arg("starts%d" % p))
                if split:
                    lst.dispatch(self._x_kernel("tc1", n), (d1 - d0) * nt * split[0],
                                 [bd, bt, scratch], (nt,), offsets=[d0 * n * 8, 0, 0])
                    lst.barrier()
                    lst.dispatch(self._x_kernel("tcs2", n), (d1 - d0) * nt * split[1],
                                 [scratch, bs, bo], (words,))
                    lst.barrier()
                else:
                    # The parts write disjoint outputs: no barrier between them.
                    lst.dispatch(self._x_kernel("series", n), (d1 - d0) * nt, [bd, bt, bs, bo],
                                 (words,), offsets=[d0 * n * 8, 0, 0, 0])
            if not split:
                lst.barrier()
            rec.native = lst.end()
            table[key] = rec
            uploads = (True, True, *uploads[2:])
        self._cache_touch(key)
        if staged or (uploads[0] and "data" in rec.owned) or (uploads[1] and "tmpl" in rec.owned):
            self.settle_writes()          # a call left in flight may still read these inputs
        self._write_uploads(key, uploads, rec.buffers["data"], data, rec.buffers["tmpl"], tmpl)
        binds = {"out%d" % p: ov for p, ov in enumerate(ovs)}
        if staged:
            for i, (d0, d1, p) in enumerate(runs):
                self._x_upload(rec.buffers["starts%d" % i],
                               startss[p][d0 - firsts[p]:d1 - firsts[p]], None)
        else:
            binds.update({"starts%d" % p: sv for p, sv in enumerate(svs)})
        if async_submit:
            self._x_after_readers()
        self._exec_run(rec.native, not async_submit, binds, None, rec)
        return out

    # ---- device timers ------------------------------------------------------------------
    def timings(self):
        """The timing log (MF_GPU_TIMING=1; _gputime), outstanding measurements settled: a
        (label, device ms) per submission of a recorded list -- its _x_list label; the device
        time it kept busy, including work submitted ahead of it in the same submission, and
        never the host's (CUDA, issuing a timed run launch by launch, sums its kernels and
        copies) -- and with MF_GPU_PROFILE=1 also ("k:<phase or kernel>", device ms) inside
        it (count those only once: they lie within the submission's)."""
        self._x_timings()
        return self.timing_log

    # ---- writes left in flight ----------------------------------------------------------
    def _writes(self):
        """The device's writes left in flight (a run with wait=False), oldest first: driver
        tokens, each with settle() -- wait for that run and free what it held. Device work
        is ordered after them by the driver; a host reader settles them."""
        holder = self._device_state
        pend = holder.__dict__.get("pending_writes")
        if pend is None:
            pend = holder.pending_writes = []
        return pend

    def settle_writes(self):
        """Wait for every write left in flight on this device."""
        settle(self._writes())

    def write_token(self):
        """A token for the writes left in flight so far on this device (the newest one), for
        settle_until: None when nothing is in flight."""
        pend = self._writes()
        return pend[-1] if pend else None

    def settle_until(self, token):
        """Wait for the writes in flight up to and including token (write_token()), not
        later ones. Each earlier write is waited on too (runs may complete out of order). A
        token already settled is a no-op."""
        pend = self._writes()
        if token is None or all(w is not token for w in pend):
            return
        while pend:
            w = pend.pop(0)
            w.settle()
            if w is token:
                break

    # ---- device zeroing -----------------------------------------------------------------
    def zero_columns(self, dest, a, b):
        """Zero dest[:, a:b] of a device-shared 2-D array on the device. Collected, and run by
        zero_columns_done() as fills behind a barrier, so they land after the correlation
        writes they may overlap. A host memset of a middle stage's complement is ~60 MB a
        call; the device clears it in ~0.3 ms."""
        sb = shared_view(dest, self, align=4)
        if sb is None or dest.ndim != 2 or b <= a or not dest.flags.c_contiguous:
            raise ValueError("zero_columns needs a device-shared 2-D array and a nonempty range")
        offset, nbytes = a * dest.itemsize, (b - a) * dest.itemsize
        if (sb.offset + offset) % 4 or nbytes % 4:
            raise ValueError("zero_columns ranges must be 4-byte aligned")
        self.__dict__.setdefault("_zero_ranges", []).append(
            (sb, dest.ctypes.data, offset, nbytes, dest.shape[0], dest.strides[0]))

    def zero_columns_done(self, wait=True):
        """Run the collected zero_columns ranges, and wait for them, for this context's other
        work and for every write left in flight on the device -- or, wait=False, leave them
        in flight as a pending write (device consumers are ordered after it)."""
        ranges, self._zero_ranges = self.__dict__.get("_zero_ranges") or [], []
        if ranges:
            # A middle stage zeroes the same ranges every segment: the recording is kept,
            # keyed on the bytes it fills (its views hold their allocations, so the
            # addresses stay theirs while it does).
            key = ("zero",) + tuple(r[1:] for r in ranges)
            table = self._exec_table()
            rec = table.get(key)
            if rec is None:
                self._exec_room(0, incoming=[r[0] for r in ranges])
                rec = Record()
                lst = self._x_list("zero")
                lst.barrier()
                for i, (sb, _, offset, nbytes, rows, pitch) in enumerate(ranges):
                    rec.buffers["dest%d" % i] = sb
                    lst.fill(sb, 0, offset=offset, nbytes=nbytes, rows=rows, pitch=pitch)
                lst.barrier()
                rec.native = lst.end()
                table[key] = rec
            self._cache_touch(key)
            self._exec_run(rec.native, wait, None, None, rec)
        if wait:
            self.settle_writes()
            self._x_idle()

    # ---- forward transform --------------------------------------------------------------
    def forward(self, n, series, starts, spectra, *, defer=False, slot=None, fused=False,
                rows=None, real=None, handle_out=None):
        """Gather a block of n samples of `series` at each start (zero past its end) and
        forward-transform it, normalised by 1/n, into a row of `spectra`.

        rows=(r0, count): only rows r0..r0+count of starts and spectra, so several series can
        fill one spectra workspace. real=(lane, stride, length): series is complex64 storage
        holding a real series of `length` samples, sample i at float lane + stride * i (one
        lane of a packed complex row: stride 2; a real series: stride 1); starts and length
        count samples. defer: held for the next work on `slot`, which runs it first; else run
        and waited for. handle_out (a list) receives a handle forward_replay takes. `fused`
        is accepted for the callers that pass it; it does not change the work."""
        two = n > 65536
        if two and (rows is not None or real is not None):
            raise UnsupportedSize("row ranges and real series need the one-stage forward")
        r0, count = rows if rows is not None else (0, spectra.shape[0])
        nser, code = ((int(real[2]), (int(real[0]) << 2) | int(real[1])) if real is not None
                      else (int(series.size), 0))
        sv, pv = shared_view(series, self), shared_view(spectra, self)
        if sv is None or pv is None:
            raise ValueError("forward buffers must belong to this GPU context")
        # Block starts are bound where they lie, unless they lie outside device memory or
        # the device stages host-written inputs: then they are uploaded every call.
        stv = shared_view(starts, self)
        staged = self.props.managed_inputs or stv is None
        if not staged and (r0 * 4) % self.props.offset_alignment:
            raise ValueError("forward row offsets must be multiples of %d"
                             % (self.props.offset_alignment // 4))
        if self.props.managed_inputs and count:
            st = starts[r0:r0 + count]
            lo = int(min(int(st.min()), series.size))
            hi = int(min(series.size, int(st.max()) + n))
            if hi > lo:
                self._x_prefetch(sv, lo * series.itemsize, (hi - lo) * series.itemsize, slot)
        # Keyed by slot: a pipelined slot is reused only after its previous work completed,
        # so its staged starts are never rewritten under a run in flight.
        key = ("forward", n, nser, code, r0, count, slot, two, staged)
        table = self._exec_table()
        rec = table.get(key)
        if rec is None:
            self._exec_room(count * n * 8 if two else 0,
                             incoming=[v for v in (sv, stv, pv) if v is not None])
            rec = Record()
            bs = (self._exec_buffer(rec, "starts", nbytes=count * 4, upload=True) if staged
                  else _STARTS)
            soff = 0 if staged else r0 * 4
            lst = self._x_list("forward")
            if two:
                split = self._x_tierc(n)
                scratch = self._exec_buffer(rec, "scratch", nbytes=count * n * 8)
                lst.dispatch(self._x_kernel("tf1", n), count * split[0], [_SERIES, bs, scratch],
                             (int(series.size),), offsets=[0, soff, 0])
                lst.barrier()
                lst.dispatch(self._x_kernel("tf2", n), count * split[1], [scratch, _SPECTRA])
                lst.barrier()
            else:
                lst.stamp("start")
                lst.dispatch(self._x_kernel("forward", n), count, [_SERIES, bs, _SPECTRA],
                             (nser, code), offsets=[0, soff, r0 * n * 8])
                lst.barrier()
                lst.stamp("forward")
            rec.native = lst.end()
            table[key] = rec
        self._cache_touch(key)
        binds = {"series": sv, "spectra": pv}
        if staged:
            # A run of this record still deferred reads the starts about to be rewritten.
            self._exec_run_holding(rec.native)
            self._x_upload(rec.buffers["starts"], starts[r0:r0 + count], slot)
            bst, row = rec.buffers["starts"], 0
        else:
            binds["starts"] = bst = stv
            row = r0
        source = None if two else (n, sv, bst, row, count, nser, code, pv,
                                   spectra.ctypes.data + r0 * n * 8, key)
        if handle_out is not None:
            handle_out.append((key, rec, binds, source))
        if defer:
            self._defer(rec.native, binds, slot, source)
        else:
            self._exec_run(rec.native, True, binds, slot, rec)

    def forward_valid(self, h):
        """Whether a forward handle (forward(handle_out=)) still names its cached record."""
        return self._exec_table().get(h[0]) is h[1]

    def forward_replay(self, h, slot):
        """Queue a forward again from its handle; False if its record is gone."""
        if not self.forward_valid(h):
            return False
        self._cache_touch(h[0])
        self._defer(h[1].native, h[2], slot, h[3])
        return True

    # ---- flat peaks ---------------------------------------------------------------------
    def peaks(self, n, data, tmpl, binsize=None, threshold=0.0, window=None, upload_data=True,
              upload_tmpl=True, slot=None, async_submit=False, sparse=False, nbins=None):
        """The peak of every (data row, template) correlation in each bin of the search window.

        Returns (idx, val), each shaped (data rows, templates, bins): the sample index of a
        bin's largest |value| and that complex value, or -1 and 0 where it does not exceed
        `threshold` -- or, sparse=True, a _SparsePeaks of the bins that do. Bins are
        `binsize` samples from the window's start (the last may be short). async_submit:
        returns a callable giving that result, while the work runs (on `slot`)."""
        lo, hi = (0, n) if window is None else (int(window[0]), int(window[1]))
        lo, hi = max(0, min(lo, n)), max(0, min(hi, n))
        if lo >= hi:
            raise ValueError("empty window (%d, %d)" % (lo, hi))
        binsize = n if binsize is None else int(binsize)
        if binsize < 1:
            raise ValueError("binsize must be >= 1")
        nbins = -(-(hi - lo) // binsize) if nbins is None else int(nbins)
        if nbins > MAX_BINS:
            # Bins are contiguous in the window: splitting the window on a bin boundary
            # splits the bins exactly, and the pieces concatenate.
            span = MAX_BINS * binsize
            parts = []
            for a in range(lo, hi, span):
                parts.append(self.peaks(n, data, tmpl, binsize=binsize, threshold=threshold,
                                        window=(a, min(a + span, hi)), upload_data=upload_data,
                                        upload_tmpl=upload_tmpl, slot=slot))
                upload_data = upload_tmpl = False
            res = (np.concatenate([p[0] for p in parts], axis=2),
                   np.concatenate([p[1] for p in parts], axis=2))
            if sparse:
                res = sparse_from_dense(*res)
            return (lambda: res) if async_submit else res
        return self._flat(n, data, tmpl, ((lo, hi, 0, data.shape[0]),), nbins, binsize,
                          threshold, upload_data, upload_tmpl, slot, async_submit, sparse)

    def peaks_grouped(self, n, data, tmpl, groups, binsize, threshold, *, upload_tmpl=True,
                      slot=None, async_submit=False, sparse=False, nbins=None, phase=None):
        """peaks over row ranges of one spectra batch, each with its own window, in one
        submission. groups holds (lo, hi, a, b): rows a..b are searched over [lo, hi).
        Every group's result has `nbins` bins (default: the most any group needs); a
        shorter window leaves its last bins empty. phase: the rows' bin phases ([rows], or
        None): row d's bins are numbered from its window's start minus phase[d]
        (run_series' bin_phase), and every row then reads its window from a row table."""
        nd = data.shape[0]
        binsize = int(binsize)
        groups = tuple((int(lo), int(hi), int(a), int(b)) for lo, hi, a, b in groups)
        for lo, hi, a, b in groups:
            if not (0 <= lo < hi <= n) or not (0 <= a < b <= nd):
                raise ValueError("invalid group (%d, %d, %d, %d)" % (lo, hi, a, b))
        top = (lambda a, b: 0) if phase is None else (lambda a, b: int(np.max(phase[a:b])))
        need = max((hi - lo + top(a, b) + binsize - 1) // binsize for lo, hi, a, b in groups)
        nbins = need if nbins is None else int(nbins)
        if nbins < need:
            raise ValueError("nbins must cover every grouped window's bins")
        if nbins > MAX_BINS:
            raise ValueError("grouped dispatch exceeds the kernel bin limit")
        rowtab = None
        if phase is not None:
            rowtab = grouped_row_windows(groups, n, nd, binsize, nbins=nbins, phase=phase)[2]
        return self._flat(n, data, tmpl, groups, nbins, binsize, threshold, True, upload_tmpl,
                          slot, async_submit, sparse, rowtab)

    def _flat(self, n, data, tmpl, groups, nbins, binsize, threshold, upload_data, upload_tmpl,
              slot, async_submit, sparse, rowtab=None):
        if not sparse:
            return self._flat_run(n, data, tmpl, groups, nbins, binsize, threshold,
                                  upload_data, upload_tmpl, slot, async_submit, False, rowtab)
        # A sparse result is gathered on the device (compaction: the host reads the count
        # and the records) or read dense and scanned on the host. Which is cheaper depends on
        # how many bins clear the threshold and on what a byte of readback costs here (a
        # bus, or nothing on unified memory): measured per call shape.
        # A kernel slot of the device trial, played on whole batches (_settings.slot).
        way = _settings.slot(self.props.name, "sparse", "flat", *SPARSE_WAYS["flat"])
        res = self._flat_run(n, data, tmpl, groups, nbins, binsize, threshold, upload_data,
                             upload_tmpl, slot, async_submit, way == "compact", rowtab)
        if way == "dense":
            res = sparsified(res, True)
        return res

    def _flat_run(self, n, data, tmpl, groups, nbins, binsize, threshold, upload_data,
                  upload_tmpl, slot, async_submit, sparse, rowtab=None):
        """rowtab: a row table ((lo, hi, bin phase) per data row, tierb.slang ROWWIN_WORDS):
        then one dispatch over every row reads its window from it, in place of one per group."""
        nd, nt = data.shape[0], tmpl.shape[0]
        if rowtab is not None:
            groups = ((0, n, 0, nd),)
        shift = (binsize.bit_length() - 1) if binsize & (binsize - 1) == 0 else -1
        t2 = float(threshold) ** 2 if threshold > 0 else 0.0
        t2bits = int(np.float32(t2).view(np.uint32))
        # A result in flight owns its slot's buffers; a waited call shares one record across
        # slots, but still runs on its slot (after the work deferred there).
        kslot = slot if async_submit else None
        rows = tuple((a, b) for _, _, a, b in groups)
        # Each group's results start at its rows' place in (rows, templates, bins) where that
        # offset is a bound view's alignment; else every group is packed, aligned, and the
        # host gathers the rows.
        unit = max(1, self.props.offset_alignment // 4)
        natural = all((a * nt * nbins) % unit == 0 for a, _ in rows)
        if natural:
            offsets, size = [a * nt * nbins for a, _ in rows], nd * nt * nbins
        else:
            offsets, size = [], 0
            for a, b in rows:
                offsets.append(size)
                size += -(-((b - a) * nt * nbins) // unit) * unit
        covered = np.zeros(nd, bool)
        for a, b in rows:
            covered[a:b] = True
        dv, tv = shared_view(data, self), shared_view(tmpl, self)
        key = ("flat", n, nd, nt, nbins, rows, kslot, sparse, dv is not None and data.ctypes.data,
               tv is not None and tmpl.ctypes.data, rowtab is not None)
        uploads = self._input_uploads(key, data, tmpl, upload_data, upload_tmpl)
        table = self._exec_table()
        rec = table.get(key)
        if rec is None:
            estimate = (sum(a.nbytes for a, v in ((data, dv), (tmpl, tv)) if v is None)
                        + size * (28 if sparse else 12) + 16)
            self._exec_room(estimate, incoming=[v for v in (dv, tv) if v is not None])
            rec = Record()
            bd = self._exec_buffer(rec, "data", dv, data.nbytes)
            bt = self._exec_buffer(rec, "tmpl", tv, tmpl.nbytes)
            bi = self._exec_buffer(rec, "idx", nbytes=size * 4, readback=True)
            bv = self._exec_buffer(rec, "val", nbytes=size * 8, readback=True)
            btab = (self._exec_buffer(rec, "rowtab", nbytes=max(16, nd * 12), upload=True)
                    if rowtab is not None else None)
            lst = self._x_list("flat")
            if sparse:
                cnt = self._exec_buffer(rec, "count", nbytes=16, readback=True)
                out = self._exec_buffer(rec, "list", nbytes=size * 16, readback=True)
                lst.fill(cnt, 0)
            if not natural or not covered.all():
                lst.fill(bi, 0xFFFFFFFF)          # bins no dispatch writes: empty
                lst.fill(bv, 0)
            lst.barrier()
            kernel = self._x_kernel("peaks1" if nbins == 1 else "peaks", n,
                                    {"rowwin": rowtab is not None})
            for g, ((a, b), off) in enumerate(zip(rows, offsets)):
                lst.dispatch(kernel, (b - a) * nt, [bd, bt, bi, bv] + ([btab] if btab else []),
                             (Arg("w%d" % g, 7),),
                             offsets=[a * n * 8, 0, off * 4, off * 8] + ([0] if btab else []))
            lst.barrier()
            if sparse:
                # The bins that cleared the threshold, gathered on the device: the host
                # reads the count and those records, not the dense table.
                lst.dispatch(self._x_kernel("compact_peaks", n), (size + 255) // 256,
                             [bi, bv, cnt, out], (size, size))
                lst.barrier()
                lst.readback(cnt, 4)
                lst.readback(out, min(size, self._SPARSE_FIRST) * 16)
            else:
                lst.readback(bi, size * 4)
                lst.readback(bv, size * 8)
            rec.native = lst.end()
            table[key] = rec
            uploads = (True, True, *uploads[2:])
        self._cache_touch(key)
        self._claim(rec.buffers["idx"])          # an earlier result still reading these
        self._exec_upload(rec, key, uploads, data, tmpl, slot)
        if rowtab is not None:
            self._x_upload(rec.buffers["rowtab"], np.ascontiguousarray(rowtab, np.uint32), slot)
            groups = ((ROWWIN_ON, n, 0, nd),)        # every row's window from the table
        binds = {"w%d" % g: (nt, lo, hi, binsize, shift & 0xFFFFFFFF, nbins, t2bits)
                 for g, (lo, hi, _, _) in enumerate(groups)}
        wait = self._exec_submit(rec.native, binds, slot, rec) if async_submit else None
        if wait is None:
            self._exec_run(rec.native, True, binds, slot, rec)
        shape = (nd, nt, nbins)

        def result():
            if wait is not None:
                wait()
            if sparse:
                return self._flat_sparse(rec, shape, rows, offsets, natural)
            return self._flat_dense(rec, shape, rows, offsets, natural, size)
        return self._track(result, owner=rec.buffers["idx"]) if async_submit else result()

    def _flat_dense(self, rec, shape, rows, offsets, natural, size):
        nd, nt, nb = shape
        idx = np.empty(size, np.int32)
        val = np.empty(size, np.complex64)
        self._x_read(rec.buffers["idx"], idx)
        self._x_read(rec.buffers["val"], val)
        if natural:
            return idx.reshape(shape), val.reshape(shape)
        oi = np.full(shape, -1, np.int32)
        ov = np.zeros(shape, np.complex64)
        for (a, b), off in zip(rows, offsets):
            count = (b - a) * nt * nb
            oi[a:b] = idx[off:off + count].reshape(b - a, nt, nb)
            ov[a:b] = val[off:off + count].reshape(b - a, nt, nb)
        return oi, ov

    def _flat_sparse(self, rec, shape, rows, offsets, natural):
        nd, nt, nb = shape
        head = np.empty(1, np.uint32)
        self._x_read(rec.buffers["count"], head)
        c = int(head[0])
        recs = np.empty((c, 4), np.uint32)
        self._x_read(rec.buffers["list"], recs)
        # Atomics fill the list in no fixed order. Positions are unique, so they are put in
        # order through a table of positions (linear) rather than sorted (c log c compares:
        # ~2 ms at 24k records).
        pos = recs[:, 0].astype(np.int64)
        if not natural:                           # packed groups: back to row positions
            starts = np.asarray(offsets, np.int64)
            g = np.searchsorted(starts, pos, side="right") - 1
            first = np.asarray([a for a, _ in rows], np.int64) * nt * nb
            pos = pos - starts[g] + first[g]
        where = np.full(nd * nt * nb, -1, np.int32)
        where[pos] = np.arange(c, dtype=np.int32)
        order = where[where >= 0]
        flat, recs = pos[order], recs[order]
        val = recs[:, 2:4].copy().view(np.float32).view(np.complex64).reshape(-1)
        return _SparsePeaks(shape, flat, recs[:, 1].view(np.int32), val)

    # ---- follow-up items ----------------------------------------------------------------

    def peaks_items(self, n, data, tmpl, items, binsize, threshold, *, async_submit=False,
                    phase=None):
        """One submission over follow-up items (lo, hi, a, b, t): rows a:b of data against
        template row t, searched over [lo, hi) in bins of binsize. Returns per item (idx, val)
        shaped (b - a, 1, nbins), or with async_submit a callable giving that list. Data and
        templates are device allocations, bound in place at each item's rows: nothing is
        copied, and the outputs come back in one read. phase: the data rows' bin phases (or
        None; run_series' bin_phase): each item then reads its rows' windows and phases from
        its own aligned section of a row table."""
        dv, tv = shared_view(data, self), shared_view(tmpl, self)
        if dv is None or tv is None:
            raise ValueError("item spectra and templates must be shared allocations")
        binsize = int(binsize)
        shift = bin_shift(binsize) & 0xFFFFFFFF
        t2bits = int(np.float32(float(threshold) ** 2 if threshold > 0 else 0).view(np.uint32))
        align_words = max(1, self.props.offset_alignment // 4)
        offs, nbs, size = plan_items(items, binsize, align_words, MAX_BINS, phase)
        tab = tab_offs = None
        if phase is not None:
            # Each item's rows (lo, hi, phase) at an aligned section: a table bound at the
            # item's own offset, as its data and outputs are (tierb.slang ROWWIN_WORDS).
            tab_offs, at = [], 0
            for lo, hi, a, b, t in items:
                tab_offs.append(at)
                at += -(-(3 * max(b - a, 1)) // align_words) * align_words
            tab = np.zeros(max(at, 4), np.uint32)
            for (lo, hi, a, b, t), o in zip(items, tab_offs):
                rows = tab[o:o + 3 * (b - a)].reshape(-1, 3)
                rows[:, 0], rows[:, 1], rows[:, 2] = lo, hi, phase[a:b]
        # Outputs per DEVICE: follow-ups run on a single-template plan per bank, each its own
        # context, and outputs per context meant an allocation on nearly every call. One
        # result may be pending: its outputs are about to be reused.
        holder = self._device_state
        prior = holder.__dict__.pop("items_inflight", None)
        if prior is not None:
            prior()
        out = holder.__dict__.get("items_out")
        if out is None or out[0].nbytes < max(size, 1) * 4:
            cap = max(size, 1, 2 * (out[0].nbytes // 4 if out else 0))
            if out is not None:
                for b in out:
                    b.destroy()
            out = holder.items_out = (self._x_alloc(cap * 4, readback=True),
                                      self._x_alloc(cap * 8, readback=True))
        bi, bv = out
        btab = None
        if tab is not None:
            btab = self._x_alloc(tab.nbytes, upload=True)
            self._x_upload(btab, tab, None)
        lst = self._x_list("items", once=True)
        for i, ((lo, hi, a, b, t), off, nb) in enumerate(zip(items, offs, nbs)):
            if b <= a:
                continue
            if btab is None:
                lst.dispatch(self._x_kernel("peaks1" if nb == 1 else "peaks", n), b - a,
                             [dv, tv, bi, bv], (1, lo, hi, binsize, shift, nb, t2bits),
                             offsets=[a * n * 8, t * n * 8, off * 4, off * 8])
            else:
                lst.dispatch(self._x_kernel("peaks1" if nb == 1 else "peaks", n,
                                            {"rowwin": True}), b - a,
                             [dv, tv, bi, bv, btab], (1, ROWWIN_ON, hi, binsize, shift, nb, t2bits),
                             offsets=[a * n * 8, t * n * 8, off * 4, off * 8, tab_offs[i] * 4])
        lst.barrier()
        lst.readback(bi, size * 4)
        lst.readback(bv, size * 8)
        native = lst.end()
        wait = self._x_submit(native, {}, None, pre=self._take_items(), pending=True)

        def result():
            wait()
            idx = np.empty(size, np.int32)
            val = np.empty(size, np.complex64)
            self._x_read(bi, idx)
            self._x_read(bv, val)
            self._x_release(native, done=True)
            if btab is not None:
                btab.destroy()
            return split_items(items, offs, nbs, idx, val)
        if not async_submit:
            return result()
        pending = self._track(result)
        holder.items_inflight = pending
        return pending

    # ---- device follow-ups --------------------------------------------------------------
    def submit_followups(self, jobs):
        """A collector giving the FilterResults of single-template follow-up jobs [(bank,
        series, kwargs)] (_gpuhost.followup_layout), submitted without waiting. Per group:
        a forward of its rows from its series allocation, then refineItems over its entries
        -- both listed over the row count, so a group's record (per shape and place in the
        batch) is replayed whatever its rows; its tables are uploaded per run, its series,
        templates and words bound per run. Every group goes in one submission. Raises
        FollowupUnsupported when the jobs cannot all run here."""
        # One context per device owns the follow-up records: every single-template plan is
        # its own context, and records per context were rebuilt whenever a batch's first job
        # moved to another template group. The owner passes on when it is destroyed.
        holder = self._device_state
        ref = holder.__dict__.get("followup_owner")
        owner = ref() if ref is not None else None
        if owner is None:
            owner = self
            holder.followup_owner = weakref.ref(self)
        return owner._submit_followups(jobs, holder)

    def _submit_followups(self, jobs, holder):
        groups, layout = _gpuhost.followup_layout(jobs, self)
        if not groups:
            return lambda: assemble_followups(layout, lambda gw: None)
        prior = holder.__dict__.pop("followups_inflight", None)
        if prior is not None:
            prior()                       # its records' tables and outputs are rewritten below
        runs, places = [], {}
        held = set()
        self._exec_hold = held
        try:
            for gw in groups:
                n, nbins, m = gw["n"], gw["nbins"], int(gw["rows"].size)
                tstage = gw["tstage"]
                ntmpl = int(tstage.shape[0])
                sv = shared_view(gw["alloc"], self)
                if sv is None or not self._x_has_kernel("items", n) or n > 65536:
                    raise FollowupUnsupported("series outside this device's reach, "
                                              "or no refineItems build for n=%d" % n)
                min_cap = max(64, (1 << 19) // max(n, 1))
                cap = max(min_cap, 1 << max(6, (max(m, 1) - 1).bit_length()))
                min_tcap = max(16, (1 << 16) // max(n, 1))
                tcap = max(min_tcap, 1 << max(4, (max(ntmpl, 1) - 1).bit_length()))
                shape = (n, nbins, cap, tcap)
                place = places[shape] = places.get(shape, -1) + 1
                rkey = ("followups",) + shape + (place,)
                rec, offs, tab = self._followup_record(rkey, n, nbins, cap, tcap)
                held.add(rkey)
                tab[offs[0] // 4:offs[0] // 4 + m] = gw["rows"]
                tab[offs[1] // 4:offs[1] // 4 + 6 * m] = gw["entries"].ravel()
                tab[offs[3] // 4:offs[3] // 4 + 3] = (m, 1, 1)
                self._x_upload(rec.buffers["tab"], tab, None)
                self._x_upload(rec.buffers["tmpl"], tstage, None)
                bs = gw["bs"]
                binds = {"series": sv, "fwd": (gw["nser"], gw["code"]),
                         "items": (ntmpl, bs, bin_shift(bs) & 0xFFFFFFFF, nbins, 0)}
                runs.append((rec, binds, gw))
        finally:
            del self._exec_hold
        reads = set()
        for rec, binds, _ in runs:
            reads |= self._reads(rec, binds)
        *first, (rec, binds, _) = runs
        wait = self._x_submit(rec.native, binds, None,
                              pre=list(self._take(None, reads))
                              + [(r.native, b) for r, b, _ in first], pending=True)
        def read(gw):
            m, nbins = gw["rows"].size, gw["nbins"]
            r = gw["_rec"]
            return (np.array(self._x_view(r.buffers["idx"], np.int32, m * nbins)).reshape(m, nbins),
                    np.array(self._x_view(r.buffers["val"], np.complex64, m * nbins))
                    .reshape(m, nbins))

        def finish():
            wait()
            for r, _, gw in runs:
                gw["_rec"] = r
            return assemble_followups(layout, read)

        # In flight on this context like any other result: whatever frees or reuses the
        # records' buffers first (an eviction, a cleared cache, an arena lease ending)
        # collects it before it does (_drain), and the results are kept for the caller.
        pending = self._track(finish)

        def collect():
            """Wait for the submission and assemble every job's results (once)."""
            try:
                return pending()
            finally:
                if holder.__dict__.get("followups_inflight") is collect:
                    holder.followups_inflight = None
        holder.followups_inflight = collect
        return collect

    def _retire(self):
        """This context is being destroyed (a driver's destroy): the device's follow-ups
        finish, and their ownership passes to the next context that runs them. A context
        whose construction failed before it reached its device has nothing to retire."""
        holder = self.__dict__.get("_device_state")
        if holder is None:
            return
        ref = holder.__dict__.get("followup_owner")
        if ref is not None and ref() is self:
            prior = holder.__dict__.pop("followups_inflight", None)
            if prior is not None:
                prior()
            del holder.followup_owner

    def _followup_record(self, key, n, nbins, cap, tcap):
        """(record, table offsets) of a follow-up group (submit_followups): its tables --
        rows, entries, the identity list the listed forward walks, and the row count as
        indirect arguments -- share one upload buffer, and its unique template rows share
        a dedicated template upload buffer."""
        align = max(16, int(self.props.offset_alignment))
        offs, at = [], 0
        for nbytes in (4 * cap, 24 * cap, 4 * cap, 16):      # entries: six words (refineItems)
            offs.append(at)
            at = -(-(at + nbytes) // align) * align
        offs.append(at)
        table = self._exec_table()
        htabs = self.__dict__.setdefault("_followup_tabs", {})
        rec = table.get(key)
        if rec is None:
            self._exec_room((cap + tcap) * n * 8 + cap * nbins * 12 + align)
            rec = Record()
            tab = self._exec_buffer(rec, "tab", nbytes=at, upload=True)
            tmpl = self._exec_buffer(rec, "tmpl", nbytes=tcap * n * 8, upload=True)
            spec = self._exec_buffer(rec, "spec", nbytes=cap * n * 8)
            # Peak values, then indices, in one buffer: one readback.
            vbytes = -(-cap * nbins * 8 // align) * align
            out = self._exec_buffer(rec, "out", nbytes=vbytes + cap * nbins * 4, readback=True)
            bv = rec.buffers["val"] = self._exec_section(out, 0, cap * nbins * 8)
            bi = rec.buffers["idx"] = self._exec_section(out, vbytes, cap * nbins * 4)
            rows, ent, ids, args = (self._exec_section(tab, o, b) for o, b in
                                    zip(offs, (4 * cap, 24 * cap, 4 * cap, 16)))
            host_tab = np.zeros(at // 4, np.uint32)
            host_tab[offs[2] // 4:offs[2] // 4 + cap] = np.arange(cap, dtype=np.uint32)
            htabs[key] = host_tab
            lst = self._x_list("followups")
            lst.barrier()                 # after writes in flight to the series (a middle stage)
            lst.listed(self._x_kernel("fwd_listed", n), args, cap,
                       [Arg("series"), rows, spec, ids, args], (Arg("fwd", 2),))
            lst.barrier()
            lst.listed(self._x_kernel("items", n), args, cap,
                       [spec, tmpl, bi, bv, ent, args], (Arg("items", 5),))
            lst.barrier()
            lst.readback(out, vbytes + cap * nbins * 4)
            rec.native = lst.end()
            table[key] = rec
        self._cache_touch(key)
        return rec, offs, htabs[key]

    # ---- grouped hierarchical calls -----------------------------------------------------
    def hier_peaks_grouped(self, n, band, data, tmpl, ct0, raw_thr, groups, binsize,
                           threshold, upload_tmpl=True, cascade_band=None, ct1=None,
                           raw_thr1=None, slot=None, async_submit=False, sparse=False,
                           nbins=None, handle_out=None, refine_reach=None, phase=None,
                           band_offsets=None, direct=None):
        """Hierarchical peaks over row ranges of one spectra batch, each with its own window:
        one recording, every tier one dispatch over all rows, each row's window read from a
        table on the device (_gpuhost.hier_peaks_grouped). groups holds (lo, hi, a, b): rows
        a..b searched over [lo, hi). Output bins follow the first group's bin count (or
        nbins)."""
        return hier_peaks_grouped(self, n, band, data, tmpl, ct0, raw_thr, groups, binsize,
                                  threshold, upload_tmpl=upload_tmpl, cascade_band=cascade_band,
                                  ct1=ct1, raw_thr1=raw_thr1, slot=slot,
                                  async_submit=async_submit, sparse=sparse, nbins=nbins,
                                  max_bins=MAX_BINS, handle_out=handle_out, phase=phase,
                                  refine_reach=refine_reach, band_offsets=band_offsets,
                                  direct=direct)
