"""Run RCAEval's own baseline methods on the same cases CloudRAG X is scored on.

Runs in its own virtual env (experiments/external/.venv) with the RCAEval package from PyPI, so the baselines use
exactly the upstream code and preprocessing (``RCAEval.utility.read_data`` + each method's ``preprocess``), and the
CloudRAG X backend keeps its own dependencies. Output: one JSON line per (case, method) with a service-level
ranking, in the schema ``cloudragx.research.rcaeval`` scores.

    experiments/external/.venv/Scripts/python -I experiments/external/run_rcaeval_baselines.py \
        --root data/rcaeval --out data/rcaeval/baselines.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

NOT_SERVICES = {"main", "PassthroughCluster", "frontend-external", "time", "traceservice", "health"}
ALIASES = {"frontendservice": "frontend"}  # trace operation columns name the frontend differently
MULTI_SOURCE = {"mmbaro", "mmnsigma"}  # also read logts.csv / tracets_err.csv / tracets_lat.csv (RE2+)
DEFAULT_METHODS = ["baro", "nsigma", "e_diagnosis", "circa", "pc_pagerank", "microcause", "causalrca", "dummy"]
SLI_METHODS = {"microcause"}  # need the user-facing latency column; Online Boutique's is the frontend's


def list_cases(root: Path, dataset: str):
    base = root / dataset
    if (base / dataset).is_dir():
        base = base / dataset
    for d in sorted(p for p in base.glob("*/*") if p.is_dir() and p.name.isdigit()):  # skip packaging leftovers
        service, fault = d.parent.name.split("_", 1)
        inj = int((d / "inject_time.txt").read_text().split()[0])
        yield dataset, d, service, fault, d.name, inj


def service_ranks(metric_ranks):
    out = []
    for r in metric_ranks:
        s = str(r).split("_", 1)[0]
        s = ALIASES.get(s, s)
        if s not in out and s not in NOT_SERVICES:
            out.append(s)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--datasets", nargs="*", default=["RE1-OB", "RE3-OB"])
    ap.add_argument("--methods", nargs="*", default=DEFAULT_METHODS)
    ap.add_argument("--drop-columns", nargs="*", default=[],
                    help="sensitivity runs only: metric columns to remove before the method sees the data")
    args = ap.parse_args()
    tag = "-without_" + "_".join(args.drop_columns) if args.drop_columns else ""

    import RCAEval.e2e as e2e
    from RCAEval.utility import read_data

    np.random.seed(0)  # only affects "dummy" (random ranking, the chance reference)
    methods = {}
    for m in args.methods:
        fn = getattr(e2e, m, None)
        if fn is None:
            print(f"skip {m}: not available in this environment", file=sys.stderr)
            continue
        methods[m] = fn
    done = set()
    if args.out.exists():  # resume
        for line in args.out.read_text().splitlines():
            r = json.loads(line)
            done.add((r["case"], r["config"]))
    with open(args.out, "a") as fh:
        for ds in args.datasets:
            for dataset, d, service, fault, rep, inj in list_cases(args.root, ds):
                case_id = f"{dataset}/{service}_{fault}/{rep}"
                f = next(d / n for n in ("simple_metrics.csv", "simple_data.csv", "data.csv") if (d / n).exists())
                data = None
                for m, fn in methods.items():
                    if (case_id, f"RCAEval-{m}{tag}") in done:
                        continue
                    if m in MULTI_SOURCE and not (d / "logts.csv").exists():
                        continue  # no log/trace time series in this dataset
                    if data is None:
                        data = read_data(str(f))
                        data = data.drop(columns=[c for c in args.drop_columns if c in data.columns])
                    t0 = time.time()
                    try:
                        extra = {"sli": "frontend_latency"} if m in SLI_METHODS else {}
                        if m in MULTI_SOURCE:
                            import pandas as pd

                            arg = {"metric": data.copy(), "logts": pd.read_csv(d / "logts.csv"),
                                   "tracets_err": pd.read_csv(d / "tracets_err.csv"),
                                   "tracets_lat": pd.read_csv(d / "tracets_lat.csv")}
                        else:
                            arg = data.copy()
                        out = fn(arg, inj, dataset=dataset.lower(), **extra)
                        ranks, err = service_ranks(out["ranks"]), None
                    except Exception as e:  # keep going; a failed method scores as an empty ranking
                        ranks, err = [], f"{type(e).__name__}: {e}"
                    row = {"dataset": dataset, "case": case_id, "true_service": service, "fault": fault, "rep": rep,
                           "split": "dev" if dataset == "RE1-OB" and rep == "1" else "test",
                           "config": f"RCAEval-{m}{tag}", "ranks": ranks, "detected": None,
                           "seconds": round(time.time() - t0, 2), "error": err}
                    fh.write(json.dumps(row) + "\n")
                    fh.flush()
                print(f"done {case_id}", flush=True)


if __name__ == "__main__":
    main()
