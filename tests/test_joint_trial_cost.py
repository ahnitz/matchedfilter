"""A bank's joint trial weighs each arm's full cost: the setup its lock makes a bank pay beyond
the cheapest arm's, plus its timed calls times the calls a bank gets (_banktrial._joint_round,
_arm_cost). Rounds are driven here by a fake clock and injected setups, so nothing depends on
timing."""
import json
import time

import numpy as np
import pytest

import matchedfilter as mf
from matchedfilter import TimeDomainFilterBank, _costfile, _settings, _trial
from matchedfilter import _banktrial
from matchedfilter.search import HierarchicalSearch

from test_joint_trials import _inspiral_bank, _data
from test_hierarchical_search import _tree, _inputs, LEAF

MODEL = _settings.arm("n", "model")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("MF_COST_FILE", raising=False)
    monkeypatch.setenv("MF_AUTOTUNE", "1")
    mf.clear_autotune_cache()
    yield
    mf.clear_autotune_cache()


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class _Bank:
    """A subject whose replay costs `per_call[arm]` seconds on the fake clock."""

    def __init__(self, clock, per_call):
        self.clock, self.per_call, self.arm, self.locked = clock, per_call, _trial.DEFAULT, None

    def arm_config(self, label):
        return label

    def use_arm(self, label):
        self.arm = label

    def lock_arm(self, label):
        self.arm = self.locked = label

    def replay(self):
        self.clock.t += self.per_call[self.arm]
        return self.arm


def _trial_with_setup(key, setup_per_template):
    """A bank trial over DEFAULT and n=model whose sampled banks measured these setups per
    template (rank 0 the default's layout, rank 1 the model's), as _note_setup keeps them."""
    tr = _trial.trial(key, lambda: [_trial.DEFAULT, MODEL])
    tr._sig = (1024, "model")
    tr._setup_rows = [dict(enumerate(row)) for row in setup_per_template]
    tr._calls, tr._lives = {}, []
    tr.parts = lambda: _banktrial._bank_parts(tr)
    return tr


def _decide(monkeypatch, life, per_call, setup_rows, templates=100, key="t|cost"):
    clock = _Clock()
    monkeypatch.setattr(time, "perf_counter", clock)
    tr = _trial_with_setup(key, setup_rows)
    bank = _Bank(clock, per_call)
    for _ in range(200):
        if tr.winner is not None:
            break
        tr._lives.append(life)
        _trial.run_round(tr, [bank], bank.replay, 1.0,
                         cost=lambda a, t: _banktrial._arm_cost(tr, a, t, 1, life, templates))
    return tr


# model: 20% faster a call; its lock costs 0.05 s more setup per template (5 s a bank)
PER_CALL = {_trial.DEFAULT: 1.0, MODEL: 0.8}
SETUP = [(0.0, 0.05), (0.0, 0.04), (0.0, 0.06)]


def test_an_arm_faster_a_call_loses_over_a_short_life(monkeypatch):
    """Over 2 calls a bank pays 5 s of setup to save 0.4 s: the default stands."""
    assert _decide(monkeypatch, 2, PER_CALL, SETUP).winner == _trial.DEFAULT


def test_the_same_arm_wins_over_a_long_life(monkeypatch):
    """Over 1000 calls the 200 s it saves pay for its 5 s of setup: it locks, confirmed."""
    tr = _decide(monkeypatch, 1000, PER_CALL, SETUP)
    assert tr.winner == MODEL


def test_without_setup_the_rule_is_the_timed_calls(monkeypatch):
    """An arm that moves no setup is judged on its calls alone, at any life."""
    zero = [(0.0, 0.0)] * 3
    assert _decide(monkeypatch, 1, PER_CALL, zero).winner == MODEL


def test_near_break_even_the_default_stands(monkeypatch):
    """At the break-even (25 calls: 25 s against 5 s + 20 s) and above it until the arm is
    cheaper by more than the tie (5%: 33 calls), the default stands; past that the arm wins."""
    for life, want in ((20, _trial.DEFAULT), (25, _trial.DEFAULT), (30, _trial.DEFAULT),
                       (33, _trial.DEFAULT), (40, MODEL)):
        mf.clear_autotune_cache()
        assert _decide(monkeypatch, life, PER_CALL, SETUP, key="t|even%d" % life).winner == want


def test_the_setup_estimate_is_the_median_over_sampled_banks():
    """A sampled bank that paid for what the job shares (the first draws at a size) does not
    set the estimate: the median of the banks' setups per template does."""
    tr = _trial_with_setup("t|median", [(0.0, 0.05), (0.0, 0.9), (0.0, 0.04)])
    assert _banktrial._setup_estimate(tr, 1) == pytest.approx(0.05)
    assert _banktrial._setup_estimate(tr, 0) == 0.0


