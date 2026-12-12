"""What a search frees goes back to the system: the library's large blocks (alloc.h) and a
search's large per-run buffers (time_domain._mapped_zeros) are mappings of their own.

From glibc's heap they would not be: glibc raises its mapping threshold to the size of any
mapped block freed (up to 32 MiB), and from then on what a released leaf bank held stays
resident as free heap, fragmented among whatever the caller allocated meanwhile. A PyCBC
job building one search per top template, each running its middles in budgeted blocks,
kept 2.3 GiB so. The tests set the threshold that way first (a 24 MiB block made and
freed), keep small arrays alive from the hooks as a caller keeps its triggers, and read
the heap with glibc's mallinfo2 (skipped elsewhere).
"""
import ctypes
import ctypes.util
import gc
import mmap
import sys

import numpy as np
import pytest

from matchedfilter import _core, _held
from matchedfilter.search import BlockInput, HierarchicalSearch, Inner, Leaf, Root
from matchedfilter.time_domain import _MAP_MIN, _mapped_zeros

N = 1 << 16
VALID = (4096, N - 4096)
BAND = (100, N // 2 - 200)
LEAF = dict(engine="hier", binsize=512, false_dismissal=1e-2)
MiB = 1 << 20


class _Mallinfo2(ctypes.Structure):
    _fields_ = [(name, ctypes.c_size_t) for name in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks",
        "fordblks", "keepcost")]


_LIBC = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL(ctypes.util.find_library("c"))
        _LIBC.mallinfo2.restype = _Mallinfo2
    except (OSError, AttributeError):
        _LIBC = None
needs_glibc = pytest.mark.skipif(_LIBC is None, reason="needs glibc's mallinfo2")


@pytest.fixture(autouse=True)
def _no_trials(monkeypatch):
    monkeypatch.setenv("MF_AUTOTUNE", "0")


def _heap():
    """(bytes in use on glibc's heap, bytes free but kept resident there), after a collection.
    The library's own mappings are in neither."""
    gc.collect()
    info = _LIBC.mallinfo2()
    return info.uordblks, info.fordblks


def _raise_glibc_threshold():
    """Make and free a 24 MiB block (a mapping), which raises glibc's mapping threshold to
    24 MiB: smaller blocks then come from its heap, as in a long-running job."""
    np.ones(24 * MiB, np.uint8)


