"""A search under a memory budget (HierarchicalSearch(memory_budget=...)): the root's direct
children run in consecutive blocks, each block's leaf banks built just before it runs over
every chunk and released after. These tests check that the results are, to the bit, those
without a budget; that the hooks keep their contract; that no more banks are alive than the
block holds and none after the run, with the garbage collector off; that nothing is computed
twice; that blocks keep packed pairs of middles whole; that a leaf's taps may be a loader;
and that without a budget the search works as it did. Equivalence runs with MF_AUTOTUNE=0,
so that every bank makes the same choices in both runs."""
import gc
import weakref

import numpy as np
import pytest

from matchedfilter import search as search_module
from matchedfilter.search import BlockInput, HierarchicalSearch, Inner, Leaf, Root
from matchedfilter.time_domain import TimeDomainFilterBank

N = 1 << 14
VALID = (2048, N - 2048)
BAND = (40, N // 2 - 100)
LEAF = dict(engine="hier", binsize=256, false_dismissal=1e-2)
FLOOR = 1                      # bytes: below any block, so every block is one unit


@pytest.fixture(autouse=True)
def _no_trials(monkeypatch):
    monkeypatch.setenv("MF_AUTOTUNE", "0")


def _spec(rng):
    h = N // 2 + 1
    return (rng.standard_normal(h) + 1j * rng.standard_normal(h)).astype(np.complex64)


def _real_taps(rng, count):
    t = rng.standard_normal(count).astype(np.float32)
    return t / np.float32(np.linalg.norm(t))


def _complex_taps(rng, counts):
    taps = np.zeros((len(counts), max(counts)), np.complex64)
    for i, c in enumerate(counts):
        t = rng.standard_normal(c) + 1j * rng.standard_normal(c)
        taps[i, :c] = t / np.linalg.norm(t)
    return taps


def _leaf(rng, name):
    return Leaf(_complex_taps(rng, (61, 91, 121)), (61, 91, 121),
                lags=rng.integers(0, 30, 3), node_id=name)


def _profile(channels):
    f = np.arange(N // 2 + 1, dtype=np.float64)
    w = np.where(f > 20, (f + 1.0) ** -2.0, 0.0)
    if len(channels) == 1:
        return (w, 1.0)
    return {c: (w * (1.0 + 0.3 * j), 1.0) for j, c in enumerate(channels)}


def _two_levels(rng, channels):
    """A leaf directly below the root, and five real middles with a leaf each. The middles
    are paired by tap count, not by their order here: (111, 131) and (171, 201) are packed
    pairs, 251 is a row alone."""
    middles = [Inner(_real_taps(rng, c), children=[_leaf(rng, ("leaf", c))], node_id=c)
               for c in (251, 131, 201, 171, 111)]
    return Root(_spec(rng), BAND, children=[_leaf(rng, "direct")] + middles,
                profile=_profile(channels), node_id="root")


def _three_levels(rng, channels):
    """Four real middles (two packed pairs), each with two real inner children (a packed
    pair of their own, read through a lane of the middles' rows) with a leaf each."""
    middles = []
    for c in (201, 151, 251, 181):
        below = [Inner(_real_taps(rng, d), children=[_leaf(rng, ("leaf", c, d))],
                       node_id=(c, d)) for d in (101, 81)]
        middles.append(Inner(_real_taps(rng, c), children=below, node_id=c))
    return Root(_spec(rng), BAND, children=middles, profile=_profile(channels),
                node_id="root")


def _inputs(rng, channels, nblocks=3):
    return {ch: BlockInput([_spec(rng) for _ in range(nblocks)], [VALID] * nblocks,
                           root_scale=lambda root, b, s=200.0 * (1.0 + 0.5 * j): s / N,
                           tags=["%s%d" % (ch, b) for b in range(nblocks)])
            for j, ch in enumerate(channels)}


def _search(root, budget):
    return HierarchicalSearch([root], threshold=2.5, context=64, leaf_options=LEAF,
                              memory_budget=budget)


def _moving_windows(leaf, chunk, channel, extra):
    """Windows that differ by leaf, chunk and channel, and leave some leaves out."""
    h = hash((str(leaf.node_id), chunk, channel)) % 5
    if h == 0:
        return []
    if h == 1:
        return None
    a = VALID[0] + 1500 * h
    return [(a - extra, a + 3000 + extra), (a + 4000 - extra, a + 5000 + extra)]


def _envelope(ctx):
    return {c: (lambda t: 1.0 + 4.0 * (np.asarray(t) % 997 > 400)) for c in ctx.channels}


def _peaks(search, inputs, windows=None, on_series=None, refilter=False):
    """Every peak the hooks are given (and, with refilter, every peak of a refilter of the
    other channel around each channel's loudest peak), as a set of (kind, leaf, chunk,
    channel, template, sample, complex SNR); and the (leaf, chunk) order of on_peaks."""
    found, order = set(), []

    def on_peaks(ctx):
        order.append((ctx.leaf.node_id, ctx.chunk))
        for ch in ctx.channels:
            p = ctx.peaks[ch]
            for t, s, v in zip(p.template_indices.tolist(), p.sample_indices.tolist(),
                               p.snr.tolist()):
                found.add(("peak", ctx.leaf.node_id, ctx.chunk, ch, t, s, v))
            if refilter and p.snr.size:
                other = next(c for c in ctx.channels if c != ch)
                s0 = int(p.sample_indices[np.argmax(np.abs(p.snr))])
                r = ctx.refilter(other, [(s0 - 64, s0 + 64)], 16, 0.0)
                for t, s, v in zip(r.template_indices.tolist(), r.sample_indices.tolist(),
                                   r.snr.tolist()):
                    found.add(("refilter", ctx.leaf.node_id, ctx.chunk, other, t, s, v))
    search.run(inputs, windows=windows, on_series=on_series, on_peaks=on_peaks)
    return found, order


@pytest.mark.parametrize("budget", [FLOOR, 600_000, 1 << 40], ids=["floor", "some", "all"])
@pytest.mark.parametrize("windows", [None, _moving_windows], ids=["valid-span", "windows"])
@pytest.mark.parametrize("channels", [("A",), ("A", "B")], ids=["one-channel", "two-channels"])
@pytest.mark.parametrize("tree", [_two_levels, _three_levels], ids=["two-levels", "three-levels"])
def test_a_budget_gives_the_peaks_of_no_budget(tree, channels, windows, budget):
    rng = np.random.default_rng(5)
    root = tree(rng, channels)
    inputs = _inputs(rng, channels)
    want, _ = _peaks(_search(root, None), inputs, windows)
    got, _ = _peaks(_search(root, budget), inputs, windows)
    assert len(want) > 20
    assert got == want


@pytest.mark.parametrize("tree", [_two_levels, _three_levels], ids=["two-levels", "three-levels"])
def test_a_budget_keeps_envelopes_and_refilters_of_the_other_channel(tree):
    rng = np.random.default_rng(6)
    root = tree(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))
    want, _ = _peaks(_search(root, None), inputs, on_series=_envelope, refilter=True)
    got, _ = _peaks(_search(root, FLOOR), inputs, on_series=_envelope, refilter=True)
    unscaled, _ = _peaks(_search(root, None), inputs, refilter=True)
    assert any(x[0] == "refilter" for x in want)
    assert {x for x in want if x[0] == "peak"} < {x for x in unscaled if x[0] == "peak"}
    assert got == want


def test_on_series_and_on_chunk_run_once_a_chunk_under_a_budget():
    """Chunk 1 searches nothing (no hook runs for it); chunks 0 and 2 have one on_series
    each, before their first on_peaks, and one on_chunk each, after their last."""
    rng = np.random.default_rng(7)
    root = _two_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))

    def windows(leaf, chunk, channel, extra):
        return [] if chunk == 1 else None
    events = []
    search = _search(root, FLOOR)
    search.run(inputs, windows=windows,
               on_series=lambda ctx: events.append(("series", ctx.chunk)),
               on_peaks=lambda ctx: events.append(("peaks", ctx.chunk)),
               on_chunk=lambda ctx: events.append(("chunk", ctx.chunk)))
    assert len(search._blocks[id(root)]) == 4
    for k in (0, 2):
        at = [i for i, e in enumerate(events) if e[1] == k]
        kinds = [events[i][0] for i in at]
        assert kinds.count("series") == 1 and kinds.count("chunk") == 1
        assert kinds[0] == "series" and kinds[-1] == "chunk"
        assert kinds.count("peaks") == 6                    # every leaf once
    assert not any(e[1] == 1 for e in events)


