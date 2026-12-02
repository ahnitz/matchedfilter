"""What a trial may cost (_choice.Choice.afford) and how a stored bank record is read at a job's
own life (_banktrial._bank_judge). Thread time is a fake clock and measured setups are
injected, so nothing depends on timing."""
import itertools
import json
import time

import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import TimeDomainFilterBank, _calibration, _choice, _costfile, _settings, _trial
from matchedfilter import _banktrial

from test_joint_trials import _inspiral_bank, _data

MODEL = _settings.arm("n", "model")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    monkeypatch.setattr(_calibration, "MEASURED", [])
    mf.clear_autotune_cache()
    yield
    mf.clear_autotune_cache()


def _ticking(monkeypatch, step=1.0, wall=1e-6):
    """time.thread_time as a clock that moves `step` seconds a reading, and time.perf_counter
    (the stake's wall clock) one that moves `wall` seconds a reading."""
    monkeypatch.setattr(time, "thread_time", _clock(step))
    monkeypatch.setattr(time, "perf_counter", _clock(wall))


def _clock(step):
    """A clock that moves `step` seconds a reading."""
    ticks = itertools.count()
    return lambda: next(ticks) * step


# ---- the rule --------------------------------------------------------------------------

def _choice2():
    return _choice.Choice(("a", "b"), what="t")


def test_a_trial_that_costs_the_stake_or_more_waits():
    """At equality the trial waits (the preference runs, the contest stays open); below, it goes
    on."""
    ch = _choice2()
    ch.charge(1.0)
    assert ch.afford(0.5, 2.0) and ch.winner is None
    assert not ch.afford(1.0, 2.0)
    assert ch.winner is None and ch.waits == 1
    assert ch.afford(1.0, 2.5)                          # a larger stake later: it may go on


def test_an_unpredicted_step_is_taken_and_then_counted():
    """Nothing measured to predict from: the step is taken; what it cost then counts."""
    ch = _choice2()
    assert ch.afford(None, 1.0)
    ch.charge(3.0)
    assert not ch.afford(None, 1.0) and ch.winner is None


def test_a_choice_that_knows_no_life_is_untouched():
    """No stake (a kernel slot, the single-template side, ...): the rule does not apply."""
    ch = _choice2()
    ch.charge(1e9)
    assert ch.afford(1e9, None) and ch.winner is None


def test_waiting_stores_nothing(monkeypatch, tmp_path):
    path = tmp_path / "costs.json"
    monkeypatch.setenv("MF_COST_FILE", str(path))
    ch = _choice.Choice(("a", "b"), store_key="t|stand")
    assert not ch.afford(1.0, 0.5)
    assert ch.winner is None
    assert not path.exists() or "choice|t|stand" not in json.loads(path.read_text())


# ---- the bank trial under the rule -------------------------------------------------------

def _bank_in_trial(life, setup0):
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    assert bank._in_trial
    bank._life_calls = life
    bank._arm_setup = {0: setup0}                      # the default's measured setup
    return bank, rng


def test_a_short_life_builds_no_candidate_and_runs_the_default(monkeypatch, tmp_path):
    """Two calls whose (fake) wall time is microseconds are a stake far below the default's
    measured 5 s of setup that predicts a candidate's build: no candidate layout is built, the
    default's result is the call's, and nothing is stored."""
    path = tmp_path / "costs.json"
    monkeypatch.setenv("MF_COST_FILE", str(path))
    bank, rng = _bank_in_trial(2, 5.0)
    data = _data(rng, 1 << 15)
    _ticking(monkeypatch)
    got = TimeDomainFilterBank.filter_series_many([(bank, data, {})])
    tr = _trial._TRIALS[_banktrial._trial_key(bank)]
    assert tr.winner is None and tr.rounds == 0 and tr.choice.waits == 1
    assert set(bank._arm_setup) == {0}                  # no candidate layout was built
    assert not bank._in_trial and bank._layouts is None
    assert not path.exists() or not any(k.startswith("choice|joint|") for k in json.loads(path.read_text()))
    mf.clear_autotune_cache()
    plain, _ = _inspiral_bank()
    plain._lock_arm(_trial.DEFAULT)
    want = TimeDomainFilterBank.filter_series_many([(plain, data, {})])
    np.testing.assert_array_equal(got[0].template_indices, want[0].template_indices)
    np.testing.assert_array_equal(got[0].snr, want[0].snr)


