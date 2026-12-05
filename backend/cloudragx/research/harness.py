"""Research harness: scenarios x seeds x pipeline configs -> metrics joined with sealed ground truth.

Every case runs in its own in-memory database and telemetry store, headless and accelerated.
All results are SYNTHETIC (simulated environment) and labelled as such.
"""

from __future__ import annotations

import csv
import json
import statistics
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from sqlalchemy import select

from cloudragx.analyzers.base import ABLATIONS, BASELINES, PipelineConfig
from cloudragx.core.bootstrap import ensure_org, seed_knowledge
from cloudragx.db.base import Database
from cloudragx.db.models import Environment, Event, Execution, GroundTruth, Hypothesis, Incident, Prediction
from cloudragx.incidents.engine import EngineOptions
from cloudragx.runtime.env_runtime import EnvRuntime
from cloudragx.simulator.scenarios import SCENARIOS
from cloudragx.telemetry.store import MemoryStore

DEV_SEEDS = (101, 102, 103, 104, 105)  # used while developing and debugging; never report these
# Held-out sets are retired once any of their cases is debugged: 201-210 (v0.2 misses on 207/209) and 301-310 (v0.3
# hard-suite misses). 401-410 is the current held-out set.
USED_TEST_SEEDS = tuple(range(201, 211)) + tuple(range(301, 311))
TEST_SEEDS = tuple(range(401, 411))  # held out: not looked at during development


def run_case(scenario_id: str, seed: int, cfg: PipelineConfig, opts: EngineOptions | None = None) -> dict:
    db = Database("sqlite://")
    db.create_all()
    store = MemoryStore()
    with db.session() as s:
        org = ensure_org(s)
        seed_knowledge(s, org)
        env = Environment(org_id=org.id, name=f"{scenario_id}-{seed}", mode="simulated", mutability="simulated",
                          scenario_id=scenario_id, seed=seed, auto_remediate=cfg.auto_remediate)
        s.add(env)
        s.flush()
        org_id, env_id = org.id, env.id
    rt = EnvRuntime(db, store, org_id, env_id, scenario_id, seed, cfg, opts or EngineOptions(seed=seed))
    sc = SCENARIOS[scenario_id]
    t0 = time.perf_counter()
    rt.run_ticks(sc.duration_ticks)
    wall = time.perf_counter() - t0
    with db.session() as s:
        row = evaluate_case(s, store, env_id, rt)
    row.update({"scenario": scenario_id, "seed": seed, "config": cfg.name, "wall_s": round(wall, 2), "synthetic": True})
    return row


def _first_good(store, env_id, start: datetime, end: datetime) -> datetime | None:
    ts, err = store.series(env_id, "gateway", "error_rate", start, end)
    _, p95 = store.series(env_id, "gateway", "p95_ms", start, end)
    n = min(len(err), len(p95))
    ok = (err[:n] < 0.01) & (p95[:n] < 400)
    for i in range(n - 2):
        if ok[i:i + 3].all():
            return datetime.fromtimestamp(ts[i], start.tzinfo)
    return None


