"""Fixed cost models and prices for the test suite, in place of the ones the library times.

The library chooses how to compute -- the block size of each group of templates, the chain of
screening tiers, the Q15 screen, whether a survivor is refined directly -- from cost models and
prices it measures by timing its own kernels, once per process, on first need. Results do not
depend on those choices beyond the documented near-threshold tolerance, but which code a test
exercises does, and so does anything a test asserts about a choice: two processes on one idle
machine chose different block sizes for one bank, and a test could pass alone and fail after
another file had timed the costs under load.

So every test runs on the numbers in tests/data/fixed_costs.json (tests/conftest.py's autouse
fixture ``_fixed_costs`` calls :func:`apply`), the same on every machine and in every run:

* the CPU cost model (``_calibration.calibrate_costs``, and its public name
  ``gatechain.calibrate_costs``), one per transform size n, whatever the series group, the
  template count asked for, the SIMD target or the load;
* the CPU prices kept through ``_prices.price_once``: the direct refine's ticks per lag x tap
  (``_prices._direct_lagtap``), the direct-or-transform prices a plan's survivors compare
  (``_prices._direct_pair_prices``) and the continuous correlation's block costs
  (``_layout._corr_block_costs``) -- only the timing (price_once's ``measure``) is replaced, so
  the memo and MF_COST_FILE records behave as before;
* ``_calibration.MEASURED`` (the calibrations' thread seconds a joint trial predicts its
  preparation from) starts empty in every test rather than holding what earlier tests timed.

A size or key the table lacks fails loudly (:class:`MissingFixedCost`, naming it) rather than
timing silently: record it with tools/record_fixed_costs.py, or mark the test ``real_costs``.

Tests about calibration or pricing themselves opt out with ``@pytest.mark.real_costs``: they
measure for real, on caches emptied for them (and restored after them), so no real number
reaches another test and no fixed number reaches them. GPU cost models and prices
(``calibrate_costs_gpu``, the GPU correlation and direct-refine prices) stay measured: see
``conftest.fix_gpu_costs`` for the tests that pin one. So do the run-time trials
(``_choice.Choice.play``, the joint trials of _trial and _banktrial), which time real calls
on the wall clock: they start from the layout and chain the fixed models choose, and the
tests that assert on a trial's outcome give it a clock of their own. A test's subprocesses
do not inherit any of this and time for real.

The models adapt to the kernels a machine has, as a calibration would: a back end without a
Q15 screen at a band gets no screen price there, the FP16 gate (ARM, ``cpu_gate_kind() ==
'f16'``) gets none at all (calibrate_costs prices no screen for it), and a back end with a
screen at a band the table has no price for fails loudly (a model without the screen's price
would never choose the screen, see ``_costmodel._q15_band``)."""
import functools
import json
from pathlib import Path

from matchedfilter import _calibration, _core, _costmodel, _gatedraws, _layout, _prices
from matchedfilter import gatechain

DATA = Path(__file__).parent / "data" / "fixed_costs.json"


class MissingFixedCost(LookupError):
    """A cost the fixed table (tests/data/fixed_costs.json) does not hold."""

    def __init__(self, what):
        super().__init__(
            "%s is not in %s: record it there (tools/record_fixed_costs.py) or mark the test "
            "@pytest.mark.real_costs if it is about the measurement itself" % (what, DATA.name))


@functools.lru_cache(maxsize=1)
def table():
    """The fixed table, read once per process."""
    return json.loads(DATA.read_text())


def cpu_model(n):
    """The fixed CPU cost model at transform size n, for this machine's kernels.

    Parameters
    ----------
    n : int
        The transform size.

    Returns
    -------
    CostModel
        The table's model at n, with the Q15 screen priced at the bands where this back end
        has one and the gate is FP32, as calibrate_costs prices it.

    Raises
    ------
    MissingFixedCost
        If the table holds no model at n, or no screen price at a band where this back end has
        a screen.
    """
    rec = table()["cpu_models"].get(str(int(n)))
    if rec is None:
        raise MissingFixedCost("a CPU cost model at n=%d" % int(n))
    screen = {}
    # The screen is priced where calibrate_costs would price it: FP32 gate, a screen at the band.
    if _costmodel.cpu_gate_kind() != "f16":
        for b in _gatedraws.candidate_bands(int(n)):
            if not _costmodel._q15_band(b):
                continue
            ent = rec["screen"].get(str(b))
            if ent is None:
                raise MissingFixedCost("the Q15 screen's price at band %d for n=%d" % (b, int(n)))
            screen[b] = ent
    return _costmodel.CostModel(int(n), rec["dense"], rec["sparse"], rec["refine"],
                                block=rec["block"], screen=screen)