def _tree(seed):
    """A root over four real middles (two packed pairs), each with a leaf of 40 complex
    templates of 700-1500 taps: leaf plans whose buffers are hundreds of KiB."""
    rng = np.random.default_rng(seed)
    middles = []
    for m, count in enumerate((301, 251, 351, 201)):
        taps = rng.standard_normal(count).astype(np.float32)
        counts = np.sort(rng.integers(700, 1500, 40))
        leaf_taps = np.zeros((40, counts.max()), np.complex64)
        for i, c in enumerate(counts):
            t = rng.standard_normal(c) + 1j * rng.standard_normal(c)
            leaf_taps[i, :c] = t / np.linalg.norm(t)
        leaf = Leaf(leaf_taps, counts, lags=rng.integers(0, 30, 40), node_id=("leaf", m))
        middles.append(Inner(taps / np.linalg.norm(taps), children=[leaf], node_id=m))
    f = np.arange(N // 2 + 1, dtype=np.float64)
    w = np.where(f > 100, (f + 1.0) ** -2.0, 0.0)
    spec = (rng.standard_normal(N // 2 + 1) + 1j * rng.standard_normal(N // 2 + 1))
    return Root(spec.astype(np.complex64), BAND, children=middles,
                profile={"A": (w, 1.0), "B": (w * 1.3, 1.0)}, node_id="root")


def _inputs(chunks=3):
    rng = np.random.default_rng(7)
    return {ch: BlockInput([(rng.standard_normal(N // 2 + 1) + 1j * rng.standard_normal(N // 2 + 1))
                            .astype(np.complex64) for _ in range(chunks)], [VALID] * chunks,
                           root_scale=lambda root, b: 300.0 / N, tags=list(range(chunks)))
            for ch in ("A", "B")}


@needs_glibc
def test_searches_one_after_another_leave_the_heap_flat_and_give_the_same_peaks(monkeypatch):
    """Five searches of the same tree one after another in one process (PyCBC builds one per
    top template), each under a budget that runs its middles in several blocks, with the
    hooks keeping small arrays alive as a caller keeps its triggers: every search gives the
    peaks of the first and of a search without a budget, and after each one is dropped the
    heap holds the caller's arrays and less than 4 MiB besides, used or free, more than after
    the first; the library's mappings are back where the first left them, none kept idle.
    During a run the freed plans' mappings kept for the next block (map_keep) stay within the
    budget and are used, and none is kept after a block's first chunk."""
    _raise_glibc_threshold()
    inputs = _inputs()
    kept = []                                      # the caller's triggers
    idle_in_chunks = []     # freed mappings kept, in a block's chunks after its first
    idle_seen = []          # freed mappings kept, as each unit's build starts (_batches)
    batches = HierarchicalSearch._batches

    def seen(self, *args, **kwargs):
        idle_seen.append(_core.map_stats()[3])
        return batches(self, *args, **kwargs)
    monkeypatch.setattr(HierarchicalSearch, "_batches", seen)

    def run(budget):
        found = []

        def on_peaks(ctx):
            for ch in ctx.channels:
                p = ctx.peaks[ch]
                found.extend(zip([ctx.leaf.node_id[1]] * len(p.snr), [ctx.chunk] * len(p.snr),
                                 [ch] * len(p.snr), p.template_indices.tolist(),
                                 p.sample_indices.tolist(), p.snr.tolist()))
                kept.append(np.array(p.snr, dtype=np.complex128).repeat(64))
            if budget is not None:
                idle_in_chunks.append(_core.map_stats()[3])
        search = HierarchicalSearch([_tree(3)], threshold=3.0, context=64, leaf_options=LEAF,
                                    memory_budget=budget)
        search.run(inputs, on_peaks=on_peaks)
        assert budget is None or len(search._blocks[id(search.roots[0])]) > 1
        return sorted(found)

    want = run(None)
    assert len(want) > 100
    heaps, mapped = [], []
    budget = 4 * MiB
    for _ in range(5):
        assert run(budget) == want
        used, free = _heap()
        kept_bytes = sum(a.nbytes for a in kept)
        heaps.append((used + free - kept_bytes, free))
        mapped.append(_core.map_stats()[1])
    first = heaps[0][0]
    growth = [round((h - first) / MiB, 2) for h, _ in heaps]
    assert max(growth) < 4, ("heap (used and free, less the caller's arrays) over the first "
                             "search's, MiB", growth, [round(f / MiB, 1) for _, f in heaps])
    assert mapped[1:] == mapped[:-1], mapped
    assert _core.map_stats()[2:] == (0, 0)
    assert 0 < max(idle_seen) <= budget, max(idle_seen)
    assert idle_in_chunks and max(idle_in_chunks) == 0, max(idle_in_chunks)


@needs_glibc
def test_a_released_plan_gives_its_pages_back():
    """A hier plan's large blocks, after glibc raised its mapping threshold, leave no free
    heap behind when the plan goes, though a small block made after it is still alive: the
    heap keeps only what its small blocks held."""
    _raise_glibc_threshold()
    before_mapped = _core.map_stats()[1]
    plan = _core.HMF(8192, 16, 64, [256, 1024], 16, 8192)
    pin = np.ones(4096)                     # a caller's block above the plan's on the heap
    held = plan.nbytes
    mapped = _core.map_stats()[1] - before_mapped
    assert mapped > 0.7 * held, ("the plan's blocks are not mapped", mapped, held)
    _, free_before = _heap()
    del plan
    _, free_after = _heap()
    assert _core.map_stats()[1] == before_mapped
    assert free_after - free_before < held - mapped + (64 << 10), (
        free_after - free_before, held, mapped)
    del pin


def test_a_plans_nbytes_counts_its_mappings_exactly():
    """The bytes a plan's nbytes counts include its mapped blocks at their mapped size: the
    mappings it adds are its nbytes but for its small blocks (here under a fifth of it), and
    go when it does."""
    before = _core.map_stats()
    plan = _core.HMF(8192, 16, 64, [256, 1024], 16, 8192)
    count, mapped = (a - b for a, b in zip(_core.map_stats()[:2], before[:2]))
    assert count > 0 and mapped % mmap.PAGESIZE == 0
    assert 0 < plan.nbytes - mapped < 0.3 * plan.nbytes, (plan.nbytes, mapped)
    del plan
    assert _core.map_stats() == before


def test_freed_mappings_kept_are_reused_counted_bounded_and_given_back():
    """With map_keep(limit), a freed plan's mappings stay idle (counted in map_stats) up to
    the limit, and an identical plan made next takes them all, its nbytes unchanged; a lower
    limit unmaps idle ones down to it, and 0 unmaps them all."""
    prev = _core.map_keep(0)
    try:
        base = _core.map_stats()
        plan = _core.HMF(8192, 16, 64, [256, 1024], 16, 8192)
        held, mapped = plan.nbytes, _core.map_stats()[1] - base[1]
        assert _core.map_keep(64 * MiB) == 0
        del plan
        assert _core.map_stats()[:2] == base[:2]
        assert _core.map_stats()[3] == mapped
        plan = _core.HMF(8192, 16, 64, [256, 1024], 16, 8192)
        # Small heap blocks use aligned_alloc(64) whose glibc malloc_usable_size can
        # absorb a 16-48 B unsplit remainder depending on chunk alignment; exact reuse
        # of the kept mappings is checked below.
        assert abs(plan.nbytes - held) < mmap.PAGESIZE, (plan.nbytes, held)
        assert _core.map_stats()[1] - base[1] == mapped and _core.map_stats()[2:] == (0, 0)
        del plan
        assert _core.map_keep(mapped // 2) == 64 * MiB
        assert 0 < _core.map_stats()[3] <= mapped // 2
        assert _core.map_keep(0) == mapped // 2
        assert _core.map_stats() == base
    finally:
        _core.map_keep(prev)


def test_a_mapped_buffer_is_zero_and_counted_at_its_mapping():
    """_mapped_zeros: zeros, writable, page aligned, its own mapping from _MAP_MIN bytes on
    (a _core.Block), which _held.Tally counts once at the mapping's size (also through a
    view); one made from a kept mapping a plan freed reads as zero too."""
    a = _mapped_zeros((3, _MAP_MIN // 8), np.complex64)
    assert a.shape == (3, _MAP_MIN // 8) and a.dtype == np.complex64
    assert not a.any() and a.flags.writeable and a.ctypes.data % mmap.PAGESIZE == 0
    a[1, 5] = 2.0
    assert a[1, 5] == 2.0
    tally = _held.Tally()
    tally.array(a)
    tally.array(a[1].real)
    assert tally.total == -(-a.nbytes // mmap.PAGESIZE) * mmap.PAGESIZE == a.base.base.nbytes
    small = _mapped_zeros((10,), np.float32)
    assert not small.any() and small.ctypes.data % 64 == 0
    prev = _core.map_keep(64 * MiB)
    try:
        a[:] = 3.0
        size = a.shape
        del a, tally
        assert _core.map_stats()[3] > 0
        b = _mapped_zeros(size, np.complex64)
        assert _core.map_stats()[3] == 0 and not b.any()
    finally:
        _core.map_keep(prev)


@needs_glibc
def test_a_dropped_mapped_buffer_leaves_no_free_heap():
    """A buffer from _mapped_zeros written and dropped after glibc raised its threshold leaves
    no free heap behind, with a small block made after it still alive."""
    _raise_glibc_threshold()
    _, free_before = _heap()
    a = _mapped_zeros((8 * MiB // 4,), np.float32)
    pin = np.ones(4096)
    a[:] = 1.0
    del a
    _, free_after = _heap()
    assert free_after - free_before < MiB, (free_after - free_before) / MiB
    del pin


def test_reused_block_zeroes_full_mapping_including_tail():
    """A _core.Block of non-64-multiple size reusing a dirty mapping zeroes the entire
    allocated mapping (including any alignment/page tail up to nbytes)."""
    prev = _core.map_keep(16 * MiB)
    try:
        dirty = _core.Block(200_000)
        np.frombuffer(dirty, dtype=np.uint8)[:] = 0xAB
        del dirty
        assert _core.map_stats()[3] > 0
        reused = _core.Block(131_100)
        buf = np.frombuffer(reused, dtype=np.uint8)
        assert not buf.any(), "reused block kept non-zero bytes from prior mapping"
        del reused
    finally:
        _core.map_keep(prev)


def test_small_idle_fragments_beyond_64_are_evicted_before_growing():
    """When more than 64 small idle mappings are pooled, a request larger than any single
    fragment evicts all of them in batches rather than capping eviction at 64."""
    prev = _core.map_keep(32 * MiB)
    try:
        blocks = [_core.Block(_MAP_MIN) for _ in range(80)]
        for b in blocks:
            np.frombuffer(b, dtype=np.uint8)[0] = 1
        del blocks, b
        assert _core.map_stats()[2] >= 80
        big = _core.Block(16 * MiB)
        assert _core.map_stats()[2:] == (0, 0)
        del big
    finally:
        _core.map_keep(prev)


@needs_glibc
def test_block_input_psds_leaves_no_free_heap():
    """Temporary overwhitening buffers inside BlockInput(..., psds=...) use mapped blocks
    for large spectra, leaving no free glibc heap even after glibc raises its threshold."""
    from matchedfilter import _gatedraws
    _raise_glibc_threshold()
    # the gate model's draw caches are process-wide: start them empty, so that what earlier
    # tests drew is not evicted (freeing heap) within this run
    _gatedraws.release_draws()
    rng = np.random.default_rng(77)
    n_big = 1 << 19
    nbins = n_big // 2 + 1
    k0, k1 = 32, nbins - 64
    spec = (rng.standard_normal(nbins) + 1j * rng.standard_normal(nbins)).astype(np.complex64)
    psd = rng.uniform(0.5, 2.0, size=nbins).astype(np.float32)
    f = np.arange(nbins, dtype=np.float64)
    prof = (np.where(f > 20, (f + 1.0) ** -2.0, 0.0), 1.0)
    root_tmpl = (rng.standard_normal(nbins) + 1j * rng.standard_normal(nbins)).astype(np.complex64)
    lt = (rng.standard_normal((1, 61)) + 1j * rng.standard_normal((1, 61))).astype(np.complex64)
    lt /= np.linalg.norm(lt)
    leaf = Leaf(lt, (61,), node_id="leaf")
    root = Root(root_tmpl, (k0, k1), children=[leaf], profile=prof, node_id="root")
    inputs = {"A": BlockInput([spec], [(4096, n_big - 4096)],
                              lambda _r, _k: 1.0 / n_big, psds=[psd])}
    _, free_before = _heap()
    search = HierarchicalSearch([root], threshold=4.0, context=64, leaf_options=LEAF)
    search.run(inputs)
    pin = np.ones(4096)
    del search
    _, free_after = _heap()
    assert free_after - free_before < 2 * MiB, (free_after - free_before) / MiB
    del pin


@needs_glibc
def test_released_kept_series_of_short_blocks_leaves_no_free_heap():
    """Kept block spectra of short FFT sizes (16 KiB per block, below _MAP_MIN) pack into
    mapped slabs so release_series returns them cleanly rather than trapping free heap."""
    from matchedfilter.time_domain import TimeDomainFilterBank

    _raise_glibc_threshold()
    rng = np.random.default_rng(78)
    taps = rng.standard_normal((12, 31)).astype(np.complex64)
    counts = np.full(12, 31, dtype=np.int64)
    bank = TimeDomainFilterBank(taps, counts, engine="corr")
    series = rng.standard_normal(1 << 21).astype(np.float32)
    _, free_before = _heap()
    bank.keep_series(series)
    bank.correlate_series(series, templates=[0])
    assert bank.kept_series_bytes > 8 * MiB
    pin = np.ones(4096)
    bank.release_series()
    _, free_after = _heap()
    assert free_after - free_before < 2 * MiB, (free_after - free_before) / MiB
    del pin, bank


def test_release_series_can_drop_single_kept_series():
    """TimeDomainFilterBank.release_series(series=s0) frees only s0's kept block spectra while
    leaving s1's spectra intact."""
    from matchedfilter.time_domain import TimeDomainFilterBank

    rng = np.random.default_rng(79)
    taps = rng.standard_normal((8, 31)).astype(np.complex64)
    counts = np.full(8, 31, dtype=np.int64)
    bank = TimeDomainFilterBank(taps, counts, engine="corr")
    s0 = rng.standard_normal(1 << 20).astype(np.float32)
    s1 = rng.standard_normal(1 << 20).astype(np.float32)
    bank.keep_series(s0)
    bank.keep_series(s1)
    bank.correlate_series(s0, templates=[0])
    half = bank.kept_series_bytes
    assert half > 0
    bank.correlate_series(s1, templates=[0])
    assert bank.kept_series_bytes == 2 * half
    bank.release_series(series=s0)
    assert bank.kept_series_bytes == half
    bank.release_series()
    assert bank.kept_series_bytes == 0


def test_ap_mf_destroy_frees_corr_fwd_cache_and_trim_caches():
    """Destroying MF and calling trim_caches() release cached C/HMF/scratch buffers cleanly."""
    import matchedfilter as mf

    has_maps = sys.platform != "win32"
    prev_keep = _core.map_keep(0)
    try:
        _core.trim_caches()
        base_cnt, base_bytes = _core.map_stats()[:2]
        n, nt, nblocks = 1024, 4, 64  # 64 * 1024 * 4 = 256 KiB -> mapped corr_fwd_tab buffers on every ISA
        rng = np.random.default_rng(4201)
        plan = _core.MF(n, 1, nt)
        tmpl = (rng.standard_normal((nt, n)) + 1j * rng.standard_normal((nt, n))).astype(np.complex64)
        for i in range(nt):
            plan.set_template(i, tmpl[i])
        series = (rng.standard_normal(nblocks * n + n) + 1j * rng.standard_normal(nblocks * n + n)).astype(np.complex64)
        starts = np.arange(0, nblocks * n, n, dtype=np.uint64)
        out = np.zeros((2, series.size), dtype=np.complex64)
        # Subset nt_call=2 < nt=4 triggers corr_fwd_tab population across all ISAs.
        plan.correlate_series_continuous(series, starts, 0, n, 0, 2, out)
        if has_maps:
            assert _core.map_stats()[1] >= base_bytes + 512 * 1024

        # Trimming while plan is still live must free idle corr_fwd_tab buffers safely.
        _core.trim_caches()
        if has_maps:
            assert _core.map_stats()[1] < base_bytes + 512 * 1024

        # Re-running correlation on the live plan after trim_caches produces identical output.
        out_re = np.zeros_like(out)
        plan.correlate_series_continuous(series, starts, 0, n, 0, 2, out_re)
        np.testing.assert_array_equal(out, out_re)
        if has_maps:
            assert _core.map_stats()[1] >= base_bytes + 512 * 1024

        del plan
        gc.collect()
        # ap_mf_destroy invalidates and frees corr_fwd_tab entries immediately.
        assert _core.map_stats()[:2] == (base_cnt, base_bytes)

        # Exercise taps_to_spectra + HMF (including thread workspace trim/re-run) + TimeDomainFilterBank followup.
        taps = rng.standard_normal((3, 64)).astype(np.float32)
        cnts = np.full(3, 64, dtype=np.int64)
        spec_out = np.empty((3, 256), dtype=np.complex64)
        _core.taps_to_spectra(taps, cnts, 256, 64, spec_out)

        hmf_plan = _core.HMF(1024, 8, 4, [128], 1, 1024)
        hmf_tmpl = (rng.standard_normal((4, 1024)) + 1j * rng.standard_normal((4, 1024))).astype(np.complex64)
        hmf_plan.set_template_batch(0, hmf_tmpl, False)
        hmf_plan.set_q15(True)
        hmf_plan.set_thresholds([0.5])
        hmf_ser = (rng.standard_normal(1024 * 16) + 1j * rng.standard_normal(1024 * 16)).astype(np.complex64) * 0.05
        hmf_starts = np.arange(0, 1024 * 8, 512, dtype=np.uintp)[:8]
        hmf_w0 = np.full(8, 256, dtype=np.uintp)
        hmf_w1 = np.full(8, 768, dtype=np.uintp)
        hmf_nb = hmf_plan.nbins(128, 256, 768)
        idx1 = np.zeros(8 * 4 * hmf_nb, dtype=np.int64)
        val1 = np.zeros(8 * 4 * hmf_nb, dtype=np.complex64)
        mag1 = np.zeros(8 * 4 * hmf_nb, dtype=np.float32)
        cnt1 = np.zeros(8 * 4, dtype=np.int32)
        idx2 = np.zeros_like(idx1)
        val2 = np.zeros_like(val1)
        mag2 = np.zeros_like(mag1)
        cnt2 = np.zeros_like(cnt1)
        hmf_plan.run_series(hmf_ser, hmf_starts, hmf_w0, hmf_w1, 0, 4, 128, 1.0, idx1, val1, mag1, cnt1)
        _core.trim_caches()
        hmf_plan.run_series(hmf_ser, hmf_starts, hmf_w0, hmf_w1, 0, 4, 128, 1.0, idx2, val2, mag2, cnt2)
        np.testing.assert_array_equal(idx1, idx2)
        np.testing.assert_array_equal(val1, val2)
        np.testing.assert_array_equal(mag1, mag2)
        np.testing.assert_array_equal(cnt1, cnt2)
        del hmf_plan

        bank = mf.TimeDomainFilterBank(
            taps, cnts, engine="hier", threshold=100.0, binsize=64,
            data_sample_rate=256.0, tap_sample_rate=256.0, fft_lengths=(256,),
            device="cpu",
        )
        td_ser = rng.standard_normal(4096).astype(np.float32)
        res1 = bank.filter_series(td_ser, windows=[(256, 3072)], binsize=64, threshold=100.0, template_index=0)
        bank_maps = _core.map_stats()[:2]
        _core.trim_heap()
        _core.trim_caches()
        assert _core.map_stats()[:2] <= bank_maps

        # Subsequent calls after trimming caches must work identically.
        spec_out2 = np.empty((3, 256), dtype=np.complex64)
        _core.taps_to_spectra(taps, cnts, 256, 64, spec_out2)
        np.testing.assert_array_equal(spec_out, spec_out2)
        res2 = bank.filter_series(td_ser, windows=[(256, 3072)], binsize=64, threshold=100.0, template_index=0)
        assert len(res1) == len(res2)
        for arr1, arr2 in zip(res1, res2):
            np.testing.assert_array_equal(arr1, arr2)

        del bank
        gc.collect()
        _core.trim_caches()
        assert _core.map_stats()[:2] == (base_cnt, base_bytes)
    finally:
        _core.map_keep(prev_keep)


def test_tier0_scratch_trimmed_to_baseline():
    """trim_caches frees thread-local Tier-0 workspaces while preserving repeated-call exactness."""
    from matchedfilter import _screeners

    _core.trim_caches()
    base = _core.map_stats()[:2]
    rng = np.random.default_rng(2026)
    n, k0, band, nt = 4096, 16, 512, 64
    power = np.ones(n, dtype=np.float64)
    spectra = (rng.standard_normal((nt, n)) + 1j * rng.standard_normal((nt, n))).astype(np.complex128)
    for t in range(1, nt):
        if t % 4 != 0:
            spectra[t] = spectra[t - 1] + 0.03 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))

    cands1 = _screeners.cluster_tier0_candidates(spectra, power, n, band, k0=k0, max_arity=16)
    _core.trim_caches()
    assert _core.map_stats()[:2] == base

    cands2 = _screeners.cluster_tier0_candidates(spectra, power, n, band, k0=k0, max_arity=16)
    _core.trim_caches()
    assert _core.map_stats()[:2] == base
    for a, b in zip(cands1, cands2):
        assert (a is None) == (b is None)
        if a is not None:
            np.testing.assert_array_equal(a.specs, b.specs)
            np.testing.assert_array_equal(a.offsets, b.offsets)
