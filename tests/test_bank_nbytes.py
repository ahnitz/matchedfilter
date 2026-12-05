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


def _bank(power=POWER):
    rng = np.random.default_rng(3)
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
    """Bytes in use on the C heap (glibc's mallinfo2: small blocks and mapped ones)."""
    gc.collect()
    info = _LIBC.mallinfo2()
    return info.uordblks + info.hblkhd


_LIBC = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL(ctypes.util.find_library("c"))
        _LIBC.mallinfo2.restype = _Mallinfo2
    except (OSError, AttributeError):
        _LIBC = None
needs_mallinfo = pytest.mark.skipif(_LIBC is None, reason="needs glibc's mallinfo2")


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
    profiles and deleted gives the heap back to within a few percent of its nbytes, less the
    references: arrays the caller holds too, which the bank counts and which stay when it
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
    own = bank.nbytes - POWER.nbytes - OTHER_POWER.nbytes
    del bank
    freed = before + built - _heap()
    assert abs(own - freed) <= 0.03 * own, (own, built, freed)
