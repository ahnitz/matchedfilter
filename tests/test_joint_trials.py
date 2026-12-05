"""Joint trials (_trial): block sizes, chains and the Q15 screen decided together by paired
rounds of complete configurations, for banks (_banktrial._joint_round) and for plans used on
their own (HierarchicalFilter.run_series)."""
import time

import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import TimeDomainFilterBank, _choice, _costfile, _settings, _trial
from matchedfilter import _banktrial
from matchedfilter import time_domain as td


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    mf.clear_autotune_cache()
    yield
    mf.clear_autotune_cache()


# ---- the round, on fake subjects with a fake clock -------------------------------------------

class _Clock:
    """perf_counter for _trial: advanced by the fake replays."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class _Subject:
    """An instance whose arms resolve to configurations through `conf`, whose replay costs
    `cost[config]` seconds (and settling `settle_cost` more), recording what ran."""

    def __init__(self, clock, conf, cost, settle_cost=0.0):
        self.clock, self.conf, self.cost, self.settle_cost = clock, conf, cost, settle_cost
        self.arm, self.ran, self.locked = _trial.DEFAULT, [], None

    def arm_config(self, label):
        # a plan's arm_config takes the trial lock (its model's screen setting): a round must
        # never resolve an arm while it holds the lock
        assert not _choice._AUTOTUNE_LOCK.locked()
        return self.conf.get(label, self.conf[_trial.DEFAULT])

    def use_arm(self, label):
        self.arm = label

    def lock_arm(self, label):
        self.arm, self.locked = label, label

    def replay(self):
        c = self.arm_config(self.arm)
        self.ran.append(c)
        self.clock.t += self.cost[c]
        return ("result", c)


def _drive(subject, arms, rounds=40, settle=None):
    tr = _trial.trial("t|unit", lambda: arms)
    out = []
    for _ in range(rounds):
        if tr.winner is not None:
            break
        out.append(_trial.run_round(tr, [subject], subject.replay, 1.0, settle=settle))
    return tr, out


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(time, "perf_counter", c)
    return c


ARMS = [_trial.DEFAULT, "n=4096", "n=model", "q15=0"]


def test_a_clearly_faster_arm_locks_and_a_slower_one_never_does(clock):
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "n=model": "c", "q15=0": "d"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 2.0, "c": 0.8, "d": 1.3})
    tr, out = _drive(s, ARMS)
    assert tr.winner == "n=model"
    # the round does not move the subject to the winner: it is left as the returned result
    # was made, and takes the winner at its next call
    assert s.locked is None and out[0] == ("result", "a") and out[-1] == ("result", conf[s.arm])
    s = _Subject(clock, conf, {"a": 1.0, "b": 2.0, "c": 1.2, "d": 1.3})
    mf.clear_autotune_cache()
    tr, _ = _drive(s, ARMS)
    assert tr.winner == _trial.DEFAULT


def test_a_tie_keeps_the_default(clock):
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "n=model": "c", "q15=0": "d"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.98, "c": 1.01, "d": 0.99})   # inside TIE
    tr, _ = _drive(s, ARMS)
    assert tr.winner == _trial.DEFAULT


def _loaded(clock, conf, factor, sd, seed):
    """A subject whose every run costs factor[config], times a lognormal load swing of sd."""
    rng = np.random.default_rng(seed)

    class Loaded(_Subject):
        def replay(self):
            c = self.arm_config(self.arm)
            self.ran.append(c)
            self.clock.t += factor[c] * float(np.exp(rng.normal(0.0, sd)))
            return ("result", c)
    return Loaded(clock, conf, {})


def test_a_large_gain_locks_under_heavy_load(clock):
    """Under +-25% a run, an arm 40% faster (the screen against no screen, 18-46% on the CPUs
    measured) is found."""
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "q15=1": "c"}
    found = 0
    for seed in range(20):
        mf.clear_autotune_cache()
        tr, _ = _drive(_loaded(clock, conf, {"a": 1.0, "b": 1.6, "c": 0.6}, 0.25, seed),
                       [_trial.DEFAULT, "n=4096", "q15=1"])
        found += tr.winner == "q15=1"
    assert found >= 19


def test_a_worse_arm_never_locks_under_heavy_load(clock):
    """Under the same load an arm 30% slower never locks."""
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "q15=0": "c"}
    for seed in range(50):
        mf.clear_autotune_cache()
        tr, _ = _drive(_loaded(clock, conf, {"a": 1.0, "b": 1.3, "c": 1.3}, 0.25, seed),
                       [_trial.DEFAULT, "n=4096", "q15=0"])
        assert tr.winner == _trial.DEFAULT, seed


def test_arms_resolving_alike_are_timed_once_and_can_only_tie(clock):
    """An arm an instance resolves to DEFAULT's configuration (the model's layout equal to the
    smallest size's, a screen the band does not have) shares its timing: one replay a round
    for both, and it cannot win."""
    conf = {_trial.DEFAULT: "a", "n=4096": "a", "n=model": "c", "q15=0": "a"}
    s = _Subject(clock, conf, {"a": 1.0, "c": 1.5})
    tr, _ = _drive(s, ARMS, rounds=1)
    assert sorted(set(s.ran)) == ["a", "c"] and len(s.ran) == 4      # settle + timed, two configs
    samples = tr.choice.samples
    assert samples["n=4096"] == samples[_trial.DEFAULT] == samples["q15=0"]


def test_settling_is_not_timed_and_the_order_alternates(clock):
    conf = {_trial.DEFAULT: "a", "n=4096": "b"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.7})
    settled = []

    def settle():
        clock.t += 100.0                     # a settling run's cost: not in the round
        settled.append(s.arm_config(s.arm))
    tr, _ = _drive(s, [_trial.DEFAULT, "n=4096"], rounds=2, settle=settle)
    assert tr.choice.samples[_trial.DEFAULT] == pytest.approx([1.0, 1.0])
    assert tr.choice.samples["n=4096"] == pytest.approx([0.7, 0.7])
    assert settled == ["a", "b", "b", "a"]          # reversed on the second round


def test_the_round_returns_defaults_result_kept_before_later_arms(clock):
    conf = {_trial.DEFAULT: "a", "n=4096": "b"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 1.5})
    kept = []
    tr = _trial.trial("t|keep", lambda: [_trial.DEFAULT, "n=4096"])
    res = _trial.run_round(tr, [s], s.replay, 1.0, keep=lambda r: kept.append(len(s.ran)) or r)
    assert res == ("result", "a")
    assert kept == [2]               # taken right after DEFAULT's timed run, before b ran
    assert s.arm == _trial.DEFAULT    # left on DEFAULT while the trial is open


def test_an_arm_that_cannot_win_leaves_the_rounds(clock):
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "n=model": "c"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 3.0, "c": 0.9})
    tr = _trial.trial("t|drop", lambda: [_trial.DEFAULT, "n=4096", "n=model"])
    for _ in range(3):
        _trial.run_round(tr, [s], s.replay, 1.0)
    assert "n=4096" in tr.choice.dropped and "n=4096" not in tr.live()
    s.ran.clear()
    _trial.run_round(tr, [s], s.replay, 1.0)
    assert "b" not in s.ran                     # no longer run


def test_a_replay_error_releases_the_guard(clock):
    class Boom(_Subject):
        def replay(self):
            raise RuntimeError("replay")
    s = Boom(clock, {_trial.DEFAULT: "a"}, {"a": 1.0})
    tr = _trial.trial("t|boom", lambda: [_trial.DEFAULT, "n=4096"])
    with pytest.raises(RuntimeError):
        _trial.run_round(tr, [s], s.replay, 1.0)
    assert not _choice.playing()


def test_a_lock_persists_across_processes_and_an_open_trial_does_not(clock, monkeypatch, tmp_path):
    """A trial's lock is kept in MF_COST_FILE and read back without a trial; an open trial's
    rounds are the process's own (a new process starts it afresh)."""
    monkeypatch.setenv("MF_COST_FILE", str(tmp_path / "costs.json"))
    conf = {_trial.DEFAULT: "a", "n=4096": "b"}
    arms = [_trial.DEFAULT, "n=4096"]
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.7})
    tr = _trial.trial("t|persist", lambda: arms)
    _trial.run_round(tr, [s], s.replay, 1.0)
    mf.clear_autotune_cache()                                       # a new process
    tr = _trial.trial("t|persist", lambda: arms)
    assert tr.rounds == 0 and tr.winner is None
    for _ in range(4 * _choice.rounds()[1]):
        if tr.winner is not None:
            break
        _trial.run_round(tr, [s], s.replay, 1.0)
    assert tr.winner == "n=4096"
    mf.clear_autotune_cache()
    assert _trial.winner("t|persist") == "n=4096"


