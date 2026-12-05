"""External validation: CloudRAG X root-cause ranking on RCAEval (real fault injections on Online Boutique).

RCAEval (Pham et al., WWW 2025; data on Zenodo record 14590730) records metrics (and, for RE2/RE3, logs and traces)
from a real Kubernetes deployment while a fault is injected into one service. Ground truth is the case folder name
``<service>_<fault>/<rep>/``; ``inject_time.txt`` holds the injection time (unix seconds).

This module replays a case through the same analyzers the live engine uses, in the same order:

1. metrics are resampled to 10 s and written to a ``MemoryStore`` (the engine's tick size; decided before looking at
   any result);
2. starting at the injection time, the robust z-score detector runs every 10 s on data up to "now" only (no
   look-ahead), with the baseline pinned to the data before injection (the same information RCAEval gives its
   methods). An anomaly counts once it has been seen on two ticks, as in the engine;
3. 60 s after the first such anomaly (the engine's settle period) its onsets are refined and
   ``rank_root_causes`` ranks the services;
4. services the ranking does not reach are appended in order of their largest z-score after injection, so every
   case gets a full ranking (RCAEval's metrics need one). Cases where this fallback decides the answer are flagged.

Differences from the simulator setting, stated up front: there are no deploy/config change events in RCAEval, so the
change signal is always zero; units are unknown, so static thresholds and the simulator-tuned scale floors are not
used; the dependency graph comes either from traces (only some Online Boutique services are traced) or from the
system's published architecture, and both are reported.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from cloudragx.analyzers.base import BASELINES, AnomalyCandidate, PipelineConfig
from cloudragx.analyzers.detect import DetectorWindow, refine_onset, robust_z_detector
from cloudragx.analyzers.rca import rank_root_causes, summarise_symptoms
from cloudragx.telemetry.schema import MetricPoint
from cloudragx.telemetry.store import MemoryStore, from_epoch
from cloudragx.twin.graph import GraphView

ENV = "rcaeval"
TICK_S = 10
SETTLE_S = 60
WINDOW_S = 600  # give up looking for a detection 10 minutes after injection
EXT_METRICS = ("p95_ms", "error_rate", "errors", "cpu", "memory", "disk", "sockets")
NOT_SERVICES = {"main", "PassthroughCluster", "frontend-external"}  # load generator / mesh artefacts, never a root

# Raw RCAEval metric suffix -> (CloudRAG X metric, multiplier). latency-50 is dropped, as RCAEval's own reader does.
METRIC_MAP = {
    "cpu": ("cpu", 1.0),
    "mem": ("memory", 1.0),
    "latency": ("p95_ms", 1000.0),
    "latency-90": ("p95_ms", 1000.0),
    "load": ("rps", 1.0),
    "workload": ("rps", 1.0),
    "error": ("errors", 1.0),
    "diskio": ("disk", 1.0),
    "socket": ("sockets", 1.0),
}

# Online Boutique's published architecture (GoogleCloudPlatform/microservices-demo README): caller -> callee.
OB_DECLARED_EDGES = [
    ("frontend", "adservice"), ("frontend", "recommendationservice"), ("frontend", "productcatalogservice"),
    ("frontend", "cartservice"), ("frontend", "shippingservice"), ("frontend", "currencyservice"),
    ("frontend", "checkoutservice"),
    ("checkoutservice", "cartservice"), ("checkoutservice", "productcatalogservice"),
    ("checkoutservice", "shippingservice"), ("checkoutservice", "currencyservice"),
    ("checkoutservice", "paymentservice"), ("checkoutservice", "emailservice"),
    ("recommendationservice", "productcatalogservice"),
    ("cartservice", "redis"),
]

# name -> (pipeline config, graph source). D is the full system's RCA path (Lab/forecast/retrieval do not touch RCA).
CONFIGS: dict[str, tuple[PipelineConfig, str]] = {
    "CRX-B_statistical": (BASELINES["B_statistical"], "none"),
    "CRX-C_no_dependency": (BASELINES["C_no_dependency"], "none"),
    "CRX-D_trace_graph": (BASELINES["D_dependency"], "trace"),
    "CRX-D_declared_graph": (BASELINES["D_dependency"], "declared"),
    "CRX-D_declared_no_temporal": (PipelineConfig("D_declared_no_temporal", use_lab=False, use_temporal=False),
                                   "declared"),
}


@dataclass
class Case:
    dataset: str
    path: Path
    service: str
    fault: str
    rep: str
    inject_time: int

    @property
    def case_id(self) -> str:
        return f"{self.dataset}/{self.service}_{self.fault}/{self.rep}"

    @property
    def split(self) -> str:
        # Only RE1-OB repetition 1 was looked at while building this adapter; everything else is held out.
        return "dev" if self.dataset == "RE1-OB" and self.rep == "1" else "test"


@dataclass
class CaseResult:
    case: Case
    config: str
    ranks: list[str]
    detected: bool
    detection_delay_s: float | None
    fallback_decided_top1: bool
    n_symptom_services: int
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------------------------------------- loading
def list_cases(root: Path, dataset: str) -> list[Case]:
    base = Path(root) / dataset
    if (base / dataset).is_dir():  # zips extract to <dataset>/<dataset>/...
        base = base / dataset
    out = []
    # repetitions are numbered folders; RE2-OB also ships a stray "checkoutservice_cpu/multi-source-data" copy
    for d in sorted(p for p in base.glob("*/*") if p.is_dir() and p.name.isdigit()):
        service, fault = d.parent.name.split("_", 1)
        inj = int((d / "inject_time.txt").read_text().split()[0])
        out.append(Case(dataset, d, service, fault, d.name, inj))
    return out


def metrics_file(case: Case) -> Path:
    for name in ("simple_metrics.csv", "simple_data.csv", "data.csv"):
        if (case.path / name).exists():
            return case.path / name
    raise FileNotFoundError(f"no metrics file in {case.path}")


def load_metrics(path: Path) -> dict[tuple[str, str], tuple[np.ndarray, np.ndarray]]:
    """Read an RCAEval metrics CSV into {(service, metric): (ts, values)} in CloudRAG X metric names."""
    with open(path, newline="") as fh:
        rows = list(csv.reader(fh))
    header = rows[0]
    data = np.array([[_num(x) for x in r] for r in rows[1:] if r], dtype=float)
    ts = data[:, 0]
    out: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
    for j, col in enumerate(header):
        if j == 0 or col == "time" or "_" not in col:
            continue
        svc, raw = col.split("_", 1)
        if svc in NOT_SERVICES or raw not in METRIC_MAP:
            continue
        metric, mult = METRIC_MAP[raw]
        v = data[:, j] * mult
        ok = np.isfinite(v) & np.isfinite(ts)  # some files have rows with an empty time cell
        out[(svc, metric)] = (ts[ok], v[ok])
    # error count -> error rate where the service also reports its request rate
    for (svc, m), (t, v) in list(out.items()):
        if m == "errors" and (svc, "rps") in out:
            t2, r = out[(svc, "rps")]
            if len(t2) == len(t) and np.array_equal(t2, t):
                out[(svc, "error_rate")] = (t, v / np.maximum(r, 1.0))
    return out


def _num(x: str) -> float:
    try:
        return float(x)
    except ValueError:
        return math.nan


def resample(series: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]], step_s: int = TICK_S):
    out = {}
    for key, (t, v) in series.items():
        if len(t) == 0:
            continue
        b = np.floor(t / step_s) * step_s
        ub, inv = np.unique(b, return_inverse=True)
        sums = np.bincount(inv, weights=v)
        cnt = np.bincount(inv)
        out[key] = (ub + step_s, sums / cnt)  # stamp each bucket at its end: a point is only known once its window closed
    return out


# ---------------------------------------------------------------------------------------------------------- graphs
def build_graph(services: list[str], edges: list[tuple[str, str]]) -> GraphView:
    nodes = [{"key": s, "kind": "cache" if s == "redis" else "service", "name": s, "attrs": {}} for s in services]
    present = set(services)
    es = [{"src": a, "dst": b, "kind": "calls", "attrs": {}} for a, b in edges if a in present and b in present]
    return GraphView(nodes, es)


def trace_edges(root: Path, datasets: tuple[str, ...] = ("RE3-OB",), cache: Path | None = None) -> list[tuple[str, str]]:
    """Caller -> callee pairs from parent/child spans, using only spans that started before each case's injection."""
    if cache and cache.exists():
        return [tuple(e) for e in json.loads(cache.read_text())]
    edges: set[tuple[str, str]] = set()
    for ds in datasets:
        for case in list_cases(root, ds):
            f = case.path / "traces.csv"
            if not f.exists():
                continue
            owner: dict[str, str] = {}
            pairs = []
            with open(f, newline="") as fh:
                for r in csv.DictReader(fh):
                    if int(r["startTime"]) // 1_000_000 >= case.inject_time:
                        continue
                    owner[r["spanID"]] = r["serviceName"]
                    pairs.append((r["parentSpanID"], r["serviceName"]))
            for parent, svc in pairs:
                caller = owner.get(parent)
                if caller and caller != svc:
                    edges.add((caller, svc))
    out = sorted(edges)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out))
    return out


