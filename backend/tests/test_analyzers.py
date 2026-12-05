from datetime import UTC, datetime, timedelta

import numpy as np

from cloudragx.actions.policy import evaluate
from cloudragx.analyzers.base import AnomalyCandidate, PipelineConfig
from cloudragx.analyzers.blast import blast_radius
from cloudragx.analyzers.detect import robust_z_detector
from cloudragx.analyzers.forecast import trend_to_limit
from cloudragx.analyzers.rca import rank_root_causes, summarise_symptoms
from cloudragx.simulator.engine import Simulator
from cloudragx.telemetry.schema import ChangeEvent, MetricPoint
from cloudragx.telemetry.store import MemoryStore
from cloudragx.twin.graph import GraphView

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def graph():
    inv = Simulator().inventory()
    return GraphView(inv["nodes"], inv["edges"])


def test_robust_z_detects_step_not_noise():
    st = MemoryStore()
    rng = np.random.default_rng(0)
    pts = []
    for i in range(360):
        v = 50 + rng.normal(0, 2) + (200 if i >= 340 else 0)
        pts.append(MetricPoint(T0 + timedelta(seconds=10 * i), "svc", "p95_ms", v))
        pts.append(MetricPoint(T0 + timedelta(seconds=10 * i), "quiet", "p95_ms", 50 + rng.normal(0, 2)))
    st.write_metrics("e", pts)
    found = robust_z_detector(st, "e", ["svc", "quiet"], T0 + timedelta(seconds=3590))
    assert [a.node for a in found] == ["svc"]
    assert abs((found[0].onset - (T0 + timedelta(seconds=3400))).total_seconds()) <= 20


def test_impact_semantics():
    g = graph()
    deps = g.dependents("db")
    assert {"order", "payment", "auth", "worker", "gateway"} <= set(deps)
    assert "queue" in g.dependents("worker")  # slow consumer backs up the queue
    assert "order" in g.dependents("queue")  # backpressure hits the publisher


def anom(node, metric, onset_s, score=20.0):
    return AnomalyCandidate(node, metric, "robust_z", T0 + timedelta(seconds=onset_s), score, 1.0, 0.1)


def test_rca_prefers_earliest_downstream_with_change():
    sym = summarise_symptoms([anom("payment", "error_rate", 0, 40), anom("order", "error_rate", 10, 30),
                              anom("frontend", "error_rate", 20, 20), anom("gateway", "error_rate", 20, 15)])
    changes = [ChangeEvent(T0 - timedelta(seconds=10), "payment", "deploy", "deploy payment v2"),
               ChangeEvent(T0 - timedelta(seconds=30), "frontend", "deploy", "decoy deploy")]
    hyps = rank_root_causes(sym, changes, graph(), PipelineConfig())
    assert hyps[0].node == "payment"
    assert hyps[0].fault_class == "bad_deployment"
    assert any(e["kind"] == "change" for e in hyps[0].supporting)
    assert "consistent with" in hyps[0].description


def test_rca_ablation_without_graph_still_ranks():
    sym = summarise_symptoms([anom("db", "p95_ms", 0), anom("order", "p95_ms", 0, 25)])
    hyps = rank_root_causes(sym, [], graph(), PipelineConfig(use_graph=False))
    assert hyps and all(h.components["graph"] == 0.0 for h in hyps)


def test_blast_radius_marks_observed_vs_predicted():
    br = blast_radius(graph(), "db", {"order": T0})
    status = {a["node"]: a["status"] for a in br["affected"]}
    assert status["order"] == "observed" and status["gateway"] == "predicted"


def test_trend_forecast_eta():
    ts = np.arange(0, 300, 10.0)
    f = trend_to_limit(ts, 50 + ts * 0.1, 100.0, 900, "x", "memory")
    assert f is not None and 200 < f.eta_s < 220 and f.risk_score > 0.9  # 79 now, +0.1/s -> 210 s


def test_policy_levels():
    act = {"id": "rollback_deployment", "params": {"service": "payment"}}
    kw = dict(risk=0.2, criticality=0.5, executions_so_far=0, allow_real_actions=False)
    assert evaluate(act, env_mode="simulated", mutability="simulated", auto_remediate=True, **kw)["decision"] == "allow"
    assert evaluate(act, env_mode="simulated", mutability="simulated", auto_remediate=False, **kw)["decision"] == "require_approval"
    assert evaluate(act, env_mode="observed", mutability="read_only", auto_remediate=True, **kw)["decision"] == "deny"
    assert evaluate(act, env_mode="observed", mutability="mutable", auto_remediate=True, **kw)["decision"] == "deny"
    shed = {"id": "shed_load", "params": {"fraction": 0.2}}
    assert evaluate(shed, env_mode="simulated", mutability="simulated", auto_remediate=True, **{**kw, "risk": 0.55})["level"] == 4


def test_robust_z_catches_flapping_but_not_drift():
    """Bursts of 2 points with clean gaps never give 3 consecutive exceedances; the M-of-N rule still fires.
    A slow drift that hovers around the threshold without returning to baseline must not."""
    st = MemoryStore()
    rng = np.random.default_rng(1)
    pts = []
    for i in range(360):
        t = T0 + timedelta(seconds=10 * i)
        burst = i >= 330 and (i // 2) % 2 == 0  # on 2, off 2
        pts.append(MetricPoint(t, "flappy", "error_rate", 0.004 + rng.normal(0, 0.0004) + (0.2 if burst else 0)))
        drift = 50 + rng.normal(0, 2) + (max(0, i - 300) * 0.4 if i >= 300 else 0)
        pts.append(MetricPoint(t, "drifty", "p95_ms", drift))
    st.write_metrics("e", pts)
    found = robust_z_detector(st, "e", ["flappy", "drifty"], T0 + timedelta(seconds=3590))
    flappy = [a for a in found if a.node == "flappy"]
    assert flappy and flappy[0].details.get("intermittent")
    assert not any(a.node == "drifty" and a.details.get("intermittent") for a in found)
