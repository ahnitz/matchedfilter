"""Every caller-supplied range and size reaching the C core is checked without overflow. Until 2026-10-22 several checks formed lo + count or a
product of counts in int or Py_ssize_t: a value near the type's maximum wrapped, the check
passed, and the kernel read or wrote out of bounds. Each case must raise and leave the
output untouched."""
import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import _core

INT_MAX = 2**31 - 1


def test_a_q15_screen_range_that_overflows_is_refused():
    f = _core.MF(1024, 2, 4)
    passed = np.full(8, 7, np.uint8)
    if f.q15_lanes() <= 0:
        pytest.skip("no Q15 screen in this build")
    with pytest.raises(ValueError):
        f.q15_screen(0, 1, INT_MAX - 1, 2, 1.0, 0, 1024, passed, bytearray())
    with pytest.raises(ValueError):
        f.q15_screen(INT_MAX - 1, 2, 0, 1, 1.0, 0, 1024, passed, bytearray())
    assert (passed == 7).all()


def test_taps_that_do_not_fit_their_rows_or_their_plan_are_refused():
    h = _core.HMF(2048, 1, 4, [256, 512])
    rows, counts = np.zeros((4, 5), np.float32), np.full(4, 3, np.int64)
    for bad in (counts[:3], np.array([3, 3, 6, 3]), np.array([3, -1, 3, 3])):
        with pytest.raises(ValueError):
            _core.Taps(rows, bad)
    with pytest.raises(ValueError, match="bad taps"):
        h.set_taps(_core.Taps(rows[:3], counts[:3]))                 # a row short
    with pytest.raises(ValueError, match="bad taps"):
        h.set_taps(_core.Taps(rows, np.array([3, 0, 3, 3])))         # a template with no taps
    taps = _core.Taps(rows, counts)
    for bad in (np.array([0, 4]), np.array([-1])):
        with pytest.raises(ValueError, match="rows"):
            taps.read_into(bad, np.zeros((2, 5), np.float32))
    with pytest.raises(ValueError, match="length a transform has"):
        taps.spectra_into(None, np.zeros((4, 100), np.complex64))


def test_taps_to_spectra_refuses_an_output_size_that_overflows():
    taps = np.zeros((2, 8), np.float32)
    counts = np.full(2, 8, np.int64)
    out = np.full(16, 3.0, np.float32)
    with pytest.raises(ValueError):
        _core.taps_to_spectra(taps, counts, 2**61, 8, out)
    assert (out == 3.0).all()


@pytest.mark.parametrize("kind", ["flat", "hier"])
def test_a_nan_threshold_is_refused(kind):
    n = 1024
    f = (mf.MatchedFilter(n, 1, 1) if kind == "flat"
         else mf.HierarchicalFilter(n, 1, 1, chain=[256]))
    f.set_templates(np.ones((1, n), np.complex64))
    f.set_data(np.ones((1, n), np.complex64))
    with pytest.raises(ValueError, match="NaN"):
        f.run(binsize=n, threshold=float("nan"))
    with pytest.raises(ValueError, match="NaN"):
        f.run_series(np.zeros(4 * n, np.complex64), binsize=n, threshold=float("nan"))


@pytest.mark.parametrize("make", [lambda: _core.MF(1024, 1, 1),
                                  lambda: _core.HMF(2048, 1, 1, [256])], ids=["MF", "HMF"])
def test_a_filter_object_cannot_be_initialised_twice(make):
    f = make()
    with pytest.raises(RuntimeError, match="already initialised"):
        f.__init__(1024, 1, 1)