# ---------------------------------------------------------------------------------------------------------- replay
def _max_z_after(store: MemoryStore, svc: str, inject: datetime, until: datetime) -> float:
    best = 0.0
    for m in EXT_METRICS:
        ts, v = store.series(ENV, svc, m, inject - timedelta(days=1), until)
        if len(v) < 10:
            continue
        base = v[ts <= inject.timestamp()]
        post = v[ts > inject.timestamp()]
        if len(base) < 5 or len(post) == 0:
            continue
        med = float(np.median(base))
        scale = max(1.4826 * float(np.median(np.abs(base - med))), abs(med) * 0.02, 1e-9)
        best = max(best, float(np.max((post - med) / scale)))
    return best


def diagnose(series, inject_time: int, graph: GraphView, cfg: PipelineConfig) -> dict:
    store = MemoryStore()
    pts = []
    for (svc, m), (t, v) in series.items():
        pts += [MetricPoint(from_epoch(float(a)), svc, m, float(b)) for a, b in zip(t, v, strict=True)]
    store.write_metrics(ENV, pts)
    services = graph.service_nodes()
    inject = from_epoch(float(inject_time))
    window = DetectorWindow(baseline_s=10**7, recent_s=0, gap_s=0)
    rows: dict[tuple[str, str], dict] = {}
    detected_at: datetime | None = None
    investigate_at: datetime | None = None
    now = inject
    end = inject + timedelta(seconds=WINDOW_S)
    while now < end:
        now += timedelta(seconds=TICK_S)
        for c in robust_z_detector(store, ENV, services, now, window=window, metrics=EXT_METRICS, min_scale={},
                                   baseline_end=inject):
            r = rows.get((c.node, c.metric))
            if r is None:
                rows[(c.node, c.metric)] = {"a": c, "hits": 1}
            else:
                r["a"].onset = min(r["a"].onset, c.onset)
                r["a"].score = max(r["a"].score, c.score)
                r["hits"] += 1
        if detected_at is None and any(r["hits"] >= 2 for r in rows.values()):
            detected_at = now
            investigate_at = now + timedelta(seconds=SETTLE_S)
        if investigate_at is not None and now >= investigate_at:
            break
    anoms: list[AnomalyCandidate] = []
    for (node, metric), r in rows.items():
        if r["hits"] < 2:
            continue
        a: AnomalyCandidate = r["a"]
        onset = refine_onset(store, ENV, node, metric, a.onset) if cfg.use_temporal else a.onset
        anoms.append(AnomalyCandidate(node, metric, a.method, onset, a.score, a.value, a.baseline, a.direction))
    symptoms = summarise_symptoms(anoms)
    hyps = rank_root_causes(symptoms, [], graph, cfg, top_k=len(services)) if symptoms else []
    ranked = [h.node for h in hyps if h.node in services]
    zmax = {s: _max_z_after(store, s, inject, now) for s in services}
    rest = sorted((s for s in services if s not in ranked), key=lambda s: (-zmax[s], s))
    # sort key per position, so scoring can treat equal keys as a tie instead of trusting the name tie-break
    keys = [[0, h.score] for h in hyps if h.node in services] + [[1, round(zmax[s], 6)] for s in rest]
    return {"ranks": ranked + rest, "keys": keys, "detected": detected_at is not None,
            "detection_delay_s": (detected_at - inject).total_seconds() if detected_at else None,
            "fallback_decided_top1": not ranked, "n_symptom_services": len(symptoms),
            "hypotheses": [{"node": h.node, "score": h.score, "class": h.fault_class, "components": h.components}
                           for h in hyps[:5]]}


