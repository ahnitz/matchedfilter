"""HierarchicalSearch against the same filters composed by hand.

The root is checked against numpy's inverse real transform; inner series against one
correlation bank per filter over the whole series; leaf peaks against a separately built
leaf bank on those series. So these tests check what the search adds -- spans, windows,
packed pairs, buffer reuse across chunks, the threshold envelope, the hooks -- and not
the filters themselves, which have their own tests."""
import numpy as np
import pytest

from matchedfilter import _core, _gpuroot
from matchedfilter import time_domain as td
from matchedfilter.device import parse
from matchedfilter.search import BlockInput, HierarchicalSearch, Inner, Leaf, Root
from matchedfilter.time_domain import TimeDomainFilterBank

N = 1 << 15                      # block length
VALID = (4096, N - 4096)
BAND = (60, N // 2 - 200)
LEAF = dict(engine="flat", binsize=512)
# Block sizes from 2048, for tests that pin both devices to one layout (a leaf left to
# choose may take 1024: _small_blocks_fit, _gpu_small_blocks).
GPU_NS = (2048, 4096, 8192, 16384, 32768, 65536)


def _spec(rng, n=N):
    h = n // 2 + 1
    return (rng.standard_normal(h) + 1j * rng.standard_normal(h)).astype(np.complex64)


def _root_ref(D, T, k0, k1, scale, n=N):
    P = np.zeros(n // 2 + 1, np.complex128)
    P[k0:k1] = np.conj(T[k0:k1].astype(np.complex128)) * D[k0:k1]
    P[0], P[-1] = P[0].real, P[-1].real
    return scale * n * np.fft.irfft(P, n)


@pytest.mark.parametrize("n", [128, 1024, 1 << 16])
def test_root_matches_inverse_real_transform_on_every_target(n):
    rng = np.random.default_rng(1)
    h = n // 2
    try:
        for tgt in _core.targets():
            _core.set_target(tgt)
            for k0, k1 in ((0, h + 1), (3, h - 5), (h // 4 + 1, h // 4 + 37), (h // 3, h + 1)):
                D, T = _spec(rng, n), _spec(rng, n)
                out = np.empty(n, np.float32)
                _core.Root(n).real(D, T, k0, k1, 0.37, out)
                ref = _root_ref(D, T, k0, k1, 0.37, n)
                np.testing.assert_allclose(out, ref, rtol=0, atol=2e-6 * np.abs(ref).max(),
                                           err_msg="%s n=%d band %d:%d" % (tgt, n, k0, k1))
    finally:
        _core.set_target(None)


def test_root_rejects_short_spectra_and_bands_past_nyquist():
    r = _core.Root(256)
    out = np.empty(256, np.float32)
    with pytest.raises(ValueError):
        r.real(np.zeros(100, np.complex64), np.zeros(129, np.complex64), 0, 10, 1.0, out)
    with pytest.raises(ValueError):
        r.real(np.zeros(129, np.complex64), np.zeros(129, np.complex64), 0, 130, 1.0, out)


def _real_taps(rng, c):
    t = rng.standard_normal(c).astype(np.float32)
    return t / np.linalg.norm(t)


def _complex_taps(rng, counts):
    taps = np.zeros((len(counts), max(counts)), np.complex64)
    for i, c in enumerate(counts):
        t = rng.standard_normal(c) + 1j * rng.standard_normal(c)
        taps[i, :c] = t / np.linalg.norm(t)
    return taps


def _tree(rng, inner_counts=(301, 451, 451, 601, 251), leaf_counts=(101, 151, 201)):
    groups = []
    for i, c in enumerate(inner_counts):
        lf = Leaf(_complex_taps(rng, leaf_counts), leaf_counts,
                  lags=rng.integers(0, 40, len(leaf_counts)), node_id=("leaf", i))
        groups.append(Inner(_real_taps(rng, c), children=[lf], node_id=("inner", i)))
    return Root(_spec(rng), BAND, children=groups, node_id="root")


def _inputs(rng, nblocks=2, channels=("A", "B")):
    return {ch: BlockInput([_spec(rng) for _ in range(nblocks)], [VALID] * nblocks,
                           root_scale=lambda root, b, s=1.0 + 0.25 * j: s / N,
                           tags=["%s%d" % (ch, b) for b in range(nblocks)])
            for j, ch in enumerate(channels)}


def _reference(root, inputs, ch, k):
    """Every node's series for block k of channel ch, each filter over the whole series."""
    inp = inputs[ch]
    out = {id(root): _root_ref(inp.spectra[k], root.spectrum, *root.band,
                               inp.root_scale(root, k)).astype(np.float32)}

    def down(node):
        for c in node.children:
            if isinstance(c, Inner):
                bank = TimeDomainFilterBank(c.taps[None, :], tap_counts=[c.count], engine="corr")
                z = bank.correlate_series(out[id(node)])[0]
                out[id(c)] = z.real.astype(np.float32) if not np.iscomplexobj(c.taps) else z
                down(c)
    down(root)
    return out


def _collect(search, inputs, windows=None, on_series=None):
    got = []

    def on_peaks(ctx):
        for ch in ctx.channels:
            got.append((ctx.leaf.node_id, ctx.chunk, ch, ctx.peaks[ch], ctx.series(ch).copy()))
    search.run(inputs, windows=windows, on_series=on_series, on_peaks=on_peaks)
    return got


def _assert_same_peaks(a, b, rtol=1e-4):
    ka = sorted(zip(a.template_indices.tolist(), a.sample_indices.tolist()))
    kb = sorted(zip(b.template_indices.tolist(), b.sample_indices.tolist()))
    assert ka == kb
    oa = np.lexsort((a.sample_indices, a.template_indices))
    ob = np.lexsort((b.sample_indices, b.template_indices))
    np.testing.assert_allclose(a.snr[oa], b.snr[ob], rtol=rtol, atol=rtol * np.abs(b.snr).max())


def _median_peak(root, inputs):
    """A threshold that half the unthresholded peaks reach."""
    got = _collect(HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF), inputs)
    return float(np.median(np.concatenate([np.abs(g[3].snr) for g in got])))


def _leaf_ref(leaf, series, windows, threshold):
    bank = TimeDomainFilterBank(leaf.taps, leaf.counts, threshold=threshold, **LEAF)
    return bank.filter_series(series, windows=windows)


def test_three_levels_match_the_filters_composed_by_hand():
    rng = np.random.default_rng(2)
    root = _tree(rng)
    inputs = _inputs(rng)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    got = _collect(search, inputs)
    assert len(got) == 5 * 2 * 2                    # leaves x chunks x channels
    pad = search.pad(root)
    for node_id, k, ch, peaks, parent in got:
        ref = _reference(root, inputs, ch, k)
        inner = next(c for c in root.children if c.node_id == ("inner", node_id[1]))
        lo, hi = VALID[0] - pad, VALID[1] + pad
        np.testing.assert_allclose(parent[lo:hi], ref[id(inner)][lo:hi], rtol=0,
                                   atol=2e-5 * np.abs(ref[id(inner)]).max())
        _assert_same_peaks(peaks, _leaf_ref(inner.children[0], ref[id(inner)], [VALID], 0.0))


def test_two_and_four_levels():
    rng = np.random.default_rng(3)
    # two: the leaf filters the root series directly
    lf = Leaf(_complex_taps(rng, (101, 151)), (101, 151), node_id="leaf")
    root2 = Root(_spec(rng), BAND, children=[lf])
    # four: root -> inner -> inner pair -> leaves
    deep = [Inner(_real_taps(rng, c), children=[Leaf(_complex_taps(rng, (101, 131)), (101, 131),
                                                     node_id=("deep", c))])
            for c in (201, 251)]
    root4 = Root(_spec(rng), BAND, children=[Inner(_real_taps(rng, 301), children=deep)])
    inputs = _inputs(rng, nblocks=1)
    for root in (root2, root4):
        search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
        got = _collect(search, inputs)
        assert got
        pad = search.pad(root)
        for node_id, k, ch, peaks, parent in got:
            ref = _reference(root, inputs, ch, k)
            leaf = next(l for l in search._leaves_below(root) if l.node_id == node_id)
            p = search._parent[id(leaf)]
            _assert_same_peaks(peaks, _leaf_ref(leaf, ref[id(p)], [VALID], 0.0))
            # the parent series is exact wherever a hook may read it: the windows +- pad
            lo, hi = VALID[0] - pad, VALID[1] + pad
            np.testing.assert_allclose(parent[lo:hi], ref[id(p)][lo:hi], rtol=0,
                                       atol=2e-5 * np.abs(ref[id(p)]).max())


def test_windows_skip_groups_and_reused_buffers_hold_no_stale_values():
    """Chunk 0 searches everything; chunk 1 one narrow window in one group and channel. The
    buffer chunk 1 reuses must read as if fresh: zero outside what chunk 1 computes."""
    rng = np.random.default_rng(4)
    root = _tree(rng)
    inputs = _inputs(rng)
    narrow = [(12000, 14000)]

    def windows(leaf, chunk, ch, extra):
        if chunk == 0:
            return None
        if leaf.node_id == ("leaf", 2) and ch == "B":
            return [(a - extra, b + extra) for a, b in narrow]
        return []
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF, context=300)
    got = _collect(search, inputs, windows=windows)
    late = [g for g in got if g[1] == 1]
    assert {(g[0], g[2]) for g in late} == {(("leaf", 2), "A"), (("leaf", 2), "B")}
    for node_id, k, ch, peaks, parent in late:
        if ch == "A":                 # searched nowhere in A: produced, and zero
            assert peaks.snr.size == 0 and not parent.any()
            continue
        inner = root.children[2]
        ref = _reference(root, inputs, ch, 1)[id(inner)]
        _assert_same_peaks(peaks, _leaf_ref(inner.children[0], ref, narrow, 0.0))
        pad = search.leaf_bank(root, inner.children[0]).max_block_length
        lo, hi = narrow[0][0] - 300 - pad, narrow[0][1] + 300 + pad
        np.testing.assert_allclose(parent[lo:hi], ref[lo:hi], rtol=0, atol=2e-5 * np.abs(ref).max())
        # exactly zero outside the span the leaf needs, whatever chunk 0 left in the slot
        assert not parent[:lo].any() and not parent[hi:].any()


@pytest.mark.parametrize("floor", [1.0, 0.5])
def test_threshold_envelope_keeps_exactly_the_peaks_above_it(floor):
    rng = np.random.default_rng(5)
    root = _tree(rng, inner_counts=(301, 401))
    inputs = _inputs(rng, nblocks=1)
    T = _median_peak(root, inputs)
    env = lambda t: floor + (1.5 - floor) * (0.5 + 0.5 * np.sin(t / 700.0))   # in [floor, 1.5]
    search = HierarchicalSearch([root], threshold=T, envelope_floor=floor, leaf_options=LEAF)
    for lf in search._leaves_below(root):
        assert search.leaf_bank(root, lf).threshold == pytest.approx(T * floor)
    seen = []

    def on_peaks(ctx):
        for ch in ctx.channels:
            p = ctx.peaks[ch]
            t = np.clip(p.sample_indices - ctx.leaf.lags[p.template_indices], 0, N - 1)
            np.testing.assert_array_equal(ctx.envelope(ch), env(t))   # the values it used
            seen.append((ctx.leaf.node_id, ctx.chunk, ch, p, ctx.series(ch).copy()))
    search.run(inputs, on_series=lambda ctx: {c: env for c in ctx.channels}, on_peaks=on_peaks)
    got = seen
    for node_id, k, ch, peaks, parent in got:
        leaf = next(l for l in search._leaves_below(root) if l.node_id == node_id)
        ref = _leaf_ref(leaf, parent, [VALID], T * floor)
        t = np.clip(ref.sample_indices - leaf.lags[ref.template_indices], 0, N - 1)
        keep = np.abs(ref.snr) >= T * env(t)
        assert keep.any() and not keep.all()
        _assert_same_peaks(peaks, type(ref)(*(f[keep] for f in ref)), rtol=0)


def test_a_channel_without_an_envelope_reports_peaks_above_the_threshold_only():
    """With envelope_floor below 1 the leaf banks filter at T * envelope_floor, for the
    channels whose envelope dips. A channel given no envelope has an envelope of 1: its
    peaks are those at or above T. (It reported everything down to T * envelope_floor.)"""
    rng = np.random.default_rng(5)
    root = _tree(rng, inner_counts=(301, 401))
    inputs = _inputs(rng, nblocks=1)
    T = _median_peak(root, inputs)
    search = HierarchicalSearch([root], threshold=T, envelope_floor=0.5, leaf_options=LEAF)
    low = lambda t: np.full(np.shape(t), 0.5)
    seen = {}

    def on_peaks(ctx):
        for ch in ctx.channels:
            seen.setdefault(ch, []).append(np.abs(ctx.peaks[ch].snr))

    search.run(inputs, on_series=lambda ctx: {ctx.channels[0]: low}, on_peaks=on_peaks)
    with_envelope, without = (np.concatenate(seen[ch]) for ch in list(inputs)[:2])
    assert without.size > 0 and without.min() >= T
    assert with_envelope.min() < T <= with_envelope.max()        # the other channel's dip is honoured


def test_a_chunk_with_no_window_runs_no_hook():
    """A chunk in which the windows callable gives no leaf a window in any channel is not
    computed: on_series, on_peaks and on_chunk run for the other chunks only, so a caller
    that keeps a record per chunk in a hook must not expect one for it."""
    rng = np.random.default_rng(8)
    root = _tree(rng, inner_counts=(301,))
    inputs = _inputs(rng, nblocks=3)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    seen = {"series": set(), "peaks": set(), "chunk": set()}
    search.run(inputs, windows=lambda leaf, chunk, channel, extra: [] if chunk == 1 else None,
               on_series=lambda ctx: seen["series"].add(ctx.chunk),
               on_peaks=lambda ctx: seen["peaks"].add(ctx.chunk),
               on_chunk=lambda ctx: seen["chunk"].add(ctx.chunk))
    assert seen == {"series": {0, 2}, "peaks": {0, 2}, "chunk": {0, 2}}


def test_an_envelope_below_its_floor_is_an_error():
    rng = np.random.default_rng(6)
    root = _tree(rng, inner_counts=(301,))
    inputs = _inputs(rng, nblocks=1)
    search = HierarchicalSearch([root], threshold=_median_peak(root, inputs), leaf_options=LEAF)
    with pytest.raises(ValueError, match="envelope_floor"):
        _collect(search, inputs,
                 on_series=lambda ctx: {c: (lambda t: np.full(t.shape, 0.5)) for c in ctx.channels})


def test_hooks_see_root_series_and_refilter_matches_the_leaf_bank():
    rng = np.random.default_rng(7)
    root = _tree(rng, inner_counts=(301, 351))
    inputs = _inputs(rng, nblocks=1)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    seen, refiltered = [], []

    def on_series(ctx):
        for ch in ctx.channels:
            ref = _root_ref(inputs[ch].spectra[0], root.spectrum, *root.band,
                            inputs[ch].root_scale(root, 0))
            np.testing.assert_allclose(ctx.series[ch], ref, rtol=0, atol=2e-6 * np.abs(ref).max())
            seen.append(ch)

    def on_peaks(ctx):
        r = ctx.refilter("B", windows=slice(10000, 11000), binsize=64, threshold=0.0,
                         template_index=1)
        direct = search.leaf_bank(root, ctx.leaf).filter_series(
            ctx.series("B"), windows=slice(10000, 11000), binsize=64, threshold=0.0,
            template_index=1)
        _assert_same_peaks(r, direct, rtol=0)
        assert ctx.series("A", node=root) is not None
        refiltered.append(ctx.leaf.node_id)
    search.run(inputs, on_series=on_series, on_peaks=on_peaks)
    assert seen == ["A", "B"] and len(refiltered) == 2


def test_nested_inner_series_cover_their_childrens_reach():
    """A short inner filter (small blocks) above long ones (large blocks), searched in one
    narrow window: the outer series must reach far enough past the inner ones' spans that
    they are exact over theirs -- block rounding alone does not cover a long child."""
    rng = np.random.default_rng(8)
    deep = [Inner(_real_taps(rng, c), children=[Leaf(_complex_taps(rng, (101,)), (101,),
                                                     node_id=("deep", c))])
            for c in (1501, 1201)]
    root = Root(_spec(rng), BAND, children=[Inner(_real_taps(rng, 51), children=deep)])
    inputs = _inputs(rng, nblocks=1, channels=("A",))
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    pad = search.pad(root)
    # Put the deep series' span edge on a block boundary of the short filter above them, so
    # whole-block rounding gives that filter nothing past the span.
    search._batches(root, N)
    short = search._inner[id(root)]              # the 51-tap filter's batch
    lo_v, hi_v = short.bank._groups[0].get_correlation_plan().valid
    edge = 3 * (hi_v - lo_v) + lo_v              # a block boundary of its output
    start = edge + pad                           # the deep series' span starts there
    narrow = [(start, start + 400)]
    got = _collect(search, inputs, windows=lambda lf, k, c, extra: narrow)
    ref = _reference(root, inputs, "A", 0)
    for node_id, k, ch, peaks, parent in got:
        leaf = next(l for l in search._leaves_below(root) if l.node_id == node_id)
        p = ref[id(search._parent[id(leaf)])]
        lo, hi = narrow[0][0] - pad, narrow[0][1] + pad
        np.testing.assert_allclose(parent[lo:hi], p[lo:hi], rtol=0, atol=2e-5 * np.abs(p).max())
        _assert_same_peaks(peaks, _leaf_ref(leaf, p, narrow, 0.0))



def test_a_leaf_threshold_option_is_refused():
    with pytest.raises(ValueError, match="leaf threshold"):
        HierarchicalSearch([], threshold=6.0, leaf_options=dict(threshold=5.0))


def test_hierarchy_construction_and_envelope_contracts():
    rng = np.random.default_rng(9)
    with pytest.raises(ValueError, match="inner filter count"):
        Inner(np.ones(5, np.float32), count=9)
    with pytest.raises(ValueError, match="inner filter count"):
        Inner(np.ones(5, np.float32), count=0)
    with pytest.raises(ValueError, match="one tag per block"):
        BlockInput([_spec(rng), _spec(rng)], [VALID, VALID], lambda r, b: 1.0, tags=["only_one"])
    with pytest.raises(ValueError, match="envelope_floor"):
        HierarchicalSearch([], threshold=6.0, envelope_floor=1e-6)
    with pytest.raises(ValueError, match="envelope_floor"):
        HierarchicalSearch([], threshold=6.0, envelope_floor=float("nan"))

    shared_leaf = Leaf(_complex_taps(rng, (101,)), (101,))
    p1 = Inner(_real_taps(rng, 51), children=[shared_leaf])
    p2 = Inner(_real_taps(rng, 51), children=[shared_leaf])
    root_shared = Root(_spec(rng), BAND, children=[p1, p2])
    with pytest.raises(ValueError, match="shared across multiple parents"):
        HierarchicalSearch([root_shared], threshold=5.0, leaf_options=LEAF)

    root = _tree(rng, inner_counts=(301,))
    inputs = _inputs(rng, nblocks=1)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    with pytest.raises(ValueError, match="non-finite"):
        _collect(search, inputs,
                 on_series=lambda ctx: {c: (lambda t: np.full(t.shape, np.nan)) for c in ctx.channels})


@pytest.mark.parametrize("count", [33, 32], ids=["odd-length", "even-length"])
def test_min_pad_and_support_bounds_checked_in_hooks(count):
    rng = np.random.default_rng(10)
    lf = Leaf(_complex_taps(rng, (count,)), (count,), node_id="leaf")
    inner = Inner(_real_taps(rng, 65), children=[lf], node_id="inner")
    root = Root(_spec(rng), BAND, children=[inner], node_id="root")
    inputs = _inputs(rng, nblocks=1, channels=("A", "B"))
    narrow = [(12000, 13000)]

    def windows(leaf, chunk, ch, extra):
        if ch == "B":
            return [(a - extra, b + extra) for a, b in narrow]
        return []

    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF, context=100,
                                min_pad=4096)
    assert search.pad(root) >= 4096

    def on_peaks(ctx):
        # Channel B has support covering narrow +- (100 + min_pad)
        sup_b = ctx.support("B")
        assert len(sup_b) == 1
        assert sup_b[0][0] <= 12000 - 100 - 4096
        assert sup_b[0][1] >= 13000 + 100 + 4096
        ctx.series("B", span=(12000 - 2048, 13000 + 2048))
        # Outside B's computed support raises ValueError
        with pytest.raises(ValueError, match="outside computed support"):
            ctx.series("B", span=(1000, 2000))
        with pytest.raises(ValueError, match="outside computed series support"):
            ctx.refilter("B", windows=slice(1000, 2000), binsize=64, threshold=0.0)
        # A window inside the support but within a template's reach of its edge raises too:
        # the leaf would read the zeros beyond the edge and return wrong SNRs (it did)
        edge = sup_b[0][1]
        with pytest.raises(ValueError, match="outside computed series support"):
            ctx.refilter("B", windows=slice(edge - 50, edge), binsize=64, threshold=0.0)
        bank = search.leaf_bank(ctx.root, ctx.leaf, "B")
        longest = int(bank.effective_data_counts.max())
        inside = ctx.refilter("B", windows=slice(edge - longest - 50, edge - longest),
                              binsize=64, threshold=0.0)
        assert len(inside.snr) > 0
        # The exact bounds: a template reads count // 2 samples before a sample and the rest
        # after it (tests/test_peak_contract.py), so a window may start that many samples
        # after the support's start and end count - 1 - count // 2 before its end, no closer.
        before = longest // 2
        after = longest - 1 - before
        start = sup_b[0][0]
        ctx.refilter("B", windows=slice(start + before, start + before + 50), binsize=64,
                     threshold=0.0)
        ctx.refilter("B", windows=slice(edge - after - 50, edge - after), binsize=64,
                     threshold=0.0)
        with pytest.raises(ValueError, match="outside computed series support"):
            ctx.refilter("B", windows=slice(start + before - 1, start + before + 50),
                         binsize=64, threshold=0.0)
        with pytest.raises(ValueError, match="outside computed series support"):
            ctx.refilter("B", windows=slice(edge - after - 50, edge - after + 1), binsize=64,
                         threshold=0.0)
        # Channel A had empty windows -> empty support -> refilter on A raises ValueError
        assert ctx.support("A") == []
        with pytest.raises(ValueError, match="outside computed series support"):
            ctx.refilter("A", windows=slice(12000, 12500), binsize=64, threshold=0.0)

    search.run(inputs, windows=windows, on_peaks=on_peaks)


def _has_gpu():
    import matchedfilter as mf
    try:
        return any(str(d) == "gpu:0" for d in mf.devices())
    except Exception:
        return False


@pytest.mark.skipif(not _has_gpu(), reason="needs a GPU")
def test_a_gpu_search_gives_the_cpu_search():
    """The whole search on a GPU -- middle correlations on the device, rows in device memory,
    leaves reading their rows (and packed lanes) in place -- against the same search on the
    CPU: every parent series to float rounding, exact zero wherever the CPU's is (outside
    what a chunk computes, including a reused buffer's narrow second chunk), and the same
    peaks."""
    rng = np.random.default_rng(12)
    root = _tree(rng)
    inputs = _inputs(rng)
    narrow = [(12000, 14000)]

    def windows(leaf, chunk, ch, extra):
        if chunk == 0:
            return None
        if leaf.node_id == ("leaf", 2) and ch == "B":
            return [(a - extra, b + extra) for a, b in narrow]
        return []
    thr = 0.5 * _median_peak(root, inputs)
    runs = {}
    for device in ("cpu", "gpu:0"):
        got = {}

        def on_peaks(ctx, got=got):
            for ch in ctx.channels:
                ser = ctx.series(ch)
                off = np.ones(ser.size, bool)            # outside what the chunk computed
                for a, b in ctx.support(ch):
                    off[a:b] = False
                got[(ctx.leaf.node_id, ctx.chunk, ch)] = (ctx.peaks[ch], ser.copy(), off)
        # Both devices on one candidate set. Left to choose, a CPU leaf may take smaller blocks
        # than a GPU one (time_domain._small_blocks_fit), which changes which samples a chunk
        # computes; this test is about device execution at one layout.
        search = HierarchicalSearch([root], threshold=thr, context=300,
                                    leaf_options=dict(LEAF, device=device, fft_lengths=GPU_NS))
        search.run(inputs, windows=windows, on_peaks=on_peaks)
        runs[device] = got
    assert runs["cpu"].keys() == runs["gpu:0"].keys()
    for key, (peaks, parent, off) in runs["cpu"].items():
        gp, gparent, goff = runs["gpu:0"][key]
        np.testing.assert_array_equal(goff, off)
        np.testing.assert_allclose(gparent, parent, rtol=0, atol=2e-5 * max(np.abs(parent).max(), 1e-30))
        assert not parent[off].any() and not gparent[off].any()
        if peaks.snr.size == 0:
            assert key[1] == 1 and gp.snr.size == 0      # only the narrow chunk is empty
        else:
            _assert_same_peaks(gp, peaks)


@pytest.mark.skipif(not _has_gpu(), reason="needs a GPU")
def test_a_search_on_the_environment_device_runs_as_on_an_explicit_one(monkeypatch):
    """A leaf device None is MF_DEVICE's, as for every bank (device.parse): the search then
    takes the same path as with the device named -- middle rows and root outputs in device
    memory, leaf calls deferred and fused rather than run one by one -- and gives the same
    peaks."""
    from matchedfilter import time_domain as td
    rng = np.random.default_rng(12)
    root = _tree(rng)
    inputs = _inputs(rng)
    thr = 0.5 * _median_peak(root, inputs)
    runs = {}
    for name, device in (("explicit", "gpu:0"), ("environment", None)):
        monkeypatch.setenv("MF_DEVICE", "gpu:0")
        undeferred = []
        real = td.TimeDomainFilterBank.correlate_and_filter_many
        monkeypatch.setattr(td.TimeDomainFilterBank, "correlate_and_filter_many",
                            staticmethod(lambda *a, **k: undeferred.append(1) or real(*a, **k)))
        search = HierarchicalSearch([root], threshold=thr, context=300,
                                    leaf_options=dict(LEAF, device=device, fft_lengths=GPU_NS))
        got = {}

        def on_peaks(ctx, got=got):
            for ch in ctx.channels:
                got[(ctx.leaf.node_id, ctx.chunk, ch)] = ctx.peaks[ch]
        search.run(inputs, on_peaks=on_peaks)
        runs[name] = got
        assert not undeferred, name
        assert search._inner and all(b._alloc is not None for b in search._inner.values()), name
        # root outputs in device memory: taken from the device's pool for the run, where
        # this device's backend runs a root (its driver's device_root)
        if _gpuroot.device_root(parse("gpu:0")) is not None:
            assert search._root_pos and search._device_root(root) is not None, name
        monkeypatch.undo()
    assert runs["explicit"].keys() == runs["environment"].keys()
    for key, peaks in runs["explicit"].items():
        _assert_same_peaks(runs["environment"][key], peaks)


@pytest.mark.skipif(not _has_gpu(), reason="needs a GPU")
def test_a_finished_gpu_search_leaves_no_context_alive():
    """Once a GPU search is gone its plans' contexts (and their records and buffers) are
    freed: the device's cache of fused recordings keeps a recording, not the contexts that
    ran it. It kept them, and a pycbc job, which builds a search per top template, held the
    last 64 fused recordings' plans -- 25 GB of device memory instead of 7."""
    import gc
    import weakref
    import matchedfilter as mf
    if next(d for d in mf.devices() if str(d) == "gpu:0").backend != "vulkan":
        pytest.skip("the fused-recording cache is Vulkan's")
    from matchedfilter import _vkcompute
    root = _tree(np.random.default_rng(21), inner_counts=(301, 351))
    root.profile = _profiles()
    inputs = _inputs(np.random.default_rng(22), nblocks=1)
    search = HierarchicalSearch([root], threshold=6.0,
                                leaf_options=dict(engine="hier", binsize=512, device="gpu:0"))
    for _ in range(2):               # the second run reuses the fused recordings
        search.run(inputs)
    # the contexts of the search's own plans (a calibration's live as long as the process)
    mine = [weakref.ref(g._plan._gpu) for bank in search._leaf_banks.values()
            for g in bank._groups if g._plan is not None and g._plan._gpu is not None]
    assert mine and _vkcompute._DEVICES[0].__dict__.get("fused_cache")
    del search
    gc.collect()
    assert [w for w in mine if w() is not None] == []


@pytest.mark.skipif(not _has_gpu(), reason="needs a GPU")
def test_fresh_device_rows_are_cleared_on_the_device(monkeypatch):
    """A device batch's new rows (a recycled allocation, poisoned here) are support from end
    to end: the bank clears what the windows do not write, on the device, and the host never
    fills them. Every series still reads as fresh -- exact zero outside what was computed --
    and the peaks are the CPU search's."""
    from matchedfilter import _gpuhost
    from matchedfilter import search as S
    monkeypatch.setattr(_gpuhost.BufferPool, "poison", True)
    first = {}                  # a device middle bank's first call: its out_support
    real = TimeDomainFilterBank.correlate_series
    real_channels = TimeDomainFilterBank.correlate_series_channels

    def spy(self, series, **kw):
        if S._parse_device(self.device).kind == "gpu" and kw.get("out") is not None:
            first.setdefault(id(self), (kw["out"].shape[-1], kw.get("out_support")))
        return real(self, series, **kw)

    def spy_channels(self, series, windows, out, out_support, **kw):
        # the search hands a batch's channels to the bank together: the first channel's
        if S._parse_device(self.device).kind == "gpu":
            first.setdefault(id(self), (out[0].shape[-1], out_support[0]))
        return real_channels(self, series, windows, out, out_support, **kw)
    monkeypatch.setattr(TimeDomainFilterBank, "correlate_series", spy)
    monkeypatch.setattr(TimeDomainFilterBank, "correlate_series_channels", spy_channels)
    for _ in range(2):          # the second search's rows come from the pool, poisoned
        test_a_gpu_search_gives_the_cpu_search()
    assert first
    for length, support in first.values():
        assert [tuple(w) for w in support] == [(0, length)]


def test_refilter_parses_windows_as_the_bank_does():
    """refilter checks its windows against the parent's support with the bank's own parser
    (time_domain._normalize_windows), so a form the bank refuses is refused up front and
    overlapping windows are merged before the support check (robustness-plan E7)."""
    from matchedfilter import search as S
    from matchedfilter.time_domain import _normalize_windows
    assert S._normalize_windows is _normalize_windows
    with pytest.raises(ValueError, match="ambiguous"):
        _normalize_windows([10, 20], 100)
    assert _normalize_windows([(0, 30), (20, 50)], 100).tolist() == [[0, 50]]


def _profiles(n=N):
    """Two different smooth signal power spectra on the root's frequency grid."""
    f = np.arange(n // 2 + 1, dtype=np.float64)
    low = np.where(f > 20, (f + 1.0) ** -2.0, 0.0)
    high = np.where(f > 20, (f + 1.0) ** -1.0, 0.0)
    return {"A": (low, 1.0), "B": (high, 1.0)}


def test_a_profile_per_channel_is_one_leaf_bank_holding_each(monkeypatch):
    """A root whose profile is a dict gives every leaf one bank, with a reference for each
    channel's profile under the channel's name, and each channel's call names its own."""
    given = []
    set_reference = TimeDomainFilterBank.set_reference

    def recording(self, reference, delta_f=None, **kw):
        given.append((self, reference, kw.get("profile")))
        return set_reference(self, reference, delta_f=delta_f, **kw)
    monkeypatch.setattr(TimeDomainFilterBank, "set_reference", recording)

    root = _tree(np.random.default_rng(11), inner_counts=(301, 351))
    inputs = _inputs(np.random.default_rng(12), nblocks=1)
    plain = _collect(HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF), inputs)

    profiles = _profiles()
    root.profile = profiles
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    got = _collect(search, inputs)
    for lf in search._leaves_below(root):
        bank = search.leaf_bank(root, lf, "A")
        assert search.leaf_bank(root, lf, "B") is bank
        assert bank.profiles == ("A", "B")
        handed = [(w, name) for b, w, name in given if b is bank]
        assert [name for _, name in handed] == ["A", "B"]
        for (w, name) in handed:            # the search's own copy of the channel's profile
            assert w is search._references[(id(root), name)][0]
            np.testing.assert_array_equal(w, profiles[name][0])
        # no channel named, or one the root has no profile for: the first profile
        assert search.leaf_bank(root, lf) is bank and search.leaf_bank(root, lf, "C") is bank
        assert search._channel_profile(root, "C") == "A" and search._channel_profile(root, None) == "A"
    # the flat engine's peaks do not depend on the reference: the same as with no profile
    assert [g[:3] for g in got] == [g[:3] for g in plain]
    for g, p in zip(got, plain):
        _assert_same_peaks(g[3], p[3], rtol=0)


@pytest.mark.skipif(not _has_gpu(), reason="needs a GPU")
def test_a_gpu_leaf_bank_measures_1024_blocks_too(monkeypatch):
    """A GPU hierarchical bank with a peak granularity (a search's leaf) measures its block
    size among candidates that include 1024, as a CPU one does; a GPU flat bank keeps the
    valid-fraction rule's sizes from 2048."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(3131)
    taps = rng.standard_normal((32, 200)).astype(np.float32)
    counts = np.full(32, 200, dtype=np.int64)
    opts = dict(tap_sample_rate=2048, data_sample_rate=2048, binsize=512, threshold=6.0,
                false_dismissal=1e-3, device="gpu:0")
    hier = TimeDomainFilterBank(taps, counts, engine="hier", **opts)
    assert hier._candidate_ns[0] == 1024 and 1024 in hier._choice_ns
    flat = TimeDomainFilterBank(taps, counts, engine="flat", **opts)
    assert flat._candidate_ns[0] == 2048


@pytest.mark.skipif(not _has_gpu(), reason="needs a GPU")
def test_a_gpu_search_has_a_leaf_bank_for_each_profile(monkeypatch):
    """A GPU plan holds one calibration. On a GPU search a root with a profile per channel
    gives every leaf a bank for each profile, calibrated on that channel's profile under no
    name, and the search runs with the hierarchical engine (the one whose plans are
    calibrated on the reference)."""
    given = []
    set_reference = TimeDomainFilterBank.set_reference

    def recording(self, reference, delta_f=None, **kw):
        given.append((self, reference, kw.get("profile")))
        return set_reference(self, reference, delta_f=delta_f, **kw)
    monkeypatch.setattr(TimeDomainFilterBank, "set_reference", recording)

    root = _tree(np.random.default_rng(21), inner_counts=(301, 351))
    profiles = _profiles()
    root.profile = profiles
    inputs = _inputs(np.random.default_rng(22), nblocks=1)
    search = HierarchicalSearch([root], threshold=6.0,
                                leaf_options=dict(engine="hier", binsize=512, device="gpu:0"))
    got = _collect(search, inputs)
    assert {(g[0], g[2]) for g in got} == {
        (lf.node_id, ch) for lf in search._leaves_below(root) for ch in "AB"}
    for lf in search._leaves_below(root):
        a, b = search.leaf_bank(root, lf, "A"), search.leaf_bank(root, lf, "B")
        assert a is not b and a.profiles == b.profiles == (None,)
        # (a bank may be given the same reference more than once)
        for bank, ch in ((a, "A"), (b, "B")):
            refs = [(w, name) for bk, w, name in given if bk is bank]
            own = search._references[(id(root), ch)][0]
            assert refs and all(w is own and name is None for w, name in refs)
            np.testing.assert_array_equal(own, profiles[ch][0])
        # no channel named, or one the root has no profile for: the first profile's bank
        assert search.leaf_bank(root, lf) is a and search.leaf_bank(root, lf, "C") is a


def test_a_search_reads_a_root_profile_once():
    """Every leaf bank of a root and channel is calibrated on one read-only copy of the root's
    profile, which the reference cache holds no snapshot of; an edit in place reaches the next
    search, and a profile without power is refused as a bank refuses it."""
    root = _tree(np.random.default_rng(16), inner_counts=(301, 351))
    w, df = _profiles()["A"]
    root.profile = (w, df)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    banks = [search.leaf_bank(root, lf, "A") for lf in search._leaves_below(root)]
    own = search._references[(id(root), None)][0]
    assert len(banks) > 1 and all(b._refs[None][0] is own for b in banks)
    assert own is not w and not own.flags.writeable
    np.testing.assert_array_equal(own, w)
    held = [e for e in td._REF_BINNED_CACHE.entries.values() if e[1][0]() is own]
    assert held and all(e[2] == (None,) for e in held)

    w[100:400] *= 3.0                       # the caller edits its array: the next search sees it
    again = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    lf = next(iter(again._leaves_below(root)))
    again.leaf_bank(root, lf, "A")
    np.testing.assert_array_equal(again._references[(id(root), None)][0], w)
    assert not np.array_equal(own, w)

    root.profile = (np.zeros_like(w), df)
    with pytest.raises(ValueError, match="holds no power or is not finite"):
        HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF).leaf_bank(root, lf, "A")


def test_one_profile_is_one_calibration_for_every_channel():
    root = _tree(np.random.default_rng(13), inner_counts=(301,))
    root.profile = _profiles()["A"]
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    for lf in search._leaves_below(root):
        bank = search.leaf_bank(root, lf, "A")
        assert search.leaf_bank(root, lf, "B") is bank and search.leaf_bank(root, lf) is bank
        assert bank.profiles == (None,)
        assert search._channel_profile(root, "B") is None


def test_refilter_runs_the_channels_own_profile():
    root = _tree(np.random.default_rng(14), inner_counts=(301,))
    root.profile = _profiles()
    inputs = _inputs(np.random.default_rng(15), nblocks=1)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    used = []
    filter_series = TimeDomainFilterBank.filter_series

    def on_peaks(ctx):
        def recording(self, *a, **k):
            used.append((self, k.get("profile")))
            return filter_series(self, *a, **k)
        TimeDomainFilterBank.filter_series = recording
        try:
            ctx.refilter("B", windows=slice(10000, 11000), binsize=64, threshold=0.0,
                         template_index=1)
        finally:
            TimeDomainFilterBank.filter_series = filter_series
        assert used[-1] == (search.leaf_bank(root, ctx.leaf, "B"), "B")
    search.run(inputs, on_peaks=on_peaks)
    assert used


def test_xxh64_is_the_reference_hash():
    """_core.xxh64 (the device root's block check) gives XXH64's published values, and a
    permutation of a block's words changes it."""
    assert _core.xxh64(b"") == 0xEF46DB3751D8E999
    assert _core.xxh64(b"a") == 0xD24EC4F1A98C6E5B
    assert _core.xxh64(b"abc") == 0x44BC2CF5AD770999
    assert _core.xxh64(b"Nobody inspects the spammish repetition") == 0xFBCEA83C8A378BF1
    a = np.arange(1000, dtype=np.uint64)
    assert _core.xxh64(a) != _core.xxh64(a[::-1].copy())


def test_the_inner_stages_compute_is_every_correlation_step_it_ran(monkeypatch):
    """timings["inner_compute"] holds the extension seconds of every inner correlation of a
    CPU search, both where the search would run a chunk as one table (here every chunk is
    declined: its flat leaves read a real lane through a copy, so it is walked again) and in
    the walk, which a chunk takes while a leaf bank's trial is open: an inner node with
    inner children is correlated by the walk itself, one with leaf children is deferred into
    correlate_and_filter_many. Either way the peaks and series are the same, to the bit."""
    from matchedfilter import _steps
    rng = np.random.default_rng(23)
    deep = [Inner(_real_taps(rng, c), children=[Leaf(_complex_taps(rng, (101, 131)), (101, 131),
                                                     node_id=("deep", c))])
            for c in (201, 251)]
    root = Root(_spec(rng), BAND, children=[Inner(_real_taps(rng, 301), children=deep)])
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=dict(LEAF, device="cpu"))
    inputs = _inputs(rng, nblocks=2)
    _collect(search, inputs)
    got = {}
    for as_table in (True, False):
        monkeypatch.setattr(HierarchicalSearch, "_chunks_as_table", lambda self, r: as_table)
        before, inner0 = _steps.CORR_COMPUTE_SECONDS, search.timings["inner"]
        walked = []
        original = search._walk

        def walk(node, step, defer=False):
            walked.append(_steps.CORR_COMPUTE_SECONDS)
            return original(node, step, defer)

        search._walk = walk
        compute0 = search.timings["inner_compute"]
        got[as_table] = _collect(search, inputs)
        del search._walk
        ran = _steps.CORR_COMPUTE_SECONDS - before
        assert ran > 0 and max(walked) > before           # the walk itself correlated
        assert search.timings["inner_compute"] - compute0 == pytest.approx(ran, rel=1e-12)
        assert ran < search.timings["inner"] - inner0
    assert len(got[True]) == len(got[False]) > 0
    for a, b in zip(got[True], got[False]):
        assert a[:3] == b[:3] and a[4].tobytes() == b[4].tobytes()
        assert all(np.array_equal(u, v) for u, v in zip(a[3], b[3]))
