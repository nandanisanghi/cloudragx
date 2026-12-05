"""Read-only investigation tools. Both the deterministic playbook and the LLM agent use these.

There is no shell tool and no actuator tool here by design.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy.orm import Session

from cloudragx.analyzers.base import AnomalyCandidate, EvidenceItem, PipelineConfig
from cloudragx.analyzers.blast import blast_radius
from cloudragx.analyzers.rca import NodeSymptoms, RankedHypothesis, rank_root_causes
from cloudragx.analyzers.slo import slo_status
from cloudragx.knowledge.search import search as kb_search
from cloudragx.lab.model import run_lab
from cloudragx.telemetry.schema import ChangeEvent
from cloudragx.telemetry.store import from_epoch
from cloudragx.twin.graph import GraphView


@dataclass
class InvestigationContext:
    session: Session
    store: object
    org_id: str
    env_id: str
    incident_id: str
    graph: GraphView
    now: datetime
    onset: datetime
    cfg: PipelineConfig
    anomalies: list[AnomalyCandidate]
    symptoms: dict[str, NodeSymptoms]
    hypotheses: list[RankedHypothesis] = field(default_factory=list)
    changes: list[ChangeEvent] = field(default_factory=list)
    blast: dict | None = None
    runbooks: list[dict] = field(default_factory=list)
    lab: dict | None = None


@dataclass
class ToolResult:
    data: dict
    evidence: list[EvidenceItem] = field(default_factory=list)


def t_incident_context(ctx: InvestigationContext) -> ToolResult:
    nodes = []
    for n, s in sorted(ctx.symptoms.items(), key=lambda kv: kv[1].onset):
        nodes.append({"node": n, "kind": ctx.graph.node(n).get("kind"), "first_anomalous": s.onset.isoformat(),
                      "severity": round(s.severity, 3),
                      "metrics": {m: {"value": round(a.value, 4), "baseline": round(a.baseline, 4), "score": round(a.score, 2),
                                      "method": a.method} for m, a in s.metrics.items()}})
    return ToolResult({"onset": ctx.onset.isoformat(), "now": ctx.now.isoformat(), "anomalous_nodes": nodes})


def t_query_metrics(ctx: InvestigationContext, node: str, metric: str, minutes: int = 30) -> ToolResult:
    ts, v = ctx.store.series(ctx.env_id, node, metric, ctx.now - timedelta(minutes=minutes), ctx.now)
    if not len(v):
        return ToolResult({"node": node, "metric": metric, "points": 0, "note": "no data"})
    pre = v[ts < ctx.onset.timestamp()]
    step = max(1, len(v) // 30)
    data = {"node": node, "metric": metric, "points": int(len(v)),
            "baseline_median": float(np.median(pre)) if len(pre) else None,
            "current": float(v[-1]), "max": float(v.max()), "min": float(v.min()),
            "series": [[from_epoch(t).isoformat(), round(float(x), 4)] for t, x in zip(ts[::step], v[::step], strict=False)]}
    ev = []
    if data["baseline_median"] is not None:
        ev.append(EvidenceItem("metric", node, f"{node}.{metric}: baseline {data['baseline_median']:.4g} -> now {data['current']:.4g}",
                               "query_metrics", {k: data[k] for k in ("baseline_median", "current", "max")}, ctx.now))
    return ToolResult(data, ev)


def t_search_logs(ctx: InvestigationContext, node: str | None = None, severity: str = "WARN", query: str | None = None,
                  minutes: int = 15) -> ToolResult:
    start = ctx.now - timedelta(minutes=minutes)
    pats = ctx.store.log_patterns(ctx.env_id, start, ctx.now, service=node, min_severity=severity)
    before = ctx.store.log_patterns(ctx.env_id, ctx.onset - timedelta(minutes=30), ctx.onset, service=node,
                                    min_severity=severity, limit=200)
    known = {(p["service"], p["template"]) for p in before}
    for p in pats:
        p["new_since_onset"] = (p["service"], p["template"]) not in known
    samples = []
    if query:
        samples = [r.to_dict() for r in ctx.store.search_logs(ctx.env_id, start, ctx.now, node, severity, query, 10)]
    ev = [EvidenceItem("log_pattern", p["service"],
                       f"new log pattern on {p['service']} ({p['count']}x since {p['first_seen'][11:19]}): {p['template'][:160]}",
                       "search_logs", p, ctx.now) for p in pats[:4] if p["new_since_onset"]]
    return ToolResult({"patterns": pats[:10], "samples": samples}, ev)


def t_trace_breakdown(ctx: InvestigationContext, minutes: int = 5) -> ToolResult:
    cur = ctx.store.call_stats(ctx.env_id, ctx.now - timedelta(minutes=minutes), ctx.now)
    base = {(r["caller"], r["callee"]): r for r in ctx.store.call_stats(ctx.env_id, ctx.onset - timedelta(minutes=20), ctx.onset)}
    rows = []
    for r in cur:
        b = base.get((r["caller"], r["callee"]))
        if not b:
            continue
        rows.append({**r, "baseline_avg_ms": round(b["avg_ms"], 2), "baseline_error_rate": round(b["error_rate"], 4),
                     "latency_ratio": round(r["avg_ms"] / max(b["avg_ms"], 1e-3), 2),
                     "error_delta": round(r["error_rate"] - b["error_rate"], 4)})
    rows.sort(key=lambda r: -(r["latency_ratio"] + 10 * r["error_delta"]))
    ev = [EvidenceItem("trace", r["callee"],
                       f"calls {r['caller']}->{r['callee']}: latency x{r['latency_ratio']}, error rate +{r['error_delta']:.2%}",
                       "trace_breakdown", r, ctx.now)
          for r in rows[:3] if r["latency_ratio"] > 1.5 or r["error_delta"] > 0.02]
    return ToolResult({"edges": rows[:12]}, ev)


def t_get_neighbours(ctx: InvestigationContext, node: str) -> ToolResult:
    return ToolResult({"node": node, **ctx.graph.neighbours(node), "attrs": ctx.graph.node(node).get("attrs", {})})


def t_list_changes(ctx: InvestigationContext, minutes: int = 30) -> ToolResult:
    ctx.changes = ctx.store.changes(ctx.env_id, ctx.onset - timedelta(minutes=minutes), ctx.now)
    ev = [EvidenceItem("change", c.service, f"{c.description} by {c.actor} at {c.ts.strftime('%H:%M:%S')}", "list_changes",
                       c.to_dict(), c.ts, "observed")
          for c in ctx.changes if c.ts <= ctx.onset + timedelta(minutes=1) and c.actor != "cloudragx"]
    return ToolResult({"changes": [c.to_dict() for c in ctx.changes]}, ev)


def t_rank_root_causes(ctx: InvestigationContext) -> ToolResult:
    if not ctx.changes:
        ctx.changes = ctx.store.changes(ctx.env_id, ctx.onset - timedelta(minutes=30), ctx.now)
    ctx.hypotheses = rank_root_causes(ctx.symptoms, [c for c in ctx.changes if c.actor != "cloudragx"], ctx.graph, ctx.cfg)
    return ToolResult({"hypotheses": [{"node": h.node, "fault_class": h.fault_class, "score": h.score,
                                       "components": h.components, "description": h.description} for h in ctx.hypotheses]})


def t_blast_radius(ctx: InvestigationContext, node: str) -> ToolResult:
    anomalous = {n: s.onset for n, s in ctx.symptoms.items()}
    ctx.blast = blast_radius(ctx.graph, node, anomalous)
    ev = []
    if ctx.blast["paths"]:
        longest = max(ctx.blast["paths"], key=len)
        ev.append(EvidenceItem("topology", node, f"observed propagation path: {' -> '.join(longest)}", "blast_radius",
                               {"path": longest}, ctx.now))
    return ToolResult(ctx.blast, ev)


def t_search_runbooks(ctx: InvestigationContext, query: str) -> ToolResult:
    if not ctx.cfg.use_retrieval:
        return ToolResult({"results": [], "note": "retrieval disabled by pipeline config"})
    hits = kb_search(ctx.session, ctx.org_id, query, k=3, hybrid=True, rerank=ctx.cfg.use_rerank)
    ctx.runbooks = hits
    return ToolResult({"results": hits})


def t_simulate_actions(ctx: InvestigationContext, node: str, fault_class: str) -> ToolResult:
    hyp = next((h for h in ctx.hypotheses if h.node == node), None)
    lab = run_lab(ctx.store, ctx.env_id, ctx.graph, node, fault_class, hyp.score if hyp else 0.3,
                  [c for c in ctx.changes if c.actor != "cloudragx"], ctx.onset, ctx.now)
    ctx.lab = lab
    return ToolResult({"options": [{"action": o.action, "expected_improvement": o.expected_improvement,
                                    "interval": o.interval, "risk": o.risk, "utility": o.utility, "durable": o.durable,
                                    "rationale": o.rationale} for o in lab["options"]],
                       "assumptions": lab["assumptions"]})


def t_check_slo(ctx: InvestigationContext) -> ToolResult:
    return ToolResult({"slos": slo_status(ctx.store, ctx.env_id, ctx.now)})


TOOLS = {
    "incident_context": (t_incident_context, "Anomalous services, metrics and onsets for this incident.", {}),
    "query_metrics": (t_query_metrics, "Time series summary of one metric for one service.",
                      {"node": "string", "metric": "string", "minutes": "integer"}),
    "search_logs": (t_search_logs, "Log patterns (templated) since onset, flagged if new vs. before onset.",
                    {"node": "string", "severity": "string", "query": "string", "minutes": "integer"}),
    "trace_breakdown": (t_trace_breakdown, "Per-call-edge latency/error now vs. before onset from traces.", {"minutes": "integer"}),
    "get_neighbours": (t_get_neighbours, "Upstream/downstream neighbours and attributes of a node.", {"node": "string"}),
    "list_changes": (t_list_changes, "Deploys, config changes, scaling and restarts around the incident.", {"minutes": "integer"}),
    "rank_root_causes": (t_rank_root_causes, "Rank root-cause hypotheses from temporal, graph and change evidence.", {}),
    "blast_radius": (t_blast_radius, "Observed and predicted propagation from a candidate origin.", {"node": "string"}),
    "search_runbooks": (t_search_runbooks, "Hybrid search over runbooks and past incident reports.", {"query": "string"}),
    "simulate_actions": (t_simulate_actions, "Run the recovery Lab for a hypothesis (read-only, twin branches).",
                         {"node": "string", "fault_class": "string"}),
    "check_slo": (t_check_slo, "Current SLO compliance and burn rates.", {}),
}
REQUIRED = {"query_metrics": ["node", "metric"], "get_neighbours": ["node"], "blast_radius": ["node"],
            "search_runbooks": ["query"], "simulate_actions": ["node", "fault_class"]}


def tool_schemas() -> list[dict]:
    out = []
    for name, (_, desc, params) in TOOLS.items():
        out.append({"name": name, "description": desc,
                    "input_schema": {"type": "object", "properties": {k: {"type": t} for k, t in params.items()},
                                     "required": REQUIRED.get(name, [])}})
    return out


def call_tool(ctx: InvestigationContext, name: str, args: dict) -> ToolResult:
    if name not in TOOLS:
        raise ValueError(f"unknown tool {name}")
    fn, _, params = TOOLS[name]
    clean = {k: v for k, v in (args or {}).items() if k in params}
    return fn(ctx, **clean)