def evaluate_case(s, store, env_id: str, rt: EnvRuntime) -> dict:
    gt = s.scalar(select(GroundTruth).where(GroundTruth.env_id == env_id))
    incs = list(s.scalars(select(Incident).where(Incident.env_id == env_id).order_by(Incident.detected_at)))
    valid_list = [tuple(a) for a in gt.valid_actions]

    def is_valid(a):
        return any(a[0] == v[0] and (v[1] == "*" or a[1] == v[1]) for v in valid_list)

    row: dict = {"incidents": len(incs)}
    if gt.onset is None:  # control run
        row.update({"has_fault": False, "false_positives": len(incs), "detected": None})
        return row
    if gt.faults and len(gt.faults) > 1:
        return {**row, **_evaluate_multi(s, gt, incs)}
    onset = gt.onset
    pre = [i for i in incs if i.onset < onset - timedelta(seconds=60)]
    post = [i for i in incs if i.onset >= onset - timedelta(seconds=60)]
    main = post[0] if post else None
    row.update({"has_fault": True, "false_positives": len(pre) + max(0, len(post) - 1) * 0, "detected": main is not None})
    if main is None:
        row.update({"rca_top1": False, "rca_top3": False, "fault_class_ok": False, "recovered": False})
        return row
    hyps = list(s.scalars(select(Hypothesis).where(Hypothesis.incident_id == main.id).order_by(Hypothesis.rank)))
    top_nodes = [h.node_key for h in hyps]
    execs = list(s.scalars(select(Execution).where(Execution.incident_id == main.id, Execution.kind == "remediation")
                           .order_by(Execution.started_at)))
    rollbacks = list(s.scalars(select(Execution).where(Execution.incident_id == main.id, Execution.kind == "rollback")))
    acted = [(e.action["id"], e.action["params"].get("service") or e.action["params"].get("node")) for e in execs
             if e.status == "succeeded"]
    diagnosed_ev = s.scalar(select(Event).where(Event.incident_id == main.id, Event.type == "incident.status_changed",
                                                Event.payload["to"].as_string() == "DIAGNOSED"))
    resolved_ok = main.status in ("RESOLVED", "CLOSED") and any(is_valid(a) for a in acted)
    affected = set(gt.affected)
    sup_nodes = []
    if hyps:
        from cloudragx.db.models import Evidence

        ev = list(s.scalars(select(Evidence).where(Evidence.id.in_(hyps[0].supporting or ["-"]))))
        sup_nodes = [e.node_key for e in ev if e.node_key]
    first_fix = next((e.started_at for e in execs
                      if is_valid((e.action["id"], e.action["params"].get("service") or e.action["params"].get("node")))), None)
    slo_back = _first_good(store, env_id, first_fix, first_fix + timedelta(hours=1)) if first_fix else None
    preds = list(s.scalars(select(Prediction).where(Prediction.env_id == env_id, Prediction.node_key == gt.root_node_key,
                                                    Prediction.risk_score >= 0.5)
                           .order_by(Prediction.predicted_at)))
    early = [p for p in preds if p.predicted_at < main.detected_at]
    row.update({
        "detection_delay_s": (main.detected_at - onset).total_seconds(),
        "diagnosis_latency_s": ((diagnosed_ev.sim_time - main.detected_at).total_seconds() if diagnosed_ev else None),
        "predicted_root": main.root_node_key, "true_root": gt.root_node_key,
        "rca_top1": main.root_node_key == gt.root_node_key,
        "rca_top3": gt.root_node_key in top_nodes[:3],
        "predicted_class": main.fault_class, "true_class": gt.fault_class,
        "fault_class_ok": main.fault_class == gt.fault_class,
        "evidence_precision": round(np.mean([n in affected for n in sup_nodes]), 3) if sup_nodes else None,
        "evidence_coverage": round(len(affected & set(main.affected or [])) / max(len(affected), 1), 3),
        "final_status": main.status,
        "recovered": resolved_ok,
        "mttr_s": (main.resolved_at - onset).total_seconds() if main.resolved_at and resolved_ok else None,
        "actions": json.dumps(acted),
        "actions_taken": len(acted),
        "unnecessary_actions": sum(not is_valid(a) for a in acted),
        "rollbacks": len(rollbacks),
        "slo_recovery_s": (slo_back - first_fix).total_seconds() if slo_back else None,
        "early_warning_lead_s": (main.detected_at - early[0].predicted_at).total_seconds() if early else None,
    })
    return row


def _acted(s, inc_ids: list[str]) -> list[tuple[str, str]]:
    execs = s.scalars(select(Execution).where(Execution.incident_id.in_(inc_ids or ["-"]), Execution.kind == "remediation",
                                              Execution.status == "succeeded").order_by(Execution.started_at))
    return [(e.action["id"], e.action["params"].get("service") or e.action["params"].get("node")) for e in execs]


