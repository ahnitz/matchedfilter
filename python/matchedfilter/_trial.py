"""Joint trials: every coupled measured choice of a filter decided at once, on real calls.

A filter's measured choices -- a bank's block size and the Q15 screen of its plans' first tiers
-- are decided together, by one trial per key, over complete configurations (each plan's gate
chain is the model's: a chain's merit depends on the profile, and a pooled chain decision
sampled on a search's first banks picked one faster there and 5-10% slower over the rest):

  * an arm is a label. DEFAULT is every dimension at its default -- a bank's smallest
    candidate block size, and for each plan the model's screen setting for its chain -- and it
    is the preference: it stands unless another arm is clearly faster. (The smallest size, not
    the model's priced layout: a tie keeps the layout that needs no pricing, and the model
    misjudged block sizes under load, 2026-10-25.) In a first pass every other arm moves one
    dimension -- a block size ("n=4096", or the model's priced layout, "n=model"), the screen ("q15=0") --
    and the instance's model fills in the rest, conditional on it. Both are properties of the
    machine, the same for every profile, so the banks a trial samples first stand for the rest.
    An instance that cannot take an arm's value (a block size that is not among its candidates,
    a screen its first band does not have) runs its default there: its smallest candidate size,
    no screen.
  * instances resolve an arm to a configuration (arm_config) and run it (use_arm); arms an
    instance resolves alike are one configuration, timed once, so they can only tie.
  * a sample is a paired round: every distinct configuration of the live arms run on the same
    work back to back, each after an untimed settling run, the order reversed every round.
    What a round holds for an arm is its cost over the work its instances will do (run_round's
    `cost`): the setup the arm makes an instance pay beyond the cheapest arm's, plus the timed
    call times the calls the instance will get. A bank's arms differ in setup (a block size's
    layout, its pricing, its plans' clustering and gate law), and a lock makes every later bank
    pay it: on a cluster GPU a trial that timed calls alone locked a layout that added 50 s of
    setup to a PyCBC job to save 1.5 s of filtering (2026-11-28). Where no arm moves setup (a
    plan's screen) the cost is the timed call. Rounds pool as ratios to DEFAULT
    (_choice.paired_choice), never as raw costs, so instances of different cost -- banks of
    other profiles, plans of other shapes -- pool into one trial.
  * an arm that can no longer win is dropped from later rounds (_choice.Choice.round). An arm
    the rule picks over DEFAULT must then win again, alone against DEFAULT in fresh rounds,
    before it locks (Choice confirm): with seven challengers on a loaded node one passes the
    rule on noise more often than one does. A pass ends at its cap of rounds, or at its
    budget of calls that could not be rounds, with its base standing unless an arm was
    clearly faster twice.
  * a trial is a coordinate search (current_pass): when a pass locks an arm other than its
    base, the next pass starts from that arm and offers it with each dimension it has not
    moved moved too ("n=4096,q15=0"), so a move that only pays after another is found; the
    search ends at a pass that keeps its base. A first pass that keeps DEFAULT ends it, so a
    trial costs a second pass only when something moved.
  * the search's end is applied by each instance resolving the winning label (lock_arm), now
    and in instances made later; every pass's lock is kept in MF_COST_FILE (store key
    "joint|" + key, then pass_key's) when one is set. A later process takes the locked passes
    and runs the first open one afresh: rounds are not kept between processes. A bank reads its
    trial's stored passes at its own life (stored_search's judge, time_domain._bank_judge), and
    a trial that cannot be afforded (_choice.Choice.afford) stores no pass.

Instances are TimeDomainFilterBanks (their block sizes and their plans' screens;
time_domain._joint_round) and HierarchicalFilters used on their own (their screen;
HierarchicalFilter.run_series). A plan inside a bank is governed by the bank's trial and runs
none of its own.
"""
from typing import Callable, Dict, Optional, Sequence

from . import _choice, _settings
from ._choice import _AUTOTUNE_LOCK, _log_autotune


#: The arm with every dimension at its default (see the module docstring): the preference.
DEFAULT = _settings.DEFAULT


#: A trial ends after this many calls of its instances that could not be a round (follow-ups,
#: calls too small to stand for the work) without a decision; DEFAULT then stands.
UNROUNDED_BUDGET = 64


