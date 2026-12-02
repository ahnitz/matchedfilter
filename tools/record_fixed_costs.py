"""Record the test suite's fixed cost models and prices (tests/data/fixed_costs.json).

The suite runs on fixed costs (tests/fixed_costs.py) rather than timing the library's kernels
in every process. This measures them once, with the library's own functions, on an idle core
of this machine, each the median of --repeats fresh processes' measurements (one process's
calibration can rank two block sizes the other way round), and writes them rounded to three
significant figures:

  cpu_models[n]       _calibration.calibrate_costs(n, 64) at the plans' default series group
  direct_lagtap[m]    _core.price_direct(real_series, complex_taps), m = "<rs><ct>"
  direct_pair[n][m]   a size-n plan's price_direct_pair() (ticks per lag x tap, per transform pair)
  corr[n]             _layout._corr_block_costs(n, "cpu")

Run on an idle machine, pinned to one core, with nothing in MF_COST_FILE:

  OMP_NUM_THREADS=1 taskset -c 30 python tools/record_fixed_costs.py [--sizes 1024,2048] \
      [--corr-sizes 1024,2048] [--repeats 5] [--out PATH]

With no --sizes it re-records every size the table already holds."""
import argparse
import json
import math
import os
import platform
import sys
from pathlib import Path

import numpy as np

TABLE = Path(__file__).resolve().parents[1] / "tests" / "data" / "fixed_costs.json"
MODES = ("00", "10", "01", "11")


def sig3(x):
    """x to three significant figures."""
    x = float(x)
    if x == 0 or not math.isfinite(x):
        return x
    return round(x, 2 - int(math.floor(math.log10(abs(x)))))


def median_of(runs):
    """The elementwise median of equally shaped records (dicts by key, lists by position);
    where the shapes differ, the first record's value."""
    first = runs[0]
    if isinstance(first, dict):
        if all(isinstance(r, dict) and set(r) == set(first) for r in runs):
            return {k: median_of([r[k] for r in runs]) for k in first}
        return first
    if isinstance(first, list):
        if all(isinstance(r, list) and len(r) == len(first) for r in runs):
            return [median_of([r[i] for r in runs]) for i in range(len(first))]
        return first
    if isinstance(first, (int, float)) and not isinstance(first, bool):
        return float(np.median([float(r) for r in runs]))
    return first


def rounded(obj):
    if isinstance(obj, dict):
        return {str(k): rounded(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [rounded(v) for v in obj]
    if isinstance(obj, (float, np.floating)):
        return sig3(obj)
    return obj


def model_record(cm):
    d = json.loads(json.dumps(cm.to_dict()))
    return {"block": d["block"], "dense": d["dense"], "sparse": d["sparse"],
            "refine": d["refine"], "screen": d["screen"]}


def pair_prices(n, mode):
    """price_direct_pair() of a size-n plan with taps, in mode "<real series><complex taps>"."""
    from matchedfilter import _core, _costmodel
    rs, ct = mode[0] == "1", mode[1] == "1"
    nt, taps = 4, n // 4
    p = _core.HMF(n, 1, nt, [64], _costmodel.default_series_group(n), n)
    rng = np.random.default_rng(1)
    h = rng.standard_normal((nt, taps * (2 if ct else 1))).astype(np.float32)
    p.set_taps(h, taps, np.full(nt, taps, np.int64), ct)
    if rs:
        p.set_real_series(True)
    got = p.price_direct_pair()
    if not got:
        raise RuntimeError("price_direct_pair failed at n=%d mode %s" % (n, mode))
    return [float(got[0]), float(got[1])]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sizes", help="comma-separated transform sizes (default: the table's)")
    ap.add_argument("--corr-sizes", help="comma-separated sizes of the correlation's block "
                    "costs (default: the table's)")
    ap.add_argument("--repeats", type=int, default=5,
                    help="fresh processes whose measurements' median is recorded (default 5)")
    ap.add_argument("--out", default=str(TABLE))
    args = ap.parse_args(argv)
    if os.environ.get("MF_COST_FILE"):
        sys.exit("unset MF_COST_FILE: the models must be measured, not read")
    old = json.loads(TABLE.read_text()) if TABLE.exists() else {}
    sizes = (sorted(int(s) for s in args.sizes.split(",")) if args.sizes
             else sorted(int(n) for n in old.get("cpu_models", {})))
    corr = (sorted(int(s) for s in args.corr_sizes.split(",")) if args.corr_sizes
            else sorted(int(n) for n in old.get("corr", {})))
    if args.repeats > 1:
        # each repeat in its own process: a process measures each model once
        import subprocess
        import tempfile
        runs = []
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(args.repeats):
                part = os.path.join(tmp, "run%d.json" % i)
                subprocess.run([sys.executable, __file__, "--repeats", "1", "--out", part,
                                "--sizes", ",".join(map(str, sizes)),
                                "--corr-sizes", ",".join(map(str, corr))], check=True)
                runs.append(json.loads(Path(part).read_text()))
        out = rounded(median_of(runs))
        out["how"] = runs[0]["how"].replace("one idle core", "one idle core (median of %d processes)"
                                            % args.repeats)
        Path(args.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
        print("wrote", args.out)
        return
    from matchedfilter import _calibration, _core, _layout, backend
    out = {"how": "tools/record_fixed_costs.py on one idle core of an %s machine, backend %s"
                  % (platform.machine(), backend()),
           "cpu_models": {}, "direct_lagtap": {}, "direct_pair": {}, "corr": {}}
    for n in sizes:
        out["cpu_models"][str(n)] = model_record(_calibration.calibrate_costs(n, 64))
        out["direct_pair"][str(n)] = {m: pair_prices(n, m) for m in MODES}
        print("n=%d recorded" % n, flush=True)
    for n in corr:
        out["corr"][str(n)] = list(_layout._corr_block_costs(n, "cpu"))
    for m in MODES:
        out["direct_lagtap"][m] = float(_core.price_direct(m[0] == "1", m[1] == "1"))
    Path(args.out).write_text(json.dumps(rounded(out), indent=1, sort_keys=True) + "\n")
    print("wrote", args.out)


if __name__ == "__main__":
    main()