def test_a_dear_calibration_counts_against_the_first_build(monkeypatch):
    """The process's measured calibration prices a size the default does not run: with it the
    first candidate is unaffordable at a life the default's setup alone would afford."""
    bank, rng = _bank_in_trial(4, 1.0)
    _calibration.MEASURED.append(10.0)
    _ticking(monkeypatch)
    TimeDomainFilterBank.filter_series_many([(bank, _data(rng, 1 << 15), {})])
    assert set(bank._arm_setup) == {0}
    assert not bank._in_trial and _trial._TRIALS[_banktrial._trial_key(bank)].winner is None


def test_a_long_life_runs_the_trial_as_before(monkeypatch):
    """A stake far above anything the trial costs: every candidate is built and rounds run."""
    bank, rng = _bank_in_trial(10 ** 9, 5.0)
    data = _data(rng, 1 << 15)
    _ticking(monkeypatch)
    for _ in range(3):
        TimeDomainFilterBank.filter_series_many([(bank, data, {})])
    tr = _trial._TRIALS[_banktrial._trial_key(bank)]
    assert tr.rounds >= 1
    assert len(bank._arm_setup) == len(bank._candidate_sig)


def test_a_bank_with_no_known_life_runs_the_trial_as_before(monkeypatch):
    """No life (a bank used on its own): no stake, no measuring run, the trial as it was."""
    bank, rng = _bank_in_trial(None, 1e9)
    _calibration.MEASURED.append(1e9)
    TimeDomainFilterBank.filter_series_many([(bank, _data(rng, 1 << 15), {})])
    tr = _trial._TRIALS[_banktrial._trial_key(bank)]
    assert getattr(tr, "_call0", None) is None and tr.rounds == 1
    assert len(bank._arm_setup) == len(bank._candidate_sig)


# ---- a stored record read at a job's own life ---------------------------------------------

class _Reader:
    """What _bank_judge reads of a bank: its templates, its life, its candidates."""
    _trial_cands = (1024, 2048, "model")

    def __init__(self, life, templates=100):
        self._life_calls, self.tap_counts = life, np.zeros(templates)


N2048 = _settings.arm("n", 2048)
# model: 0.01 s more setup a template (1 s a 100-template bank) for 0.5 ms less a call
PARTS = {"setup": {_trial.DEFAULT: 0.0, N2048: 0.02, MODEL: 0.01},
         "call": {_trial.DEFAULT: 1e-3, N2048: 1e-3, MODEL: 0.5e-3}, "calls": 10.0}


def test_a_stored_record_is_scored_at_the_readers_life():
    """The record's value was judged at the writer's life: a short reader keeps the default,
    a long one takes the model (break-even 2,000 calls; the tie puts the switch at ~2,223)."""
    rec = dict(PARTS, value=_trial.DEFAULT)
    assert _banktrial._bank_judge(_Reader(10))(rec, _trial.DEFAULT) == _trial.DEFAULT
    assert _banktrial._bank_judge(_Reader(2100))(rec, _trial.DEFAULT) == _trial.DEFAULT
    assert _banktrial._bank_judge(_Reader(3000))(rec, _trial.DEFAULT) == MODEL
    rec = dict(PARTS, value=MODEL)
    assert _banktrial._bank_judge(_Reader(10))(rec, _trial.DEFAULT) == _trial.DEFAULT


def test_the_reader_and_the_rounds_score_alike():
    """One score: a round's cost of an arm equals the stored parts' score at the same life."""
    tr = _trial.trial("t|score", lambda: [_trial.DEFAULT, MODEL])
    tr._sig, tr._setup_rows, tr._calls, tr._lives = (1024, "model"), [{0: 0.0, 1: 0.01}], {}, []
    # a round of 2 jobs on 100 templates whose banks get 10 calls each (life 10 per job)
    round_cost = _banktrial._arm_cost(tr, MODEL, 2 * 0.5e-3, 2, 10.0, 100)
    assert round_cost == pytest.approx(_banktrial._bank_score(0.01, 0.5e-3, 100, 20))


def test_a_record_without_parts_keeps_its_value():
    rec = {"value": MODEL, "median": {_trial.DEFAULT: 1.0, MODEL: 0.5}}
    assert _banktrial._bank_judge(_Reader(10))(rec, _trial.DEFAULT) is None
    assert _banktrial._bank_judge(_Reader(None)) is None                       # no life: values stand