def test_a_winner_on_noise_is_not_confirmed(clock):
    """An arm the rule picks must win again, alone against the default: a burst of wins that
    does not repeat leaves the default standing."""
    conf = {_trial.DEFAULT: "a", "n=4096": "b"}
    seq = iter([0.8] * _choice.rounds()[0] + [1.0] * 40)        # fast at first only

    class Burst(_Subject):
        def replay(self):
            c = self.arm_config(self.arm)
            self.ran.append(c)
            self.clock.t += next(seq) if c == "b" else 1.0
            return ("result", c)
    s = Burst(clock, conf, {})
    tr, _ = _drive(s, [_trial.DEFAULT, "n=4096"])
    assert tr.winner == _trial.DEFAULT


def test_labels_round_trip():
    """Every dimension's arms read back to themselves (_settings: one grammar for every trial),
    one move or several in DIMS order; a label that names no dimension or no value, or spells
    an arm out of order, is not an arm."""
    for label in (_settings.DEFAULT, "n=2048", "n=model", "q15=1", "q15=0",
                  "single=cpu", "side=cpu", "kern:coarse:256=tierb_256_c16w@64",
                  "n=4096,q15=0", "single=cpu,kern:coarse:256=tierb_256_c16w@64"):
        assert _settings.compose(_settings.moves(label)) == label
    assert _settings.moves("n=4096,q15=0") == {"n": 4096, "q15": False}
    for bad in ("chain=2048:256", "chain=+1", "blocks=2", "q15=2", "single=tpu", "n=", "fuse=0",
                "q15=0,n=4096", "n=4096,n=2048", "n=4096,"):
        with pytest.raises(ValueError):                    # chains are never arms
            _settings.moves(bad)


def test_a_pass_offers_the_winner_with_each_undecided_dimension_moved():
    proposals = ["n=4096", "n=model", "q15=1", "q15=0"]
    assert _settings.around(_trial.DEFAULT, proposals) == [_trial.DEFAULT] + proposals
    assert _settings.around("n=4096", proposals) == ["n=4096", "n=4096,q15=1", "n=4096,q15=0"]
    assert _settings.around("n=4096,q15=0", proposals) == ["n=4096,q15=0"]