def test_series_read_in_on_peaks_under_a_budget_are_those_without():
    """PeaksContext.series of the parent and of the root, read inside on_peaks, hold what
    they hold without a budget wherever the budget's run computed them."""
    rng = np.random.default_rng(8)
    root = _three_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))

    def read(budget):
        got = {}

        def on_peaks(ctx):
            for ch in ctx.channels:
                parent = ctx.series(ch)
                got[(ctx.leaf.node_id, ctx.chunk, ch)] = (
                    parent.copy(), ctx.support(ch), ctx.series(ch, node=root).copy())
        _search(root, budget).run(inputs, on_peaks=on_peaks)
        return got
    want, got = read(None), read(FLOOR)
    assert got.keys() == want.keys()
    for key, (parent, support, root_series) in got.items():
        assert np.array_equal(root_series, want[key][2])
        assert support
        for a, b in support:
            assert np.array_equal(parent[a:b], want[key][0][a:b])


def _counting_banks(monkeypatch):
    """Weak references to every leaf bank a search hands out (a list: a released bank's id
    may be reused by the next one)."""
    refs = []
    leaf_bank = HierarchicalSearch.leaf_bank

    def recording(self, root, leaf, channel=None):
        bank = leaf_bank(self, root, leaf, channel)
        if not any(r() is bank for r in refs):
            refs.append(weakref.ref(bank))
        return bank
    monkeypatch.setattr(HierarchicalSearch, "leaf_bank", recording)
    return refs


@pytest.mark.parametrize("as_table", [True, False], ids=["table", "walk"])
@pytest.mark.parametrize("tree", [_two_levels, _three_levels], ids=["two-levels", "three-levels"])
def test_no_more_banks_live_than_a_block_holds_and_none_after_the_run(monkeypatch, tree,
                                                                      as_table):
    """With the collector off: inside every on_peaks no more leaf banks are alive than the
    leaves of the largest unit (a pair of middles: two leaves, or four at three levels), nor
    any template group or plan of a bank already released; after the run none of them, nor
    the inner batches below the middles, nor the taps a loader returned. Chunks run as one
    table each, or walked (as while a joint trial is open), whose compiled steps the root's
    correlation bank keeps."""
    if not as_table:
        monkeypatch.setattr(HierarchicalSearch, "_chunks_as_table", lambda self, root: False)
    rng = np.random.default_rng(9)
    root = tree(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))
    loaded = []
    # every leaf's taps through a loader, whose arrays only the banks may keep
    for leaf in search_module.HierarchicalSearch([root], 1.0)._leaves_below(root):
        def loader(taps=leaf.taps):
            out = taps.copy()
            loaded.append(weakref.ref(out))
            return out
        leaf.taps, leaf.complex_taps = loader, True
    refs = _counting_banks(monkeypatch)
    search = _search(root, FLOOR)
    batches, alive, parts, stale = [], [], [], []

    def on_peaks(ctx):
        live = [r() for r in refs if r() is not None]
        alive.append(len(live))
        batches.extend(weakref.ref(b) for b in search._inner.values())
        # the groups and plans of the live banks; those of a released bank must be gone
        held = set()
        for bank in live:
            for g in bank._groups:
                for part in (g, g.__dict__.get("_plan")):
                    if part is not None:
                        if not any(r() is part for r in parts):
                            parts.append(weakref.ref(part))
                        held.add(id(part))
        stale.append(sum(1 for r in parts if r() is not None and id(r()) not in held))
    gc.collect()
    gc.disable()
    try:
        search.run(inputs, on_peaks=on_peaks)
        largest = 2 if tree is _two_levels else 4
        assert alive and max(alive) <= largest
        assert len(refs) > largest
        assert parts and max(stale) == 0
        assert all(r() is None for r in refs)
        assert all(r() is None for r in parts)
        assert all(r() is None for r in loaded) and loaded
        assert all(b() is None or b() is search._inner.get(id(root)) for b in batches)
    finally:
        gc.enable()


class _CountingRoot:
    """A root transform plan that counts its calls."""

    def __init__(self, plan, calls):
        self.plan, self.calls = plan, calls

    def real(self, *args):
        self.calls.append(1)
        return self.plan.real(*args)


def _roomy_tree(rng, channels, three_levels=False):
    """A two- or three-level tree with enough leaf mass per unit that a budget leaving
    headroom for every chunk's root outputs and kept spectra still splits into multiple blocks."""
    counts = np.linspace(301, 701, 24, dtype=np.int64)
    big_leaf = lambda nid: Leaf(_complex_taps(rng, counts), counts,
                                lags=rng.integers(0, 30, len(counts)), node_id=nid)
    if three_levels:
        middles = [
            Inner(_real_taps(rng, c),
                  children=[Inner(_real_taps(rng, d), children=[big_leaf(("leaf", c, d))],
                                  node_id=(c, d))
                            for d in (101, 81)],
                  node_id=c)
            for c in (201, 151, 251, 181, 221, 171)
        ]
        return Root(_spec(rng), BAND, children=middles, profile=_profile(channels), node_id="root")
    middles = [
        Inner(_real_taps(rng, c), children=[big_leaf(("leaf", c))], node_id=c)
        for c in (251, 131, 201, 171, 111, 231, 161)
    ]
    return Root(_spec(rng), BAND, children=[big_leaf("direct")] + middles,
                profile=_profile(channels), node_id="root")


