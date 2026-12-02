"""Input residency and in-flight results (Pending) shared by the Vulkan, CUDA and Metal
dispatch caches."""
from ._shared import allocation_serial


class Pending:
    """An in-flight dispatch's result, materialized once on first call.

    Returned for async_submit: the caller encodes the next batch while this
    one runs. The context keeps every unfinished one, so evicting or clearing
    cached buffers can finish them first -- a result is read from those
    buffers, and reading one after its release reads freed memory.
    """
    __slots__ = ("ctx", "fn", "result", "done", "stats", "owner", "live", "error")

    #: Per-dispatch statistics a finish leaves on the context (last_refinements, ...). A
    #: result can be materialised early -- _drain from timings(), a cache eviction, a slot
    #: reuse -- and in any order, while callers read these attributes when THEY collect
    #: it: each result restores its own values whenever it is returned. Read stale, a
    #: deferred hierarchical call counted 0 refinements and marked itself empty.
    STATS = ("last_refinements", "last_tier1_survivors", "last_direct_refinements",
             "last_fft_refinements", "last_tier0_checked")

    def __init__(self, ctx, fn, owner=None, live=None):
        self.ctx, self.fn, self.result, self.done = ctx, fn, None, False
        self.stats = None
        self.owner = owner
        self.live = live
        self.error = None

    def _forget(self):
        """No longer in flight: off the context's lists."""
        self.done = True
        self.ctx._inflight.pop(id(self), None)
        if self.owner is not None and self.ctx.__dict__.get("_owned", {}).get(self.owner) is self:
            del self.ctx._owned[self.owner]

    def __call__(self):
        if not self.done:
            self._forget()
            fn, self.fn, self.live = self.fn, None, None
            try:
                self.result = fn()
            except BaseException as error:
                # Whoever collected it (its caller, or a later call draining the context)
                # gets the error now; its caller must not be answered None afterwards.
                self.error = error
                raise
            self.stats = {k: getattr(self.ctx, k) for k in self.STATS if hasattr(self.ctx, k)}
        elif self.error is not None:
            raise RuntimeError("this result is lost: its run failed when it was collected (%r)"
                               % (self.error,)) from self.error
        else:
            for k, v in (self.stats or {}).items():
                setattr(self.ctx, k, v)
        return self.result

    def take(self):
        """What an assembly in the extension reads (_results._CallParts.take): (True, the
        run's readback tuple) when the result has a readback (live: a function that waits
        for the run and returns it) and nothing collected it before; else (False, the
        result, collected now if it was not). Taking a readback leaves no result here: the
        buffers it names are read by the caller before anything reuses them."""
        if self.done or self.live is None:
            return False, self()
        self._forget()
        live, self.fn, self.live = self.live, None, None
        try:
            return True, live()
        except BaseException as error:
            self.error = error               # asked for again, it raises (__call__)
            raise


