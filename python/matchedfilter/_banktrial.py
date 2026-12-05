"""The joint trial of a TimeDomainFilterBank and the device trials of its batches.

A bank's joint trial (_trial: paired timed rounds of complete configurations) chooses its
block size, gate chain and screen: a round of it runs on a batch of bank calls
(_joint_round), weighs each arm's setup against its timed calls over the banks' lives
(_arm_cost, _bank_score), and is afforded against the stake of the decision (_bank_stake,
_choice.Choice.afford); a stored lock is read at the reader's own life (_bank_judge,
_bank_lock). The device trials of a GPU batch (_gpu_batch) and the choice of where a
single-template call runs (_single_choice) live here too. The bank's own side of the trial --
its arms, their configurations and layouts (TimeDomainFilterBank._joint_arms, _arm_config,
_use_arm, _lock_arm, _prepare_arms) -- stays on the bank class.

What this module may import: the package's modules below the bank (_calibration, _choice,
_core, _settings, _trial, device, _hierarchical) at top level, never time_domain or anything
that imports it. time_domain imports this module at top level, and _batches and search use it;
the bank class it replays (TimeDomainFilterBank.filter_series_many) is imported inside
_joint_round, at call time. Code here calls its own names through the module's globals, so a
test that patches a name on this module (monkeypatch.setattr(_banktrial, "_arm_cost", ...))
reaches every caller.
"""

import itertools
import time
import weakref
from contextlib import contextmanager

import numpy as np

from . import _calibration, _choice, _core, _settings, _trial
from . import device as _device
from ._choice import _AUTOTUNE_LOCK, TIE as _TIE, _autotune_enabled, held, playing
from ._hierarchical import _record_cpu_trial


def _trial_key(bank):
    """The joint trial a bank joins: its device, its block-size candidates (smallest single
    sizes, then "model"), its statistics. An arm means the same for every bank of the key, so
    the banks of a search pool their rounds into one trial and one lock. "bank-cost": the
    rounds hold each arm's full cost (_joint_round); a lock stored under the earlier "bank"
    key was judged on timed calls alone, and named the device as given (None for MF_DEVICE's,
    so a CPU job and a GPU job shared it): it is not read. The device is the one the bank
    runs on (_device_name)."""
    return _key_of(bank, bank._trial_cands, bank.two_sided_output)


def _key_of(bank, cands, two_sided):
    """The trial key of a bank of bank's device, threshold and false-dismissal budget with
    these block-size candidates and two-sidedness (_trial_key)."""
    key = "bank-cost|%s|%s|%g|%g" % (_device_name(bank.device),
                                     ",".join(str(n) for n in cands),
                                     float(bank.threshold), float(bank.false_dismissal))
    # A bank whose gates see half its output power (two_sided_output) runs other chains at
    # other costs: its arms are a trial of their own.
    return key + "|two-sided" if two_sided else key


class RunTrials:
    """The joint trials of the leaf banks of one run of a search under a memory budget, which
    builds its banks block by block: a key's trial is one decision for the run, as without a
    budget, where every bank of the key is in the run's first batch.

    The search sets ``later`` at each block to the leaves of its later blocks, whose calls a
    block's trial stakes as the key's (_bank_stake), so the stake is the run's, not the
    block's. ``settled`` holds the keys the run has settled -- a trial the run could not afford,
    or one begun in a block that ended before it decided -- and the arm their later banks take
    (_bank_lock): they are built out of trial and run on the table from their first chunk.
    Nothing here outlives the run: what a block-sized view settled is not a lock a later run
    inherits (the unbudgeted path stores no refusal either), and a trial begun stays open in
    the process store, as it does without a budget."""

    def __init__(self):
        self.later = []         # (tap counts, analytic, complex taps, calls in the run) of later leaves
        self.settled = {}       # trial key -> the arm the run's later banks take
        self.started = set()    # trial keys whose rounds began in this run

    def end_block(self):
        """Settle, for the rest of the run, every key whose trial began in the block and has
        not decided: a later block's banks are new, and joining the rounds would prepare
        their candidate layouts again. They take the trial's current base (_trial.Trial.base):
        DEFAULT in its first pass, else the arm an earlier pass locked."""
        for key in self.started:
            tr = _trial._TRIALS.get(key)
            if key not in self.settled and (tr is None or tr.winner is None):
                self.settled[key] = tr.base if tr is not None else _trial.DEFAULT

    def later_calls(self, bank):
        """The calls the run's later leaves of bank's trial key get (bank stands for the
        key's device, threshold and false-dismissal budget)."""
        from .time_domain import _BLOCK_TRIAL_RANKS     # (time_domain imports this module)
        key = _trial_key(bank)
        total = 0
        for counts, analytic, complex_taps, calls in self.later:
            # the key the leaf's bank will join, its sizes derived as its constructor does
            cands = tuple(bank._single_sizes(counts, analytic)[:_BLOCK_TRIAL_RANKS - 1]) + ("model",)
            if _key_of(bank, cands, not complex_taps and not analytic) == key:
                total += int(calls)
        return total