def test_a_move_that_wins_only_after_another_is_found_by_the_next_pass(clock):
    """The screen off loses at the default size and wins at n=4096: the first pass locks
    n=4096, the pass around it locks the screen off there, and the search ends on both."""
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "q15=0": "c", "n=4096,q15=0": "d"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.8, "c": 1.2, "d": 0.6})
    tr, out = _drive(s, ["n=4096", "q15=0"])
    assert tr.winner == "n=4096,q15=0"
    # every round leaves the subject on the arm its returned result was made on: the default
    # in the first pass, n=4096 (the second pass's base) after it
    assert s.locked is None and out[0] == ("result", "a") and out[-1] == ("result", "b")
    assert s.arm == "n=4096"
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.8, "c": 1.2, "d": 0.82})
    mf.clear_autotune_cache()
    tr, _ = _drive(s, ["n=4096", "q15=0"])                 # a tie around n=4096 keeps it
    assert tr.winner == "n=4096" and s.locked is None and s.arm == "n=4096"


def test_each_pass_is_kept_and_an_open_pass_is_resumed(clock, monkeypatch, tmp_path):
    monkeypatch.setenv("MF_COST_FILE", str(tmp_path / "c.json"))
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "n=4096,q15=0": "d"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.8, "d": 0.6})
    tr = _trial.trial("t|unit", lambda: ["n=4096", "q15=0"])
    while tr.base == _trial.DEFAULT:
        _trial.run_round(tr, [s], s.replay, 1.0)
    assert tr.winner is None and tr.base == "n=4096"
    _trial.clear()
    assert _trial.winner("t|unit") is None                 # the pass around n=4096 is open
    tr = _trial.trial("t|unit", lambda: ["n=4096", "q15=0"])
    assert tr.base == "n=4096"                             # resumed there, not from DEFAULT
    while tr.winner is None:
        _trial.run_round(tr, [s], s.replay, 1.0)
    _trial.clear()
    assert _trial.winner("t|unit") == "n=4096,q15=0"


# ---- banks ------------------------------------------------------------------------------------

def _inspiral_bank(seed=5):
    rng = np.random.default_rng(seed)
    counts = list(rng.integers(300, 900, 48))
    rate, df = 2048.0, 1.0 / 16
    f = np.arange(int(rate / 2 / df) + 1) * df
    w = np.where((f > 20) & (f < 900), np.maximum(f, 1.0) ** (-7.0 / 3), 0.0)
    taps = []
    for c in counts:
        ff = np.fft.rfftfreq(c, 1 / rate)
        amp = np.sqrt(np.interp(ff, f, w))
        h = np.fft.irfft(amp * np.exp(2j * np.pi * rng.random(ff.size)), c)
        taps.append((h / np.linalg.norm(h)).astype(np.float32))
    bank = TimeDomainFilterBank(taps, tap_counts=counts, engine='hier', threshold=5.5,
                                false_dismissal=0.001, binsize=256)
    bank.set_reference(w, delta_f=df)
    return bank, rng


def _data(rng, L=1 << 16):
    x = ((rng.standard_normal(L) + 1j * rng.standard_normal(L)) / np.sqrt(2)).astype(np.complex64)
    x[30000:30400] += 40 * np.exp(1j * np.linspace(0, 30, 400))
    return x


def test_a_run_settles_an_undecided_trial_on_the_base_it_has_reached(clock):
    """A budgeted run's block that ends with its key's trial undecided settles the key for
    the run (RunTrials.end_block) on the trial's current base -- the arm an earlier pass
    locked, which its banks were running -- not on DEFAULT."""
    conf = {_trial.DEFAULT: "a", "n=4096": "b", "n=4096,q15=0": "d"}
    s = _Subject(clock, conf, {"a": 1.0, "b": 0.8, "d": 0.6})
    tr = _trial.trial("t|unit", lambda: ["n=4096", "q15=0"])
    while tr.base == _trial.DEFAULT:
        _trial.run_round(tr, [s], s.replay, 1.0)
    assert tr.winner is None and tr.base == "n=4096"
    run = _banktrial.RunTrials()
    run.started.add("t|unit")
    run.end_block()
    assert run.settled == {"t|unit": "n=4096"}


def test_a_bank_proposes_sizes_chains_and_the_screen_and_starts_on_the_default():
    bank, _ = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    bank._prepare_arms()
    arms = bank._joint_arms()
    assert arms[0] == _trial.DEFAULT
    assert [a for a in arms if a.startswith("n=")] == [_settings.arm("n", n) for n in bank._trial_cands[1:]]
    assert bank._layout_rank == bank._arm_rank(_trial.DEFAULT) == 0     # the smallest size
    assert {n for _, n in bank.chosen_layout} == {bank._trial_cands[0]}
    assert all(p._governed for p in bank._layout_plans(0))              # the bank's trial governs


def _calls_to_lock(bank):
    """The most calls a bank's trial can take to lock. The trial is a coordinate search: a
    pass runs up to the cap of rounds, an arm that beats the base must win again in up to
    as many, and a pass that moves is followed by another, one per dimension at most and a
    last one that keeps its base. On a real clock an arm can win (20 rounds when both moves
    pay 20%, 26 with 15% timing noise), which twice the cap did not allow for: the arm64
    sanitizer Nightly of 2026-11-17 was still in its trial after 21 calls."""
    moves = {m.split("=")[0] for a in bank._joint_arms() if a != _trial.DEFAULT
             for m in a.split(",")}
    return (len(moves) + 1) * 2 * _choice.rounds()[1] + 1