def pass_key(key: str, base) -> str:
    """The store key of a coordinate pass around base (the first pass's, around DEFAULT, is key)."""
    return key if base == DEFAULT else "%s|%s" % (key, base)


def current_pass(make: Callable[[object, list], "_choice.Choice"], proposals: Sequence[str]):
    """A coordinate search's pass now: the first open one, or the last when the search is over
    (its winner is the search's). make(base, arms) gives the pass around base (its arms
    _settings.around(base, proposals), base first: base is its preference); a pass that locks
    an arm other than its base opens the pass around that arm. A pass with nothing left to
    move locks its base at once, so the search's end is on file like any pass."""
    base = DEFAULT
    while True:
        arms = _settings.around(base, proposals)
        ch = make(base, arms)
        if ch.winner is None and len(arms) < 2:
            with _AUTOTUNE_LOCK:
                ch.lock(base)
        if ch.winner is None or ch.winner == base:
            return ch
        base = ch.winner


#: What a judge (stored_search) returns for a pass whose record does not decide for the
#: caller: the pass runs afresh in this process (reopened), and its lock replaces the record.
REOPEN = object()

#: store key -> the pass bases this process reopened (stored_search; Trial._make).
_REOPENED: Dict[str, set] = {}


def stored_search(key: str, judge: Optional[Callable[[dict, str], object]] = None):
    """The end of a coordinate search kept in MF_COST_FILE under key (pass_key), or None
    while a pass is open. judge(record, base), when given, answers each pass from its record
    instead of the record's "value": a label, None to take the value (a record it cannot read
    otherwise), or REOPEN (the record does not decide for the caller: the pass is open in this
    process, Trial runs it afresh)."""
    base = DEFAULT
    while True:
        pk = pass_key(key, base)
        rec = _choice.stored_record(pk)
        if rec is None:
            return None
        w = judge(rec, base) if judge is not None else None
        if w is REOPEN:
            with _AUTOTUNE_LOCK:
                _REOPENED.setdefault(key, set()).add(base)
            return None
        value = _settings.valid(str(rec["value"]))
        if w is None:
            w = value
        elif w != value and w != base and _choice.stored_record(pass_key(key, w)) is None:
            # the judge moved off the stored lock to an arm whose pass was never run: what
            # follows it is not known, so this pass runs afresh
            with _AUTOTUNE_LOCK:
                _REOPENED.setdefault(key, set()).add(base)
            return None
        if w is None or w == base:
            return w
        base = w


class Trial:
    """One key's joint trial: a coordinate search (current_pass) of paired measured choices
    (_choice.Choice) over arm labels, DEFAULT first."""

    def __init__(self, key: str, arms: Sequence[str]):
        self.key = key
        self.proposals = [a for a in dict.fromkeys(arms) if a != DEFAULT]
        self._passes: Dict[str, _choice.Choice] = {}
        #: parts() -> dict: the parts of each arm's cost the instances measured, kept in each
        #: pass's record beside its lock (time_domain._joint_round: setup per template, the
        #: timed call, the calls an instance gets)
        self.parts: Optional[Callable[[], dict]] = None

    def _make(self, base, arms):
        ch = self._passes.get(base)
        if ch is None:
            what = "TRIAL %s" % self.key + ("" if base == DEFAULT else " around %s" % base)
            if base != DEFAULT:
                _log_autotune("%s: arms %s", what, list(arms))
            with _AUTOTUNE_LOCK:
                fresh = base in _REOPENED.get("joint|" + self.key, ())
            ch = self._passes[base] = _choice.Choice(
                tuple(arms), store_key=pass_key("joint|" + self.key, base), what=what,
                budget=(0, UNROUNDED_BUDGET), label=str, parse=_settings.valid, confirm=True,
                kind="joint", fresh=fresh)
            ch.fields = lambda: (self.parts() if self.parts is not None else {})
            # what the trial has spent counts against every later pass too (Choice.afford)
            ch.spent = sum(p.spent for b, p in self._passes.items() if b != base)
        return ch

    @property
    def choice(self) -> "_choice.Choice":
        """The pass now (current_pass)."""
        return current_pass(self._make, self.proposals)

    @property
    def base(self):
        """What the subjects run while the trial is open: the current pass's base."""
        return self.choice.preference

    @property
    def winner(self) -> Optional[str]:
        ch = self.choice
        return ch.winner

    @property
    def arms(self):
        """Every arm the trial has offered, pass by pass (the first pass's first)."""
        self.choice                                         # the passes reached so far
        return tuple(dict.fromkeys(a for ch in self._passes.values() for a in ch.candidates))

    def live(self):
        return self.choice.live()

    @property
    def rounds(self) -> int:
        """Rounds of every pass so far."""
        return sum(len(ch.samples.get(ch.preference, ())) for ch in self._passes.values())

    def round(self, timings: Dict[str, float]) -> Optional[str]:
        self.choice.round(timings)
        return self.winner

    def tick(self) -> Optional[str]:
        """A call of the trial's instances that could not be a round."""
        ch = self.choice
        with _AUTOTUNE_LOCK:
            ch.tick()
        return self.winner