def run(root: Path, datasets: tuple[str, ...], configs: list[str] | None = None,
        cache_dir: Path | None = None, log=print) -> list[CaseResult]:
    edges_trace = trace_edges(root, cache=(cache_dir / "ob_trace_edges.json") if cache_dir else None)
    names = configs or list(CONFIGS)
    results: list[CaseResult] = []
    for ds in datasets:
        cases = list_cases(root, ds)
        for i, case in enumerate(cases, 1):
            series = resample(load_metrics(metrics_file(case)))
            services = sorted({s for s, _ in series})
            graphs = {"none": build_graph(services, []), "trace": build_graph(services, edges_trace),
                      "declared": build_graph(services, OB_DECLARED_EDGES)}
            for name in names:
                cfg, gsrc = CONFIGS[name]
                d = diagnose(series, case.inject_time, graphs[gsrc], cfg)
                results.append(CaseResult(case, name, d["ranks"], d["detected"], d["detection_delay_s"],
                                          d["fallback_decided_top1"], d["n_symptom_services"],
                                          {"hypotheses": d["hypotheses"], "keys": d["keys"]}))
            if log and (i % 25 == 0 or i == len(cases)):
                log(f"{ds}: {i}/{len(cases)} cases")
    return results


# ---------------------------------------------------------------------------------------------------------- scoring
def hit_at(row: dict, k: int) -> float:
    """1 if the true service is in the top k. With ``keys`` (one sort key per position), positions with equal keys
    form a tie and the true service is taken to sit anywhere in its tie group with equal chance, so a ranking that
    cannot tell two services apart gets the expected score, not whatever the alphabetical tie-break gives."""
    ranks = row["ranks"]
    if row["true_service"] not in ranks:
        return 0.0
    i = ranks.index(row["true_service"])
    keys = row.get("keys")
    if not keys:
        return 1.0 if i < k else 0.0
    tie = [j for j, key in enumerate(keys) if key == keys[i]]
    before = min(tie)
    return min(max((k - before) / len(tie), 0.0), 1.0)