def test_the_record_keeps_the_parts_of_each_arms_cost(monkeypatch, tmp_path):
    path = tmp_path / "costs.json"
    monkeypatch.setenv("MF_COST_FILE", str(path))
    tr = _decide(monkeypatch, 1000, PER_CALL, SETUP, key="t|parts")
    assert tr.winner == MODEL
    rec = json.loads(path.read_text())["choice|joint|t|parts"]
    assert rec["value"] == MODEL
    assert rec["setup"][MODEL] == pytest.approx(0.05) and rec["setup"][_trial.DEFAULT] == 0.0
    assert rec["call"][MODEL] == pytest.approx(0.8) and rec["call"][_trial.DEFAULT] == pytest.approx(1.0)
    assert rec["calls"] == 1000


def test_a_lock_judged_on_calls_alone_is_not_read(monkeypatch, tmp_path):
    """A bank trial's lock under the earlier key ("bank|...", judged on timed calls alone) is
    not read: the bank opens a trial, which a lock under the new key ("bank-cost|...") ends."""
    path = str(tmp_path / "costs.json")
    monkeypatch.setenv("MF_COST_FILE", path)
    bank, _ = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    key = _banktrial._trial_key(bank)
    assert key.startswith("bank-cost|")
    old = "choice|joint|bank|" + key[len("bank-cost|"):]
    for k in (old, old + "|" + MODEL):
        _costfile._store_cost(path, k, {"value": MODEL})
    mf.clear_autotune_cache()                                          # a new process
    again, _ = _inspiral_bank()
    assert again._in_trial and again._bank_arm == _trial.DEFAULT
    assert _trial.winner(_banktrial._trial_key(again)) is None
    _costfile._store_cost(path, "choice|joint|" + key, {"value": _trial.DEFAULT})
    mf.clear_autotune_cache()
    third, _ = _inspiral_bank()
    assert not third._in_trial and third._layouts is None


def test_a_bank_on_its_own_counts_the_calls_it_has_had(monkeypatch):
    """With no search to say how many calls it gets, a bank's life is the calls it has had."""
    bank, rng = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    assert _banktrial._life(bank) == 1                                         # before its first call
    data = _data(rng, 1 << 15)
    for k in range(1, 4):
        if not bank._in_trial:
            break
        TimeDomainFilterBank.filter_series_many([(bank, data, {})])
        assert bank._calls_seen == k and _banktrial._life(bank) == k


def test_a_search_gives_each_leaf_bank_the_calls_of_its_run():
    """A search hands each leaf bank the calls its run makes of it: one a chunk and channel
    (a CPU bank serves both channels); with a windows callable it does not know them."""
    rng = np.random.default_rng(3)
    root = _tree(rng)
    inputs = _inputs(rng, nblocks=3)
    search = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    search.run(inputs)
    banks = list(search._leaf_banks.values())
    assert banks and all(b._life_calls == 3 * 2 for b in banks)
    windowed = HierarchicalSearch([root], threshold=0.0, leaf_options=LEAF)
    windowed.run(inputs, windows=lambda leaf, chunk, channel, extra: None)
    assert all(b._life_calls is None for b in windowed._leaf_banks.values())


def test_a_sampled_bank_measures_the_setup_of_every_layout(monkeypatch):
    """A sampled bank's setup is measured where it runs: the default's layout at its first
    reference, each candidate layout as the trial builds it (_prepare_arms); the trial keeps
    each layout's excess over the cheapest per template."""
    ticks = iter(np.arange(0.0, 1e6, 1.0))
    monkeypatch.setattr(time, "thread_time", lambda: float(next(ticks)))
    bank, _ = _inspiral_bank()
    assert getattr(bank, "_layouts", None), "a new bank with block sizes to choose from holds its candidate layouts"
    ranks = range(len(bank._candidate_sig))
    assert set(bank._arm_setup) == {0}
    bank._prepare_arms()
    assert set(bank._arm_setup) == set(ranks) and all(v > 0 for v in bank._arm_setup.values())
    tr = _trial_with_setup("t|note", [])
    _banktrial._note_setup(tr, bank)
    _banktrial._note_setup(tr, bank)                                           # once a bank
    assert len(tr._setup_rows) == 1
    row = tr._setup_rows[0]
    assert set(row) == set(ranks) and min(row.values()) == 0.0


