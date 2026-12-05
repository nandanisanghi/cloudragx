"""Counterfactual recovery Lab.

Uses a *fitted, simplified* model - not the simulator's code - so recovery planning is evaluated
honestly against a system whose real mechanics it does not know:

* per-service baseline vs current state is estimated from telemetry (medians);
* utilisation responds to capacity changes as rho' = rho * replicas / replicas';
* latency follows a generic M/M/1-style curve 1/(1-rho) anchored at the observed baseline;
* a rollback restores the pre-change baseline with probability p_fix that depends on how well the
  change lines up with the symptom onset and on the hypothesis score;
* upstream (user-facing) excess is assumed to scale with the root's excess.

Each option is Monte-Carlo sampled over parameter uncertainty; results are labelled ``predicted``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np

from cloudragx.actions.catalog import ACTIONS, STATEFUL_KINDS
from cloudragx.analyzers.rca import change_score
from cloudragx.telemetry.schema import ChangeEvent
from cloudragx.twin.graph import GraphView

VERIFY_HORIZON_S = 300.0  # the engine verifies an action this long after it runs (EngineOptions.verify_s)

STATE_METRICS = ("rps", "p95_ms", "error_rate", "saturation", "cpu", "memory", "queue_depth", "replicas", "disk",
                 "hit_rate", "packet_loss")


@dataclass
class ServiceFit:
    node: str
    baseline: dict
    current: dict
    memory_slope_per_min: float = 0.0
    queue_slope_per_s: float = 0.0
    disk_slope_per_min: float = 0.0
    queue_inflow: float | None = None  # publish rate into the consumed queue(s), when measured


@dataclass
class OptionResult:
    action: dict
    expected_improvement: float
    interval: tuple[float, float]
    time_to_recover_s: float | None
    durable: bool
    risk: float
    cost_delta_per_hour: float
    reversible: bool
    utility: float
    ops: list[dict]
    rationale: list[str] = field(default_factory=list)
    curve: list[dict] = field(default_factory=list)


def _med(store, env_id, node, metric, a, b):
    _, v = store.series(env_id, node, metric, a, b)
    return float(np.median(v)) if len(v) else None


def _slope(store, env_id, node, metric, a, b):
    ts, v = store.series(env_id, node, metric, a, b)
    if len(v) < 5:
        return 0.0
    return float(np.polyfit(ts - ts[0], v, 1)[0])


def fit_service(store, env_id: str, node: str, onset: datetime, now: datetime) -> ServiceFit:
    base, cur = {}, {}
    for m in STATE_METRICS:
        b = _med(store, env_id, node, m, onset - timedelta(minutes=30), onset - timedelta(minutes=1))
        # backlogs move fast: a 2-minute median of a growing queue lags far behind its real depth
        recent = timedelta(seconds=30) if m == "queue_depth" else timedelta(minutes=2)
        c = _med(store, env_id, node, m, now - recent, now)
        if b is not None:
            base[m] = b
        if c is not None:
            cur[m] = c
    return ServiceFit(node, base, cur,
                      _slope(store, env_id, node, "memory", now - timedelta(minutes=6), now) * 60,
                      _slope(store, env_id, node, "queue_depth", now - timedelta(minutes=3), now),
                      _slope(store, env_id, node, "disk", now - timedelta(minutes=5), now) * 60)


def _curve(rho: float) -> float:
    rho = max(rho, 0.0)
    return 1 / (1 - rho) if rho < 0.9 else 10 + 60 * (rho - 0.9)


def deficit(fit: ServiceFit, st: dict) -> float:
    """Normalised distance from baseline health (0 = baseline)."""
    b = fit.baseline
    d = 0.0
    if "error_rate" in st:
        d += max(0.0, st["error_rate"] - b.get("error_rate", 0)) / 0.02
    if "p95_ms" in st and b.get("p95_ms"):
        d += max(0.0, st["p95_ms"] / b["p95_ms"] - 1.0)
    if "saturation" in st:
        d += max(0.0, st["saturation"] - max(b.get("saturation", 0.6), 0.85)) * 3
    if "queue_depth" in st:
        d += max(0.0, st["queue_depth"] - b.get("queue_depth", 0)) / 5000
    if "memory" in st:
        d += max(0.0, st["memory"] - 85) / 10
    if "disk" in st:
        d += max(0.0, st["disk"] - max(b.get("disk", 60), 70)) / 5
    if "hit_rate" in st:
        d += max(0.0, b.get("hit_rate", 0.9) - st["hit_rate"]) / 0.1
    if "packet_loss" in st:
        d += max(0.0, st["packet_loss"] - b.get("packet_loss", 0)) / 0.02
    return d


def candidate_actions(root: str, fault_class: str, graph: GraphView, changes: list[ChangeEvent], fits: dict,
                      tier: list[str] | None = None) -> list[dict]:
    nd = graph.node(root)
    kind = nd.get("kind")
    replicas = int(nd.get("attrs", {}).get("replicas", 1) or 1)
    cands: list[dict] = []
    if kind == "k8s_node":
        return [{"id": "drain_node", "params": {"node": root}}, {"id": "shed_load", "params": {"fraction": 0.2}}]
    if kind == "external_api":
        return [{"id": "failover_dependency", "params": {"service": root}}, {"id": "shed_load", "params": {"fraction": 0.2}}]
    if tier:
        cands += [{"id": "scale_tier", "params": {"services": sorted(tier), "factor": f}} for f in (2, 3)]
    if "disk_gb" in nd.get("attrs", {}).get("config", {}):
        cands.append({"id": "expand_volume", "params": {"service": root}})
    targets = [root]
    if kind == "message_queue":  # a backlog is fixed at the consumer
        targets = [a for a in graph.neighbours(root)["upstream"] if graph.node(a).get("kind") == "worker"] or [root]
    for t in targets:
        tn = graph.node(t)
        reps = int(tn.get("attrs", {}).get("replicas", replicas) or 1)
        kinds = {c.kind for c in changes if c.service == t}
        if "deploy" in kinds:
            cands.append({"id": "rollback_deployment", "params": {"service": t}})
        if "config" in kinds:
            cands.append({"id": "rollback_config", "params": {"service": t}})
        if tn.get("kind") not in STATEFUL_KINDS:
            cands.append({"id": "scale_service", "params": {"service": t, "replicas": reps * 2}})
            cands.append({"id": "scale_service", "params": {"service": t, "replicas": reps * 3}})
            cands.append({"id": "restart_service", "params": {"service": t}})
    cands.append({"id": "shed_load", "params": {"fraction": 0.2}})
    return cands


def simulate_option(action: dict, fit: ServiceFit, fault_class: str, hyp_score: float, changes: list[ChangeEvent],
                    onset: datetime, graph: GraphView, rng: np.random.Generator, n: int = 200,
                    tier: list[str] | None = None) -> OptionResult:
    aid, p = action["id"], action["params"]
    spec = ACTIONS[aid]
    cur, base = fit.current, fit.baseline
    d0 = max(deficit(fit, cur), 1e-6)
    svc = p.get("service") or fit.node
    node = graph.node(svc)
    reps = int(node.get("attrs", {}).get("replicas", 1) or 1)
    cost_rep = float(node.get("attrs", {}).get("cost_per_replica_hr", 0.1))
    rationale: list[str] = []
    samples = []
    ttr: float | None = None
    durable = True
    cost = 0.0
    ops: list[dict] = []
    risk = spec["risk"]

    if aid in ("rollback_deployment", "rollback_config"):
        ck = "deploy" if aid == "rollback_deployment" else "config"
        rel = [c for c in changes if c.service == svc and c.kind == ck]
        cs = max((change_score(c, onset) for c in rel), default=0.0)
        p_fix = min(0.95, 0.25 + 0.5 * cs + 0.3 * hyp_score)
        rationale.append(f"{ck} change on {svc} aligns with onset (score {cs:.2f}); p_fix~{p_fix:.2f}")
        for _ in range(n):
            fixed = rng.random() < p_fix
            samples.append(1.0 if fixed else rng.uniform(0.0, 0.1))
        if fit.current.get("queue_depth", 0) < 1000:
            ttr = 120.0
        else:  # undoing the change restores the consumers' pre-fault throughput, then the backlog drains
            drain = _drain_time(fit, _restored_capacity(fit))
            ttr = 120.0 + drain if drain is not None else None
        ops = [{"op": "set_attr", "node": svc, "key": "rolled_back", "value": ck}]
    elif aid == "scale_service":
        new = int(p["replicas"])
        k = new / max(reps, 1)
        cost = (new - reps) * cost_rep
        saturation_driven = fault_class in ("cpu_saturation", "queue_backlog", "latency_regression") or cur.get("saturation", 0) > 0.95
        for _ in range(n):
            if not saturation_driven:
                samples.append(rng.uniform(0.0, 0.08))
                continue
            rho = cur.get("saturation", 1.0) * rng.uniform(0.85, 1.15) / k
            st = dict(cur)
            st["saturation"] = rho
            if base.get("p95_ms"):
                st["p95_ms"] = base["p95_ms"] * _curve(rho) / _curve(min(base.get("saturation", 0.6), 0.89))
            st["error_rate"] = base.get("error_rate", 0) + max(0.0, rho - 1.0) * 0.5
            imp = None
            if fault_class == "queue_backlog":  # judged on the backlog still there when verification runs
                left = _depth_after(fit, k * rng.uniform(0.85, 1.15), VERIFY_HORIZON_S)
                st["queue_depth"] = left
                if left > _queue_limit(fit):  # verification would fail and undo the scale-up
                    imp = 0.5 * max(0.0, 1 - deficit(fit, st) / d0)
            samples.append(imp if imp is not None else max(0.0, 1 - deficit(fit, st) / d0))
        tier = tier or []
        if saturation_driven and len(tier) > 1 and svc in tier:
            share = 1.0 / len(tier)
            samples = [x * share for x in samples]
            rationale.append(f"covers 1 of {len(tier)} saturated services; the rest stay saturated")
        if saturation_driven:
            rationale.append(f"capacity x{k:.1f}: utilisation {cur.get('saturation', 0):.2f} -> {cur.get('saturation', 0) / k:.2f}")
            if fault_class == "queue_backlog":
                drain = _drain_time(fit, k)
                ttr = 90.0 + drain if drain is not None else None
                left = _depth_after(fit, k, VERIFY_HORIZON_S)
                rationale.append(f"backlog {cur.get('queue_depth', 0):.0f} -> ~{left:.0f} after {VERIFY_HORIZON_S:.0f}s"
                                 + (f", drained in ~{drain:.0f}s" if drain is not None else ", never drains"))
            else:
                ttr = 90.0
        else:
            rationale.append(f"{fault_class} is not capacity-driven; scaling unlikely to help")
            risk += 0.05
        if fault_class == "connection_exhaustion":
            risk += 0.2
            rationale.append("more replicas open more DB connections")
        ops = [{"op": "set_attr", "node": svc, "key": "replicas", "value": new}]
    elif aid in ("drain_node", "failover_dependency"):
        target_class = "node_network_degradation" if aid == "drain_node" else "dependency_outage"
        p_fix = 0.9 if fault_class == target_class else 0.08
        samples = [1.0 if rng.random() < p_fix else float(rng.uniform(0.0, 0.1)) for _ in range(n)]
        rationale.append(f"addresses {target_class.replace('_', ' ')}" if fault_class == target_class
                         else f"does not address {fault_class.replace('_', ' ')}")
        ttr = 120.0 if aid == "drain_node" else 30.0
        ops = [{"op": "set_attr", "node": p.get("node") or svc, "key": "drained" if aid == "drain_node" else "endpoint",
                "value": True if aid == "drain_node" else "secondary"}]
    elif aid == "scale_tier":
        k = float(p.get("factor", 2))
        names = list(p.get("services", []))
        cost = sum(int(graph.node(x).get("attrs", {}).get("replicas", 1) or 1) * (k - 1)
                   * float(graph.node(x).get("attrs", {}).get("cost_per_replica_hr", 0.1)) for x in names)
        reps = max(reps, 1)
        cost_rep = max(cost / max(k - 1, 1e-6) / reps, 1e-6)  # so relative cost reflects the whole tier
        if fault_class in ("traffic_surge", "cpu_saturation", "latency_regression") or cur.get("saturation", 0) > 0.95:
            for _ in range(n):
                rho = cur.get("saturation", 1.0) * rng.uniform(0.85, 1.15) / k
                st = dict(cur)
                st["saturation"] = rho
                if base.get("p95_ms"):
                    st["p95_ms"] = base["p95_ms"] * _curve(rho) / _curve(min(base.get("saturation", 0.6), 0.89))
                st["error_rate"] = base.get("error_rate", 0) + max(0.0, rho - 1.0) * 0.5
                samples.append(max(0.0, 1 - deficit(fit, st) / d0))
            rationale.append(f"x{k:g} capacity on {len(names)} saturated services ({', '.join(names)})")
            ttr = 120.0
        else:
            samples = list(rng.uniform(0.0, 0.08, n))
            rationale.append(f"{fault_class} is not capacity-driven; scaling the tier is unlikely to help")
        ops = [{"op": "set_attr", "node": x, "key": "replicas_factor", "value": k} for x in names]
    elif aid == "expand_volume":
        if fault_class == "disk_exhaustion":
            samples = list(rng.uniform(0.8, 1.0, n))
            growing = fit.disk_slope_per_min > 0.2
            durable = not growing
            rationale.append(f"doubles free space; disk still growing {fit.disk_slope_per_min:.1f}%/min, so it buys time"
                             if growing else "doubles free space")
            ttr = 60.0
        else:
            samples = list(rng.uniform(0.0, 0.05, n))
            rationale.append("disk is not the constraint")
        ops = [{"op": "set_attr", "node": svc, "key": "disk_factor", "value": 2}]
    elif aid == "restart_service":
        if fault_class == "memory_leak":
            slope = max(fit.memory_slope_per_min, 0.1)
            recur_min = max((90 - base.get("memory", 50)) / slope, 1.0)
            durable = False
            frac = min(1.0, recur_min / 30.0)
            samples = list(rng.uniform(0.7, 1.0, n) * frac)
            rationale.append(f"clears leaked memory; recurs in ~{recur_min:.0f} min at {slope:.2f}%/min (not durable)")
            ttr = 60.0
        else:
            samples = list(rng.uniform(0.0, 0.15, n))
            rationale.append("restart does not address the suspected cause")
        ops = [{"op": "set_attr", "node": svc, "key": "restarted", "value": True}]
    elif aid == "shed_load":
        f = float(p.get("fraction", 0.2))
        samples = list(rng.uniform(0.1, 0.35, n))
        rationale.append(f"sheds {f:.0%} of users (counts against availability SLO)")
        ops = [{"op": "set_attr", "node": "gateway", "key": "shed_fraction", "value": f}]
        ttr = 30.0
    arr = np.clip(np.array(samples), 0, 1)
    mean = float(arr.mean())
    lo, hi = float(np.quantile(arr, 0.05)), float(np.quantile(arr, 0.95))
    base_cost = max(reps * cost_rep, 1e-6)  # cost relative to the target's current spend
    rel_cost = max(cost, 0) / base_cost  # +100% spend on the service -> 1.0
    utility = mean - 0.5 * risk - 0.15 * rel_cost - (0.3 if not durable else 0.0) - 0.05 * (1 - (hi - lo < 0.5))
    curve = _curve_points(d0, mean, ttr)
    return OptionResult(action, round(mean, 4), (round(lo, 4), round(hi, 4)), ttr, durable, round(min(risk, 1.0), 3),
                        round(cost, 3), spec["reversible"], round(utility, 4), ops, rationale, curve)


def _drain_time(fit: ServiceFit, k: float) -> float | None:
    depth = fit.current.get("queue_depth", 0.0)
    outflow = fit.current.get("rps", 0.0)
    inflow = _inflow(fit)
    new_out = outflow * k
    if new_out <= inflow:
        return None
    return depth / (new_out - inflow)


def _inflow(fit: ServiceFit) -> float:
    """Arrival rate: consumption + net growth, or the measured publish rate when that is higher."""
    est = fit.current.get("rps", 0.0) + max(fit.queue_slope_per_s, 0.0)
    return max(est, fit.queue_inflow or 0.0)


def _queue_limit(fit: ServiceFit) -> float:
    """Depth the verifier accepts (slo.health_check: max(2x baseline, baseline + 500))."""
    b = fit.baseline.get("queue_depth", 0.0)
    return max(2 * b, b + 500.0)


def _depth_after(fit: ServiceFit, k: float, horizon_s: float) -> float:
    """Backlog left after ``horizon_s`` with consumer capacity x k."""
    depth = fit.current.get("queue_depth", 0.0)
    return max(0.0, depth + (_inflow(fit) - fit.current.get("rps", 0.0) * k) * horizon_s)


def _restored_capacity(fit: ServiceFit) -> float:
    """Throughput multiplier when a fault that slowed the consumers is undone (saturated now, baseline before)."""
    cur, base = fit.current.get("saturation", 1.0), fit.baseline.get("saturation", 0.6)
    return max(1.2, cur / max(base, 0.3))


def _curve_points(d0: float, improvement: float, ttr: float | None) -> list[dict]:
    t_end = ttr or 600.0
    pts = []
    for i in range(11):
        t = i * 60.0
        frac = min(t / t_end, 1.0) if t_end else 1.0
        pts.append({"t_s": t, "deficit": round(d0 * (1 - improvement * frac), 4)})
    return pts


def run_lab(store, env_id: str, graph: GraphView, root: str, fault_class: str, hyp_score: float,
            changes: list[ChangeEvent], onset: datetime, now: datetime, seed: int = 0) -> dict:
    rng = np.random.default_rng(seed)
    # changes made by CloudRAG X itself are not candidate causes; a later rollback means the change is already undone
    reverted = {(c.service, "deploy" if "version" in c.before else "config") for c in changes if c.kind == "rollback"}
    changes = [c for c in changes if c.actor != "cloudragx" and (c.service, c.kind) not in reverted]
    targets = {root}
    if graph.node(root).get("kind") == "message_queue":
        targets |= {a for a in graph.neighbours(root)["upstream"] if graph.node(a).get("kind") == "worker"}
    fits = {t: fit_service(store, env_id, t, onset, now) for t in targets}
    if fault_class == "queue_backlog":
        # a backlog is measured on the queue, but fixed at its consumers: give each consumer the depth and growth
        # of the queues it reads, otherwise the model sees no backlog and any scale-up looks like an instant fix
        for t in [t for t in targets if graph.node(t).get("kind") == "worker"]:
            queues = [q for q in graph.neighbours(t)["downstream"] if graph.node(q).get("kind") == "message_queue"]
            qfits = [fit_service(store, env_id, q, onset, now) for q in queues]
            if qfits and "queue_depth" not in fits[t].current:
                f = fits[t]
                f.current["queue_depth"] = sum(q.current.get("queue_depth", 0.0) for q in qfits)
                f.baseline["queue_depth"] = sum(q.baseline.get("queue_depth", 0.0) for q in qfits)
                f.queue_slope_per_s = sum(q.queue_slope_per_s for q in qfits)
                pub = [q.current["rps"] for q in qfits if "rps" in q.current]
                f.queue_inflow = sum(pub) if pub else None
    tier = []
    if fault_class in ("traffic_surge", "cpu_saturation"):
        # only services this root can explain: a saturated service that belongs to another fault is not ours to scale
        scope = graph.explained_by(root, fault_class)
        for n in graph.service_nodes():
            if graph.node(n).get("kind") in STATEFUL_KINDS or n not in scope:
                continue
            sat = _med(store, env_id, n, "saturation", now - timedelta(minutes=2), now)
            if sat is not None and sat > 0.85:
                tier.append(n)
        if len(tier) < 2:
            tier = []  # a single service is covered by scale_service
    results = []
    for a in candidate_actions(root, fault_class, graph, changes, fits, tier):
        svc = a["params"].get("service", root)
        fit = fits.get(svc) or fits[root]
        results.append(simulate_option(a, fit, fault_class, hyp_score, changes, onset, graph, rng, tier=tier))
    results.sort(key=lambda r: -r.utility)
    root_fit = fits[root]
    return {
        "options": results,
        "model_fit": {t: {"baseline": f.baseline, "current": f.current, "memory_slope_per_min": f.memory_slope_per_min,
                          "queue_slope_per_s": f.queue_slope_per_s} for t, f in fits.items()},
        "current_deficit": round(deficit(root_fit, root_fit.current), 4),
        "assumptions": [
            "simplified queueing model fitted from the last 30 min of telemetry; not the system's real dynamics",
            "rollback restores pre-change baseline with probability p_fix (change/onset alignment + hypothesis score)",
            "user-facing impact assumed proportional to root-service deficit",
            "costs from declared per-replica price; Monte Carlo over +/-15% utilisation uncertainty",
        ],
    }