def ac_at(rows: list[dict], k: int) -> float:
    return sum(hit_at(r, k) for r in rows) / len(rows) if rows else float("nan")


def tied_top1(row: dict) -> bool:
    keys = row.get("keys")
    return bool(keys and len(keys) > 1 and keys[0] == keys[1])


def avg_at(rows: list[dict], k: int = 5) -> float:
    return sum(ac_at(rows, j) for j in range(1, k + 1)) / k


def service_ranks(metric_ranks: list[str]) -> list[str]:
    """RCAEval methods rank ``<service>_<metric>`` columns; collapse to services in order of first appearance."""
    out: list[str] = []
    for r in metric_ranks:
        s = r.split("_", 1)[0]
        if s not in out and s not in NOT_SERVICES:
            out.append(s)
    return out


def to_rows(results: list[CaseResult]) -> list[dict]:
    return [{"dataset": r.case.dataset, "case": r.case.case_id, "true_service": r.case.service, "fault": r.case.fault,
             "rep": r.case.rep, "split": r.case.split, "config": r.config, "ranks": r.ranks,
             "keys": r.extra.get("keys"), "detected": r.detected,
             "detection_delay_s": r.detection_delay_s, "fallback_decided_top1": r.fallback_decided_top1,
             "n_symptom_services": r.n_symptom_services} for r in results]