def _device_name(device):
    """The device a call runs on as the cost file's records name it: a GPU as its device
    trials' records do (_gpu_devs: ordinal and name), the CPU with its SIMD target
    (_core.backend, as its price records). A device given as None is MF_DEVICE's."""
    d = _device.parse(device)
    if d.kind == "gpu":
        return _gpu_devs([d])[0]
    return "%s %s" % (d, _core.backend())


def _rank_in(sig, label) -> int:
    """The candidate layout (its index in sig, a bank's _candidate_sig) an arm runs: its own
    for "n=" (a size, or the model's priced layout), else the default -- the first."""
    sig = list(sig or ("model",))
    want = _settings.moves(label).get("n", sig[0])
    return sig.index(want) if want in sig else 0


def _median(values):
    return float(np.median(values)) if len(values) else 0.0


def _bank_parts(tr):
    """What a bank trial's record keeps beside its lock (_trial.Trial.parts): per arm, the
    setup it makes a bank pay beyond the cheapest arm's per template (seconds, median over
    the sampled banks) and its timed call (seconds per job, median over its rounds), and the
    calls a bank gets (median over the rounds)."""
    sig = getattr(tr, "_sig", ())
    calls = getattr(tr, "_calls", {})
    return {"setup": {str(a): _setup_estimate(tr, _rank_in(sig, a)) for a in calls},
            "call": {str(a): _median(v) for a, v in calls.items()},
            "calls": _median(getattr(tr, "_lives", []))}


def _setup_estimate(tr, rank):
    """The setup a lock on the rank-th layout makes a bank pay beyond its cheapest layout's,
    per template: the median over the trial's sampled banks (_note_setup) of each one's own,
    which leaves out a bank that paid for what the job shares (the first draws of the gate law
    at a block size, a cost calibration)."""
    return _median([row[rank] for row in getattr(tr, "_setup_rows", ()) if rank in row])


def _bank_score(setup, call, templates, calls):
    """An arm's full cost over banks' lives, the one score a bank trial ranks its arms by --
    in its rounds (_arm_cost) and when a later process reads a stored record (_bank_judge):
    the setup its lock makes them pay beyond the cheapest arm's, per template, times their
    templates, plus its time per call (job) times the calls they get."""
    return float(setup) * float(templates) + float(calls) * float(call)


def _arm_cost(tr, label, seconds, calls, life, templates):
    """An arm's cost a bank trial's round holds (_joint_round): _bank_score of its setup
    estimate (_setup_estimate) over the round's templates and of its timed replay of `calls`
    jobs, `seconds`, over the calls the round's banks get (`life` per job replayed). Keeps the
    timed call for the record (_bank_parts)."""
    per_call = seconds / max(calls, 1)
    tr._calls.setdefault(label, []).append(per_call)
    return _bank_score(_setup_estimate(tr, _rank_in(tr._sig, label)), per_call, templates,
                       life * max(calls, 1))


#: device name -> [seconds, calls]: production's wall time of leaf calls (bank calls) in this
#: process, which a search adds after each run (HierarchicalSearch.run, from its leaf timing),
#: less the batches a joint trial took (_joint_round): the second measurement of a bank
#: trial's stake (_call_wall).
_PRODUCTION = {}


def _note_production(device, seconds, calls):
    """Add seconds of leaf wall time over `calls` bank calls on device to _PRODUCTION."""
    rec = _PRODUCTION.setdefault(_device_name(device), [0.0, 0])
    rec[0] += float(seconds)
    rec[1] += int(calls)


def _call_wall(tr, device):
    """A bank trial's wall time per bank call: the larger of its own settled, waited call of the
    default (tr._job0_wall) and production's measured wall per call in this process so far
    (_PRODUCTION). The waited call reads below production's on a device with many jobs in
    flight (an RTX 6000: 0.47 against 0.72-0.78 ms a call), and production has no measurement
    before the first search's leaf stage has run, so a first decision takes the waited call
    and a later one production's own."""
    wall = getattr(tr, "_job0_wall", None)
    seconds, calls = _PRODUCTION.get(_device_name(device), (0.0, 0))
    if calls > 0 and seconds > 0:
        wall = max(wall or 0.0, seconds / calls)
    return wall


