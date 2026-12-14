"""A bank's nbytes is the bytes it holds: its arrays and what its compiled plans allocated.

The compiled plans count every block they own as the allocator sizes it, so on glibc the
heap a plan or a bank gives back when deleted is what nbytes said it held.
"""
import ctypes
import ctypes.util
import gc
import sys

import numpy as np
import pytest

from matchedfilter import TimeDomainFilterBank, _core

DELTA_F = 1.0 / 16
FREQ = np.arange(16385) * DELTA_F
POWER = np.where(FREQ > 20.0, np.maximum(FREQ, 1.0) ** (-7.0 / 3.0), 0.0)
OTHER_POWER = POWER / (1.0 + (40.0 / np.maximum(FREQ, 1.0)) ** 4)


def _bank(power=POWER, seed=3):
    rng = np.random.default_rng(seed)
    taps = (rng.standard_normal((48, 400)) + 1j * rng.standard_normal((48, 400)))
    taps /= np.linalg.norm(taps, axis=1, keepdims=True)
    bank = TimeDomainFilterBank(taps.astype(np.complex64), engine="hier", threshold=5.5,
                                false_dismissal=1e-3, binsize=256, device="cpu")
    bank.set_reference(power, delta_f=DELTA_F, profile="H1")
    return bank


def _series():
    rng = np.random.default_rng(4)
    return ((rng.standard_normal(1 << 14) + 1j * rng.standard_normal(1 << 14))
            / np.sqrt(2.0)).astype(np.complex64)


class _Mallinfo2(ctypes.Structure):
    _fields_ = [(name, ctypes.c_size_t) for name in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks",
        "fordblks", "keepcost")]


def _heap():
    """Bytes in use on the C heap (glibc's mallinfo2: small blocks and mapped ones), with the
    library's own mappings (its large blocks, _core.map_stats)."""
    gc.collect()
    info = _LIBC.mallinfo2()
    return info.uordblks + info.hblkhd + _core.map_stats()[1]


def _mallinfo_sees_malloc(libc):
    """Whether mallinfo2 counts a block malloc returns: not under a sanitizer, whose
    allocator replaces glibc's (the nightly ASan/UBSan job), where it counts only what
    glibc's own allocator still holds."""
    process = ctypes.CDLL(None)       # malloc as the library resolves it (a sanitizer's)
    process.malloc.restype, process.malloc.argtypes = ctypes.c_void_p, [ctypes.c_size_t]
    process.free.argtypes = [ctypes.c_void_p]
    size = 1 << 16
    before = libc.mallinfo2()
    block = process.malloc(size)
    after = libc.mallinfo2()
    process.free(block)
    grew = (after.uordblks + after.hblkhd) - (before.uordblks + before.hblkhd)
    return grew >= size


_LIBC = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL(ctypes.util.find_library("c"))
        _LIBC.mallinfo2.restype = _Mallinfo2
        if not _mallinfo_sees_malloc(_LIBC):
            _LIBC = None
    except (OSError, AttributeError):
        _LIBC = None
needs_mallinfo = pytest.mark.skipif(
    _LIBC is None, reason="needs glibc's allocator and its mallinfo2 (not a sanitizer's)")


def test_a_second_profile_adds_its_plans_to_the_bank():
    bank = _bank()
    bank.filter_series(_series(), profile="H1")
    one = bank.nbytes
    plans = sum(g.plan._mf.nbytes for g in bank._groups)
    bank.set_reference(OTHER_POWER, delta_f=DELTA_F, profile="L1")
    bank.filter_series(_series(), profile="L1")
    added = sum(g.plan._mf.nbytes for g in bank._groups)
    assert bank.nbytes - one >= added > 0, (one, bank.nbytes, plans, added)