def test_a_layout_shared_with_another_rank_is_charged_that_ranks_build():
    """The model's layout often prices every batch at a size a single-size arm offers: the trial
    then built it once, for that arm, and the model's rank cost only its pricing. A lock on the
    model builds it in every bank, so its setup is its pricing plus the shared rank's build."""
    class _B:
        tap_counts = np.zeros(10)
        _candidate_sig = (1024, 2048, "model")
        _arm_setup = {0: 1.0, 1: 3.0, 2: 0.2}
        _arm_shares = {2: 1}
    tr = _trial_with_setup("t|share", [])
    _banktrial._note_setup(tr, _B())
    assert tr._setup_rows[0] == pytest.approx({0: 0.0, 1: 0.2, 2: 0.22})


class _KeyBank:
    """What a bank's trial key reads: its device as given, candidates and statistics."""
    _trial_cands = (1024, 2048, "model")
    threshold, false_dismissal = 6.0, 0.001

    def __init__(self, device):
        self.device = device
        self.two_sided_output = False


def test_the_trial_key_names_the_device_the_bank_runs_on(monkeypatch):
    """Banks on different devices join different trials (and keep different records): the
    key names the device a bank runs on -- a GPU by ordinal and name, the CPU with its SIMD
    target -- and a bank given no device (MF_DEVICE's) gets the key of that device named."""
    from matchedfilter import _core
    from matchedfilter.device import Device
    monkeypatch.setenv("MF_DEVICE", "cpu")
    gpu = Device("gpu", 0, "Some GPU", "vulkan")
    cpu_key = _banktrial._trial_key(_KeyBank("cpu"))
    assert _banktrial._trial_key(_KeyBank(None)) == cpu_key
    assert _banktrial._trial_key(_KeyBank(gpu)) != cpu_key
    assert "|cpu:0 %s|" % _core.backend() in cpu_key
    assert "|gpu:0 Some GPU|" in _banktrial._trial_key(_KeyBank(gpu))
    # the single-template side's choice names it the same way
    assert _banktrial._single_choice(None, 1024, 8).store_key == _banktrial._single_choice("cpu", 1024, 8).store_key
    assert _banktrial._single_choice(gpu, 1024, 8).store_key == "single-device|gpu:0 Some GPU|1024|8"


def test_a_dropped_arms_layouts_are_released_with_the_collector_off():
    """An arm the trial drops never runs again: its candidate layouts and their plans go at
    once (_release_layouts), with nothing left for the garbage collector to find; the
    default's layout (the others' template source) and the live arms' stay."""
    import gc
    import weakref
    bank, _ = _inspiral_bank()
    if not getattr(bank, "_layouts", None) or len(bank._layouts) < 3:
        pytest.skip("the model offered fewer than three layouts")
    bank._prepare_arms()
    other = bank._arm_rank(_settings.arm("n", bank._trial_cands[1]))
    model = bank._arm_rank(MODEL)
    # the model's layout may be the other size's (or the default's) partition: then it stays
    shared = bank._layouts[model].get("_built") is bank._layouts[other].get("_built")
    plans = [weakref.ref(g._plan) for g in bank._layouts[other]["_built"] if g.__dict__.get("_plan") is not None]
    assert plans
    was = gc.isenabled()
    gc.disable()
    try:
        bank._release_layouts({0, model} if not shared else {0})
        if not shared:
            assert bank._layouts[other] is None
            assert all(p() is None for p in plans)
        assert bank._layouts[0] is not None
        assert all(g.__dict__.get("_plan") is not None for g in bank._layouts[0]["_built"] if g.is_hier)
    finally:
        if was:
            gc.enable()


def test_the_round_that_decides_is_the_last_one_run_and_is_logged_before_the_lock(monkeypatch, capsys):
    """The round whose result locks the trial is the last one played: no replay runs after
    it, and its log line comes before the lock's."""
    monkeypatch.setenv("MF_AUTOTUNE_LOG", "1")
    clock = _Clock()
    monkeypatch.setattr(time, "perf_counter", clock)
    tr = _trial_with_setup("t|last", [(0.0, 0.05)])
    bank = _Bank(clock, PER_CALL)
    replays = []

    def replay():
        replays.append(bank.arm)
        return bank.replay()
    rounds = 0
    while tr.winner is None:
        _trial.run_round(tr, [bank], replay, 1.0,
                         cost=lambda a, t: _banktrial._arm_cost(tr, a, t, 1, 2, 100))
        rounds += 1
    assert tr.winner == _trial.DEFAULT
    # every round played its two arms once untimed and once timed, and nothing after the lock
    assert len(replays) == rounds * 2 * 2
    n = len(replays)
    _trial.run_round(tr, [bank], replay, 1.0)          # locked: the winner runs once
    assert len(replays) == n + 1
    log = [line for line in capsys.readouterr().err.splitlines() if "TRIAL t|last" in line]
    lock = next(i for i, line in enumerate(log) if "->" in line)
    assert any("round %d:" % rounds in line for line in log[:lock])
    assert not any(" round " in line for line in log[lock + 1:])
