"""Early-warning evaluation: how much earlier than the regular alarm, and how often on healthy systems.

Replays each scenario through the simulator and the telemetry store only (no incident engine), scanning every
3 ticks like the live engine does. A warning counts once it is seen on two consecutive scans (as in the engine).

Per fault run:   first confirmed early warning on the true root, first regular alarm (threshold + robust z) on it,
                 lead = alarm - warning (positive = warned earlier), and whether a *preventive* warning came first.
Per control run: confirmed watch-level warnings (distinct node.metric) and preventive warnings (should be 0).

Thresholds were set on dev seeds 101-103; report the held-out seeds (TEST_SEEDS). SYNTHETIC data.

    uv run python -m cloudragx.research.early_warning_eval [--seeds 401,...] [--out ../docs/research/data]
"""

from __future__ import annotations

import argparse
import csv
import statistics
from pathlib import Path

from cloudragx.analyzers.detect import detect
from cloudragx.analyzers.early_warning import early_warnings
from cloudragx.research.harness import TEST_SEEDS
from cloudragx.simulator.scenarios import SCENARIOS, build_simulator
from cloudragx.telemetry.store import MemoryStore
from cloudragx.twin.graph import GraphView

FAULTS = ("hard-slow-leak", "memory-leak", "disk-exhaustion", "queue-backlog", "multicloud-slow-leak",
          "multicloud-disk-filling", "multicloud-db-exhaustion")
CONTROLS = ("control", "hard-noisy-control", "multicloud-control")


def run(sid: str, seed: int) -> dict:
    sc = SCENARIOS[sid]
    sim, st = build_simulator(sid, seed=seed), MemoryStore()
    dt = sim.dt
    streak: dict[tuple[str, str], int] = {}
    confirmed: set[tuple[str, str]] = set()
    warn = prevent = alarm = None
    preventive_ctl = 0
    for _ in range(sc.duration_ticks):
        out = sim.step()
        st.write_metrics("e", out.metrics, "simulated")
        st.write_logs("e", out.logs, "simulated")
        if out.changes:
            st.write_changes("e", out.changes, "simulated")
        if sim.tick % 3:
            continue
        g = GraphView(**sim.inventory())
        ws = early_warnings(st, "e", g, out.t)
        streak = {(w.node, w.metric): streak.get((w.node, w.metric), 0) + 1 for w in ws}
        ok = [w for w in ws if streak[(w.node, w.metric)] >= 2]
        confirmed |= {(w.node, w.metric) for w in ok}
        if sc.target is None:
            preventive_ctl += sum(w.preventive for w in ok)
            continue
        root = [w for w in ok if w.node == sc.target]
        if warn is None and root:
            warn = sim.tick
        if prevent is None and any(w.preventive for w in root):
            prevent = sim.tick
        if alarm is None and any(a.node == sc.target for a in detect(st, "e", g.service_nodes(), out.t,
                                                                      ("threshold", "robust_z"))):
            alarm = sim.tick
        if warn is not None and alarm is not None and sim.tick > alarm + 60:
            break
    row = {"scenario": sid, "seed": seed, "synthetic": True}
    if sc.target is None:
        row.update({"control": True, "watch_warnings": len(confirmed), "preventive_warnings": preventive_ctl})
    else:
        row.update({"control": False, "onset_s": sc.onset_tick * dt,
                    "warn_s": None if warn is None else warn * dt, "alarm_s": None if alarm is None else alarm * dt,
                    "lead_s": None if warn is None or alarm is None else (alarm - warn) * dt,
                    "preventive_before_alarm": prevent is not None and (alarm is None or prevent < alarm)})
    return row


def summarise(rows: list[dict]) -> list[dict]:
    out = []
    for sid in dict.fromkeys(r["scenario"] for r in rows):
        rs = [r for r in rows if r["scenario"] == sid]
        if rs[0]["control"]:
            out.append({"scenario": sid, "runs": len(rs),
                        "watch_warnings_per_run": round(statistics.fmean(r["watch_warnings"] for r in rs), 2),
                        "runs_with_preventive_warning": sum(r["preventive_warnings"] > 0 for r in rs)})
        else:
            leads = [r["lead_s"] for r in rs if r["lead_s"] is not None]
            out.append({"scenario": sid, "runs": len(rs),
                        "warned_before_alarm": sum(1 for x in leads if x > 0),
                        "median_lead_s": statistics.median(leads) if leads else None,
                        "max_lead_s": max(leads) if leads else None,
                        "preventive_before_alarm": sum(r["preventive_before_alarm"] for r in rs)})
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default=",".join(map(str, TEST_SEEDS)))
    ap.add_argument("--scenarios", default=",".join(FAULTS + CONTROLS))
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    seeds = [int(x) for x in a.seeds.split(",")]
    rows = []
    for sid in a.scenarios.split(","):
        for seed in seeds:
            rows.append(run(sid, seed))
            print(rows[-1], flush=True)
    summ = summarise(rows)
    for s in summ:
        print(s)
    if a.out:
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        for name, data in (("early-warning-runs.csv", rows), ("early-warning-summary.csv", summ)):
            keys = list(dict.fromkeys(k for r in data for k in r))
            with open(out / name, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=keys)
                w.writeheader()
                w.writerows(data)


if __name__ == "__main__":
    main()