def _roomy_budget(root, inputs):
    """A budget whose first block holds the first half of the root's units, at the bytes a
    run at the floor measures each at its block's end, with room beside them for every
    chunk's root outputs and the middles' spectra kept from them (about 2.5 times the
    outputs), plus one chunk's transient output: five times the outputs, less than any later
    unit. Built from measurements, not a byte count: what a plan holds depends on the SIMD
    target's width (its 16-bit screens are padded to its lanes)."""
    probe = _search(root, FLOOR)
    probe.run(inputs)
    bank = probe._inner[id(root)].bank
    fixed = search_module._held_bytes([bank]) - bank.kept_series_bytes
    units = [held - fixed for held, _ in probe._block_held[id(root)]]
    outputs = sum(2 * (len(s) - 1) * np.dtype(np.float32).itemsize
                  for inp in inputs.values() for s in inp.spectra)
    assert min(units[len(units) // 2:]) > 5 * outputs
    return fixed + sum(units[:len(units) // 2]) + 5 * outputs


@pytest.mark.parametrize("tree", [False, True], ids=["two-levels", "three-levels"])
def test_the_root_and_each_middle_run_once_a_chunk_and_channel(monkeypatch, tree):
    """The root transform runs once per chunk and channel; every row of every inner batch is
    correlated once per chunk and channel (the walk, which prepares each chunk's jobs), when
    the budget leaves headroom for the cached chunk outputs."""
    monkeypatch.setattr(HierarchicalSearch, "_chunks_as_table", lambda self, root: False)
    rng = np.random.default_rng(10)
    root = _roomy_tree(rng, ("A", "B"), three_levels=tree)
    inputs = _inputs(rng, ("A", "B"))
    calls = []
    search = _search(root, _roomy_budget(root, inputs))
    root_plan = search._root_plan
    search._root_plan = lambda n: _CountingRoot(root_plan(n), calls)
    rows = {}
    prepare_job = search_module._InnerBatch.prepare_job

    def counting(batch, channel, batch_rows):
        for row in batch_rows:
            key = (batch.children[0].node_id, channel, row)
            rows[key] = rows.get(key, 0) + 1
        return prepare_job(batch, channel, batch_rows)
    monkeypatch.setattr(search_module._InnerBatch, "prepare_job", counting)
    search.run(inputs, on_peaks=lambda ctx: None)
    assert len(search._blocks[id(root)]) > 1
    assert len(calls) == 3 * 2
    assert rows and set(rows.values()) == {3}


@pytest.mark.parametrize("tree", [False, True], ids=["two-levels", "three-levels"])
def test_the_root_output_is_transformed_once_a_chunk_and_channel_for_the_middles(tree):
    """When the budget leaves headroom for cached chunks, the middles' correlation bank keeps
    the block spectra of each chunk's root output from the first block that correlates it: later
    blocks add none (they read the kept ones, and release each chunk after its last block), and
    the run ends with zero kept bytes."""
    rng = np.random.default_rng(17)
    root = _roomy_tree(rng, ("A", "B"), three_levels=tree)
    inputs = _inputs(rng, ("A", "B"))
    search = _search(root, _roomy_budget(root, inputs))
    kept = []

    def on_peaks(ctx):
        kept.append((len(search._blocks[id(root)]),
                     search._inner[id(root)].bank.kept_series_bytes))
    search.run(inputs, on_peaks=on_peaks)
    nblocks = len(search._blocks[id(root)])
    assert nblocks > 1
    # the first block with middles (at two levels the leaf below the root comes first)
    assert any(b > 0 for _, b in kept), "the middles' bank kept no spectra"
    start = min(i for i, b in kept if b > 0)
    first = max(b for i, b in kept if i == start)
    assert all(b == first for i, b in kept if start < i < nblocks) and start < nblocks
    assert all(0 < b <= first for i, b in kept if i == nblocks)
    assert search._inner[id(root)].bank.kept_series_bytes == 0


def _units(root):
    """The root's children as blocks must keep them: each leaf alone, each packed pair
    together."""
    batch = search_module._InnerBatch([c for c in root.children if isinstance(c, Inner)],
                                      N, True)
    by_row = {}
    for pos, child in enumerate(c for c in root.children if isinstance(c, Inner)):
        by_row.setdefault(batch.row_of[pos][0], set()).add(child.node_id)
    return ([{c.node_id} for c in root.children if isinstance(c, Leaf)]
            + [by_row[row] for row in sorted(by_row)])


def test_blocks_keep_packed_pairs_whole_and_a_budget_below_the_floor_runs_one_unit_each():
    rng = np.random.default_rng(11)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=1)
    units = _units(root)
    assert sorted(map(len, units)) == [1, 1, 2, 2]
    search = _search(root, FLOOR)
    search.run(inputs)
    assert [{c.node_id for c in block} for block in search._blocks[id(root)]] == units


def _per_template_stand_in(scale=1e6):
    """A stand-in for _held_bytes: scale bytes a template, the same at build and at end."""
    return lambda owners: int(scale) * sum(getattr(o, "n_templates", 0) for o in owners)


def test_the_measured_bytes_size_the_blocks(monkeypatch):
    """At 1 MB a template (a stand-in measurement): with a budget that holds everything, one
    block holds every unit; with a budget that holds two middles' leaf banks with the root
    batch's rows for them, the first pair of middles, measured after the leaf below the
    root, does not fit beside it and starts the next block, and every later block holds
    exactly two middles."""
    monkeypatch.setattr(search_module, "_held_bytes", _per_template_stand_in())
    rng = np.random.default_rng(12)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=1)
    search = _search(root, 1 << 50)
    search.run(inputs)
    assert [len(b) for b in search._blocks[id(root)]] == [6]
    # the root batch's correlation bank measures 0 here (no templates), so two middles'
    # leaf banks (6 templates) and their row fill the budget
    search = _search(root, 6e6 + N * 8 + 1)
    search.run(inputs)
    assert [len(b) for b in search._blocks[id(root)]] == [1, 2, 2, 1]


def _identical_middles(npairs=12):
    """A root over 2 x npairs identical middles (the same taps, each with the same leaf)."""
    rng = np.random.default_rng(43)
    middle, leaf = _real_taps(rng, 201), _complex_taps(rng, (61, 91, 121))
    middles = [Inner(middle.copy(), children=[Leaf(leaf.copy(), (61, 91, 121), node_id=i)],
                     node_id=i) for i in range(2 * npairs)]
    return Root(_spec(rng), BAND, children=middles, profile=_profile(("A",)), node_id="r")


def _pair_bytes(root, inputs):
    """What one block of one pair holds at its end, and the fixed overhead (the root batch's
    correlation bank), as a run at the floor measures them (at its third block, after the
    bank's first correlations sized its transforms' call buffers)."""
    probe = _search(root, FLOOR)
    probe.run(inputs)
    bank = probe._inner[id(root)].bank
    fixed = search_module._held_bytes([bank]) - bank.kept_series_bytes
    return probe._block_held[id(root)][2][0] - fixed, fixed


def _identical_blocks(pairs_that_fit=3):
    """The block sizes of identical middles under a budget that fits pairs_that_fit pairs
    and a quarter at the bytes a pair holds at a block's end, run twice on one search and
    once on another. (A pair holds about a fifth less when built, so the run's first block,
    sized before any block measured its calls' growth, also holds pairs_that_fit: half a
    pair spare would put that block on the edge of a fourth.)"""
    root = _identical_middles()
    inputs = _inputs(np.random.default_rng(44), ("A",), nblocks=1)
    pair, fixed = _pair_bytes(root, inputs)
    budget = fixed + (pairs_that_fit + 0.25) * pair
    out = []
    for search in (_search(root, budget), _search(root, budget)):
        for _ in range(2 if not out else 1):
            search.run(inputs)
            out.append([len(b) for b in search._blocks[id(root)]])
    return out


def test_identical_middles_take_identical_blocks_run_after_run_and_in_a_fresh_process():
    """Identical units give the same blocks every time: every block holds the pairs that
    fit -- here three -- in repeated runs, in another search, and in a fresh process."""
    import json
    import os
    import subprocess
    import sys
    sizes = _identical_blocks()
    assert all(s == 6 for s in sizes[0][:-1]) and sizes[0][-1] <= 6, sizes
    assert all(s == sizes[0] for s in sizes), sizes
    here = os.path.dirname(os.path.abspath(__file__))
    # the fresh process runs as the suite does: the fixed cost models (conftest's
    # _fixed_costs), no trials, none of the developer's MF_* settings
    env = {k: v for k, v in os.environ.items() if not k.startswith("MF_")}
    env.update(MF_AUTOTUNE="0", PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    got = subprocess.run([sys.executable, "-c",
                          "import json, fixed_costs, test_memory_budget as t\n"
                          "from _pytest.monkeypatch import MonkeyPatch\n"
                          "fixed_costs.apply(MonkeyPatch())\n"
                          "print(json.dumps(t._identical_blocks()))"],
                         cwd=here, env=env, capture_output=True, text=True, check=True)
    assert json.loads(got.stdout.strip().splitlines()[-1]) == sizes


def test_slowly_rising_tap_lengths_pack_into_few_blocks():
    """Middles whose leaves' tap lengths rise a little from one to the next, under a budget
    that holds them all: one block."""
    rng = np.random.default_rng(45)
    middles = [Inner(_real_taps(rng, 101 + 2 * i),
                     children=[Leaf(_complex_taps(rng, (61 + i, 91 + i, 121 + i)),
                                    (61 + i, 91 + i, 121 + i), node_id=i)], node_id=i)
               for i in range(16)]
    root = Root(_spec(rng), BAND, children=middles, profile=_profile(("A",)), node_id="r")
    search = _search(root, 1 << 50)
    search.run(_inputs(rng, ("A",), nblocks=1))
    assert [len(b) for b in search._blocks[id(root)]] == [16]


def test_one_odd_unit_does_not_price_the_rest():
    """A one-template leaf of long taps below the root, first, then identical middles: the
    middles are predicted at the mean bytes a template of the middles measured, so the odd
    unit does not make them run one pair a block."""
    root = _identical_middles()
    rng = np.random.default_rng(46)
    root.children.insert(0, Leaf(_complex_taps(rng, (2001,)), (2001,), node_id="odd"))
    search = HierarchicalSearch([root], 2.5, leaf_options=LEAF)   # (indexes the new child)
    del search
    root = Root(root.spectrum, root.band, children=root.children, profile=root.profile,
                node_id="r")
    inputs = _inputs(rng, ("A",), nblocks=1)
    pair, fixed = _pair_bytes(root, inputs)
    search = _search(root, fixed + 3.5 * pair)
    search.run(inputs)
    sizes = [len(b) for b in search._blocks[id(root)]]
    assert all(s == 6 for s in sizes[1:-1]) and len(sizes) <= 2 + 12 // 3, sizes


def test_the_first_unit_of_a_kind_is_measured_not_priced_at_another_kinds_bytes():
    """The review's shape: a cheap leaf below the root first, then middles whose leaf banks
    hold far more per template. The first pair of middles is built and measured rather than
    predicted at the leaf's bytes a template (far too small), so no block exceeds the
    budget."""
    rng = np.random.default_rng(1)

    def leaf(name, counts):
        return Leaf(_complex_taps(rng, counts), counts, node_id=name)
    short = leaf("direct", (31, 31, 31, 31, 31, 31))
    middles = [Inner(_real_taps(rng, c), children=[leaf(("m", c), (1501, 1801, 2001))],
                     node_id=c) for c in (101, 111, 121, 131, 141, 151, 161, 171)]
    root = Root(_spec(rng), BAND, children=[short] + middles, profile=_profile(("A",)),
                node_id="r")
    inputs = _inputs(rng, ("A",), nblocks=1)
    pair, fixed = _pair_bytes(root, inputs)
    budget = fixed + 2.5 * pair
    search = _search(root, budget)
    search.run(inputs)
    held = [total for total, _ in search._block_held[id(root)]]
    assert len(held) > 1 and all(total <= budget for total in held), (held, budget)


def test_blocks_are_sized_for_the_growth_measured_from_build_to_end(monkeypatch):
    """A stand-in measurement whose bytes triple from a unit's build to any later look (as
    banks grow at their first calls): the first block measures that growth, and every later
    block stays within the budget."""
    seen = set()

    def growing(owners):
        total = 0
        for o in owners:
            n = getattr(o, "n_templates", 0) * int(1e6)
            total += n * (3 if id(o) in seen else 1)
            seen.add(id(o))
        return total
    monkeypatch.setattr(search_module, "_held_bytes", growing)
    root = _identical_middles(npairs=6)
    budget = 3 * 6e6 * 2.5 + 3 * N * 8         # about two and a half pairs at their end size
    search = _search(root, budget)
    search.run(_inputs(np.random.default_rng(47), ("A",), nblocks=1))
    held = [total for total, _ in search._block_held[id(root)]]
    assert len(held) > 2 and all(total <= budget for total in held[1:]), (held, budget)


def test_each_kind_of_unit_is_sized_for_its_own_growth(monkeypatch):
    """A leaf below the root whose bytes do not grow, then middles whose bytes triple from a
    unit's build to any later look (a stand-in measurement): the first block measures the
    middles' growth, and every later block stays within the budget at it, while the leaf's
    growth stays its own."""
    seen = set()

    def growing(owners):
        total = 0
        for o in owners:
            n = getattr(o, "n_templates", 0)
            total += n * int(1e6) * (3 if n != 1 and id(o) in seen else 1)
            seen.add(id(o))
        return total
    monkeypatch.setattr(search_module, "_held_bytes", growing)
    middles = _identical_middles(npairs=6)
    rng = np.random.default_rng(48)
    root = Root(middles.spectrum, middles.band, profile=middles.profile, node_id="r",
                children=[Leaf(_complex_taps(rng, (61,)), (61,), node_id="direct")]
                + list(middles.children))
    budget = 3 * 6e6 * 2.5 + 3 * N * 8         # about two and a half pairs at their end size
    search = _search(root, budget)
    search.run(_inputs(rng, ("A",), nblocks=1))
    held = [total for total, _ in search._block_held[id(root)]]
    assert len(held) > 2 and all(total <= budget for total in held[1:]), (held, budget)


def test_a_taps_loader_is_called_once_a_build_and_gives_the_array_form():
    rng = np.random.default_rng(13)
    root = _two_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))
    want, _ = _peaks(_search(root, None), inputs)
    calls = {}
    leaves = list(HierarchicalSearch([root], 1.0)._leaves_below(root))
    for leaf in leaves:
        def loader(taps=leaf.taps, name=leaf.node_id):
            calls[name] = calls.get(name, 0) + 1
            return taps
        leaf.taps = loader
        leaf.complex_taps = True
    # without a budget: built once, kept for the next run
    search = _search(root, None)
    assert _peaks(search, inputs)[0] == want
    assert _peaks(search, inputs)[0] == want
    assert calls == {leaf.node_id: 1 for leaf in leaves}
    # under a budget: built for its block in every run
    calls.clear()
    search = _search(root, FLOOR)
    assert _peaks(search, inputs)[0] == want
    assert _peaks(search, inputs)[0] == want
    assert calls == {leaf.node_id: 2 for leaf in leaves}


def test_a_taps_loader_and_a_memory_budget_refuse_bad_arguments_by_name():
    rng = np.random.default_rng(14)
    taps = _complex_taps(rng, (61, 91))
    with pytest.raises(ValueError, match="complex_taps"):
        Leaf(lambda: taps, (61, 91))
    with pytest.raises(ValueError, match="complex_taps"):
        Leaf(taps, (61, 91), complex_taps=False)
    assert Leaf(taps, (61, 91), complex_taps=True).complex_taps
    assert not Leaf(taps.real.copy(), (61, 91)).complex_taps
    for bad, why in ((lambda: taps[:1], "2 rows"), (lambda: taps[0], "2 rows"),
                     (lambda: list(taps), "2 rows"), (lambda: taps, "complex_taps=False")):
        with pytest.raises(ValueError, match=why):
            Leaf(bad, (61, 91), complex_taps=False if why.startswith("complex") else True
                 ).read_taps()
    root = Root(_spec(rng), BAND, children=[Leaf(taps, (61, 91))])
    for budget in (0, -1, float("nan"), float("inf"), "1 GB", True):
        with pytest.raises(ValueError, match="memory_budget"):
            HierarchicalSearch([root], 2.0, memory_budget=budget)
    assert HierarchicalSearch([root], 2.0, memory_budget=np.int64(1 << 30)).memory_budget == 2**30


def test_a_budget_on_a_gpu_search_is_refused(monkeypatch):
    """A GPU search keeps no chunk's root output for later blocks: a budget there is refused
    by name, not run some other way."""
    gpu = search_module._parse_device("cpu")
    gpu = type(gpu)("gpu", 0, "a GPU", "vulkan")
    monkeypatch.setattr(search_module, "_parse_device", lambda device: gpu)
    rng = np.random.default_rng(15)
    root = Root(_spec(rng), BAND, children=[Leaf(_complex_taps(rng, (61,)), (61,))])
    with pytest.raises(ValueError, match="memory_budget runs on the CPU only"):
        HierarchicalSearch([root], 2.0, memory_budget=1 << 30)
    assert HierarchicalSearch([root], 2.0).memory_budget is None


def test_without_a_budget_peaks_come_chunk_by_chunk_in_walk_order():
    """The order on main: per chunk, the leaf directly below the root, then each middle's
    leaf in row order (by tap count: 111, 131 | 171, 201 | 251)."""
    rng = np.random.default_rng(16)
    root = _two_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))
    _, order = _peaks(_search(root, None), inputs)
    walk = ["direct"] + [("leaf", c) for c in (111, 131, 171, 201, 251)]
    assert order == [(name, k) for k in range(3) for name in walk]