def test_a_banks_trial_runs_without_a_cost_file_switches_exactly_and_locks(monkeypatch, affordable):
    """Without MF_COST_FILE a bank's real calls are the trial's rounds; every arm reports the
    same triggering templates as an untrialled bank; the trial locks, and a later bank
    builds only the winner's layout."""
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    plain, _ = _inspiral_bank()
    plain._in_trial = False
    data = _data(rng)
    ref = set(np.unique(plain.filter_series(data).template_indices))
    for _ in range(_calls_to_lock(bank)):
        out = TimeDomainFilterBank.filter_series_many([(bank, data, {})])[0]
        assert set(np.unique(out.template_indices)) == ref
        if not bank._in_trial:
            break
    assert not bank._in_trial and bank._layouts is None                # locked, the rest freed
    w = _trial.winner(_banktrial._trial_key(bank))
    assert w is not None and bank._bank_arm == w
    later, _ = _inspiral_bank()
    assert later._layouts is None and not later._in_trial              # only the winner built
    assert later.chosen_layout == bank.chosen_layout


def test_a_bank_adopts_a_persisted_lock_without_pricing(monkeypatch, tmp_path):
    """A lock on file applies at the bank's first reference: no trial, and for a lock that
    fixes no block size, no block-size pricing -- the default (smallest) size alone."""
    monkeypatch.setenv("MF_COST_FILE", str(tmp_path / "costs.json"))
    bank, _ = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    key = _banktrial._trial_key(bank)
    smallest = bank._trial_cands[0]
    for k in ("choice|joint|" + key, "choice|joint|%s|q15=0" % key):          # a finished search
        _costfile._store_cost(str(tmp_path / "costs.json"), k, {"value": "q15=0"})
    mf.clear_autotune_cache()                                          # a new process
    from matchedfilter import _calibration
    priced = []
    orig = _calibration.price_block_sizes
    monkeypatch.setattr(_calibration, "price_block_sizes", lambda *a, **k: priced.append(1) or orig(*a, **k))
    again, rng = _inspiral_bank()
    assert _banktrial._trial_key(again) == key
    assert again._layouts is None and not again._in_trial and not priced
    assert {n for _, n in again.chosen_layout} == {smallest}
    TimeDomainFilterBank.filter_series_many([(again, _data(rng, 1 << 15), {})])
    assert all(p._arm == "q15=0" and not p._q15 for p in again._layout_plans(0))


def test_a_banks_size_lock_builds_that_size():
    bank, _ = _inspiral_bank()
    if len(bank._trial_cands) < 3:
        pytest.skip("one single size only")
    other = bank._trial_cands[1]
    tr = _trial.trial(_banktrial._trial_key(bank), bank._joint_arms)
    tr.choice.lock(_settings.arm("n", other))
    tr.choice.lock(tr.base)                               # the pass around it keeps it
    assert tr.winner == _settings.arm("n", other)
    again, _ = _inspiral_bank()
    assert {n for _, n in again.chosen_layout} == {other} and again._layouts is None


# ---- plans used on their own --------------------------------------------------------------------