@needs_mallinfo
def test_a_plan_holds_what_its_nbytes_says():
    """A compiled plan's nbytes is the heap its making took and its deletion gives back."""
    before = _heap()
    plan = _core.HMF(2048, 4, 64, [128, 512], 8, 2048)
    made = _heap() - before
    held = plan.nbytes
    del plan
    freed = before + made - _heap()
    assert abs(held - made) <= 0.01 * made, (held, made)
    assert abs(held - freed) <= 0.01 * freed, (held, freed)


@needs_mallinfo
def test_deleting_a_bank_frees_what_its_nbytes_says():
    """With the module caches a first bank fills already full, a bank built, filtered with two
    profiles and deleted gives the heap back to within a few percent of its nbytes. The
    references are the caller's arrays: the bank does not count them, and they stay when it
    goes."""
    def make():
        bank = _bank()
        bank.set_reference(OTHER_POWER, delta_f=DELTA_F, profile="L1")
        for profile in ("H1", "L1"):
            bank.filter_series(_series(), profile=profile)
        return bank
    make()                                           # a first bank fills the module caches
    before = _heap()
    bank = make()
    built = _heap() - before
    own = bank.nbytes
    del bank
    freed = before + built - _heap()
    assert abs(own - freed) <= 0.03 * own, (own, built, freed)


def _batched_banks(monkeypatch):
    """Three banks of different templates filtered together twice (filter_series_many, as a
    search's leaf batch runs them): the first keeps the batch's compiled steps, which name the
    other two banks' groups and plans."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    banks = [_bank(seed=s) for s in (1, 2, 3)]
    for _ in range(2):
        TimeDomainFilterBank.filter_series_many([(b, _series(), {}) for b in banks])
    assert banks[0].__dict__.get("_compiled_steps")
    return banks


def test_a_bank_does_not_count_the_banks_its_compiled_steps_name(monkeypatch):
    """Each bank of a batch holds what it holds when it is filtered alone, to the few hundred
    bytes of the compiled steps' own arrays (the bank keeping the steps counts those): not the
    other banks' plans, which the steps it keeps name."""
    banks = _batched_banks(monkeypatch)
    for seed, bank in zip((1, 2, 3), banks):
        alone = _bank(seed=seed)
        alone.filter_series(_series(), profile="H1")
        alone.filter_series(_series(), profile="H1")
        assert abs(bank.nbytes - alone.nbytes) <= 0.001 * alone.nbytes, (seed, bank.nbytes,
                                                                          alone.nbytes)


@needs_mallinfo
def test_the_banks_of_a_batch_count_what_deleting_them_frees(monkeypatch):
    """The nbytes of a batch's banks add up to the heap deleting them gives back. The one
    reference they all hold is the caller's, counted by none of them."""
    _batched_banks(monkeypatch)                      # a first batch fills the module caches
    before = _heap()
    banks = _batched_banks(monkeypatch)
    built = _heap() - before
    held = sum(b.nbytes for b in banks)
    del banks
    freed = before + built - _heap()
    assert abs(held - freed) <= 0.02 * freed, (held, freed)


def test_what_no_owner_names_is_counted_by_none():
    """A bank counts what its holders name. An object the package keeps for every bank (a
    device context, a buffer pool, the plans every bank of one block length shares) is named
    by none of them, so a bank that reaches it does not count it: here a stand-in context
    holding 8 MB, reached from two banks."""
    class Context:
        def __init__(self):
            self.pool = np.zeros(1 << 20)
    banks = [_bank(seed=s) for s in (1, 2)]
    for bank in banks:
        bank.filter_series(_series(), profile="H1")
    alone = [bank.nbytes for bank in banks]
    context = Context()
    for bank in banks:
        bank._context = context
        bank._groups[0]._context = context
    assert [bank.nbytes for bank in banks] == alone