def test_under_a_budget_peaks_come_block_by_block_in_walk_order():
    """Block by block, each over every chunk, the leaves of each block in walk order."""
    rng = np.random.default_rng(16)
    root = _two_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))
    _, order = _peaks(_search(root, FLOOR), inputs)
    blocks = [["direct"], [("leaf", 111), ("leaf", 131)], [("leaf", 171), ("leaf", 201)],
              [("leaf", 251)]]
    assert order == [(name, k) for block in blocks for k in range(3) for name in block]


def test_after_a_trial_locks_the_losing_layouts_plans_are_freed_without_the_collector(
        monkeypatch, tmp_path):
    """Without a budget: the compiled steps a batch's banks keep must not hold the plans of
    the layouts their joint trial lost. From the first call after the trial locks, every
    plan the banks no longer hold is unreachable, with the collector off. The trial is
    afforded whatever the machine and earlier tests: an empty cost file of its own, a
    call's wall time fixed (_trials_on) and every step affordable."""
    from matchedfilter import _choice
    from test_leaf_steps import _bank
    _trials_on(monkeypatch)
    monkeypatch.setenv("MF_COST_FILE", str(tmp_path / "costs.json"))
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    rng = np.random.default_rng(23)
    banks = [_bank(rng, binsize=500), _bank(rng, complex_taps=True, binsize=500)]
    S = 1 << 17
    seen = []

    def note_plans():
        for bank in banks:
            snaps = [s for s in (bank.__dict__.get("_layouts") or ()) if s is not None]
            for groups in [bank._groups] + [s.get("_built") or () for s in snaps]:
                for g in groups:
                    plan = g.__dict__.get("_plan")
                    if plan is not None and not any(r() is plan for r in seen):
                        seen.append(weakref.ref(plan))
    gc.collect()
    gc.disable()
    try:
        # calls until the trial has locked, and one more
        after = None
        for _ in range(200):
            x = rng.standard_normal(S).astype(np.float32)
            note_plans()
            TimeDomainFilterBank.filter_series_many(
                [(b, x, dict(windows=slice(3001, S - 2999), binsize=500)) for b in banks])
            if after is not None:
                break
            if not any(getattr(b, "_in_trial", False) for b in banks):
                after = True
        assert after, "no trial locked"
        # what the banks hold: their groups' plans, and any layout they keep for a later arm
        held = set()
        for bank in banks:
            snaps = [s for s in (bank.__dict__.get("_layouts") or ()) if s is not None]
            for groups in [bank._groups] + [s.get("_built") or () for s in snaps]:
                held.update(id(g.__dict__.get("_plan")) for g in groups)
        assert len(seen) > len(held), "the trial built no other layout"
        kept = [p for p in (r() for r in seen) if p is not None and id(p) not in held]
        assert kept == [], [sorted({type(o).__name__ for o in gc.get_referrers(p)})
                             for p in kept]
    finally:
        gc.enable()


class _Stop(Exception):
    pass