#: key -> Trial, for the process (forgotten by clear_autotune_cache).
_TRIALS: Dict[str, Trial] = {}


def trial(key: str, arms: Callable[[], Sequence[str]]) -> Trial:
    """The trial of key, made on first use with the arms arms() proposes (the first instance's
    proposal: later instances resolve the same labels)."""
    with _AUTOTUNE_LOCK:
        tr = _TRIALS.get(key)
    if tr is None:
        proposed = list(arms())
        created = False
        with _AUTOTUNE_LOCK:
            tr = _TRIALS.get(key)
            if tr is None:
                tr = _TRIALS[key] = Trial(key, proposed)
                created = True
        if created:
            _log_autotune("TRIAL %s arms %s", key, list(tr.arms))
    return tr


def winner(key: str, judge: Optional[Callable[[dict, str], object]] = None) -> Optional[str]:
    """The key's lock: reached in this process or kept in MF_COST_FILE (None if neither);
    judge answers the stored passes (stored_search)."""
    with _AUTOTUNE_LOCK:
        tr = _TRIALS.get(key)
    if tr is not None:
        return tr.winner
    return stored_search("joint|" + key, judge)


def run_round(tr: Trial, subjects: Sequence, replay: Callable[[], object], work: float,
              settle: Optional[Callable[[], None]] = None,
              keep: Optional[Callable[[object], object]] = None,
              cost: Optional[Callable[[str, float], float]] = None):
    """One paired round of tr over subjects, all on the same work (Choice.play: the one round
    engine): each distinct configuration of the live arms is put on every subject (use_arm),
    run untimed (settle(), else replay(): a GPU batch settles by replaying until it builds no
    more recordings) and then timed over one replay(), the order reversing every round.
    The round belongs to the trial's current pass (current_pass). Returns the result of the
    pass's base's timed replay (passed through keep() as soon as it is taken, before another
    arm's replay can reuse its buffers). The subjects are left on that base, the arm the
    returned result was made on, whatever the round decided: each takes up the winner
    (lock_arm), or runs the next pass's arms, at its next call. `work` (the round's
    pairs) only scales the log (MF_AUTOTUNE_LOG): rounds are judged as
    ratios to DEFAULT. cost(label, seconds) is the arm's cost the round holds, its timed
    replay taking `seconds` (the module docstring; default: the seconds, for subjects whose
    arms do not move setup)."""
    def use(label):
        for s in subjects:
            s.use_arm(label)

    def run(label):
        use(label)
        return replay()

    def warm(label):
        use(label)
        (settle or replay)()

    ch = tr.choice

    def note(values):
        # logged before the rule judges the round, so a lock it makes is logged after it
        _log_autotune("%s round %d: %s", ch.what, tr.rounds + 1,
                      {a: "%.3g" % (v / max(work, 1e-30)) for a, v in values.items()})
    home = ch.preference
    try:
        res = ch.play(run, set(), config=lambda a: tuple(s.arm_config(a) for s in subjects),
                      warm=warm, keep=keep, cost=cost, note=note)
    except BaseException:
        use(home)
        raise
    # The subjects are left as the returned result was made: a caller reads a subject after
    # the call (a bank's block length and filter for a peak), so a winner or a new pass's
    # base with another configuration is taken up at the subject's next call, not here.
    use(home)
    return res


def clear() -> None:
    with _AUTOTUNE_LOCK:
        _TRIALS.clear()
        _REOPENED.clear()
