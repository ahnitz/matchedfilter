"""The hierarchical plan's data rows and template rows, on the compiled plan itself: which copy of
a data row a run reads, whose rows it runs on, and what a plan that holds no spectra makes."""
import subprocess
import shutil

import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import _core

N, ND, NT = 1024, 4, 48


@pytest.fixture(scope="module")
def case():
    """Taps, their spectra, a reference profile, and data rows holding some of the templates."""
    rng = np.random.default_rng(1)
    x = np.arange(200) / 2048.0
    rows = np.array([np.exp(2j * np.pi * (20 * x + (300 + 37 * i) * x * x)) * np.hanning(200)
                     for i in range(NT)])
    rows = (rows / np.linalg.norm(rows, axis=1)[:, None]).astype(np.complex64)
    taps = _core.Taps(rows, np.full(NT, 200, np.int64))
    spectra = np.zeros((NT, N), np.complex64)
    taps.spectra_into(None, spectra)
    noise = rng.standard_normal((ND, N)) + 1j * rng.standard_normal((ND, N))
    data = np.fft.fft(noise, axis=1) / N
    for d in range(ND):
        data[d] += 9 * spectra[5 * d] / N * np.exp(-2j * np.pi * np.arange(N) * (300 + 50 * d) / N)
    return taps, spectra, (abs(spectra) ** 2).mean(0).astype(np.float32), data.astype(np.complex64)


def _plan(case, bands, owner=None, hold=0, q15=False, reference=True, offsets=None, thr=3.0):
    taps, spectra, power, data = case
    args = (N, ND, NT, list(bands), ND, N)
    plan = _core.HMF(*args, owner) if owner is not None else _core.HMF(*args)
    if q15 and not plan.set_q15(True):
        pytest.skip("this target has no 16-bit screen at the band")
    plan.set_taps(taps)
    assert plan.hold(hold) or not hold
    if offsets is not None:
        plan.set_band_offsets(list(offsets))
    if reference:
        plan.set_reference(power)
    _load(plan, spectra)
    plan.set_thresholds([thr] * len(bands))
    _set(plan, data)
    return plan


def _load(plan, spectra):
    for t in range(NT):
        plan.set_template(t, spectra[t])


def _set(plan, data):
    for d in range(ND):
        plan.set_data(d, data[d])


def _run(plan, nt=NT):
    rows = ND * nt
    index, value = np.zeros(rows, np.int64), np.zeros(rows, np.complex64)
    snr, count = np.zeros(rows, np.float32), np.zeros(rows, np.int32)
    plan.run(0, ND, 0, nt, N, 5.0, 0, N, index, value, snr, count)
    return np.where(count > 0, index, -1), np.where(count > 0, abs(value), 0)


def _passed(plan):
    """Pairs each tier passed in one run."""
    before = [s[1] for s in plan.tier_stats()]
    _run(plan)
    return [s[1] - b for s, b in zip(plan.tier_stats(), before)]


@pytest.fixture
def _restore_target():
    yield
    mf.set_target(None)


@pytest.mark.parametrize("bands", [(128,), (256,), (512,), (128, 256)])
def test_a_part_of_the_templates_reads_the_data_set_last(case, bands):
    """A run over every template goes through the shared screeners, whose data rows are their own;
    one over part of them reads the tier's. Each must know what the other has not written."""
    _, spectra, power, data = case
    screened, plain = _plan(case, bands), _plan(case, bands)
    members = np.arange(NT, dtype=np.int32)
    for which, (band, count) in enumerate(zip(bands, (4, 8))):
        rows = np.ascontiguousarray(spectra[::NT // count, :band]
                                    / np.sqrt(power[:band].sum() / power.sum())).astype(np.complex64)
        offsets = (np.arange(count + 1) * (NT // count)).astype(np.int32)
        assert getattr(screened, "set_tier%d_clusters" % which)(rows, offsets, members, 0)
    _set(screened, 0 * data)
    assert (_run(screened, NT - 8)[0] < 0).all()
    _set(screened, data)
    _run(screened)
    for got, want in zip(_run(screened, NT - 8), _run(plain, NT - 8)):
        np.testing.assert_array_equal(got, want)
    assert (_run(plain, NT - 8)[0] >= 0).any()


def test_plans_of_two_targets_share_no_rows(case, _restore_target):
    """AVX and AVX2 have one float width and different 16-bit ones, which size the scratch: plans
    of both on one thread each find what they find alone."""
    names = [t for t in mf.targets() if t in ("AVX2", "AVX", "SSE4")]
    if len(names) < 2:
        pytest.skip("needs two targets")
    alone = {}
    for name in names:
        mf.set_target(name)
        alone[name] = _run(_plan(case, (128, 256), q15=True))
        _core.trim_caches()
    for order in (names, names[::-1]):
        plans = []
        for name in order:
            mf.set_target(name)
            plans.append(_plan(case, (128, 256), q15=True))
        for name, plan in list(zip(order, plans)) * 2:
            for got, want in zip(_run(plan), alone[name]):
                np.testing.assert_array_equal(got, want)
        del plans, plan
        _core.trim_caches()


@pytest.mark.parametrize("hold", [1, 2])
@pytest.mark.parametrize("q15", [False, True])
@pytest.mark.parametrize("reference", [False, True])
def test_a_plan_without_spectra_finds_the_same(case, hold, q15, reference):
    """Whatever it holds, with the 16-bit first screen or without, and scaled by a reference or by
    each template's own power."""
    want = _run(_plan(case, (128, 256), q15=q15, reference=reference))
    got = _run(_plan(case, (128, 256), hold=hold, q15=q15, reference=reference))
    assert (want[0] >= 0).sum() > 10
    np.testing.assert_array_equal(got[0], want[0])
    np.testing.assert_allclose(got[1], want[1], rtol=1e-5)


def test_a_child_makes_no_rows_of_another_band_for_its_owner(case):
    """Owner and child share made rows only while they cut the same band of the spectrum."""
    bands, moved = (64, 128, 256), (0, 0, 40)
    _, spectra, power, data = case
    want = [_passed(_plan(case, bands, hold=2, q15=True, offsets=k)) for k in ((0, 0, 0), moved)]
    owner = _plan(case, bands, hold=2, q15=True)
    child = _plan(case, bands, owner=owner, hold=2, q15=True)
    owner.set_band_offsets(list(moved))
    owner.set_reference(power)
    _load(owner, spectra)
    _set(owner, data)
    _set(child, data)
    assert _passed(child) == want[0]
    assert _passed(owner) == want[1]
    assert want[0] != want[1]


def test_taps_are_settled_once_templates_are_made_from_them(case):
    plan = _plan(case, (128, 256), hold=1)
    with pytest.raises(ValueError):
        plan.set_taps(case[0])


def test_the_installed_header_compiles_alone(tmp_path):
    """C callers get matchedfilter.h and nothing of src/."""
    import os
    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if cc is None or os.name == "nt":
        pytest.skip("needs a C compiler")
    source = tmp_path / "h.c"
    source.write_text("#include <matchedfilter.h>\nint main(void){ return 0; }\n")
    subprocess.run([cc, "-I", mf.include_dir(), "-fsyntax-only", str(source)], check=True,
                   capture_output=True, timeout=60)