@pytest.mark.parametrize("error", [_Stop, KeyboardInterrupt], ids=["exception", "interrupt"])
def test_a_run_a_hook_stops_leaves_nothing_and_a_rerun_gives_fresh_peaks(error):
    """A hook raises in the second block of a run under a budget. With the collector off,
    nothing of the run is held after it -- no leaf bank, no root output, no kept spectra --
    and the same search run again on other data gives the peaks of a fresh search."""
    rng = np.random.default_rng(31)
    root = _two_levels(rng, ("A", "B"))
    first, second = _inputs(rng, ("A", "B")), _inputs(np.random.default_rng(32), ("A", "B"))
    want, _ = _peaks(_search(root, None), second)
    search = _search(root, FLOOR)
    banks = []

    def on_peaks(ctx):
        banks.extend(weakref.ref(b) for b in search._leaf_banks.values())
        if ctx.leaf.node_id == ("leaf", 171) and ctx.chunk == 1:
            raise error("stop")
    gc.collect()
    gc.disable()
    try:
        with pytest.raises(error):
            search.run(first, on_peaks=on_peaks)
        assert banks and all(b() is None for b in banks)
        assert not search._leaf_banks and not search._root_outs
        assert search._inner[id(root)].bank.kept_series_bytes == 0
    finally:
        gc.enable()
    got, _ = _peaks(search, second)
    assert len(want) > 20 and got == want


def test_keeping_a_series_again_drops_what_was_kept_of_it():
    """A series rewritten in place and kept again is transformed anew: the bank never reads
    spectra kept of contents it no longer holds."""
    rng = np.random.default_rng(33)
    rows = np.stack([_real_taps(rng, c) for c in (301, 301, 301)])
    bank = TimeDomainFilterBank(rows, engine="corr", device="cpu")
    x = rng.standard_normal(N).astype(np.float32)
    out = np.zeros((1, N), np.complex64)
    bank.keep_series(x)
    bank.correlate_series(x, out=out, templates=[1])
    x[:] = rng.standard_normal(N).astype(np.float32)       # rewritten, as a next run would
    bank.keep_series(x)
    bank.correlate_series(x, out=out, templates=[1])
    fresh = TimeDomainFilterBank(rows, engine="corr", device="cpu")
    want = np.zeros((1, N), np.complex64)
    fresh.correlate_series(x, out=want, templates=[1])
    assert np.array_equal(out, want)
    bank.release_series()


def test_reading_another_blocks_middle_under_a_budget_raises_a_clear_error():
    """Without a budget a hook reads any middle of the chunk; under one, a middle of another
    block has no series, and asking for it says so by name."""
    rng = np.random.default_rng(35)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=1)
    middles = [c for c in root.children if isinstance(c, Inner)]

    def read_every_middle(ctx):
        for m in middles:
            ctx.series("A", node=m)
    _search(root, None).run(inputs, on_peaks=read_every_middle)
    with pytest.raises(ValueError, match="under a memory budget"):
        _search(root, FLOOR).run(inputs, on_peaks=read_every_middle)


def test_under_a_budget_windows_is_asked_about_a_chunk_when_the_first_block_reaches_it():
    """The first block asks windows about chunk k after its hooks for chunk k - 1 and before
    those for chunk k; later blocks ask nothing."""
    rng = np.random.default_rng(36)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=3)
    search = _search(root, FLOOR)
    events = []

    def windows(leaf, chunk, channel, extra):
        events.append(("windows", len(search._blocks[id(root)]), chunk))
        return None
    search.run(inputs, windows=windows,
               on_peaks=lambda ctx: events.append(("peaks", len(search._blocks[id(root)]),
                                                   ctx.chunk)))
    asked = [e for e in events if e[0] == "windows"]
    assert {e[1] for e in asked} == {1}
    for k in range(3):
        first_ask = events.index(next(e for e in asked if e[2] == k))
        hooks = [i for i, e in enumerate(events) if e[0] == "peaks" and e[1] == 1]
        assert all(i < first_ask for i in hooks if events[i][2] < k)
        assert all(i > first_ask for i in hooks if events[i][2] >= k)


def test_freeing_layouts_without_a_plan_notes_no_release():
    """Only a plan actually let go makes the next call sweep every memo of compiled steps:
    freeing layouts whose groups made no plan (or none at all) notes nothing."""
    from matchedfilter import _steps, time_domain
    from test_leaf_steps import _bank
    bank = _bank(np.random.default_rng(37))
    before = _steps._RELEASES[0]
    time_domain._free_layouts([])
    time_domain._free_layouts([{"_built": [g for g in bank._groups
                                            if g.__dict__.get("_plan") is None]}])
    assert _steps._RELEASES[0] == before


def test_compiled_steps_of_a_layout_the_bank_may_run_again_are_not_stale():
    """Steps whose bank is on another layout now are not valid for a call, but they name
    only plans the bank still holds (a candidate its trial may run again), so a sweep keeps
    them; once the bank lets that layout go they are stale."""
    from matchedfilter import _steps
    from test_leaf_steps import _bank
    rng = np.random.default_rng(38)
    bank = _bank(rng)
    bank.filter_series(rng.standard_normal(1 << 17).astype(np.float32))
    compiled = next(iter(bank.__dict__["_compiled_steps"].values()))
    assert _steps._steps_valid(compiled) and not _steps._steps_stale(compiled)
    d = bank.__dict__
    saved = d.get("_built"), d.get("_layouts")
    try:
        d["_layouts"] = [{"_built": saved[0]}]        # the layout kept as a candidate
        d["_built"] = []                             # the bank on another one now
        assert not _steps._steps_valid(compiled)
        assert not _steps._steps_stale(compiled)
        d["_layouts"] = None                         # the candidate let go
        assert _steps._steps_stale(compiled)
    finally:
        d["_built"], d["_layouts"] = saved


def test_a_trial_charges_a_bank_built_where_a_freed_one_was(monkeypatch):
    """A trial charges each sampled bank's candidate layouts once. A bank built after another
    was freed may take its address (its id()), as a budget's blocks do; it is charged too.
    (Here every id() in _banktrial is the same, as if each bank took the last one's place.)"""
    from types import SimpleNamespace
    from matchedfilter import _banktrial

    class Bank:
        def __init__(self):
            self._arm_setup = {1: 0.25}

    class Choice:
        def __init__(self):
            self.charged = []

        def charge(self, v):
            self.charged.append(v)
    monkeypatch.setattr(_banktrial, "id", lambda obj: 1, raising=False)
    tr, ch = SimpleNamespace(), Choice()
    first = Bank()
    tr._prepared = [weakref.ref(first)]
    _banktrial._charge_steps(tr, ch)
    second = Bank()
    tr._prepared = [weakref.ref(second)]
    _banktrial._charge_steps(tr, ch)
    assert ch.charged == [0.25, 0.25]


def test_a_block_a_call_names_twice_is_kept_once():
    """A correlation whose block layout names a start twice, not next to each other, keeps
    that block once."""
    rng = np.random.default_rng(40)
    rows = np.stack([_real_taps(rng, 101) for _ in range(3)])
    bank = TimeDomainFilterBank(rows, engine="corr", device="cpu", fft_lengths=(1024,))
    group = bank._groups[0]
    cplan = group.get_correlation_plan()
    plan = cplan._continuous_plan()
    lo, hi = cplan.valid
    x = rng.standard_normal(1 << 14).astype(np.float32)
    plan.keep_series(x)
    starts = np.array([0, 4096, 0], dtype=np.uintp)
    out = np.zeros((1, len(x)), np.complex64)
    plan.correlate_series_continuous_real(x, starts, lo, hi, 1, 1, out)
    assert plan.kept_bytes() == 2 * 8 * group.n
    plan.release_series()


def test_several_roots_under_a_budget_give_the_peaks_of_no_budget_run_after_run():
    """Two roots in one search: each runs its own blocks, and the search run twice gives the
    peaks of a search without a budget both times."""
    rng = np.random.default_rng(41)
    roots = [_two_levels(rng, ("A", "B")), _three_levels(rng, ("A", "B"))]
    for i, root in enumerate(roots):
        root.node_id = ("root", i)
    inputs = _inputs(rng, ("A", "B"))

    def search(budget):
        return HierarchicalSearch(roots, threshold=2.5, context=64, leaf_options=LEAF,
                                  memory_budget=budget)
    want, _ = _peaks(search(None), inputs, on_series=_envelope)
    budgeted = search(FLOOR)
    assert _peaks(budgeted, inputs, on_series=_envelope)[0] == want
    assert _peaks(budgeted, inputs, on_series=_envelope)[0] == want
    assert all(len(budgeted._blocks[id(r)]) > 1 for r in roots)