class InputUploads:
    def _track(self, fn, owner=None, live=None):
        """Register an in-flight readback; see Pending. owner: the output buffers the readback
        reads, so a later call that reuses them collects this result first (_claim). live: a
        function that waits for the run and returns its readback tuple (Pending.take)."""
        inflight = self.__dict__.setdefault("_inflight", {})
        pending = Pending(self, fn, None if owner is None else id(owner), live)
        inflight[id(pending)] = pending
        if owner is not None:
            self.__dict__.setdefault("_owned", {})[id(owner)] = pending
        return pending

    def _claim(self, owner):
        """Collect the in-flight result reading `owner` (output buffers) before a call reuses
        them: writes its inputs, or submits over its outputs. Without this an async result
        read after a same-shaped call returned that call's peaks."""
        pending = self.__dict__.get("_owned", {}).get(id(owner))
        if pending is not None:
            pending()

    def _drain(self):
        """Finish every in-flight dispatch, keeping its result for its caller. One that fails
        does not stop the others (their buffers may be freed next): the first error is raised
        once every dispatch has been collected, and the failed result raises again for its
        own caller (Pending)."""
        first = None
        for pending in list(self.__dict__.get("_inflight", {}).values()):
            try:
                pending()
            except Exception as error:
                first = first or error
        if first is not None:
            raise first

    def _input_uploads(self, key, data, tmpl, upload_data, upload_tmpl):
        """Invalidate all resident copies when an input changes.

        Each cached storage shape owns its buffers. Clearing a caller's dirty flag
        after one dispatch cannot make the other copies current. Source slices
        also matter: equal shapes need not refer to the same data.

        The backend records the returned signature only after a successful
        write. This bookkeeping never scans or hashes the spectrum contents.
        """
        needed, signatures = [], []
        for name, array, dirty in (("data", data, upload_data),
                                   ("tmpl", tmpl, upload_tmpl)):
            resident = self._uploaded[name]
            if dirty:
                resident.clear()
            # the allocation's serial too: a freed one's address is reused (BufferPool)
            signature = (array.ctypes.data, array.shape, array.strides,
                         allocation_serial(array))
            needed.append(resident.get(key) != signature)
            signatures.append(signature)
        return (*needed, *signatures)

    def _write_uploads(self, key, uploads, b_data, data, b_tmpl, tmpl):
        """Write the inputs _input_uploads found stale into their device buffers, and record
        their signatures under key (only after the write succeeded)."""
        from ._shared import write_input
        if uploads[0]:
            write_input(b_data, data)
            self._uploaded["data"][key] = uploads[2]
        if uploads[1]:
            write_input(b_tmpl, tmpl)
            self._uploaded["tmpl"][key] = uploads[3]

    cache_limit_bytes = 512 * 1024 * 1024
    # Recordings are kept per pipelining slot (8 by default) and per chain, and a joint trial
    # runs several chains: at 32 entries a trialling plan evicted and re-recorded every call
    # (63 buffer allocations per call at n=4096). Memory is bounded by the byte limit.
    cache_limit_entries = 256

    def _evict_all(self):
        """Evict every executor record at once."""
        self._exec_clear()

    @staticmethod
    def _allocation(buf):
        owner = getattr(buf, 'owner', None)
        return owner.buffer if owner is not None else buf

    def _cached_buffers(self):
        """Every buffer a record binds: its own, and callers' shared allocations (which
        _cache_bytes counts only once their caller has let go)."""
        for rec in self.__dict__.get('_exec_records', {}).values():
            yield from rec.buffers.values()

    def _cache_bytes(self, incoming=()):
        """Bytes eviction could free: buffers the cache owns, and borrowed shared
        allocations only once their caller has let go (see _shared._caller_holds). A
        search's middle-stage output, read in place by every fine bank's forward, is
        ~0.5 GB its caller keeps; counted, it filled the budget by itself, and every call
        evicted and re-recorded (100 recordings and 1500 buffer allocations per 8
        segments)."""
        from ._shared import _caller_holds
        allocations = {}
        for buf in (*self._cached_buffers(), *incoming):
            owner = getattr(buf, 'owner', None)
            if owner is not None and _caller_holds(owner):
                continue
            allocation = self._allocation(buf)
            allocations[id(allocation)] = getattr(allocation, 'nbytes', 0)
        return sum(allocations.values())

    def _cache_touch(self, key):
        order = getattr(self, '_cache_order', None)
        if order is None:
            order = self._cache_order = {}
        order.pop(key, None)
        order[key] = None

    def _cache_room(self, estimate, *, incoming=()):
        """Evict least-recently used records until estimate more bytes fit the budget,
        counting shared allocations once. A single oversized operation is still permitted;
        the budget bounds retained work. Incoming shared buffers stay counted even if their
        last old record is evicted while making room."""
        order = getattr(self, '_cache_order', {})
        hold = self.__dict__.get('_exec_hold', ())     # records a running call still binds
        while order:
            if (len(order) < self.cache_limit_entries
                    and self._cache_bytes(incoming) + estimate <= self.cache_limit_bytes):
                break
            key = next((k for k in order if k not in hold), None)
            if key is None:
                break
            order.pop(key)
            self._exec_evict(key)
