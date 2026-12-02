"""A hierarchical GPU call keeps one record (buffers and a recording) per way it can run:
how sparse results are read, which gate, which feed. Each record owns its copies of the
inputs, so an input is current in a record only if that record took the last write.

Run on the simulated driver (tests/sim_driver.py), which has no hierarchical kernels: the
run is replaced by a read of the record's tier-0 template buffer, what its gate would use."""
import numpy as np
import pytest

import sim_driver
from matchedfilter import _settings
from matchedfilter._gpuhier import HierOps


class _NoKernel:
    def run(self, *args):
        raise AssertionError("not run")


class _Context(sim_driver.Context):
    def _x_kernel(self, name, n, consts=None):
        return _NoKernel()


@pytest.fixture
def reads_templates(monkeypatch):
    def run(self, rec, binds, shape, sparse, way, cascade, slot, async_submit):
        self._x_idle()                                            # the uploads land
        held = rec.buffers["ct0"]
        return np.array(self._x_view(held, np.complex64, held.nbytes // 8))

    monkeypatch.setattr(HierOps, "_hier_run", run)


def test_new_templates_reach_the_record_of_each_way(reads_templates):
    """Two ways of one call have run. New coarse templates arrive (a new reference: the
    caller says so once) while the first way runs. The second way's next call, with the
    same inputs and nothing flagged, must gate with the new templates too. (Its record kept
    the old ones: the mark that the inputs were current was shared by both records.)"""
    ctx = _Context()
    n, band, nd, nt = 2048, 256, 4, 3
    rng = np.random.default_rng(5)
    data = (rng.standard_normal((nd, n)) + 1j * rng.standard_normal((nd, n))).astype(np.complex64)
    templates = (rng.standard_normal((nt, n)) + 1j * rng.standard_normal((nt, n))).astype(np.complex64)
    old = np.ascontiguousarray(templates[:, :band])
    new = np.full_like(old, 3 + 0j)

    def call(way, coarse, changed):
        with _settings.running({"kern:sparse:hier": way}):
            return ctx.hier_peaks(n, band, data, templates, coarse, 1e-3, binsize=n,
                                  upload_data=False, upload_tmpl=changed, sparse=True)

    call("rows", old, True)
    call("compact", old, False)
    np.testing.assert_array_equal(call("rows", new, True)[:new.size], new.ravel())
    np.testing.assert_array_equal(call("compact", new, False)[:new.size], new.ravel())
    # and nothing is written again while the inputs stay the same
    written = []
    upload = ctx._x_upload
    ctx._x_upload = lambda *args, **kwargs: written.append(1) or upload(*args, **kwargs)
    call("rows", new, False)
    call("compact", new, False)
    assert written == []