def test_a_budget_with_the_joint_trial_open_across_blocks(monkeypatch, tmp_path):
    """With joint trials on and more rounds to play than the first block has chunks, the
    first block's leaf banks run in the trial's rounds (the walk, not one table) and the
    trial is still open when it ends: the run settles it (RunTrials), so later blocks'
    banks are built out of trial. Every leaf is searched once a chunk and channel, and no
    bank is alive after the run, with the collector off. Whether the trial is afforded
    does not depend on the machine or on earlier tests: an empty cost file of its own, a
    call's wall time fixed (_trials_on) and every step affordable."""
    from matchedfilter import _choice
    _trials_on(monkeypatch, rounds="50")
    monkeypatch.setenv("MF_COST_FILE", str(tmp_path / "costs.json"))
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    rng = np.random.default_rng(42)
    root = _three_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"), nblocks=6)
    refs = _counting_banks(monkeypatch)
    search = _search(root, FLOOR)
    in_trial, calls = [], {}

    def on_peaks(ctx):
        in_trial.append((len(search._blocks[id(root)]),
                         sum(1 for b in search._leaf_banks.values()
                             if getattr(b, "_in_trial", False))))
        calls[(ctx.leaf.node_id, ctx.chunk)] = calls.get((ctx.leaf.node_id, ctx.chunk), 0) + 1
    gc.collect()
    gc.disable()
    try:
        search.run(inputs, on_peaks=on_peaks)
        assert {block for block, n in in_trial if n} == {1}, in_trial
        assert set(calls.values()) == {1} and len(calls) == 8 * 6
        assert all(r() is None for r in refs)
    finally:
        gc.enable()


def test_a_hook_running_the_same_budgeted_search_again_is_refused():
    """A hook that runs the same search again would rewrite the outer run's root outputs
    and release its state under a budget: refused by name. Without a budget it is allowed
    (and exact)."""
    rng = np.random.default_rng(48)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=2)
    for budget in (None, FLOOR):
        search = _search(root, budget)
        nested = []

        def on_peaks(ctx):
            if not nested:
                nested.append(1)
                search.run(inputs)
        if budget is None:
            search.run(inputs, on_peaks=on_peaks)
        else:
            with pytest.raises(RuntimeError, match="memory budget"):
                search.run(inputs, on_peaks=on_peaks)
            search.run(inputs)                        # usable again afterwards


def test_a_middle_without_series_is_told_apart_from_another_blocks_middle():
    """Under a budget a hook asking for a middle's series is told why there is none: the
    middle's own leaves have no window in the chunk (the same as without a budget), or it is
    a middle of another block."""
    rng = np.random.default_rng(49)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=1)
    by_id = {c.node_id: c for c in root.children if isinstance(c, Inner)}

    def windows(leaf, chunk, channel, extra):
        return [] if leaf.node_id == ("leaf", 111) else None    # 111 pairs with 131

    def read(node):
        def on_peaks(ctx):
            if ctx.leaf.node_id == ("leaf", 131):
                ctx.series("A", node=node)
        return on_peaks
    for budget in (None, FLOOR):
        with pytest.raises(ValueError, match="none of its leaves has a window"):
            _search(root, budget).run(inputs, windows=windows, on_peaks=read(by_id[111]))
    with pytest.raises(ValueError, match="another block"):
        _search(root, FLOOR).run(inputs, windows=windows, on_peaks=read(by_id[251]))


def _held_at_block_ends(search, root, inputs):
    """Run search, measuring from the hooks, after each block's last hook, everything its
    leaf banks and the inner batches hold -- the root batch's correlation bank and slots
    among them -- less the root outputs' spectra the bank keeps (outside the budget): one
    Tally, independent of the search's own accounting. Returns one figure per block."""
    from matchedfilter import _held
    ends = {}

    def on_peaks(ctx):
        tally = _held.Tally()
        for bank in search._leaf_banks.values():
            tally.owned(bank)
        for batch in search._inner.values():
            tally.owned(batch)
        kept = search._inner[id(root)].bank.kept_series_bytes if id(root) in search._inner else 0
        ends[len(search._blocks[id(root)])] = tally.total - kept
    search.run(inputs, on_peaks=on_peaks)
    return [ends[i + 1] for i in range(len(search._blocks[id(root)]))]


def test_what_a_block_holds_at_its_end_is_measured_there_and_within_its_bound():
    """A leaf below the root first, then long middles with small leaves: the middles'
    correlation bank grows within the first middle block (its transforms' call-sized
    buffers). Each
    block's recorded bytes equal an independent measurement at its end (the bank as it is
    then, not as it was when the block started), and stay within the recorded bound."""
    rng = np.random.default_rng(51)
    middle, leaf = _real_taps(rng, 3001), _complex_taps(rng, (31,))
    root = Root(_spec(rng), BAND, children=[Leaf(_complex_taps(rng, (31,)), (31,), node_id="d")] + [
        Inner(middle.copy(), children=[Leaf(leaf.copy(), (31,), node_id=i)], node_id=i)
        for i in range(48)], profile=_profile(("A",)), node_id="r")
    inputs = _inputs(rng, ("A",), nblocks=1)
    pair, fixed = _pair_bytes(root, inputs)
    for pairs in (2.1, 3.1, 4.1):
        search = _search(root, fixed + pairs * pair)
        for _ in range(2):
            measured = _held_at_block_ends(search, root, inputs)
            recorded = search._block_held[id(root)]
            assert [held for held, _ in recorded] == measured, (recorded, measured)
            assert all(m <= bound for m, (_, bound) in zip(measured, recorded)), recorded


def test_every_block_counts_the_middles_correlation_bank():
    """The root batch's correlation bank (every middle's spectra) is held by every block and
    counted in each: with long middles and small leaves the bank outweighs a pair's leaf
    banks, and a budget of the bank and two and a half pairs runs two pairs a block (not
    the many a budget that forgot the bank would)."""
    rng = np.random.default_rng(51)
    middle, leaf = _real_taps(rng, 3001), _complex_taps(rng, (31,))
    root = Root(_spec(rng), BAND, children=[
        Inner(middle.copy(), children=[Leaf(leaf.copy(), (31,), node_id=i)], node_id=i)
        for i in range(48)], profile=_profile(("A",)), node_id="r")
    inputs = _inputs(rng, ("A",), nblocks=1)
    pair, fixed = _pair_bytes(root, inputs)
    assert fixed > 2 * pair
    search = _search(root, fixed + 2.5 * pair)
    measured = _held_at_block_ends(search, root, inputs)
    sizes = [len(b) for b in search._blocks[id(root)]]
    assert [held for held, _ in search._block_held[id(root)]] == measured
    assert all(m > fixed for m in measured)
    assert all(size <= 4 for size in sizes) and len(sizes) >= 6, (sizes, pair, fixed)


def _trials_on(monkeypatch, rounds="2"):
    """Joint trials on, from a clean store, with the wall time of a call fixed at 1 s (so a
    trial's stake is its calls to come, whatever the machine)."""
    import matchedfilter as mf
    from matchedfilter import _banktrial
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    monkeypatch.setenv("MF_TRIAL_ROUNDS", rounds)
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    monkeypatch.setattr(_banktrial, "_call_wall", lambda tr, device: 1.0)
    mf.clear_autotune_cache()


def _first_stake(monkeypatch, root, inputs, budget):
    """The first stake a trial of the search's leaf banks weighs, from a clean trial store."""
    import matchedfilter as mf
    from matchedfilter import _banktrial
    mf.clear_autotune_cache()
    stakes = []
    stake = _banktrial._bank_stake

    def recording(tr, banks, here):
        stakes.append(stake(tr, banks, here))
        return stakes[-1]
    monkeypatch.setattr(_banktrial, "_bank_stake", recording)
    _search(root, budget).run(inputs)
    monkeypatch.setattr(_banktrial, "_bank_stake", stake)
    return next(s for s in stakes if s is not None)


def test_a_budgets_trial_stakes_the_calls_of_the_whole_run(monkeypatch):
    """The first block (one leaf) decides its key's trial with the stake of every leaf of the
    key over the run -- the stake the unbudgeted search's first batch weighs -- not its own
    block's calls."""
    _trials_on(monkeypatch)
    rng = np.random.default_rng(52)
    root = _two_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"))
    unbudgeted = _first_stake(monkeypatch, root, inputs, None)
    assert unbudgeted == 6 * 3 * 2                   # six leaves, three chunks, two channels
    assert _first_stake(monkeypatch, root, inputs, FLOOR) == unbudgeted