def test_parts_that_miss_an_offered_arm_reopen_the_trial(monkeypatch, tmp_path):
    """Parts without the n=2048 arm cannot rank it: the pass runs afresh in this process and its
    lock replaces the record."""
    rec = {"value": _trial.DEFAULT, "setup": {_trial.DEFAULT: 0.0, MODEL: 0.01},
           "call": {_trial.DEFAULT: 1e-3, MODEL: 0.5e-3}}
    assert _banktrial._bank_judge(_Reader(10))(rec, _trial.DEFAULT) is _trial.REOPEN
    path = tmp_path / "costs.json"
    monkeypatch.setenv("MF_COST_FILE", str(path))
    _costfile._store_cost(str(path), "choice|joint|t|re", rec)
    judge = _banktrial._bank_judge(_Reader(10))
    assert _trial.winner("t|re", judge) is None
    tr = _trial.trial("t|re", lambda: [_trial.DEFAULT, MODEL])
    assert tr.winner is None                                            # not the record's lock
    with _choice._AUTOTUNE_LOCK:
        tr.choice.lock(MODEL)
    assert json.loads(path.read_text())["choice|joint|t|re"]["value"] == MODEL


def test_a_rescored_move_to_an_unrun_pass_reopens_the_first(monkeypatch, tmp_path):
    """A long reader re-scores the first pass to the model, but no pass around the model was
    ever run: the first pass runs afresh rather than end on the record's default."""
    path = tmp_path / "costs.json"
    monkeypatch.setenv("MF_COST_FILE", str(path))
    _costfile._store_cost(str(path), "choice|joint|t|mv", dict(PARTS, value=_trial.DEFAULT))
    assert _trial.winner("t|mv", _banktrial._bank_judge(_Reader(10))) == _trial.DEFAULT
    mf.clear_autotune_cache()
    assert _trial.winner("t|mv", _banktrial._bank_judge(_Reader(3000))) is None
    assert _trial.trial("t|mv", lambda: [_trial.DEFAULT, MODEL]).winner is None


def test_a_bank_sampled_after_a_drop_builds_only_the_live_arms_layouts(monkeypatch):
    """An arm the trial has dropped is never played: a bank first sampled afterwards does not
    build its layout (whichever arm it is)."""
    bank, rng = _bank_in_trial(10 ** 9, 5.0)
    if len(bank._candidate_sig) < 3:
        pytest.skip("the model offered fewer than three layouts")
    tr = _trial.trial(_banktrial._trial_key(bank), bank._joint_arms)
    gone = next(a for a in tr.live() if a != _trial.DEFAULT and _banktrial._rank_in(bank._candidate_sig, a))
    tr.choice.drop(gone)
    _ticking(monkeypatch)
    TimeDomainFilterBank.filter_series_many([(bank, _data(rng, 1 << 15), {})])
    assert _banktrial._rank_in(bank._candidate_sig, gone) not in bank._arm_setup
    assert {_banktrial._rank_in(bank._candidate_sig, a) for a in tr.live()} <= set(bank._arm_setup)


def test_a_first_build_is_predicted_from_the_dearest_first_build_measured():
    """A size the trial has not built yet costs about what the first build of another size
    cost (its draws, its calibrations), not the default's cheaper setup."""
    class _T:
        _ranks_built = {1}
        _first_builds = [0.6]
    class _B:
        _arm_setup = {0: 0.01}
    assert _banktrial._prepare_step(_T(), _B(), 1, [_B()]) == pytest.approx(0.01)
    assert _banktrial._prepare_step(_T(), _B(), 2, [_B()]) == pytest.approx(0.6)
    _calibration.MEASURED.append(2.0)
    assert _banktrial._prepare_step(_T(), _B(), 2, [_B()]) == pytest.approx(2.01)


def test_the_stake_is_the_wall_time_of_the_batchs_call(monkeypatch):
    """The stake counts the default call's wall time (host and device), not its thread time:
    with a thread clock that does not move and a wall clock that does, a long life still
    affords the trial."""
    bank, rng = _bank_in_trial(10 ** 6, 5.0)
    monkeypatch.setattr(time, "perf_counter", _clock(1e-3))
    monkeypatch.setattr(time, "thread_time", lambda: 0.0)
    TimeDomainFilterBank.filter_series_many([(bank, _data(rng, 1 << 15), {})])
    tr = _trial._TRIALS[_banktrial._trial_key(bank)]
    assert tr._job0_wall > 0
    assert _banktrial._bank_stake(tr, [bank], {id(bank): 1}) == pytest.approx(tr._job0_wall * 10 ** 6)
    assert tr.rounds >= 1