def summarise(rows: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        for key in [(r["config"], r["dataset"], r["split"], "all"), (r["config"], r["dataset"], r["split"], r["fault"])]:
            groups.setdefault(key, []).append(r)
    out = []
    for (cfg, ds, split, fault), rs in sorted(groups.items()):
        det = [r for r in rs if r.get("detected") is not None]
        out.append({"config": cfg, "dataset": ds, "split": split, "fault": fault, "n": len(rs),
                    "AC@1": round(ac_at(rs, 1), 3), "AC@3": round(ac_at(rs, 3), 3), "Avg@5": round(avg_at(rs), 3),
                    "tied_top1": round(sum(tied_top1(r) for r in rs) / len(rs), 3),
                    "detected": round(sum(bool(r["detected"]) for r in det) / len(det), 3) if det else None,
                    "fallback_top1": round(sum(bool(r.get("fallback_decided_top1")) for r in det) / len(det), 3)
                    if det else None})
    return out


def report_md(summary: list[dict], meta: dict) -> str:
    lines = ["# CloudRAG X on RCAEval (real fault injections, Online Boutique)", "",
             "> **REAL-SYSTEM DATA, NOT SYNTHETIC.** Cases come from RCAEval (Zenodo 14590730): faults injected into a "
             "real Online Boutique deployment. Results cover these two datasets only.", ""]
    lines += [f"- {k}: {v}" for k, v in meta.items()]
    lines.append("")
    for split in ("test", "dev"):
        for ds in sorted({s["dataset"] for s in summary}):
            sel = [s for s in summary if s["split"] == split and s["dataset"] == ds and s["fault"] == "all"]
            if not sel:
                continue
            lines += [f"## {ds}, {split} split ({sel[0]['n']} cases)", "",
                      "| method | AC@1 | AC@3 | Avg@5 | top-1 tied | detected | answer from fallback |",
                      "|---|---|---|---|---|---|---|"]
            for s in sorted(sel, key=lambda s: -s["Avg@5"]):
                det = "" if s["detected"] is None else s["detected"]
                fb = "" if s["fallback_top1"] is None else s["fallback_top1"]
                lines.append(f"| {s['config']} | {s['AC@1']} | {s['AC@3']} | {s['Avg@5']} | {s['tied_top1']} | {det} "
                             f"| {fb} |")
            lines.append("")
            faults = sorted({s["fault"] for s in summary if s["dataset"] == ds and s["fault"] != "all"})
            cfgs = [s["config"] for s in sorted(sel, key=lambda s: -s["Avg@5"])]
            lines += [f"Avg@5 by fault ({ds}, {split}):", "", "| method | " + " | ".join(faults) + " |",
                      "|---|" + "---|" * len(faults)]
            for c in cfgs:
                vals = {s["fault"]: s["Avg@5"] for s in summary
                        if s["config"] == c and s["dataset"] == ds and s["split"] == split}
                lines.append(f"| {c} | " + " | ".join(str(vals.get(f, "")) for f in faults) + " |")
            lines.append("")
    return "\n".join(lines)


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]


def write_outputs(rows: list[dict], out: Path, meta: dict) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "cases.jsonl", "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    summary = summarise(rows)
    with open(out / "summary.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summary[0]))
        w.writeheader()
        w.writerows(summary)
    meta = {**meta, "generated": datetime.now().isoformat(timespec="seconds")}
    (out / "report.md").write_text(report_md(summary, meta), encoding="utf-8")
    return {"summary": summary, "meta": meta}