def test_a_later_leafs_calls_count_under_the_key_its_own_bank_joins(monkeypatch):
    """RunTrials.later_calls counts a later leaf's calls under the trial key the leaf's own
    bank reports: its block sizes from its own tap counts (taps longer than the largest
    block a bank may choose widen its choice) and its own series, whichever bank stands for
    the key."""
    from matchedfilter import _banktrial
    _trials_on(monkeypatch)
    rng = np.random.default_rng(56)
    reference = _profile(("A",))[0]
    leaves, banks = [], []
    for counts in ((61, 91), (700,), (3000, 3100), (5000,), (9000,)):
        for analytic in (False, True):
            for complex_taps in (False, True):
                taps = (_complex_taps(rng, counts) if complex_taps else
                        np.stack([np.pad(_real_taps(rng, c), (0, max(counts) - c))
                                  for c in counts]))
                bank = TimeDomainFilterBank(taps, counts, threshold=1.0, analytic=analytic,
                                            **LEAF)
                bank.set_reference(reference, delta_f=1.0)
                leaves.append((np.asarray(counts), analytic, complex_taps, 1))
                banks.append(bank)
    keys = [_banktrial._trial_key(b) for b in banks]
    assert len(set(keys)) > 2, keys                  # the spread reaches several keys
    run = _banktrial.RunTrials()
    run.later = leaves
    for bank, key in zip(banks, keys):
        assert run.later_calls(bank) == keys.count(key), key


@pytest.mark.parametrize("analytic", ["absent", None, False, True])
def test_the_run_takes_a_leafs_series_as_its_bank_does(analytic):
    """Whether a leaf's bank reads an analytic series, as the run counts its later leaves
    (_leaf_analytic), is what the bank is built with: leaf_options' value where it gives one
    (None as False), else analytic for real taps below a quadrature filter."""
    rng = np.random.default_rng(57)

    def real_leaf(name):
        return Leaf(np.stack([_real_taps(rng, 61)]), (61,), lags=[0], node_id=name)
    below_quadrature, below_real = real_leaf("q"), real_leaf("r")
    root = Root(_spec(rng), BAND, profile=_profile(("A",)), node_id="root", children=[
        Inner(_complex_taps(rng, (151,))[0], children=[below_quadrature], node_id="quad"),
        Inner(_real_taps(rng, 131), children=[below_real], node_id="real")])
    options = dict(LEAF) if analytic == "absent" else dict(LEAF, analytic=analytic)
    search = HierarchicalSearch([root], threshold=2.5, context=64, leaf_options=options)
    for leaf in (below_quadrature, below_real):
        assert search._leaf_analytic(leaf) == search.leaf_bank(root, leaf).analytic


def _record_tables_and_trials(monkeypatch, search, root):
    """Per block (numbered from 1): whether each chunk ran as one table, and whether each
    leaf bank was built in its trial (a block's banks are built before it is numbered: the
    count of blocks so far, plus one)."""
    tables, in_trial = {}, {}
    as_table = HierarchicalSearch._chunks_as_table
    leaf_bank = HierarchicalSearch.leaf_bank

    def table(self, r):
        got = as_table(self, r)
        tables.setdefault(len(self._blocks.get(id(root), ())), []).append(got)
        return got

    seen = []

    def bank(self, r, leaf, channel=None):
        b = leaf_bank(self, r, leaf, channel)
        if not any(o() is b for o in seen):          # as built
            seen.append(weakref.ref(b))
            in_trial.setdefault(len(self._blocks.get(id(root), ())) + 1, set()).add(
                bool(getattr(b, "_in_trial", False)))
        return b
    monkeypatch.setattr(HierarchicalSearch, "_chunks_as_table", table)
    monkeypatch.setattr(HierarchicalSearch, "leaf_bank", bank)
    return tables, in_trial


def test_after_a_refusal_later_blocks_are_built_out_of_trial_and_run_on_the_table(monkeypatch):
    """A trial the run cannot afford is refused in the first block. The refusal settles the
    key for the run: the later blocks' banks are built on the default, out of trial, and
    every chunk of theirs runs as one table from the first."""
    from matchedfilter import _choice
    _trials_on(monkeypatch)
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: False)
    rng = np.random.default_rng(53)
    root = _two_levels(rng, ("A",))
    search = _search(root, FLOOR)
    tables, in_trial = _record_tables_and_trials(monkeypatch, search, root)
    search.run(_inputs(rng, ("A",)))
    assert in_trial[1] == {True}                     # the first block's bank asked
    later = [b for b in tables if b > 1]
    assert later and all(in_trial[b] == {False} for b in later), in_trial
    assert all(all(tables[b]) for b in later), tables
    assert search._trial_run is None                 # nothing kept after the run


def _count_candidate_builds(monkeypatch, search, root):
    """Per block, the candidate layouts (rank 1 and up) the leaf banks built."""
    built = {}
    setup_of = TimeDomainFilterBank._setup_of

    def counting(self, r, began):
        if r:
            block = len(search._blocks.get(id(root), ()))
            built[block] = built.get(block, 0) + 1
        return setup_of(self, r, began)
    monkeypatch.setattr(TimeDomainFilterBank, "_setup_of", counting)
    return built


def test_a_trial_begun_in_one_block_is_not_prepared_again_in_the_next(monkeypatch):
    """A trial the run affords begins in the first block and, with more rounds to play than
    the block has chunks, has not decided when the block ends: later blocks' banks run the
    default rather than join the rounds, so no later block builds candidate layouts."""
    from matchedfilter import _choice
    _trials_on(monkeypatch, rounds="50")
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    rng = np.random.default_rng(54)
    root = _two_levels(rng, ("A",))
    search = _search(root, FLOOR)
    built = _count_candidate_builds(monkeypatch, search, root)
    search.run(_inputs(rng, ("A",)))
    assert built and set(built) == {1}, built


def test_a_budget_builds_no_more_candidate_layouts_than_no_budget(monkeypatch):
    """With every trial step affordable and rounds left over, the budgeted run builds no more
    candidate layouts than the unbudgeted one (which prepares the banks its rounds sample)."""
    from matchedfilter import _choice
    _trials_on(monkeypatch, rounds="50")
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)
    rng = np.random.default_rng(55)
    root = _two_levels(rng, ("A",))
    inputs = _inputs(rng, ("A",), nblocks=1)
    totals = {}
    for budget in (None, FLOOR):
        import matchedfilter as mf
        mf.clear_autotune_cache()
        search = _search(root, budget)
        # the counter for this run alone (the fixtures' patches stay)
        with monkeypatch.context() as patch:
            built = _count_candidate_builds(patch, search, root)
            search.run(inputs)
        totals[budget] = sum(built.values())
    assert 0 < totals[FLOOR] <= totals[None], totals


def test_finished_middle_groups_release_kept_series_before_later_groups():
    """With middle filters across multiple FFT block-length groups, finished groups release
    their kept root spectra as soon as later blocks need only subsequent groups, while
    still giving bit-exact peaks relative to no budget."""
    rng = np.random.default_rng(56)
    # 24 short-tap middles (12 packed rows) and 4 long-tap middles (2 packed rows)
    # so root_batch.bank splits into two distinct FFT block-length groups.
    counts = [31] * 24 + [4501] * 4
    middles = [
        Inner(_real_taps(rng, c),
              children=[Leaf(_complex_taps(rng, (61, 91)), (61, 91), node_id=("leaf", i))],
              node_id=i)
        for i, c in enumerate(counts)
    ]
    root = Root(_spec(rng), BAND, children=middles, profile=_profile(("A",)), node_id="r")
    inputs = _inputs(rng, ("A",), nblocks=2)
    want, _ = _peaks(_search(root, None), inputs)

    search = _search(root, FLOOR)
    got, group_kept = set(), []

    def on_peaks(ctx):
        for ch in ctx.channels:
            p = ctx.peaks[ch]
            for t, s, v in zip(p.template_indices.tolist(), p.sample_indices.tolist(),
                               p.snr.tolist()):
                got.add(("peak", ctx.leaf.node_id, ctx.chunk, ch, t, s, v))
        bank = search._inner[id(root)].bank
        per_group = []
        for g in bank._groups:
            mf = getattr(g.__dict__.get("_corr_plan"), "_mf", None)
            per_group.append(int(mf.kept_bytes()) if mf is not None else 0)
        group_kept.append((len(search._blocks[id(root)]), per_group))

    search.run(inputs, on_peaks=on_peaks)
    assert got == want
    assert len(group_kept[0][1]) >= 2
    # Never hold kept spectra in both group 0 and group 1 at the same time
    assert all(sum(1 for b in per if b > 0) <= 1 for _, per in group_kept), group_kept
    assert search._inner[id(root)].bank.kept_series_bytes == 0