def _evaluate_multi(s, gt: GroundTruth, incs: list[Incident]) -> dict:
    """Two or more independent faults. A fault counts as diagnosed when some incident names its root (top-1); it counts
    as recovered when that incident was verified resolved and a valid action for that fault was executed. The case
    succeeds only if every fault is diagnosed / recovered."""
    first_onset = gt.onset
    pre = [i for i in incs if i.onset < first_onset - timedelta(seconds=60)]
    post = [i for i in incs if i.onset >= first_onset - timedelta(seconds=60)]
    all_valid = [tuple(v) for f in gt.faults for v in f["valid_actions"]]

    def valid_for(a, f):
        return any(a[0] == v[0] and (v[1] == "*" or a[1] == v[1]) for v in f["valid_actions"])

    acted_all = _acted(s, [i.id for i in post])
    per = []
    for f in gt.faults:
        inc = next((i for i in post if i.root_node_key == f["root"]), None)
        top3 = False
        for i in post:
            hyps = list(s.scalars(select(Hypothesis).where(Hypothesis.incident_id == i.id).order_by(Hypothesis.rank).limit(3)))
            top3 |= f["root"] in [h.node_key for h in hyps]
        acted = _acted(s, [inc.id]) if inc else []
        recovered = bool(inc and inc.status in ("RESOLVED", "CLOSED") and any(valid_for(a, f) for a in acted))
        per.append({"root": f["root"], "found": inc is not None, "top3": top3,
                    "class_ok": bool(inc and inc.fault_class == f["fault_class"]), "recovered": recovered,
                    "resolved_at": inc.resolved_at if recovered else None, "status": inc.status if inc else None})
    rollbacks = s.scalar(select(Execution.id).where(Execution.incident_id.in_([i.id for i in post] or ["-"]),
                                                     Execution.kind == "rollback").limit(1))
    ok_all = all(p["recovered"] for p in per)
    return {
        "has_fault": True, "multi_fault": True, "false_positives": len(pre), "detected": bool(post),
        "detection_delay_s": (post[0].detected_at - first_onset).total_seconds() if post else None,
        "predicted_root": ",".join(sorted({i.root_node_key or "?" for i in post})),
        "true_root": ",".join(f["root"] for f in gt.faults),
        "rca_top1": all(p["found"] for p in per), "rca_top3": all(p["top3"] for p in per),
        "roots_found_fraction": round(sum(p["found"] for p in per) / len(per), 3),
        "predicted_class": None, "true_class": None,  # per-fault classes are in fault_detail; excluded from macro-F1
        "fault_class_ok": all(p["class_ok"] for p in per),
        "final_status": ",".join(str(p["status"]) for p in per),
        "recovered": ok_all,
        "mttr_s": (max(p["resolved_at"] for p in per) - first_onset).total_seconds() if ok_all else None,
        "actions": json.dumps(acted_all), "actions_taken": len(acted_all),
        "unnecessary_actions": sum(not any(a[0] == v[0] and (v[1] == "*" or a[1] == v[1]) for v in all_valid)
                                   for a in acted_all),
        "rollbacks": int(rollbacks is not None),
        "fault_detail": json.dumps([{k: v for k, v in p.items() if k != "resolved_at"} for p in per]),
    }


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.fmean(xs), 4) if xs else None


def summarise(rows: list[dict]) -> dict:
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["config"], []).append(r)
    out = {}
    for cfg, rs in by.items():
        fault = [r for r in rs if r["has_fault"]]
        control = [r for r in rs if not r["has_fault"]]
        tp = sum(bool(r.get("detected")) for r in fault)
        fp = sum(r["false_positives"] for r in rs)
        fn = len(fault) - tp
        prec = tp / (tp + fp) if tp + fp else None
        rec = tp / len(fault) if fault else None
        f1 = (2 * prec * rec / (prec + rec)) if prec and rec else None
        classes = sorted({r["true_class"] for r in fault if r.get("true_class")})
        f1s = []
        for c in classes:
            tpc = sum(1 for r in fault if r.get("true_class") == c and r.get("fault_class_ok"))
            fpc = sum(1 for r in fault if r.get("predicted_class") == c and r.get("true_class") != c)
            fnc = sum(1 for r in fault if r.get("true_class") == c and not r.get("fault_class_ok"))
            f1s.append(2 * tpc / (2 * tpc + fpc + fnc) if tpc + fpc + fnc else 0.0)
        out[cfg] = {
            "cases": len(rs), "fault_cases": len(fault), "control_cases": len(control),
            "detection_precision": round(prec, 4) if prec is not None else None,
            "detection_recall": round(rec, 4) if rec is not None else None,
            "detection_f1": round(f1, 4) if f1 is not None else None,
            "false_positives_total": fp, "false_negatives": fn,
            "false_positives_per_control_run": _mean([r["false_positives"] for r in control]),
            "mean_detection_delay_s": _mean([r.get("detection_delay_s") for r in fault]),
            "rca_top1": _mean([float(r.get("rca_top1", False)) for r in fault]),
            "rca_top3": _mean([float(r.get("rca_top3", False)) for r in fault]),
            "roots_found_fraction_multi": _mean([r.get("roots_found_fraction") for r in fault if r.get("multi_fault")]),
            "fault_class_macro_f1": round(statistics.fmean(f1s), 4) if f1s else None,
            "evidence_precision": _mean([r.get("evidence_precision") for r in fault]),
            "evidence_coverage": _mean([r.get("evidence_coverage") for r in fault]),
            "mean_diagnosis_latency_s": _mean([r.get("diagnosis_latency_s") for r in fault]),
            "recovery_success_rate": _mean([float(bool(r.get("recovered"))) for r in fault]),
            "mean_mttr_s": _mean([r.get("mttr_s") for r in fault]),
            "unnecessary_action_rate": _mean([r.get("unnecessary_actions", 0) / max(r.get("actions_taken", 0), 1)
                                              for r in fault if r.get("actions_taken")]),
            "rollback_rate": _mean([float(r.get("rollbacks", 0) > 0) for r in fault]),
            "mean_slo_recovery_s": _mean([r.get("slo_recovery_s") for r in fault]),
            "early_warning_cases": sum(r.get("early_warning_lead_s") is not None for r in fault),
        }
    return out