def _bank_stake(tr, banks, here):
    """What a bank trial's decision can change over the life the library knows (the stake of
    _choice.Choice.afford): the wall time per bank call (_call_wall: host and device time, which
    an arm could save either of) times the calls each of the trial's banks in the batch still
    gets in the run, summed over the banks. A bank's calls are its jobs: one per chunk and
    channel (_life_calls), less those it has had before this batch; here[id(bank)] is its jobs
    in this batch, which count as calls still to come. None where a bank's life is not known (a
    bank used on its own, a search with a windows callable): the rule does not apply there.
    Not counted: the single-template follow-ups a caller runs on a bank (their number is not
    known when the trial decides), which a block size changes too."""
    if not banks:
        return None
    wall = _call_wall(tr, banks[0].device)
    if wall is None:
        return None
    left = 0
    for b in banks:
        life = getattr(b, "_life_calls", None)
        if not life:
            return None
        before = int(getattr(b, "_calls_seen", 0)) - int(here.get(id(b), 0))
        left += max(int(life) - before, 0)
    # under a memory budget, the run's later blocks' banks of the key too (RunTrials)
    run = getattr(banks[0], "_trial_run", None)
    if run is not None:
        left += run.later_calls(banks[0])
    return float(wall) * left


def _prepare_step(tr, bank, rank, banks=()):
    """The predicted thread time of building a bank's rank-th candidate layout (the next step
    of a trial's preparation, _prepare_arms), from this process's own measurements:
      * the bank's default layout's measured setup (_arm_setup[0]: its layout, build and
        chains), for a rank another bank of the trial has built already;
      * for the first build of a rank, which pays the first-time work at a size the default
        does not run (gate-law draws, chain tables, the cost calibration of each size it
        prices), the dearest of: the default's measured setup over the trial's banks (the first
        bank's, which paid that work at the default's size), this bank's plus the dearest
        cost calibration this process has measured (_calibration.MEASURED), and the dearest
        first build of another rank the trial has measured.
    None when nothing has been measured: the step is taken and measured (afford).
    How wrong it can be: the default's first-time work stands in for a larger size's (in a cold
    8060S job the whole preparation, two layouts on six banks, cost 5.3 s against the first
    bank's default setup of 2.6 s; a calibration at another size took 0.5-0.7x the first one's
    thread time, which also starts the device), and the model's layout may price two or three
    sizes, not one. An under-prediction costs the one step taken before the next check (a
    calibration and its draws: about 2 s on the 8060S; one layout's draws and chains, about
    0.6 s on its CPU); an over-prediction leans to the preference."""
    own = (getattr(bank, "_arm_setup", None) or {}).get(0)
    if rank in getattr(tr, "_ranks_built", set()):
        return own
    dearest = max([(getattr(b, "_arm_setup", None) or {}).get(0) or 0.0 for b in banks]
                  + list(getattr(tr, "_first_builds", ())), default=0.0)
    cal = max(_calibration.MEASURED) if _calibration.MEASURED else None
    if own is None and cal is None and not dearest:
        return None
    return max(float(dearest), float(own or 0.0) + float(cal or 0.0))


#: Serial numbers that name banks for as long as the process runs (_bank_serial).
_BANK_SERIALS = itertools.count(1)


def _bank_serial(bank):
    """A number naming bank, never another: an id() is reused once its object is freed, and
    a search under a memory budget builds and frees banks block by block."""
    serial = bank.__dict__.get("_trial_serial")
    if serial is None:
        serial = bank.__dict__["_trial_serial"] = next(_BANK_SERIALS)
    return serial


def _charge_steps(tr, ch):
    """Charge a trial's Choice (ch) for the candidate layouts its sampled banks have built since
    the last charge: each one's measured thread time (_arm_setup, rank >= 1), once per bank
    (named by _bank_serial); a rank built on one bank is no longer a first build
    (_prepare_step)."""
    charged = tr.__dict__.setdefault("_charged", set())
    built = tr.__dict__.setdefault("_ranks_built", set())
    for ref in getattr(tr, "_prepared", ()):
        b = ref()
        if b is None:
            continue
        for r, v in (getattr(b, "_arm_setup", None) or {}).items():
            if r and (_bank_serial(b), r) not in charged:
                charged.add((_bank_serial(b), r))
                if r not in built:
                    tr.__dict__.setdefault("_first_builds", []).append(v)
                built.add(r)
                ch.charge(v)