@pytest.mark.parametrize("budget", [None, FLOOR], ids=["no-budget", "floor"])
def test_block_input_psds_divides_in_band_without_mutating_spectra(budget):
    """BlockInput(..., psds=...) divides each block's spectrum by its PSD over root.band
    when computing root outputs, tolerating zero PSD outside root.band and leaving caller
    spectra untouched."""
    rng = np.random.default_rng(57)
    root = _two_levels(rng, ("A", "B"))
    raw = {ch: [_spec(rng) for _ in range(2)] for ch in ("A", "B")}
    orig = {ch: [s.copy() for s in raw[ch]] for ch in raw}
    psds = {}
    ref = {}
    k0, k1 = BAND
    for ch in raw:
        psds[ch], ref[ch] = [], []
        for s in raw[ch]:
            p = rng.uniform(0.5, 2.5, size=len(s)).astype(np.float32)
            p[:k0] = 0.0
            p[k1:] = 0.0
            psds[ch].append(p)
            div = np.zeros_like(s)
            np.divide(s[k0:k1], p[k0:k1], out=div[k0:k1])
            ref[ch].append(div)

    inputs_ref = {
        ch: BlockInput(ref[ch], [VALID] * 2,
                       root_scale=lambda _r, _b, j=j: 200.0 * (1.0 + 0.5 * j) / N)
        for j, ch in enumerate(("A", "B"))
    }
    inputs_psd = {
        ch: BlockInput(raw[ch], [VALID] * 2,
                       root_scale=lambda _r, _b, j=j: 200.0 * (1.0 + 0.5 * j) / N,
                       psds=psds[ch])
        for j, ch in enumerate(("A", "B"))
    }
    want, _ = _peaks(_search(root, None), inputs_ref)
    got, _ = _peaks(_search(root, budget), inputs_psd)
    assert got == want
    for ch in raw:
        for s_now, s_orig in zip(raw[ch], orig[ch]):
            assert np.array_equal(s_now, s_orig)


def test_tight_budget_streams_chunks_without_accumulating_root_outputs_or_kept_series():
    """With a tight budget over many chunks, cross-block root outputs and kept spectra are not
    accumulated (O(1) transient root buffers), idle mappings are cleared before chunk 0 peaks,
    and results match unbudgeted runs."""
    from matchedfilter import _core

    rng = np.random.default_rng(58)
    root = _two_levels(rng, ("A", "B"))
    inputs = _inputs(rng, ("A", "B"), nblocks=6)
    want, _ = _peaks(_search(root, None), inputs, on_series=_envelope)

    search = _search(root, FLOOR)
    got = set()
    kept_bytes = []
    root_out_counts = []
    idle_bytes = []
    series_chunks, done_chunks = [], []

    def on_peaks(ctx):
        for ch in ctx.channels:
            p = ctx.peaks[ch]
            for t, s, v in zip(p.template_indices.tolist(), p.sample_indices.tolist(),
                               p.snr.tolist()):
                got.add(("peak", ctx.leaf.node_id, ctx.chunk, ch, t, s, v))
        kept_bytes.append(search._inner[id(root)].bank.kept_series_bytes)
        root_out_counts.append(len([k for k in search._root_outs if k[0] == id(root)]))
        idle_bytes.append(_core.map_stats()[3])

    search.run(
        inputs,
        on_series=lambda ctx: series_chunks.append(ctx.chunk) or _envelope(ctx),
        on_peaks=on_peaks,
        on_chunk=lambda ctx: done_chunks.append(ctx.chunk),
    )
    assert got == want
    assert len(search._blocks[id(root)]) > 1
    assert series_chunks == list(range(6))
    assert done_chunks == list(range(6))
    assert kept_bytes and max(kept_bytes) == 0
    assert root_out_counts and max(root_out_counts) == 2
    assert idle_bytes and max(idle_bytes) == 0


def test_tls_survivor_scratch_does_not_grow_plan_held_bytes_and_matches_flat():
    """Transient survivor/direct-refine buffers live in TLS, leaving plan bytes flat across
    1-, 2-, and 3-tier chains and matching flat filtering."""
    from matchedfilter import HierarchicalFilter, MatchedFilter, _core
    from matchedfilter.time_domain import _tap_spectra

    rng = np.random.default_rng(59)
    n, nt, nd, bs = 1024, 32, 4, 256
    taps = rng.standard_normal((nt, 96)).astype(np.float32)
    counts = np.full(nt, 96, dtype=np.int64)
    spectra = np.zeros((nt, n), dtype=np.complex64)
    _tap_spectra(taps, counts, n, 1.0, False, spectra)
    ref = rng.uniform(0.5, 1.5, size=n).astype(np.float32)
    # Inject strong signals into every block so hundreds of survivors exercise all TLS buffers
    x = rng.standard_normal(nd * n).astype(np.float32)
    for d in range(nd):
        x[d * n + 400 : d * n + 496] += 4.0 * taps[d % nt]
    data = np.stack([np.fft.fft(x[d * n : (d + 1) * n]).astype(np.complex64) for d in range(nd)])
    flat = MatchedFilter(n, ndata=nd, ntemplates=nt, device="cpu")
    flat.set_templates(spectra)
    flat.set_data(data)
    want_i, want_v = flat.run(binsize=bs, threshold=4.5, window=(96, n - 96), raw=True)
    want_i, want_v = want_i.copy(), want_v.copy()

    for chain in ((128,), (64, 256), (64, 128, 256)):
        hmf = HierarchicalFilter(n, ndata=nd, ntemplates=nt, snr=4.5, fd=1e-4, chain=chain, device="cpu")
        hmf.set_reference(ref)
        hmf.set_templates(spectra)
        hmf.set_taps(taps, counts)
        hmf.set_data(data)
        got_i, got_v = hmf.run(binsize=bs, threshold=4.5, window=(96, n - 96), raw=True)
        got_i, got_v = got_i.copy(), got_v.copy()
        held0 = search_module._held_bytes([hmf])
        # Repeat at low threshold so every pair fires into fire_d/fire_t/dfd/dft/dir_sub
        hmf.run(binsize=bs, threshold=1.0, window=(96, n - 96), raw=True)
        assert search_module._held_bytes([hmf]) == held0
        # High-SNR peaks should match flat output across every chain depth
        hi = np.abs(want_v) >= 6.0
        assert np.any(hi)
        assert np.array_equal(got_i[hi], want_i[hi])
        assert np.allclose(got_v[hi], want_v[hi], atol=1e-4)
        del hmf

    _core.trim_caches()


@pytest.mark.parametrize("q15", [False, True], ids=["float-gates", "q15-screen"])
@pytest.mark.parametrize("chain", [(128,), (64, 256), (64, 128, 256)], ids=["1", "2", "3"])
def test_a_configured_plan_holds_what_its_runs_read(chain, q15):
    """A hierarchical plan, configured, holds what its runs read (_core.HMF.reserve): a run
    with every pair firing (every gate path and the direct refine) adds to its compiled plan
    only its call's peak table (rows times bins) and the few kilobytes of buffers sized by
    the call (the transforms' bin accumulators, the gate kernels' peak buffers) -- not the
    gate tiers' copies, 100 to 230 kB here with the Q15 screen when made on first use."""
    import ctypes
    from matchedfilter import HierarchicalFilter
    from matchedfilter.time_domain import _tap_spectra

    class Peak(ctypes.Structure):               # ap_peak
        _fields_ = [("index", ctypes.c_long), ("re", ctypes.c_float),
                    ("im", ctypes.c_float), ("magnitude", ctypes.c_float)]
    rng = np.random.default_rng(60)
    n, nt, nd, bs = 1024, 32, 4, 256
    taps = rng.standard_normal((nt, 96)).astype(np.float32)
    counts = np.full(nt, 96, dtype=np.int64)
    spectra = np.zeros((nt, n), dtype=np.complex64)
    _tap_spectra(taps, counts, n, 1.0, False, spectra)
    data = np.fft.fft(rng.standard_normal((nd, n))).astype(np.complex64)
    hmf = HierarchicalFilter(n, ndata=nd, ntemplates=nt, snr=4.5, fd=1e-4, chain=chain,
                             device="cpu")
    hmf.set_reference(rng.uniform(0.5, 1.5, size=n).astype(np.float32))
    hmf.set_templates(spectra)
    hmf.set_taps(taps, counts)
    hmf.set_data(data)
    hmf.use_arm("q15=%d" % q15)
    window = (96, n - 96)
    plan = hmf._execution_plan()
    held = plan.nbytes
    hmf.run(binsize=bs, threshold=0.0, window=window, raw=True)
    table = nd * nt * hmf.nbins(bs, window) * ctypes.sizeof(Peak)
    assert 0 <= plan.nbytes - held - table <= 8 << 10, (plan.nbytes - held, table)
