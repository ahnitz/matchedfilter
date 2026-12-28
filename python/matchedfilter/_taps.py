"""A bank's FIR taps, held once.

``_core.Taps`` keeps the taps in the layout the kernels multiply by. A template group and its
plans, follow-up steps and spectra all read the one object; nothing else holds the rows.
"""
import numpy as np

from . import _core


def tap_rows(taps, stride, rows=None):
    """The taps of a _core.Taps as they were given.

    Parameters
    ----------
    taps : _core.Taps
        The taps.
    stride : int
        Columns of the result: a template's taps beyond them are left out, fewer are padded
        with zeros.
    rows : ndarray of int64, optional
        The templates wanted (default None: all).

    Returns
    -------
    ndarray
        (rows, stride) float32, or complex64 for complex taps.
    """
    out = np.empty((len(taps) if rows is None else len(rows), int(stride)),
                   dtype=np.complex64 if taps.complex else np.float32)
    taps.read_into(rows, out)
    return out


def tap_spectra(taps, n, rows=None):
    """Spectra of a _core.Taps on n-sample blocks at the taps' own rate: (rows, n) complex64,
    centre tap at lag 0, not conjugated. rows as :func:`tap_rows` takes them."""
    out = np.empty((len(taps) if rows is None else len(rows), int(n)), dtype=np.complex64)
    taps.spectra_into(rows, out)
    return out