def _bank_judge(bank):
    """How a bank reads a stored record of its trial (_trial.stored_search's judge): the
    record's parts -- each arm's setup per template and time per call -- scored with this
    bank's own templates and life by the trial's score (_bank_score) and rule (the paired rule
    over that one row, _choice.paired_choice: an arm other than the pass's base wins only
    cheaper by more than the tie), not the record's value, which was judged at the life of
    the job that wrote it. None (every record's value stands) when the bank's life is not
    known. For one record (judge(record, base)):
      * no parts, or parts of fewer than two arms (a lock written before parts were kept, or
        by a contest that ended with no round): the record's value stands;
      * parts that miss an arm the key offers (a block size of its candidates) or the pass's
        base, or that are not finite and positive: _trial.REOPEN -- the parts cannot decide,
        and the pass runs afresh in this process;
      * otherwise the arm the rule picks.
    The parts carry the trial's known bias: the sampled banks' setup estimate is 3-14x the
    job's real difference (toward the default); it is read as stored."""
    life = getattr(bank, "_life_calls", None)
    if not life:
        return None
    templates = max(len(bank.tap_counts), 1)
    offered = {_trial.DEFAULT} | {_settings.arm("n", n) for n in getattr(bank, "_trial_cands", ())[1:]}

    def judge(rec, base):
        setup, call = rec.get("setup"), rec.get("call")
        if not isinstance(setup, dict) or not isinstance(call, dict) or len(call) < 2:
            return None
        arms = [a for a in call if _settings.valid(str(a)) is not None]
        if base not in arms or not offered.issubset(arms) or any(a not in setup for a in arms):
            return _trial.REOPEN
        try:
            scores = {a: _bank_score(setup[a], call[a], templates, life) for a in arms}
        except (TypeError, ValueError):
            return _trial.REOPEN
        if not all(np.isfinite(v) and v > 0 for v in scores.values()):
            return _trial.REOPEN
        w, _ = _choice.paired_choice({a: [v] for a, v in scores.items()}, base, 1, minimum=1)
        return _settings.valid(str(w if w is not None else base))
    return judge


def _bank_lock(bank):
    """A bank's trial's lock (_trial.winner) as the bank reads it: the arm its search's run
    under a memory budget settled for its key (RunTrials), else one reached in this process,
    or a stored record judged with the bank's own life (_bank_judge); None while its trial is
    open."""
    run = getattr(bank, "_trial_run", None)
    if run is not None:
        arm = run.settled.get(_trial_key(bank))
        if arm is not None:
            return arm
    return _trial.winner(_trial_key(bank), _bank_judge(bank))


@contextmanager
def reading(banks):
    """While a caller's hook reads the results of these banks' last calls (their peaks, with
    the banks' block lengths and filters), the banks stay as those results were made: a call
    the hook makes on one of them, full or of one template, neither takes a decided trial's
    winner nor plays a round. A search holds its leaf banks so while its on_peaks hooks run."""
    banks = list(banks)
    for bank in banks:
        bank._readers = getattr(bank, "_readers", 0) + 1
    try:
        yield
    finally:
        for bank in banks:
            bank._readers -= 1


def take_lock(bank):
    """Move a bank to its trial's winner if the trial has decided, the bank has not yet taken
    it, and nobody is reading the bank's last results (reading). The round that decides a
    trial leaves its banks as their returned results were made (_trial.run_round), so the
    winner is taken at the start of a bank's next full call -- a batch (_joint_round), a call
    of its own (TimeDomainFilterBank.filter_series) -- or by its search before a chunk.
    Returns nothing."""
    if getattr(bank, "_in_trial", False) and not getattr(bank, "_readers", 0):
        won = _bank_lock(bank)
        if won is not None:
            bank._lock_arm(won)


def _note_setup(tr, bank):
    """Keep a sampled bank's setup per layout for the trial, once it has built its candidate
    layouts (_prepare_arms: every one, or those of the arms live when it was first sampled):
    per rank, the thread time its layout and its plans' chains took (_arm_setup) beyond its
    cheapest rank's, per template."""
    if getattr(bank, "_setup_noted", False):
        return
    bank._setup_noted = True
    got = getattr(bank, "_arm_setup", None) or {}
    # the ranks it built: every candidate's, or those of the arms still live when it was
    # first sampled (_prepare_arms)
    ranks = [r for r in range(len(getattr(bank, "_candidate_sig", ()) or ())) if r in got]
    if 0 not in got or len(ranks) < 2:
        return
    # A layout the trial found already built for another rank (the model pricing a bank at a
    # single size it offers) cost its own pricing here; a lock on it pays that rank's build,
    # references and chains as well, in every bank.
    shares = getattr(bank, "_arm_shares", {})
    full = {r: got[r] + (got.get(shares[r], 0.0) if r in shares else 0.0) for r in ranks}
    low = min(full.values())
    nt = max(len(bank.tap_counts), 1)
    tr._setup_rows.append({r: (full[r] - low) / nt for r in ranks})