class _Stub:
    def __init__(self, life, seen, device=None):
        self._life_calls, self._calls_seen, self.device = life, seen, device


def test_the_stake_counts_each_banks_calls_two_jobs_a_bank():
    """A bank with two jobs in a batch (two channels) makes two calls of it: the stake is the
    wall per call times the calls each bank still gets, summed over the banks."""
    class _T:
        _job0_wall = 2.0
    # two banks of 20 calls (10 chunks x 2 channels), each with its 2 jobs of this batch
    # counted in _calls_seen already: 20 calls each still to come, this batch's included
    banks = [_Stub(20, 2), _Stub(20, 2)]
    assert _banktrial._bank_stake(_T(), banks, {id(b): 2 for b in banks}) == pytest.approx(2.0 * 40)
    # later in the run: 6 calls had before this batch, 14 to come
    banks = [_Stub(20, 8), _Stub(20, 8)]
    assert _banktrial._bank_stake(_T(), banks, {id(b): 2 for b in banks}) == pytest.approx(2.0 * 28)
    assert _banktrial._bank_stake(_T(), [_Stub(20, 2), _Stub(None, 0)], {}) is None


def test_production_wall_per_call_replaces_a_lower_waited_one():
    """The per-call wall is the larger of the waited call's and production's measured one."""
    class _T:
        _job0_wall = 1.0
    assert _banktrial._call_wall(_T(), None) == 1.0
    _banktrial._note_production(None, 30.0, 10)
    assert _banktrial._call_wall(_T(), None) == pytest.approx(3.0)
    _banktrial._note_production(None, -25.0, -5)                # a trial's batch taken back out
    assert _banktrial._call_wall(_T(), None) == pytest.approx(1.0)


def _waits(tr):
    return sum(ch.waits for ch in tr._passes.values())


def test_a_later_decision_point_with_production_twice_the_waited_call_runs_the_trial(monkeypatch):
    """A process whose production calls cost twice its first waited call: the first bank's
    trial waits; a bank of the next search at a life where the waited figure says wait still
    waits without production's measurement, and with it (2x) the trial runs. Once it has
    played a round, a later bank whose stake is tiny does not stop it."""
    monkeypatch.setattr(time, "perf_counter", _clock(1e-6))
    monkeypatch.setattr(time, "thread_time", _clock(1e-9))
    first, rng = _bank_in_trial(2, 1.0)
    data = _data(rng, 1 << 15)
    TimeDomainFilterBank.filter_series_many([(first, data, {})])
    tr = _trial._TRIALS[_banktrial._trial_key(first)]
    assert tr.winner is None and _waits(tr) == 1 and set(first._arm_setup) == {0}
    wall = tr._job0_wall
    life = int(0.75 / wall)                             # 1x: a stake of 0.75 against 1.0

    def bank_of_next_search(life, setup0=1.0):
        b, _ = _inspiral_bank()
        b._life_calls, b._arm_setup = life, {0: setup0}
        return b
    second = bank_of_next_search(life)
    assert second._in_trial                             # the trial is still open
    TimeDomainFilterBank.filter_series_many([(second, data, {})])
    assert _waits(tr) == 2 and set(second._arm_setup) == {0}
    _banktrial._note_production(first.device, 2 * wall * 100, 100)     # production: 2x the waited call
    third = bank_of_next_search(life)
    TimeDomainFilterBank.filter_series_many([(third, data, {})])
    assert _waits(tr) == 2 and len(third._arm_setup) > 1 and tr.rounds >= 1
    fourth = bank_of_next_search(1, setup0=100.0)
    for _ in range(12):
        if tr.winner is not None:
            break
        TimeDomainFilterBank.filter_series_many([(fourth, data, {})])
    assert _waits(tr) == 2                         # never waits again once it has run
    won = tr.winner
    assert won is not None
    fifth = bank_of_next_search(life)
    assert not fifth._in_trial                          # the lock is read at its reference
    TimeDomainFilterBank.filter_series_many([(fifth, data, {})])
    assert tr.winner == won                             # nothing reverts