def _plan(chain=None, nt=7, seed=123):
    rng = np.random.default_rng(seed)
    n = 1024
    k = np.arange(n)
    power = np.where((k > 4) & (k < n // 2), np.maximum(k, 1.0) ** (-7.0 / 3), 0.0)
    p = mf.HierarchicalFilter(n, 1, nt, snr=5.5, fd=1e-3, chain=chain)
    p.set_reference(power)
    t = (rng.normal(size=(nt, n)) + 1j * rng.normal(size=(nt, n))).astype(np.complex64)
    p.set_templates(t / np.linalg.norm(t, axis=1, keepdims=True))
    series = rng.normal(size=8192).astype(np.float32)
    starts = (np.arange(7) * n).astype(np.int64)
    return p, series, starts


def _run(p, series, starts, raw=False):
    m = len(starts)
    return p.run_series(series, starts=starts, win_start=np.zeros(m, np.int64),
                        win_end=np.full(m, p.n, np.int64), raw=raw)


@pytest.mark.parametrize("raw", [False, True])
def test_a_plans_rounds_return_the_defaults_results(raw, affordable):
    """The screen changes no result, so a pinned plan's rounds (its only arms: the screen) give
    the same peaks as an untrialled run; raw results, which reuse buffers, are copies."""
    if not mf._hierarchical._q15_available(256):
        pytest.skip("backend has no Q15 screen")
    p, series, starts = _plan(chain=(256, 512))
    p._governed = True                                  # no trial: the reference result
    ref = _run(p, series, starts, raw=raw)
    ref = tuple(x.copy() for x in ref) if raw else ref.copy()
    p._governed = False
    for _ in range(3):
        got = _run(p, series, starts, raw=raw)
        for a, b in (zip(got, ref) if raw else [(got, ref)]):
            np.testing.assert_array_equal(a, b)
    (trial,) = mf.get_autotune_state()["trials"].values()
    assert set(trial["arms"]) == {_trial.DEFAULT, "q15=1", "q15=0"}
    assert len(trial["samples"][_trial.DEFAULT]) == 3
    assert tuple(p.config) == (256, 512)                 # a pinned chain stands


def test_no_trial_with_autotune_off_or_inside_a_bank(monkeypatch):
    p, series, starts = _plan()
    p._governed = True
    _run(p, series, starts)
    assert not mf.get_autotune_state()["trials"]
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    q, series, starts = _plan()
    _run(q, series, starts)
    assert not mf.get_autotune_state()["trials"] and q.autotune_info["status"] == "model"


def test_a_plan_runs_its_model_chain_whatever_the_arm():
    """Arms move the screen (and a bank's block size), never a plan's chain: its model's."""
    p, series, starts = _plan()
    _run(p, series, starts)
    chain = tuple(p.config)
    assert chain == p.autotune_info["model"]
    for arm in (_trial.DEFAULT, "q15=1", "q15=0", "n=4096", "n=model"):
        p.use_arm(arm)
        assert tuple(p.config) == chain
        assert p.arm_config(arm)[0] == chain
    if mf._hierarchical._q15_available(chain[0]):
        p.use_arm("q15=1")
        assert p._q15
        p.use_arm("q15=0")
        assert not p._q15


def _settle_run(times, builds):
    """_settle over replays taking times[i] and building builds[i] recordings."""
    from matchedfilter import _banktrial
    now, made, i = [0.0], [0], [0]

    def replay():
        now[0] += times[i[0]]
        made[0] += builds[i[0]]
        i[0] += 1
    return _banktrial._settle(replay, lambda: made[0], clock=lambda: now[0])


def test_a_gpu_batch_settles_to_a_steady_time_not_only_to_no_builds():
    """A joint round's settle on a GPU replays until a replay builds nothing AND runs within
    half the tie of the one before: a batch that has built everything can still run 10-25%
    slower for a replay or two (dev3), and settled by builds alone the arm played first in a
    round read 14-21% slower than the same configuration played later."""
    # builds on the first replay, then runs slower for two more before it is steady
    assert _settle_run([10.0, 8.0, 6.5, 5.0, 5.05], [3, 0, 0, 0, 0]) == 5
    # steady at once after the build: two replays
    assert _settle_run([10.0, 5.0, 5.0], [3, 0, 0]) == 3
    assert _settle_run([5.0, 5.0], [0, 0]) == 2
    # a replay within the tolerance that built something is not steady state
    assert _settle_run([5.0, 5.0, 5.0], [0, 1, 0]) == 3
    # never steady: bounded
    from matchedfilter import _banktrial
    assert _settle_run([10.0, 5.0, 10.0, 5.0, 10.0, 5.0], [0] * 6) == _banktrial._SETTLE_REPLAYS
    assert _banktrial._SETTLE_TOL == pytest.approx(0.025)


def test_get_autotune_state_does_not_deadlock_on_single_arm_trial():
    mf.clear_autotune_cache()
    _trial.trial("t|single_arm", lambda: [_trial.DEFAULT])
    state = mf.get_autotune_state()
    assert state["trials"]["t|single_arm"]["winner"] == _trial.DEFAULT


def test_held_playing_flag_is_thread_local():
    import threading
    other_saw = []
    ready = threading.Event()
    proceed = threading.Event()

    def worker():
        ready.wait(timeout=5.0)
        other_saw.append(_choice.playing())
        proceed.set()

    t = threading.Thread(target=worker)
    t.start()
    with _choice.held():
        assert _choice.playing() is True
        ready.set()
        proceed.wait(timeout=5.0)
    t.join(timeout=5.0)
    assert other_saw == [False]
    assert _choice.playing() is False


def test_unsampled_banks_defer_non_default_layouts_and_pricing(monkeypatch, affordable):
    """During set_reference, banks in an open trial build only DEFAULT's layout (rank 0), free
    raw taps immediately, and defer block-size pricing and extra HMF builds to the _ROUND_BANKS
    sampled banks in _joint_round."""
    from matchedfilter import _calibration
    priced = []
    orig = _calibration.price_block_sizes
    monkeypatch.setattr(_calibration, "price_block_sizes",
                        lambda *a, **k: priced.append(1) or orig(*a, **k))

    banks_and_rngs = [_inspiral_bank(seed=20 + i) for i in range(6)]
    banks = [b for b, _ in banks_and_rngs]
    assert getattr(banks[0], "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"

    assert not priced, "set_reference must not run price_block_sizes before trial sampling"
    for b in banks:
        assert b._raw_taps is None and b._taps_list is None
        assert b._layouts[0] is not None
        assert all(s is None for s in b._layouts[1:])

    data = _data(banks_and_rngs[0][1], 1 << 15)
    # Run one joint round across all 6 banks: only _ROUND_BANKS (2) banks materialize arms.
    TimeDomainFilterBank.filter_series_many([(b, data, {}) for b in banks])
    materialized = sum(1 for b in banks if b._layouts is not None and all(s is not None for s in b._layouts))
    unmaterialized = sum(1 for b in banks if b._layouts is not None and any(s is None for s in b._layouts))
    assert materialized <= _banktrial._ROUND_BANKS
    assert unmaterialized >= len(banks) - _banktrial._ROUND_BANKS
    # The round's banks built all their candidate layouts up front (_prepare_arms), the rest
    # none: a bank prices only in its first round, never in a later pass of the trial.
    prepared = [b for b in banks if b._arms_ready]
    assert len(prepared) == _banktrial._ROUND_BANKS
    assert all(_holds_live_layouts(b) for b in prepared)


def _holds_live_layouts(bank):
    """Whether a bank that prepared its arms holds the candidate layout of every arm its
    trial still plays (how many arms a round drops depends on the timings, so the layouts of
    dropped arms may or may not be there); a locked bank holds none."""
    if bank._layouts is None:
        return True
    tr = _trial.trial(_banktrial._trial_key(bank), bank._joint_arms)
    return all(bank._layouts[bank._arm_rank(a)] is not None for a in tr.live())


def test_multi_round_batch_bounds_sampled_banks_and_locks_all(monkeypatch, affordable):
    """Across an entire multi-round trial on a large batch, at most _TRIAL_SAMPLE_BANKS banks
    ever materialize non-default layouts (zero after the cohort warmup rounds), and locking
    locks every bank in the batch."""
    from matchedfilter import _calibration
    priced_calls = []
    orig = _calibration.price_block_sizes
    monkeypatch.setattr(_calibration, "price_block_sizes",
                        lambda *a, **k: priced_calls.append(1) or orig(*a, **k))

    banks_and_rngs = [_inspiral_bank(seed=100 + i) for i in range(16)]
    banks = [b for b, _ in banks_and_rngs]
    assert getattr(banks[0], "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"

    data = _data(banks_and_rngs[0][1], 1 << 15)
    warmup_rounds = _banktrial._TRIAL_SAMPLE_BANKS // _banktrial._ROUND_BANKS
    for _ in range(warmup_rounds):
        if all(not b._in_trial for b in banks):
            break
        TimeDomainFilterBank.filter_series_many([(b, data, {}) for b in banks])
    calls_after_cohort_warmup = len(priced_calls)
    ever_sampled = sum(1 for b in banks if b._layouts is None or b._arms_ready)
    if _trial.winner(_banktrial._trial_key(banks[0])) is None:        # the trial is still open
        assert ever_sampled <= _banktrial._TRIAL_SAMPLE_BANKS
        # A sampled bank built every candidate layout in its first round (_prepare_arms): what
        # keeps later rounds from pricing, whichever configurations the trial's passes reach.
        # It holds the layout of every arm still live; a dropped arm's is freed at once.
        assert all(_holds_live_layouts(b) for b in banks if b._arms_ready)

    for _ in range(_calls_to_lock(banks[0])):
        if all(not b._in_trial for b in banks):
            break
        TimeDomainFilterBank.filter_series_many([(b, data, {}) for b in banks])
        # While still open, no round beyond the cohort warmup may price a new bank.
        if any(b._in_trial for b in banks):
            assert len(priced_calls) == calls_after_cohort_warmup

    assert all(not b._in_trial and b._layouts is None for b in banks)


def test_lazy_non_default_arm_lock_matches_direct_build():
    """Locking a bank onto an unmaterialized non-default block-size arm builds that layout on
    demand from rank 0's group taps and matches a fresh bank built directly at that size."""
    bank, rng = _inspiral_bank(seed=42)
    if len(bank._trial_cands) < 3 or bank._layouts is None:
        pytest.skip("need at least two single block sizes")
    other = bank._trial_cands[1]
    arm = _settings.arm("n", other)
    rank = bank._arm_rank(arm)
    assert bank._layouts[rank] is None

    # Lock directly onto the unmaterialized arm without calling _prepare_arms first.
    bank._lock_arm(arm)
    assert bank._layouts is None
    assert {n for _, n in bank.chosen_layout} == {other}

    tr = _trial.trial(_banktrial._trial_key(bank), bank._joint_arms)
    tr.choice.lock(arm)
    tr.choice.lock(tr.base)
    direct, _ = _inspiral_bank(seed=42)
    assert direct.chosen_layout == bank.chosen_layout
    for i in range(len(bank.filters_f)):
        np.testing.assert_array_equal(bank.filters_f[i], direct.filters_f[i])
    x = _data(rng, 1 << 15)
    r1 = bank.filter_series(x)
    r2 = direct.filter_series(x)
    np.testing.assert_array_equal(r1.template_indices, r2.template_indices)
    np.testing.assert_allclose(np.abs(r1.snr), np.abs(r2.snr), rtol=2e-5, atol=1e-4)



def test_a_call_that_ends_the_trial_leaves_the_bank_as_its_results_were_made(monkeypatch, affordable):
    """The call whose round decides the trial returns the results of the arm it started on.
    A caller's hook reads the bank after the call (the block length and the filter of a
    template, to rebuild the correlation around a peak), so the bank must still describe
    those results: a winner with another block size is applied when the bank is next called,
    not before the call returns. Reported from a PyCBC search on 2026-12-01: after the
    switch from 1024 to 2048 the hook's signal-consistency tests read 2048-sample filters
    against peaks found in 1024-sample blocks."""
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    other = next(a for a in bank._joint_arms() if a.startswith("n="))
    real = _banktrial._arm_cost

    def cost(tr, label, seconds, calls, life, templates):
        real(tr, label, seconds, calls, life, templates)        # keeps the record of the call
        return 0.4 if label == other else 1.0                    # the other size always wins

    monkeypatch.setattr(_banktrial, "_arm_cost", cost)
    data = _data(rng)
    sizes = set()
    for _ in range(_calls_to_lock(bank)):
        was_in_trial = bank._in_trial
        out = TimeDomainFilterBank.filter_series_many([(bank, data, {})])[0]
        assert out.template_indices.size
        reported = np.array([bank.get_block_length(int(t)) for t in out.template_indices])
        assert np.array_equal(reported, out.block_lengths)
        assert all(bank.get_filter_f(int(t)).size == n
                   for t, n in zip(out.template_indices[:8], out.block_lengths[:8]))
        sizes.update(out.block_lengths.tolist())
        if not was_in_trial:
            break
    assert not bank._in_trial and _trial.winner(_banktrial._trial_key(bank)) == other
    assert len(sizes) > 1                                        # the block size did change


@pytest.fixture
def affordable(monkeypatch):
    """Every trial step may be taken: the rule that weighs a trial's cost against the work
    left (_choice.Choice.afford) reads this process's timings, which a test of what a trial
    does to a bank must not depend on."""
    monkeypatch.setattr(_choice.Choice, "afford", lambda self, upcoming, stake: True)


def _peaks(results):
    """A call's peaks as a sorted list of (template, sample, block length), and their SNRs in
    that order."""
    order = np.lexsort((results.sample_indices, results.template_indices))
    return (list(zip(results.template_indices[order].tolist(), results.sample_indices[order].tolist(),
                     results.block_lengths[order].tolist())), results.snr[order])


def test_a_size_dropped_in_one_pass_is_built_again_when_a_later_pass_offers_it(monkeypatch, affordable):
    """A round frees the layouts of the block sizes it drops. When the screen setting wins the
    first pass, the pass around it offers those sizes again with that setting, and the bank
    builds their layouts again and plays on to a lock. (It raised a TypeError on every later
    call: the reference the layouts are built from had been let go once all were built.)"""
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    screen = next((a for a in bank._joint_arms() if a.startswith("q15=")), None)
    if screen is None:
        pytest.skip("no screen arm on this device")
    real = _banktrial._arm_cost

    def cost(tr, label, seconds, calls, life, templates):
        real(tr, label, seconds, calls, life, templates)
        return 0.4 if label == screen else 1.0              # the screen arm wins; sizes lose

    monkeypatch.setattr(_banktrial, "_arm_cost", cost)
    data = _data(rng)
    released = False
    for _ in range(_calls_to_lock(bank) + 1):
        TimeDomainFilterBank.filter_series_many([(bank, data, {})])
        released = released or (bank._layouts is not None and None in bank._layouts)
        if not bank._in_trial:
            break
    assert released                                          # a dropped size's layout was freed
    assert not bank._in_trial and _trial.winner(_banktrial._trial_key(bank)) == screen


def test_a_candidate_layout_that_fails_to_build_leaves_the_bank_filtering_as_before(monkeypatch, affordable):
    """The first round builds every candidate layout over the one in use. A build that fails
    part-way (out of memory) raises to the caller, and the bank then filters exactly as
    before. (It was left on the half-built layout and returned no peaks, without an error.)"""
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    data = _data(rng)
    before = _peaks(bank.filter_series(data))
    real = td._TemplateGroup

    def failing(*args, **kwargs):
        # the first group of the first candidate built: the second block size's layout,
        # which always differs from the one in use (the model's may coincide with it)
        raise MemoryError("simulated")

    monkeypatch.setattr(td, "_TemplateGroup", failing)
    with pytest.raises(MemoryError):
        TimeDomainFilterBank.filter_series_many([(bank, data, {})])
    monkeypatch.setattr(td, "_TemplateGroup", real)
    after = _peaks(bank.filter_series(data))
    assert after[0] == before[0] and len(before[0]) > 0
    np.testing.assert_array_equal(after[1], before[1])


def test_a_candidate_whose_plans_fail_to_resolve_leaves_the_bank_on_its_layout(monkeypatch, affordable):
    """The first round also resolves each candidate layout's plans (their chains). If that
    fails for a candidate after its layout was built and switched to, the bank goes back to
    the layout it was on: it is called by its arm's name, so it must not be left running
    another arm's layout."""
    from matchedfilter import HierarchicalFilter
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    data = _data(rng)
    before = _peaks(bank.filter_series(data))
    home = bank._built
    real = HierarchicalFilter.arm_configs

    def failing(self, label):
        if bank._layout_rank != 0:                           # a candidate's plan
            raise MemoryError("simulated")
        return real(self, label)

    monkeypatch.setattr(HierarchicalFilter, "arm_configs", failing)
    with pytest.raises(MemoryError):
        TimeDomainFilterBank.filter_series_many([(bank, data, {})])
    monkeypatch.setattr(HierarchicalFilter, "arm_configs", real)
    assert bank._layout_rank == 0 and bank._built is home
    after = _peaks(bank.filter_series(data))
    assert after[0] == before[0]
    np.testing.assert_array_equal(after[1], before[1])


def test_a_lock_whose_layout_fails_to_build_leaves_the_bank_filtering(monkeypatch, affordable):
    """A bank the trial never sampled frees its layout before it builds the winner's (two
    layouts never share memory). If that build fails, the error reaches the caller and the
    bank is back on the default size, filtering as a bank that never left it does. (It was
    left without groups and raised on every later call.)"""
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    plain, _ = _inspiral_bank()
    plain._in_trial = False
    data = _data(rng)
    want = _peaks(plain.filter_series(data))
    real, calls = type(bank)._build, []

    def failing(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise MemoryError("simulated")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(bank), "_build", failing)
    with pytest.raises(MemoryError):
        bank._lock_arm(_settings.arm("n", bank._trial_cands[1]))
    monkeypatch.setattr(type(bank), "_build", real)
    got_results = bank.filter_series(data)
    got = _peaks(got_results)
    assert got[0] == want[0] and len(want[0]) > 0
    np.testing.assert_array_equal(got[1], want[1])
    assert all(bank.get_block_length(t) == n for t, _, n in got[0])
    # and its trial is over for it: on the default, it neither tries that layout again nor
    # plays further rounds
    assert not bank._in_trial and bank._bank_arm == _trial.DEFAULT


def _loud(results, floor=8.0):
    """The peaks above `floor`, as a sorted list of (template, sample), and their SNRs."""
    keep = np.abs(results.snr) >= floor
    order = np.lexsort((results.sample_indices[keep], results.template_indices[keep]))
    return (list(zip(results.template_indices[keep][order].tolist(),
                     results.sample_indices[keep][order].tolist())), results.snr[keep][order])


def test_whichever_arm_wins_every_call_gives_the_loud_peaks_of_a_bank_without_a_trial(
        monkeypatch, affordable):
    """A trial changes how a bank computes, never what a caller is owed. For each arm in
    turn made the winner, every call of the bank -- during the rounds, at the switch and
    after the lock -- returns the loud peaks (well above threshold, where no gate may
    dismiss) of a bank that runs with autotune off, at the same samples with the same SNR."""
    data = _data(np.random.default_rng(5))
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    plain, _ = _inspiral_bank()
    want = _loud(plain.filter_series(data))
    assert len(want[0]) > 20
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    probe, _ = _inspiral_bank()
    arms = [a for a in probe._joint_arms() if a != _trial.DEFAULT]
    assert len(arms) >= 2
    real = _banktrial._arm_cost
    for winner in arms:
        mf.clear_autotune_cache()

        def cost(tr, label, seconds, calls, life, templates, winner=winner):
            real(tr, label, seconds, calls, life, templates)      # keeps the record of the call
            return 0.4 if label == winner else 1.0

        monkeypatch.setattr(_banktrial, "_arm_cost", cost)
        bank, _ = _inspiral_bank()
        for call in range(_calls_to_lock(bank) + 2):
            got = _loud(TimeDomainFilterBank.filter_series_many([(bank, data, {})])[0])
            assert got[0] == want[0], (winner, call)
            np.testing.assert_allclose(got[1], want[1], rtol=1e-4, err_msg="%s call %d" % (winner, call))
        assert not bank._in_trial
        assert _trial.winner(_banktrial._trial_key(bank)).split(",")[0] == winner.split(",")[0]


def _decide_for_another_size(monkeypatch, bank, data):
    """Play the bank's trial through filter_series_many until its round decides for the first
    other block size; returns the results of that deciding call."""
    other = next(a for a in bank._joint_arms() if a.startswith("n="))
    real = _banktrial._arm_cost

    def cost(tr, label, seconds, calls, life, templates):
        real(tr, label, seconds, calls, life, templates)
        return 0.4 if label == other else 1.0

    monkeypatch.setattr(_banktrial, "_arm_cost", cost)
    for _ in range(_calls_to_lock(bank)):
        out = TimeDomainFilterBank.filter_series_many([(bank, data, {})])[0]
        if _trial.winner(_banktrial._trial_key(bank)) is not None:
            return out
    raise AssertionError("the trial did not decide")


def test_a_bank_called_on_its_own_takes_the_winner_too(monkeypatch, affordable):
    """After the round that decides its trial a bank is still as that round's results were
    made. Its next full call takes the winner -- also a call of its own (filter_series), not
    only a batch -- and frees the other layouts. (A bank only ever called directly after
    the decision stayed in its trial for good, holding every candidate layout.)"""
    bank, rng = _inspiral_bank()
    data = _data(rng)
    decided = _decide_for_another_size(monkeypatch, bank, data)
    assert bank._in_trial and bank._layouts is not None       # as the deciding call left it
    assert set(decided.block_lengths.tolist()) == {bank.get_block_length(0)}
    out = bank.filter_series(data)
    assert not bank._in_trial and bank._layouts is None
    assert bank._bank_arm == _trial.winner(_banktrial._trial_key(bank))
    assert set(out.block_lengths.tolist()) == {bank.get_block_length(0)}


def test_a_bank_whose_results_are_being_read_stays_as_they_were_made(monkeypatch, affordable):
    """While a caller reads a bank's last results (a search's hook: _banktrial.reading), a
    call it makes on the bank, full or not, leaves the bank's block lengths and filters as
    those results were made; the winner is taken at the first call after the reading."""
    bank, rng = _inspiral_bank()
    data = _data(rng)
    decided = _decide_for_another_size(monkeypatch, bank, data)
    lengths = set(decided.block_lengths.tolist())
    held = bank._built
    with _banktrial.reading([bank]):
        again = bank.filter_series(data)
        many = TimeDomainFilterBank.filter_series_many([(bank, data, {})])[0]
        assert set(again.block_lengths.tolist()) == set(many.block_lengths.tolist()) == lengths
        # the same layout object, still in its trial, with its candidates
        assert bank._built is held and bank._in_trial and bank._layouts is not None
    bank.filter_series(data)
    assert not bank._in_trial and bank._layouts is None