def _built(banks):
    """Recordings built so far by the GPU contexts of these banks' live layouts
    (Executor.built): a batch that built one paid setup, which is not what a trial ranks."""
    total = 0
    for bank in banks:
        for g in getattr(bank, '_groups', ()) or ():
            ctx = getattr(getattr(g, '_plan', None), '_gpu', None)     # built plans only
            if ctx is not None:
                total += ctx.built()
    return total


#: Banks of a batch a joint round replays: a round needs comparable work, not the whole batch.
#: Rounds pool as ratios, so a few banks per round, rotated from round to round over the
#: batch's banks (other profiles in turn), sample the arms as well as all of them; the rest of
#: the batch runs once, on the default. A test67 batch held 17 banks: replaying all of them
#: for every configuration cost 11 s of a 74 s job (dev2, 2026-10-26).
_ROUND_BANKS = 2
#: Maximum banks in a batch that ever materialize trial layouts across all rounds of a trial.
_TRIAL_SAMPLE_BANKS = 4 * _ROUND_BANKS

#: A joint round's settle on a GPU (_joint_round): replays until one builds nothing and runs
#: within this fraction of the one before -- half the paired rule's tie, so what is left of
#: the drift cannot by itself carry an arm past the tie -- and at most this many replays.
_SETTLE_TOL = _TIE / 2
_SETTLE_REPLAYS = 5


def _settle(replay, built, clock=None):
    """Replay a GPU batch until it is in steady state, for a joint round's timed replay;
    returns the replays run. A batch after a switch builds recordings and uploads, and runs
    slower for a replay or two after it has built everything (the driver settling the
    buffers it just allocated). So it is replayed until a replay builds nothing (built(),
    the batch's contexts' recordings) and runs within _SETTLE_TOL of the replay before, at
    most _SETTLE_REPLAYS times. Settled by builds alone, a round's first configuration timed
    10-25% slower than its second use (dev3, Renoir RADV), and the arm played first in a
    round read 14-21% slower than the same configuration played later; settled to time, the order made no difference."""
    clock = clock or time.perf_counter
    prev = None
    for n in range(1, _SETTLE_REPLAYS + 1):
        before = built()
        t0 = clock()
        replay()
        t = clock() - t0
        if built() == before and prev is not None and abs(t - prev) <= _SETTLE_TOL * prev:
            return n
        prev = t
    return _SETTLE_REPLAYS


