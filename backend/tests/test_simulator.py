import numpy as np
import pytest

from cloudragx.simulator.scenarios import SCENARIOS, build_simulator


def run(sim, n):
    out = None
    for _ in range(n):
        out = sim.step()
    return {(p.service, p.metric): p.value for p in out.metrics}


def test_deterministic_for_seed():
    a, b = build_simulator("bad-deployment", seed=5), build_simulator("bad-deployment", seed=5)
    assert run(a, 50) == run(b, 50)


def test_control_run_stays_healthy():
    m = run(build_simulator("control", seed=3), 200)
    assert m[("gateway", "error_rate")] < 0.01
    assert m[("gateway", "p95_ms")] < 200


@pytest.mark.parametrize("sid", [k for k, v in SCENARIOS.items() if v.fault and v.suite == "core"])
def test_fault_degrades_and_valid_action_recovers(sid):
    sc = SCENARIOS[sid]
    sim = build_simulator(sid, seed=11)
    before = run(sim, sc.onset_tick - 5)
    during = run(sim, 40)
    tgt = sc.target
    degraded = any(during.get((tgt, m), 0) > before.get((tgt, m), 0) * 1.5 + 0.01
                   for m in ("p95_ms", "error_rate", "memory", "saturation", "cpu", "packet_loss", "rps"))
    degraded |= during.get((tgt, "hit_rate"), 1) < before.get((tgt, "hit_rate"), 1) - 0.2
    degraded |= during.get((tgt, "disk"), 0) > before.get((tgt, "disk"), 0) + 10
    assert degraded or during[("queue", "queue_depth")] > 1000
    action, svc = sc.valid_actions[0]
    if action == "drain_node":
        params = {"node": svc}
    elif action == "scale_tier":
        params = {"services": ["gateway", "frontend", "auth", "order"], "factor": 2}
    else:
        params = {"service": svc}
    res = sim.apply_action(action, params)
    assert res["ok"], res
    after = run(sim, 40)
    assert after[("gateway", "error_rate")] < 0.01
    assert after[("gateway", "p95_ms")] < 160


def test_wrong_action_does_not_fix_bad_deploy():
    sim = build_simulator("bad-deployment", seed=2)
    run(sim, 100)
    sim.apply_action("scale_service", {"service": "payment", "replicas": 6})
    m = run(sim, 30)
    assert m[("payment", "error_rate")] > 0.15


def test_actuator_rejects_unknown_and_out_of_range():
    sim = build_simulator("control")
    assert not sim.apply_action("scale_service", {"service": "nope", "replicas": 2})["ok"]
    assert not sim.apply_action("scale_service", {"service": "order", "replicas": 99})["ok"]
    assert not sim.apply_action("rm_rf", {})["ok"]


def test_telemetry_shapes():
    sim = build_simulator("queue-backlog", seed=1)
    out = sim.step()
    assert out.spans and out.metrics
    assert {"gateway", "db", "queue", "worker"} <= {p.service for p in out.metrics}
    assert np.isfinite([p.value for p in out.metrics]).all()


def test_drain_moves_pods_and_twin_inventory_follows():
    sim = build_simulator("node-network-degradation", seed=4)
    run(sim, 100)
    before = {e["src"]: e["dst"] for e in sim.inventory()["edges"] if e["kind"] == "runs_on"}
    assert sim.apply_action("drain_node", {"node": "node-b"})["ok"]
    after = {e["src"]: e["dst"] for e in sim.inventory()["edges"] if e["kind"] == "runs_on"}
    assert "node-b" in before.values() and "node-b" not in after.values()
    assert not sim.apply_action("drain_node", {"node": "node-b"})["ok"]  # idempotent guard


def test_failover_only_for_external():
    sim = build_simulator("control")
    assert not sim.apply_action("failover_dependency", {"service": "order"})["ok"]
    assert sim.apply_action("failover_dependency", {"service": "payment-gw"})["ok"]


def test_hard_suite_knobs():
    """Noise widens fluctuations; hiccups are rare and short; two-fault scenarios inject both faults."""
    import numpy as np

    def p95_spread(sid):
        sim = build_simulator(sid, seed=5)
        vals = []
        for _ in range(80):
            out = sim.step()
            vals += [p.value for p in out.metrics if p.service == "order" and p.metric == "p95_ms"]
        return float(np.std(vals))

    assert p95_spread("hard-noisy-control") > p95_spread("control") * 1.5
    sim = build_simulator("hard-double-staggered", seed=5)
    assert sorted(f.service for f in sim.faults) == ["cache", "payment"]
