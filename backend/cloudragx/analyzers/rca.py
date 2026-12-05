"""Root-cause ranking from three independent signals (temporal, graph, change) plus severity.

Output language is deliberately non-causal ("consistent with"): a hypothesis is only marked
confirmed after an intervention (remediation in reality, or a confirmation test) supports it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import networkx as nx

from cloudragx.analyzers.base import AnomalyCandidate, PipelineConfig
from cloudragx.telemetry.schema import ChangeEvent
from cloudragx.twin.graph import GraphView

WEIGHTS = {"severity": 0.15, "temporal": 0.30, "graph": 0.30, "change": 0.25, "demand": 0.25}


@dataclass
class NodeSymptoms:
    node: str
    onset: datetime
    severity: float
    metrics: dict[str, AnomalyCandidate] = field(default_factory=dict)


@dataclass
class RankedHypothesis:
    node: str
    fault_class: str
    score: float
    components: dict
    description: str
    supporting: list[dict]
    contradicting: list[dict]
    tests: list[str]


def summarise_symptoms(anoms: list[AnomalyCandidate]) -> dict[str, NodeSymptoms]:
    out: dict[str, NodeSymptoms] = {}
    for a in anoms:
        ns = out.get(a.node)
        sev = a.score / (a.score + 5.0)
        if ns is None:
            out[a.node] = NodeSymptoms(a.node, a.onset, sev, {a.metric: a})
        else:
            ns.onset = min(ns.onset, a.onset)
            ns.severity = max(ns.severity, sev)
            ns.metrics[a.metric] = a
    return out


def change_score(change: ChangeEvent, onset: datetime) -> float:
    dt = (onset - change.ts).total_seconds()
    if dt < -60:  # change happened well after symptoms started
        return 0.0
    if dt < 0:
        return 0.4 * math.exp(dt / 60.0)
    return math.exp(-dt / 600.0)


def classify(node: str, kind: str, sym: NodeSymptoms | None, changes: list[ChangeEvent], graph: GraphView,
             all_sym: dict[str, NodeSymptoms]) -> str:
    m = set(sym.metrics) if sym else set()
    kinds = {c.kind for c in changes}
    if kind == "k8s_node":
        return "node_network_degradation" if "packet_loss" in m else "node_pressure"
    if kind == "external_api":
        return "dependency_outage"
    if "disk" in m:
        return "disk_exhaustion"
    if kind == "cache" and "hit_rate" in m:
        return "cache_degradation"
    if is_demand_surge(node, sym, graph):
        return "traffic_surge"
    mem = sym.metrics.get("memory") if sym else None
    if "restarts" in m or (mem is not None and (mem.value >= 75 or not ({"cpu", "saturation"} & m))):
        return "memory_leak"
    if kind == "database" and ("db_connections" in m or "saturation" in m or "p95_ms" in m):
        return "connection_exhaustion"
    neighbours = graph.neighbours(node)
    queues = [q for q in neighbours["downstream"] if graph.node(q).get("kind") == "message_queue"]
    if kind == "message_queue" or (kind == "worker" and any(q in all_sym for q in queues)):
        return "queue_backlog"
    if "error_rate" in m and "deploy" in kinds:
        return "bad_deployment"
    if "cpu" in m or ("saturation" in m and "error_rate" not in m):
        return "cpu_saturation"
    if "error_rate" in m:
        return "error_spike"
    return "latency_regression"


def is_demand_surge(node: str, sym: NodeSymptoms | None, graph: GraphView) -> bool:
    """Ingress service whose request rate jumped: load, not a defect.

    Ingress = an API gateway, or a service nothing calls that is not a queue consumer (consumers have no callers
    either, but their rate follows the queue, not users)."""
    if sym is None or "rps" not in sym.metrics or sym.metrics["rps"].direction != "up":
        return False
    nd = graph.node(node)
    if nd.get("kind") == "api_gateway":
        return True
    consumes = any(d.get("kind") == "consumes_from" for _, _, d in graph.g.out_edges(node, data=True))
    return not graph.neighbours(node)["upstream"] and not consumes and nd.get("kind") == "service"


TESTS = {
    "node_network_degradation": ["Check packet loss / retransmits on the node", "Compare pods on this node with the same services elsewhere"],
    "dependency_outage": ["Check the provider status page and client-side error codes", "Fail over in a twin branch and compare"],
    "disk_exhaustion": ["Find what retains data (WAL, replication slots, logs)", "Project time-to-full from the growth slope"],
    "cache_degradation": ["Compare hit ratio and evictions before/after the change", "Check whether DB load rose only after hit ratio fell"],
    "traffic_surge": ["Compare request rate with the same hour on previous days", "Check per-client request distribution for bots"],
    "memory_leak": ["Fit a trend to memory since the last deploy; a leak shows a sustained positive slope",
                    "Roll back the deployment in a twin branch and compare projected memory"],
    "connection_exhaustion": ["Compare db_connections with configured max_connections",
                              "Check pool-timeout log templates in callers vs before onset"],
    "queue_backlog": ["Compare consumer throughput with publish rate", "Check consumer config/deploy history"],
    "bad_deployment": ["Diff error log templates before/after the deploy", "Roll back in a twin branch"],
    "cpu_saturation": ["Compare CPU per request before/after the change", "Scale in a twin branch and compare latency"],
    "error_spike": ["Group new error templates", "Inspect traces with errors for the first failing span"],
    "latency_regression": ["Break down trace latency by span to find the slowest hop"],
}


def rank_root_causes(symptoms: dict[str, NodeSymptoms], changes: list[ChangeEvent], graph: GraphView,
                     cfg: PipelineConfig, top_k: int = 5) -> list[RankedHypothesis]:
    if not symptoms:
        return []
    min_onset = min(s.onset for s in symptoms.values())
    changes_by_node: dict[str, list[ChangeEvent]] = {}
    for c in changes:
        changes_by_node.setdefault(c.service, []).append(c)

    candidates = set(symptoms)
    if cfg.use_changes:
        candidates |= {n for n, cs in changes_by_node.items() if any(change_score(c, min_onset) > 0.2 for c in cs)}
    if cfg.use_graph:
        for n in list(symptoms):
            candidates |= {d for d, hops in graph.dependencies(n, depth=1).items()
                           if graph.node(d).get("kind") != "k8s_node"}
    candidates = {c for c in candidates if c in graph.g}

    if cfg.rca_strategy == "max_severity":
        ranked = sorted(symptoms.values(), key=lambda s: (-s.severity, s.node))[:top_k]
        return [RankedHypothesis(s.node, classify(s.node, graph.node(s.node).get("kind", ""), s, [], graph, symptoms),
                                 round(s.severity, 4), {"severity": s.severity},
                                 f"{s.node} shows the strongest anomaly ({', '.join(s.metrics)})",
                                 [_anom_ev(a) for a in s.metrics.values()], [], []) for s in ranked]

    # --- component scores
    sev = {n: (symptoms[n].severity if n in symptoms else 0.0) for n in candidates}
    temp = {n: (math.exp(-(symptoms[n].onset - min_onset).total_seconds() / 120.0) if n in symptoms else 0.0)
            for n in candidates}
    chg: dict[str, tuple[float, ChangeEvent | None]] = {}
    for n in candidates:
        best = (0.0, None)
        for c in changes_by_node.get(n, []):
            sc = change_score(c, symptoms[n].onset if n in symptoms else min_onset)
            if sc > best[0]:
                best = (sc, c)
        chg[n] = best
    gscore = {n: 0.0 for n in candidates}
    if cfg.use_graph:
        cg = graph.causal_graph().subgraph(candidates).copy()
        for _u, v, d in cg.edges(data=True):
            d["w"] = d.get("weight", 1.0) * (sev.get(v, 0.0) + 0.05)
        pers = {n: sev[n] + 1e-3 for n in cg.nodes}
        try:
            pr = nx.pagerank(cg, alpha=0.85, personalization=pers, weight="w", max_iter=200)
        except nx.PowerIterationFailedConvergence:  # pragma: no cover
            pr = pers
        mx = max(pr.values()) or 1.0
        gscore = {n: pr.get(n, 0.0) / mx for n in candidates}

    weights = dict(WEIGHTS)
    if not cfg.use_graph:
        weights["graph"] = 0.0
    if not cfg.use_temporal:
        weights["temporal"] = 0.0
    if not cfg.use_changes:
        weights["change"] = 0.0
    if not cfg.use_severity:
        weights["severity"] = 0.0
    if not cfg.use_changes:
        weights["demand"] = 0.0
    demand = {n: 1.0 if is_demand_surge(n, symptoms.get(n), graph) else 0.0 for n in candidates}
    surge_nodes = [n for n, v in demand.items() if v] if cfg.use_changes else []
    tot = sum(weights.values()) or 1.0
    weights = {k: v / tot for k, v in weights.items()}

    hyps = []
    for n in candidates:
        comps = {"severity": sev[n], "temporal": temp[n], "graph": gscore[n], "change": chg[n][0], "demand": demand[n]}
        score = sum(weights[k] * comps[k] for k in comps)
        supporting, contradicting = [], []
        sym = symptoms.get(n)
        if sym:
            supporting += [_anom_ev(a) for a in sym.metrics.values()]
        if chg[n][1] is not None and chg[n][0] > 0.2 and cfg.use_changes:
            c = chg[n][1]
            supporting.append({"kind": "change", "node": n, "summary": f"{c.description} at {c.ts.isoformat()}",
                               "data": c.to_dict()})
        # explained-away check: an anomalous dependency that started no later than this node
        if surge_nodes and n not in surge_nodes and sym:
            score *= 0.7
            contradicting.append({"kind": "load", "node": surge_nodes[0],
                                  "summary": f"request rate at ingress {surge_nodes[0]} jumped; {n}'s saturation may be load, not a defect"})
        if cfg.use_graph and cfg.use_temporal and sym and not demand[n]:
            for d in graph.dependencies(n, depth=1):
                ds = symptoms.get(d)
                if ds and ds.onset <= sym.onset + timedelta(seconds=30) and d != n:
                    score *= 0.6
                    contradicting.append({"kind": "topology", "node": d,
                                          "summary": f"dependency {d} was already anomalous at {ds.onset.isoformat()}; "
                                                     f"{n}'s symptoms may be propagated from it"})
                    break
        if not sym:
            contradicting.append({"kind": "absence", "node": n, "summary": f"no anomaly detected on {n} itself"})
            score *= 0.7
        kind = graph.node(n).get("kind", "")
        fc = classify(n, kind, sym, changes_by_node.get(n, []), graph, symptoms)
        desc = (f"Evidence is consistent with {fc.replace('_', ' ')} originating at {n}"
                + (f" (first anomalous at {sym.onset.strftime('%H:%M:%S')} UTC)" if sym else ""))
        hyps.append(RankedHypothesis(n, fc, round(score, 4), {k: round(v, 4) for k, v in comps.items()}, desc,
                                     supporting, contradicting, TESTS.get(fc, [])))
    # ties broken by name: ``candidates`` is a set, whose order changes with the per-process string hash seed, so
    # sorting on score alone made equal-score rankings differ from run to run
    hyps.sort(key=lambda h: (-h.score, h.node))
    return hyps[:top_k]


def _anom_ev(a: AnomalyCandidate) -> dict:
    return {"kind": "anomaly", "node": a.node,
            "summary": f"{a.metric} {a.direction} to {a.value:.3g} (baseline {a.baseline:.3g}, score {a.score:.1f}, "
                       f"{a.method}) since {a.onset.strftime('%H:%M:%S')}",
            "data": {"metric": a.metric, "value": a.value, "baseline": a.baseline, "score": a.score,
                     "method": a.method, "onset": a.onset.isoformat()}}


def confidence_margin(hyps: list[RankedHypothesis]) -> float:
    if not hyps:
        return 0.0
    if len(hyps) == 1:
        return hyps[0].score
    return hyps[0].score - hyps[1].score
