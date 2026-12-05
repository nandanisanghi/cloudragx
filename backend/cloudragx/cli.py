"""cloudragx CLI: serve | experiment | scenario | rcaeval | terraform."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="cloudragx")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="run the API (with embedded simulator runtime)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--reload", action="store_true")

    ex = sub.add_parser("experiment", help="run baselines/ablations headless and write a report")
    ex.add_argument("--name", default="experiment")
    ex.add_argument("--scenarios", nargs="*")
    ex.add_argument("--seeds", nargs="*", type=int)
    ex.add_argument("--split", choices=["dev", "test"], default="test")
    ex.add_argument("--suite", choices=["core", "hard", "multicloud", "all"], default="core")
    ex.add_argument("--baselines", nargs="*")
    ex.add_argument("--ablations", nargs="*")
    ex.add_argument("--out", default=None)

    sc = sub.add_parser("scenario", help="run one scenario through the full pipeline and print the outcome")
    sc.add_argument("scenario")
    sc.add_argument("--seed", type=int, default=7)
    sc.add_argument("--config", default="E_full")

    rc = sub.add_parser("rcaeval", help="score root-cause ranking on RCAEval cases (real fault injections)")
    rc.add_argument("--root", default="../data/rcaeval", help="folder holding the extracted RCAEval datasets")
    rc.add_argument("--datasets", nargs="*", default=["RE1-OB", "RE3-OB"])
    rc.add_argument("--configs", nargs="*", help="CloudRAG X configs (default: all in research/rcaeval.py)")
    rc.add_argument("--baselines", nargs="*", default=[],
                    help="JSONL files from experiments/external/run_rcaeval_baselines.py to score alongside")
    rc.add_argument("--out", default=None)

    tf = sub.add_parser("terraform", help="show what a Terraform state declares and, with --region, its drift vs AWS")
    tf.add_argument("state", help="terraform.tfstate or the JSON of `terraform show -json`")
    tf.add_argument("--region", help="compare with live AWS in this region (read-only calls)")
    tf.add_argument("--profile", help="AWS profile for the comparison (use the read-only one)")

    args = ap.parse_args(argv)
    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("cloudragx.api.app:factory", factory=True, host=args.host, port=args.port, reload=args.reload)
    elif args.cmd == "experiment":
        from cloudragx.research.harness import DEV_SEEDS, TEST_SEEDS, run_experiment

        seeds = tuple(args.seeds) if args.seeds else (TEST_SEEDS if args.split == "test" else DEV_SEEDS)
        out = Path(args.out or f"../experiments/reports/{datetime.now():%Y%m%d-%H%M%S}-{args.name}")
        res = run_experiment(args.name, args.scenarios, seeds, args.baselines, args.ablations, out_dir=out,
                             suite=args.suite)
        print(json.dumps(res["summary"], indent=2))
        print(f"report written to {out.resolve()}")
    elif args.cmd == "scenario":
        from cloudragx.analyzers.base import BASELINES
        from cloudragx.research.harness import run_case

        print(json.dumps(run_case(args.scenario, args.seed, BASELINES[args.config]), indent=2, default=str))
    elif args.cmd == "rcaeval":
        from cloudragx.research import rcaeval

        root = Path(args.root)
        results = rcaeval.run(root, tuple(args.datasets), args.configs, cache_dir=root / "cache")
        rows = rcaeval.to_rows(results)
        wanted = {r.case.case_id for r in results}
        for f in args.baselines:
            rows += [r for r in rcaeval.load_jsonl(Path(f)) if r["case"] in wanted]
        out = Path(args.out or f"../experiments/reports/{datetime.now():%Y%m%d-%H%M%S}-rcaeval")
        res = rcaeval.write_outputs(rows, out, {"datasets": ", ".join(args.datasets), "cases": len(wanted),
                                                "baseline files": ", ".join(args.baselines) or "none"})
        for s in res["summary"]:
            if s["fault"] == "all":
                print(f"{s['dataset']:7s} {s['split']:4s} {s['config']:28s} n={s['n']:3d} AC@1={s['AC@1']:.3f} "
                      f"AC@3={s['AC@3']:.3f} Avg@5={s['Avg@5']:.3f}")
        print(f"report written to {out.resolve()}")
    elif args.cmd == "terraform":
        from cloudragx.connectors import terraform as tfm

        inv = tfm.inventory(tfm.load_state(args.state))
        out = {"nodes": [{"key": n["key"], "kind": n["kind"], "tf_address": n["attrs"]["tf_address"]}
                         for n in inv["nodes"]],
               "edges": [f"{e['src']} -{e['kind']}-> {e['dst']} ({e['attrs']['via']})" for e in inv["edges"]]}
        if args.region:
            from cloudragx.connectors.aws import AwsConnector, LiveAwsSource

            conn = AwsConnector(LiveAwsSource(args.region, args.profile), args.region, terraform_state=args.state)
            conn.discover()
            out["drift"] = conn.drift
        print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