def calibrate_costs(n, ntemplates, blocks=_calibration._CAL_BLOCKS, reps=_calibration._CAL_REPS,
                    seed=_calibration._CAL_SEED, group=None):
    """_calibration.calibrate_costs on the fixed table: the model kept in the process under the
    key calibrate_costs keeps it under (so a model a test puts there is the one returned), else
    the table's model at n, kept there.

    Parameters
    ----------
    n : int
        The transform size.
    ntemplates : int
        Unused, as in calibrate_costs (which calibrates at _costmodel._CAL_TEMPLATES).
    blocks, reps, seed : int, optional
        The calibration's calls; only the defaults have fixed models.
    group : int, optional
        The series group (default: the plans' own); it keys the process's model, not the
        table's.

    Returns
    -------
    CostModel
        The model.

    Raises
    ------
    MissingFixedCost
        For a calibration with other calls than the default ones, or a size the table lacks.
    """
    group = _core.series_group(int(n), int(group or _costmodel.default_series_group(n)))
    g16 = _costmodel.cpu_gate_kind() == "f16"
    how = (int(blocks), int(reps), int(seed))
    key = (int(n), _costmodel._CAL_TEMPLATES, group) + how + (("g16s",) if g16 else ())
    if key in _costmodel._COSTS:
        return _costmodel._COSTS[key]
    if how != (_calibration._CAL_BLOCKS, _calibration._CAL_REPS, _calibration._CAL_SEED):
        raise MissingFixedCost("a CPU cost model measured with blocks=%d, reps=%d, seed=%d" % how)
    cm = _costmodel._COSTS[key] = cpu_model(n)
    return cm


def _mode(parts):
    """The (real series, complex taps) mode a price key ends with: "00" for none."""
    return parts[-1] if len(parts) > 0 and len(parts[-1]) == 2 and parts[-1].isdigit() else "00"


def fixed_price(file_key):
    """(value, record) the table holds for a price_once key, or None for a key it does not fix
    (a GPU's prices, or a price_once a test calls itself).

    Parameters
    ----------
    file_key : str
        The key price_once keeps the price under in MF_COST_FILE.

    Returns
    -------
    tuple or None
        What price_once's measure returns: the price and the record to store.

    Raises
    ------
    MissingFixedCost
        For a CPU price the table lacks.
    """
    t = table()
    if file_key.startswith("choice|direct-lagtap|"):
        # choice|direct-lagtap|backend|gate[|mode]
        parts = file_key.split("|")
        mode = _mode(parts[4:])
        v = t["direct_lagtap"].get(mode)
        if v is None:
            raise MissingFixedCost("the direct refine's lag x tap price in mode %s" % mode)
        return float(v), {"value": float(v)}
    if file_key.startswith("choice|direct-pair|"):
        # choice|direct-pair|n|backend|gate[|mode]
        parts = file_key.split("|")
        n, mode = parts[2], _mode(parts[5:])
        v = t["direct_pair"].get(n, {}).get(mode)
        if v is None:
            raise MissingFixedCost("the direct-or-transform refine prices at n=%s in mode %s" % (n, mode))
        return (float(v[0]), float(v[1])), {"lagtap": float(v[0]), "fftpair": float(v[1])}
    if file_key.startswith("corr4,") and file_key.count(",") == 1:
        # corr4,n: the CPU's continuous correlation (a GPU's key names its device and kernels)
        n = file_key.split(",")[1]
        v = t["corr"].get(n)
        if v is None:
            raise MissingFixedCost("the continuous correlation's block costs at n=%s" % n)
        return tuple(float(x) for x in v), [float(x) for x in v]
    return None


def _price_once(original):
    def price_once(memo, mkey, file_key, measure, read):
        """price_once with the table's price in place of the timing, for the keys it fixes."""
        fixed = fixed_price(str(file_key))
        if fixed is None:
            return original(memo, mkey, file_key, measure, read)
        return original(memo, mkey, file_key, lambda: fixed, read)
    return price_once


def apply(monkeypatch):
    """Put the fixed costs in place for as long as `monkeypatch` holds its changes.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Holds the replacements; undoing it restores the library's own measurement.
    """
    monkeypatch.setattr(_calibration, "calibrate_costs", calibrate_costs)
    monkeypatch.setattr(gatechain, "calibrate_costs", calibrate_costs)
    once = _price_once(_prices.price_once)
    monkeypatch.setattr(_prices, "price_once", once)
    monkeypatch.setattr(_layout, "price_once", once)
    monkeypatch.setattr(_calibration, "MEASURED", [])


def timed_caches():
    """The caches a real_costs test is isolated from, as (dict, name) pairs: those that hold
    measured costs, or results computed from them under keys that do not name the costs
    (gatechain._PRICE_CACHE: block-size prices by profile and size). A real_costs test runs
    with them empty and leaves them as it found them."""
    return [(_costmodel._COSTS, "_costmodel._COSTS"), (gatechain._PRICE_CACHE, "gatechain._PRICE_CACHE"),
            (_prices._DIRECT_LAGTAP, "_prices._DIRECT_LAGTAP"), (_prices._DIRECT_PAIR, "_prices._DIRECT_PAIR"),
            (_layout._CORR_COSTS, "_layout._CORR_COSTS")]
