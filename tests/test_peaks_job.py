"""A call's peaks are assembled when first asked for (_results._PeaksJob), the jobs of one
batch together. The parts an assembly reads are read once."""
import numpy as np
import pytest

from matchedfilter import _core, _results


def _job():
    """One peak of template 3 in a block of 1024 samples starting at sample 100."""
    index = np.full((1, 1, 1), 5, np.int64)
    value = np.ones((1, 1, 1), np.complex64)
    return _results._PeaksJob([(np.array([3], np.int64), np.array([100], np.int64), None, 1024,
                                (index, value))], None, ())


def test_a_job_gives_its_peaks_each_time_it_is_asked():
    job = _job()
    first = job.result()
    assert first.template_indices.tolist() == [3] and first.sample_indices.tolist() == [105]
    assert first.block_starts.tolist() == [100] and first.block_lengths.tolist() == [1024]
    assert job.result() is first


@pytest.mark.parametrize("batched", [True, False])
def test_peaks_whose_assembly_failed_are_an_error_when_asked_for_again(monkeypatch, batched):
    """An assembly that fails (out of memory) raises to the caller that asked. The jobs'
    parts were consumed, so every job of the batch raises when asked again. (They answered
    None, or an empty result for a job on its own: peaks lost without an error.)"""
    jobs = [_job(), _job()] if batched else [_job()]
    if batched:
        _results._PeaksBatch(jobs)

    def failing(spec):
        raise MemoryError("simulated")

    monkeypatch.setattr(_core, "assemble_peaks", failing)
    with pytest.raises(MemoryError):
        jobs[0].result()
    monkeypatch.undo()
    for job in jobs:
        with pytest.raises(RuntimeError, match="assembly failed"):
            job.result()
