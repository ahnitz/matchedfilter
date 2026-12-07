"""Counting the bytes an object holds by ownership (TimeDomainFilterBank.nbytes).

Each class that holds memory names what it holds in a small method (``_count_held(tally)``)
and hands it to a Tally: its arrays, the containers of arrays it keeps (caches, memos,
pools), its compiled objects, and the objects it owns, which count their own in turn. The
Tally adds each buffer and each compiled object once, however many owners name it. Nothing
is found by walking the object graph: what no owner names is not counted.
"""
import numpy as np

from . import _core
from ._series import SeriesLayout

#: The arrays of a SeriesLayout.
_LAYOUT_ARRAYS = ("starts", "phase", "low", "high", "order")


class Tally:
    """Bytes added up once each: an array's buffer (whichever view names it) and a compiled
    object's heap bytes (its ``nbytes``)."""

    __slots__ = ("total", "_seen")

    def __init__(self):
        self.total = 0
        self._seen = set()

    def array(self, a, count=True):
        """Add the buffer of array a (anything else adds nothing). With count False, mark it
        counted without adding it: an array its holder was given and keeps as given is the
        giver's."""
        if not isinstance(a, np.ndarray):
            return
        base = a
        while isinstance(base.base, np.ndarray):
            base = base.base
        owner = base if base.base is None else base.base
        if id(owner) in self._seen:
            return
        self._seen.add(id(owner))
        if not count:
            return
        if owner is base:
            self.total += base.nbytes
            return
        if isinstance(owner, _core.Block):              # the allocator's bytes for it
            self.total += owner.nbytes
            return
        try:
            self.total += memoryview(owner).nbytes     # an array over another object's buffer
        except (TypeError, ValueError):                 # not a buffer, or a closed one
            self.total += base.nbytes

    def arrays(self, value):
        """Add the arrays value holds: an array, a SeriesLayout's arrays, or those in a tuple,
        list or dict (its values) of these, nested. Other objects in it add nothing: a
        container's owner names what else it holds."""
        stack = [value]
        while stack:
            v = stack.pop()
            if isinstance(v, np.ndarray):
                self.array(v)
            elif isinstance(v, (tuple, list)):
                stack.extend(v)
            elif isinstance(v, dict):
                stack.extend(v.values())
            elif isinstance(v, SeriesLayout):
                for name in _LAYOUT_ARRAYS:
                    self.array(v.__dict__.get(name))

    def compiled(self, obj):
        """Add a compiled object's heap bytes (its ``nbytes``), once."""
        if obj is None or type(obj).__module__ != _core.__name__ or id(obj) in self._seen:
            return
        self._seen.add(id(obj))
        self.total += int(getattr(obj, "nbytes", 0) or 0)

    def owned(self, obj):
        """Add what obj counts as its own (its ``_count_held``), once."""
        if obj is None or id(obj) in self._seen:
            return
        self._seen.add(id(obj))
        count = getattr(obj, "_count_held", None)
        if count is not None:
            count(self)