def test_the_count_walks_nothing_and_evaluates_no_property(monkeypatch):
    """nbytes adds up what each holder names. It enters no object it was not told about and
    reads no property: an object that fails when anything is read from it, left on the bank,
    a group and a plan, is never touched, and neither is any property of the classes it
    counts (one that computed or allocated would change what it measures)."""
    from matchedfilter import _filter, _gatedraws, _hierarchical, time_domain
    bank = _bank()
    bank.set_reference(OTHER_POWER, delta_f=DELTA_F, profile="L1")
    for profile in ("H1", "L1"):
        bank.filter_series(_series(), profile=profile)
    want = bank.nbytes

    class Tripwire:
        def __getattribute__(self, name):
            raise AssertionError("nbytes read %s of an object no holder names" % name)
    group = bank._groups[0]
    for holder in (bank, group, group.plan):
        holder.__dict__["_tripwire"] = Tripwire()
    called = []

    def tripped(self):
        called.append(type(self).__name__)
        raise AssertionError("nbytes evaluated a property")
    for cls in (_filter.MatchedFilter, _hierarchical.HierarchicalFilter,
                time_domain._TemplateGroup, time_domain.TimeDomainFilterBank,
                _gatedraws.ProfileClass):
        for name, value in list(vars(cls).items()):
            if isinstance(value, property) and name != "nbytes":
                monkeypatch.setattr(cls, name, property(tripped))
    assert bank.nbytes == want
    assert not called


def test_a_correlation_and_leaf_batch_is_counted_by_its_banks(monkeypatch):
    """A batch of correlation and leaf calls (correlate_and_filter_many, as a search's chunk
    runs them) keeps its compiled steps on its first leaf bank. The correlation bank counts
    what it holds alone, not the leaf plans the steps name, and the leaf bank counts its own
    plans once."""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    rng = np.random.default_rng(6)
    rows = rng.standard_normal((2, 301)).astype(np.float32)
    rows /= np.linalg.norm(rows, axis=1, keepdims=True)

    def corr_bank():
        return TimeDomainFilterBank(rows, engine="corr", device="cpu")

    corr, leaf = corr_bank(), _bank(seed=7)
    x = _series()
    for _ in range(2):
        out = np.zeros((2, len(x)), np.complex64)
        TimeDomainFilterBank.correlate_and_filter_many(
            [(corr, x, dict(out=out))], [(leaf, out[r], dict(profile="H1")) for r in range(2)])
    assert leaf.__dict__.get("_compiled_steps")
    assert not corr.__dict__.get("_compiled_steps")
    alone = corr_bank()
    alone_out = np.zeros((2, len(x)), np.complex64)
    for _ in range(2):
        alone.correlate_series(x, out=alone_out)
    assert abs(corr.nbytes - alone.nbytes) <= 0.01 * alone.nbytes, (corr.nbytes, alone.nbytes)
    single = _bank(seed=7)
    for r in range(2):
        single.filter_series(out[r], profile="H1")
    assert abs(leaf.nbytes - single.nbytes) <= 0.02 * single.nbytes, (leaf.nbytes, single.nbytes)


@needs_mallinfo
def test_a_bank_that_has_done_everything_frees_what_its_nbytes_says(monkeypatch):
    """Against a holder nbytes misses: a bank taken through its setup, its joint trial to a
    lock, two profiles, batches of calls, a follow-up (one template) and a call below its
    threshold (its ungated plan) gives the heap back on deletion to within 2% of its nbytes."""
    monkeypatch.delenv("MF_AUTOTUNE", raising=False)

    def make():
        bank = _bank()
        bank.set_reference(OTHER_POWER, delta_f=DELTA_F, profile="L1")
        x = _series()
        for _ in range(6):
            TimeDomainFilterBank.filter_series_many(
                [(bank, x, dict(profile=p)) for p in ("H1", "L1")])
        bank.filter_series(x, profile="H1", template_index=5)
        bank.filter_series(x, profile="L1", threshold=3.0)
        assert not bank._in_trial                    # the trial has locked
        return bank
    make()                                           # a first bank fills the module caches
    before = _heap()
    bank = make()
    built = _heap() - before
    held = bank.nbytes
    del bank
    freed = before + built - _heap()
    assert abs(held - freed) <= 0.02 * freed, (held, built, freed)