def _joint_round(jobs):
    """A round of the joint trial of the banks of this batch that are in one (_trial.run_round):
    each distinct configuration of the trial's live arms runs a few of those banks' jobs
    (_ROUND_BANKS, rotated), settled on its first run and timed, and their results are
    DEFAULT's; the rest of the batch runs once. Banks whose trial has locked adopt the lock
    here. Returns the batch's results, or None when no round ran."""
    if playing() or not jobs or not _autotune_enabled():
        return None
    groups = {}
    here = {}                       # bank -> its jobs (calls) in this batch
    for bank, _, kw in jobs:
        if ((kw or {}).get("template_index") is not None or not getattr(bank, '_in_trial', False)
                or getattr(bank, "_readers", 0)):          # (a hook is reading its last results)
            continue
        bank._calls_seen = getattr(bank, "_calls_seen", 0) + 1      # its life so far (_life)
        here[id(bank)] = here.get(id(bank), 0) + 1
        key = _trial_key(bank)
        w = _bank_lock(bank)
        if w is not None:
            bank._lock_arm(w)
            continue
        groups.setdefault(key, {})[id(bank)] = bank
    if not groups:
        return None
    from .time_domain import TimeDomainFilterBank
    gpu = any(_device.parse(b.device).kind == "gpu" for b, _, _ in jobs)

    def settle_for(sub):
        banks = [b for b, _, _ in sub]
        return lambda: _settle(lambda: TimeDomainFilterBank.filter_series_many(sub),
                               lambda: _built(banks))

    begin = time.perf_counter()
    out = [None] * len(jobs)
    timed = set()
    for key, byid in groups.items():
        banks = list(byid.values())
        tr = _trial.trial(key, banks[0]._joint_arms)
        if tr.parts is None:
            # what the rounds weigh beside the timed calls, kept in the record (_bank_parts)
            tr._sig = tuple(banks[0]._candidate_sig)
            tr._setup_rows, tr._calls, tr._lives = [], {}, []
            tr.parts = lambda tr=tr: _bank_parts(tr)
        if len(tr.live()) < 2:
            ch = tr.choice
            with _AUTOTUNE_LOCK:
                ch.lock(_trial.DEFAULT)
        if tr.winner is not None:
            for b in banks:
                b._lock_arm(tr.winner)
            continue
        # Sample up to _TRIAL_SAMPLE_BANKS interior tap-length quantiles paired antithetically,
        # rotating by a monotonic round counter so every round balances short and long profiles
        # without materializing new trial layouts in late rounds.
        ordered = sorted(
            banks,
            key=lambda b: int(np.max(b.tap_counts)) if len(b.tap_counts) else 0,
        )
        if len(ordered) > _TRIAL_SAMPLE_BANKS:
            m = _TRIAL_SAMPLE_BANKS
            quantiles = [ordered[(2 * i + 1) * len(ordered) // (2 * m)] for i in range(m)]
        else:
            quantiles = ordered
        sample = []
        lo, hi = 0, len(quantiles) - 1
        while lo <= hi:
            sample.append(quantiles[lo])
            if lo < hi:
                sample.append(quantiles[hi])
            lo += 1
            hi -= 1
        seq = getattr(tr, "_round_seq", 0)
        tr._round_seq = seq + 1
        k = (seq * _ROUND_BANKS) % len(sample)
        chosen = (sample[k:] + sample[:k])[:_ROUND_BANKS]
        pick = {id(b) for b in chosen}
        idx = [j for j, (b, _, kw) in enumerate(jobs) if id(b) in pick
               and (kw or {}).get("template_index") is None and j not in timed]
        if not idx:
            continue
        sub = [jobs[j] for j in idx]
        sub_work = sum(len(b.filters_f) * int(np.asarray(x).size) for b, x, _ in sub)
        if sub_work <= 0:
            continue

        def replay(sub=sub):
            return TimeDomainFilterBank.filter_series_many(sub)

        # What the trial may cost (_choice.Choice.afford): the stake is the wall time per bank
        # call (first measured on one settled call of the default on every job of the trial's
        # banks in this batch -- the batch's own call, whose results it keeps -- and later
        # production's own when larger, _call_wall) times the calls the banks still get in the
        # run; where a bank's life is not known there is none, and the trial runs as it did.
        res0 = None
        if getattr(tr, "_call0", None) is None and all(getattr(b, "_life_calls", None) for b in banks):
            ids = {id(b) for b in banks}
            mine = [j for j, (b, _, kw) in enumerate(jobs) if id(b) in ids
                    and (kw or {}).get("template_index") is None and j not in timed]
            batch = [jobs[j] for j in mine]
            with held():
                if gpu:
                    settle_for(batch)()
                began, began_cpu = time.perf_counter(), time.thread_time()
                res0 = TimeDomainFilterBank.filter_series_many(batch)
                tr._call0 = time.perf_counter() - began
                tr._job0_wall = tr._call0 / max(len(batch), 1)
                tr._job0_cpu = (time.thread_time() - began_cpu) / max(len(batch), 1)
            for j, r in zip(mine, res0):
                out[j] = r
            timed.update(mine)
        # Once the trial has played a round it runs to its lock, as before the rule: a later
        # decision point does not take back what it has begun.
        stake = None if getattr(tr, "_started", False) else _bank_stake(tr, banks, here)
        ch = tr.choice

        def afford(b, r, ch=ch, stake=stake, tr=tr):
            _charge_steps(tr, ch)
            return ch.afford(_prepare_step(tr, b, r, banks), stake)
        # the sampled banks whose builds the trial charges (_charge_steps), held weakly: a
        # trial outlives its search, and its banks must not
        prepared = tr.__dict__.setdefault("_prepared", [])
        prepared.extend(weakref.ref(b) for b in chosen if all(b is not o() for o in prepared))
        # A bank's first round materializes every candidate layout it may be asked for (and
        # prices the model's block sizes), so all of that happens within the cohort's warmup
        # rounds: lazily, a later pass of the trial meeting a configuration the bank had not
        # yet built priced it then (Nightly arm64, 2026-11-11: 8 priced calls where 6). Each
        # layout is a step the trial must afford before it is built.
        ready = True
        live = {_rank_in(tr._sig, a) for a in tr.live()}
        for b in chosen:
            if not b._prepare_arms(afford if stake is not None else None, live):
                ready = False
                break
            _note_setup(tr, b)
        _charge_steps(tr, ch)
        if ready and stake is not None:
            if res0 is not None:
                ch.charge(tr._job0_cpu * len(sub))  # the default's run the round repeats
            ready = ch.afford(getattr(tr, "_round_cost", None), stake)
        if not ready:
            # the trial cannot be afforded now: these banks run the default for their life
            # (nothing stored); the trial stays open, and the next search's banks ask again.
            # Under a memory budget the refusal settles the key for the run (RunTrials): the
            # stake was the run's, so later blocks' banks need not ask again.
            arm = tr.winner if tr.winner is not None else _trial.DEFAULT
            for b in banks:
                if b._in_trial:
                    b._lock_arm(arm)
            run = getattr(banks[0], "_trial_run", None)
            if run is not None:
                run.settled[key] = arm
            continue
        tr._started = True
        run = getattr(banks[0], "_trial_run", None)
        if run is not None:
            run.started.add(key)

        # An arm's cost over the round's banks' lives: the setup its lock makes them pay beyond
        # the cheapest arm's (the sampled banks' median per template, _setup_estimate), plus
        # the timed replay times the calls each bank gets per call replayed (_life). An arm
        # that moves no layout (the screen) costs its timed calls alone.
        round_banks = list({id(jobs[j][0]): jobs[j][0] for j in idx}.values())
        life = sum(_life(b) for b in round_banks) / len(sub)
        templates = sum(len(b.tap_counts) for b in round_banks)
        tr._lives.append(life)

        def cost(label, seconds, tr=tr, life=life, templates=templates, calls=len(sub)):
            return _arm_cost(tr, label, seconds, calls, life, templates)

        began = time.thread_time()
        res = _trial.run_round(tr, _BankArms.of([jobs[j][0] for j in idx]), replay, sub_work,
                               settle=settle_for(sub) if gpu else None, cost=cost)
        if stake is not None:
            # the round's runs beyond the one of the default's the batch needs: charged, and the
            # next round's prediction
            tr._round_cost = max(time.thread_time() - began - tr._job0_cpu * len(sub), 0.0)
            ch.charge(tr._round_cost)
        if tr.winner is not None:
            # Banks whose jobs of this batch are still to run take the winner now. The
            # round's banks keep the layout their returned results were made on (a caller's
            # hook reads their block lengths and filters) and take it at their next call.
            for b in banks:
                if b._in_trial and id(b) not in pick:
                    b._lock_arm(tr.winner)
        else:
            # an arm the round dropped never runs again: its layouts go now, not at the lock
            live = {_rank_in(tr._sig, a) for a in tr.live()}
            for b in banks:
                b._release_layouts(live)
        for j, r in zip(idx, res):
            out[j] = r
        timed.update(idx)
    rest = [j for j in range(len(jobs)) if j not in timed]
    if timed and rest:
        with held():                                    # the rest runs once, untimed
            for j, r in zip(rest, TimeDomainFilterBank.filter_series_many([jobs[j] for j in rest])):
                out[j] = r
    if not timed:
        return None
    if not gpu:
        _record_cpu_trial(begin)
    # a batch a trial took is not production's measure of a call (_PRODUCTION): the search adds
    # its leaf time, this takes it out again
    _note_production(jobs[0][0].device, -(time.perf_counter() - begin), -len(jobs))
    return out


def _life(bank) -> int:
    """The calls a bank in a trial gets, for the weight of its timed calls against its setup
    (_joint_round): the calls its search will make of it in the run (_life_calls, set by
    HierarchicalSearch.run where every chunk of the run is searched); else the calls it has had
    so far, a lower bound -- the trial decides on a bank's first calls, and what a bank used on
    its own will be asked later is not known, so the arm that costs more setup must pay for
    itself in the calls seen (the default, the preference, stands otherwise)."""
    life = getattr(bank, "_life_calls", None)
    return int(life) if life else max(int(getattr(bank, "_calls_seen", 0)), 1)


class _BankArms:
    """A bank as a joint-trial subject (_trial.run_round)."""

    def __init__(self, bank):
        self.bank = bank

    @classmethod
    def of(cls, banks):
        return [cls(b) for b in banks]

    def arm_config(self, label):
        return self.bank._arm_config(label)

    def use_arm(self, label):
        self.bank._use_arm(label)

    def lock_arm(self, label):
        self.bank._lock_arm(label)



#: The configurations each device set's trials have settled (Choice.play's `ran`).
_GPU_RAN = {}
#: The kernel slots each batch composition (devices, banks, follow-ups or not) consulted the
#: last time a waited run of it ran (_gpu_batch).
_SEEN_BY_BATCH = {}


def _gpu_trials(gpus, jobs, seen):
    """The device trials of a batch: (name, {dimension: alternatives}, exercised(dimension)).
    Each decides its dimensions (_settings.DIMS) together, in coordinate passes
    (_trial.current_pass): the first pass's arms move one. exercised says
    whether this batch runs a dimension at all: an arm counts as running the batch
    differently only through dimensions it exercises (_gpu_batch), so a trial is played
    only on batches that can tell its arms apart."""
    follow = any((kw or {}).get("template_index") is not None for _, _, kw in jobs)
    yield "gpu-single", {"single": ["cpu"]}, lambda d: follow
    registered = _settings.slots({g.name for g in gpus})
    yield "gpu-kernels", {d: [alt] for d, (_, alt) in registered.items()}, lambda d: d in seen


def _gpu_default(name, registered):
    """A batch dimension's default: the declared one, or a kernel slot's registered one."""
    if name in registered:
        return registered[name][0]
    return _settings.dim(name).default


def _gpu_batch(jobs, run):
    """Run a batch (run() -> its results) with the device trials' settings (_gpu_trials): per
    set of GPU devices, a paired _choice.Choice per trial over its arms, played on the batch
    itself where the batch can tell them apart (Choice.play: every arm that runs the batch
    differently runs it, waited, back to back), its lock then in force for every batch
    (_settings). One trial plays a batch; the others take their locks or defaults. Returns
    run()'s results."""
    # A bank's device None is MF_DEVICE's (device.parse), as everywhere in the library.
    parsed = [_device.parse(b.device) for b, _, _ in jobs if hasattr(b, "device")]
    gpus = [d for d in parsed if d.kind == "gpu"]
    if not gpus:
        return run()
    devs = _gpu_devs(gpus)
    locked = _settings.locks(devs)
    names = {d.name for d in gpus}
    if playing() or not _autotune_enabled():
        with _settings.running(dict(locked)):
            return run()
    # the slots this batch's composition consulted when a waited run of it last ran
    comp = (devs, tuple(sorted({id(b) for b, _, _ in jobs})),
            any((kw or {}).get("template_index") is not None for _, _, kw in jobs))
    seen = _SEEN_BY_BATCH.get(comp, set())
    registered = _settings.slots(names)

    def seen_run(moved):
        _settings._SEEN.clear()
        try:
            with _settings.running(dict(locked, **moved)):
                return run()
        finally:
            # a pipelined batch (wait=False) submits its calls after run() returns: it records
            # nothing here, and must not erase what a waited run (a play) recorded
            got = {d for dev, d in _settings._SEEN if dev in names}
            if got:
                _SEEN_BY_BATCH[comp] = got
                while len(_SEEN_BY_BATCH) > 256:
                    _SEEN_BY_BATCH.pop(next(iter(_SEEN_BY_BATCH)))

    for name, dims, exercised in _gpu_trials(gpus, jobs, seen):
        if not dims or all(d in locked for d in dims):
            continue
        proposals = [_settings.arm(d, v) for d in sorted(dims) for v in dims[d]]

        def make(base, arms, name=name):
            what = "%s %s" % (name.upper(), devs) + ("" if base == _settings.DEFAULT
                                                      else " around %s" % base)
            return _choice.choice(name, (devs, base), arms, confirm=True, parse=_settings.valid,
                                  store_key=_trial.pass_key("%s|%s" % (name, "+".join(devs)), base),
                                  what=what)
        ch = _trial.current_pass(make, proposals)
        if ch.winner is None:
            def config(label, dims=dims, exercised=exercised):
                mv = _settings.moves(label)
                return tuple(mv.get(d, _gpu_default(d, registered)) if exercised(d)
                             else _gpu_default(d, registered) for d in sorted(dims))
            if len({config(a) for a in ch.live()}) < 2:
                continue            # every live arm runs this batch alike: nothing to play
            ran = _GPU_RAN.setdefault((name, devs), set())
            res = ch.play(lambda label: seen_run(_settings.moves(label)), ran, config=config)
            ch = _trial.current_pass(make, proposals)
            if ch.winner is not None:
                _lock_trial(locked, ch.winner, dims, registered)
            return res
        _lock_trial(locked, ch.winner, dims, registered)
    return seen_run({})


def _lock_trial(locked, winner, dims, registered):
    """A device trial's end into its device set's settings: each of its dimensions at the
    winning arm's value, or at its default."""
    win = _settings.moves(winner)
    for d in dims:
        locked[d] = win.get(d, _gpu_default(d, registered))


def _gpu_devs(gpus):
    return tuple(sorted({"%s %s" % (d, d.name) for d in gpus}))


def _single_choice(device, n, nblocks):
    """Where single-template calls of this shape (device, block size, block count's power of
    two) run (_settings "side"): paired, played on the calls (TimeDomainFilterBank._single_play)."""
    key = (_device_name(device), int(n), 1 << max(0, int(nblocks) - 1).bit_length())
    return _choice.choice("single-device", key, (_settings.DEFAULT, _settings.arm("side", "cpu")),
                          confirm=True, parse=_settings.valid,
                          store_key="single-device|%s|%d|%d" % key,
                          what="SINGLE %s n=%d blocks~%d" % key)


def _side_of(label):
    return _settings.moves(label).get("side", _settings.dim("side").default)