def build_configs(baselines: list[str] | None = None, ablations: list[str] | None = None) -> list[PipelineConfig]:
    cfgs = [BASELINES[b] for b in (baselines if baselines is not None else list(BASELINES))]
    for a in ablations if ablations is not None else list(ABLATIONS):
        cfgs.append(replace(BASELINES["E_full"], name=f"E_full-{a}", **ABLATIONS[a]))
    return cfgs


def run_experiment(name: str, scenarios: list[str] | None = None, seeds: tuple[int, ...] = TEST_SEEDS,
                   baselines: list[str] | None = None, ablations: list[str] | None = None,
                   out_dir: Path | None = None, progress=print, suite: str = "core") -> dict:
    scenarios = scenarios or [k for k, v in SCENARIOS.items() if suite == "all" or v.suite == suite]
    cfgs = build_configs(baselines, ablations)
    rows = []
    total = len(cfgs) * len(scenarios) * len(seeds)
    i = 0
    for cfg in cfgs:
        for sc in scenarios:
            for seed in seeds:
                i += 1
                r = run_case(sc, seed, cfg)
                rows.append(r)
                if progress:
                    progress(f"[{i}/{total}] {cfg.name:<24} {sc:<26} seed={seed:<4} top1={r.get('rca_top1')} "
                             f"recovered={r.get('recovered')} fp={r['false_positives']} ({r['wall_s']}s)")
    summary = summarise(rows)
    try:
        sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        sha = "uncommitted"
    meta = {"name": name, "synthetic": True, "git_sha": sha, "seeds": list(seeds), "scenarios": scenarios,
            "configs": [c.to_dict() for c in cfgs], "generated_at": datetime.now().isoformat(timespec="seconds")}
    if out_dir:
        write_report(out_dir, meta, rows, summary)
    return {"meta": meta, "summary": summary, "rows": rows}


def write_report(out_dir: Path, meta: dict, rows: list[dict], summary: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    keys = sorted({k for r in rows for k in r})
    with open(out_dir / "results.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    (out_dir / "summary.json").write_text(json.dumps({"meta": meta, "summary": summary}, indent=2, default=str))
    cols = ["detection_f1", "false_positives_per_control_run", "mean_detection_delay_s", "rca_top1", "rca_top3",
            "fault_class_macro_f1", "evidence_precision", "recovery_success_rate", "mean_mttr_s",
            "unnecessary_action_rate", "rollback_rate"]
    lines = [f"# Experiment: {meta['name']}", "",
             "> **SYNTHETIC RESULTS.** Produced by the CloudRAG X simulator, not a production system. "
             "They measure behaviour on these scenarios only and are not evidence of real-world performance.", "",
             f"- git: `{meta['git_sha']}`  generated: {meta['generated_at']}",
             f"- scenarios: {', '.join(meta['scenarios'])}", f"- seeds: {meta['seeds']}", "",
             "| config | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for cfg, m in summary.items():
        lines.append(f"| {cfg} | " + " | ".join("" if m.get(c) is None else str(m.get(c)) for c in cols) + " |")
    lines += ["", "Metric definitions: see docs/research/methodology.md."]
    (out_dir / "report.md").write_text("\n".join(lines) + "\n")
