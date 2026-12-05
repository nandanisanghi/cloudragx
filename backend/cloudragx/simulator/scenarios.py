"""Reproducible fault scenarios with sealed ground truth."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from cloudragx.simulator.engine import Simulator
from cloudragx.simulator.faults import FAULTS


@dataclass(frozen=True)
class ExtraFault:
    """A second, independent fault in the same run (hard suite)."""

    fault: str
    target: str
    onset_tick: int
    valid_actions: tuple[tuple[str, str], ...]
    expected_affected: tuple[str, ...] = ()
    fault_params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    description: str
    fault: str | None  # key in FAULTS, None for control runs
    target: str | None
    fault_params: dict = field(default_factory=dict)
    onset_tick: int = 90
    duration_ticks: int = 300
    expected_affected: tuple[str, ...] = ()
    expected_path: tuple[str, ...] = ()
    valid_actions: tuple[tuple[str, str], ...] = ()  # (action_id, service)
    expected_findings: str = ""
    suite: str = "core"  # "core" (the ten demo scenarios) or "hard" (benchmark stressors)
    extra_faults: tuple[ExtraFault, ...] = ()
    noise: float = 1.0
    hiccup_rate: float = 0.0
    n_decoys: int = 3
    clouds: tuple[tuple[str, str], ...] = ()  # (host, cloud): multi-cloud placement of the three clusters


# multi-cloud shop: edge tier on AWS (EKS), business services on Google Cloud (GKE), data tier on Azure (AKS)
MULTICLOUD = (("node-a", "aws"), ("node-b", "gcp"), ("node-c", "azure"))

SCENARIOS: dict[str, Scenario] = {
    s.id: s
    for s in [
        Scenario(
            "memory-leak", "Memory leak -> OOM restart loop",
            "Release order v2.4.1 leaks memory; pods are OOMKilled repeatedly and latency/errors spike during restarts.",
            "memory_leak", "order", {}, 90, 330,
            ("order", "frontend", "gateway"), ("order", "frontend", "gateway"),
            (("rollback_deployment", "order"),),
            "order memory climbs linearly after deploy v2.4.1, restarts counter increments, OOMKilled logs.",
        ),
        Scenario(
            "db-connection-exhaustion", "DB connection exhaustion -> API latency",
            "A Terraform change lowers db max_connections from 300 to 90; the pool saturates and every DB caller slows down.",
            "connection_exhaustion", "db", {}, 90, 300,
            ("db", "order", "payment", "auth", "worker", "frontend", "gateway"), ("db", "order", "frontend", "gateway"),
            (("rollback_config", "db"),),
            "db_connections pinned at the new limit right after the config change; pool timeout errors in callers.",
        ),
        Scenario(
            "bad-deployment", "Bad deployment -> elevated error rate",
            "payment v3.2.0 throws NullPointerException on ~30% of charges; errors propagate to order, frontend and gateway.",
            "bad_deployment", "payment", {}, 90, 300,
            ("payment", "order", "frontend", "gateway"), ("payment", "order", "frontend", "gateway"),
            (("rollback_deployment", "payment"),),
            "payment error_rate steps up at the deploy; new exception template in payment logs.",
        ),
        Scenario(
            "queue-backlog", "Queue backlog -> downstream degradation",
            "A config push drops worker batch_size to 4; consumers fall behind, the queue grows and backpressure slows order.",
            "queue_backlog", "worker", {}, 90, 300,
            ("worker", "queue", "order", "frontend", "gateway"), ("worker", "queue", "order", "frontend", "gateway"),
            (("rollback_config", "worker"), ("scale_service", "worker")),
            "worker saturation pegged at 1.0, queue_depth grows linearly, order latency rises once backpressure kicks in.",
        ),
        Scenario(
            "cpu-saturation", "CPU saturation -> cascading latency",
            "A security config push raises auth bcrypt_cost to 14; auth CPU saturates and latency cascades to frontend and gateway.",
            "cpu_saturation", "auth", {}, 90, 300,
            ("auth", "frontend", "gateway"), ("auth", "frontend", "gateway"),
            (("rollback_config", "auth"), ("scale_service", "auth")),
            "auth cpu ~90%+ and saturation > 1 right after config change; frontend/gateway latency follows.",
        ),
        Scenario(
            "cache-degradation", "Cache degradation -> database overload",
            "A platform config push shrinks the Redis memory budget; the hit ratio collapses, misses hit Postgres and every DB caller slows down.",
            "cache_degradation", "cache", {}, 90, 300,
            ("cache", "db", "order", "auth", "payment", "worker", "frontend", "gateway"), ("cache", "db", "order", "frontend", "gateway"),
            (("rollback_config", "cache"),),
            "cache hit_rate drops right after the maxmemory change; db load and connections rise after it; the DB is a symptom, not the cause.",
        ),
        Scenario(
            "node-network-degradation", "Kubernetes node network degradation",
            "The NIC on node-b starts dropping packets; every pod scheduled there (order, payment, worker) sees resets and timeouts.",
            "node_network_degradation", "node-b", {}, 90, 300,
            ("node-b", "order", "payment", "worker", "frontend", "gateway"), ("node-b", "order", "frontend", "gateway"),
            (("drain_node", "node-b"),),
            "node-b packet_loss rises; only services running on node-b degrade at the same moment; no deploy or config change explains it.",
        ),
        Scenario(
            "dependency-outage", "External payment provider outage",
            "The primary card processor (payment-gw) returns 503s and times out; payment, order and checkout degrade. Our own code did not change.",
            "dependency_outage", "payment-gw", {}, 90, 300,
            ("payment-gw", "payment", "order", "frontend", "gateway"), ("payment-gw", "payment", "order", "frontend", "gateway"),
            (("failover_dependency", "payment-gw"),),
            "payment-gw error rate and latency jump first; payment errors follow; failing over to the secondary endpoint recovers.",
        ),
        Scenario(
            "traffic-surge", "Traffic surge -> saturation",
            "A campaign sends ~1.6x normal traffic; the gateway, frontend and auth tiers saturate. Nothing is broken, there is just not enough capacity.",
            "traffic_surge", "gateway", {}, 90, 300,
            ("gateway", "frontend", "auth", "order"), ("gateway", "frontend", "auth"),
            (("scale_tier", "*"),),
            "ingress request rate jumps first; saturation follows on every tier at once; scaling the saturated tier is the fix, not a rollback.",
        ),
        Scenario(
            "disk-exhaustion", "Database disk filling up (predictable)",
            "A new replication slot for an analytics replica is never consumed; WAL piles up and the database volume fills at ~4.5%/min until writes fail.",
            "disk_exhaustion", "db", {}, 90, 300,
            ("db",), ("db",),
            (("rollback_config", "db"),),
            "db disk usage climbs linearly after the replication-slot change; forecasting sees exhaustion before users do.",
        ),
        Scenario(
            "control", "Control run (no fault)",
            "Normal diurnal traffic with benign deploys and config changes. Used to measure false positives.",
            None, None, {}, 90, 300,
        ),
        # ---------------------------------------------------------------- hard suite (benchmark stressors)
        Scenario(
            "hard-slow-leak", "Slow memory leak (gradual onset)",
            "Release order v2.4.2 leaks memory ~5x slower than the classic leak; nothing looks wrong for many minutes.",
            "memory_leak", "order", {"rate": 0.35, "version": "v2.4.2"}, 90, 420,
            ("order", "frontend", "gateway"), ("order", "frontend", "gateway"),
            (("rollback_deployment", "order"),),
            "order memory creeps up after the deploy; restarts only much later. Forecasting can warn early.",
            suite="hard",
        ),
        Scenario(
            "hard-flapping-deploy", "Flapping errors after a deploy",
            "payment v4.1.0 has a race condition: error bursts come and go every 20-50 seconds instead of staying up.",
            "flapping_deploy", "payment", {}, 90, 300,
            ("payment", "order", "frontend", "gateway"), ("payment", "order", "frontend", "gateway"),
            (("rollback_deployment", "payment"),),
            "payment error_rate alternates between normal and ~20%; the deploy is the common factor.",
            suite="hard",
        ),
        Scenario(
            "hard-low-error-canary", "Low-severity bad release",
            "order v2.5.0 fails ~6% of requests - well under any static alert threshold.",
            "bad_deployment", "order", {"error": 0.06, "version": "v2.5.0"}, 90, 300,
            ("order", "frontend", "gateway"), ("order", "frontend", "gateway"),
            (("rollback_deployment", "order"),),
            "small but persistent error-rate step on order at the deploy.",
            suite="hard",
        ),
        Scenario(
            "hard-noisy-cache", "Cache degradation in noisy telemetry",
            "Same cache fault as the core scenario, but with 2.5x normal noise, benign latency hiccups and six unrelated changes.",
            "cache_degradation", "cache", {}, 90, 300,
            ("cache", "db", "order", "auth", "payment", "worker", "frontend", "gateway"), ("cache", "db", "order", "frontend", "gateway"),
            (("rollback_config", "cache"),),
            "hit ratio drop is still the first real change, but noise and decoys compete for attention.",
            suite="hard", noise=2.5, hiccup_rate=0.08, n_decoys=6,
        ),
        Scenario(
            "hard-double-concurrent", "Two unrelated faults at once",
            "At the same minute, an auth config push saturates its CPU and a worker config push slows queue consumers.",
            "cpu_saturation", "auth", {}, 90, 300,
            ("auth", "frontend", "gateway"), ("auth", "frontend", "gateway"),
            (("rollback_config", "auth"), ("scale_service", "auth")),
            "two independent roots; each needs its own fix. Treating it as one incident leaves one fault in place.",
            suite="hard",
            extra_faults=(ExtraFault("queue_backlog", "worker", 90, (("rollback_config", "worker"), ("scale_service", "worker")),
                                     ("worker", "queue", "order")),),
        ),
        Scenario(
            "hard-double-staggered", "Second fault during an incident",
            "payment v3.2.0 starts failing; 2.5 minutes later, while that is being handled, a cache config push collapses the hit ratio.",
            "bad_deployment", "payment", {}, 90, 300,
            ("payment", "order", "frontend", "gateway"), ("payment", "order", "frontend", "gateway"),
            (("rollback_deployment", "payment"),),
            "fixing the first fault does not end the incident; the second root must be found too.",
            suite="hard",
            extra_faults=(ExtraFault("cache_degradation", "cache", 105, (("rollback_config", "cache"),),
                                     ("cache", "db", "order", "auth", "worker")),),
        ),
        Scenario(
            "hard-noisy-control", "Noisy control run (no fault)",
            "No fault: 2.5x noise, benign latency hiccups and six unrelated deploys/config changes. Measures false alarms.",
            None, None, {}, 90, 300, suite="hard", noise=2.5, hiccup_rate=0.08, n_decoys=6,
        ),
        # ---------------------------------------------------------------- multi-cloud (AWS + GCP + Azure)
        Scenario(
            "multicloud-slow-leak", "Multi-cloud: slow memory leak on Google Cloud (early warning)",
            "Gateway and frontend run on AWS, order/payment/worker on Google Cloud, the data tier on Azure. Release "
            "order v2.4.2 on GKE leaks memory slowly; the early-warning detector should flag the drift before the alarm.",
            "memory_leak", "order", {"rate": 0.35, "version": "v2.4.2"}, 90, 420,
            ("order", "frontend", "gateway"), ("order", "frontend", "gateway"),
            (("rollback_deployment", "order"),),
            "order (GCP) memory creeps up after the deploy; AWS-side latency follows much later.",
            suite="multicloud", clouds=MULTICLOUD,
        ),
        Scenario(
            "multicloud-db-exhaustion", "Multi-cloud: Azure database exhausts connections, AWS and GCP callers slow down",
            "A config change lowers max_connections on the Azure-hosted database; callers on Google Cloud and the AWS "
            "edge degrade. The root cause is in a different cloud from the loudest symptoms.",
            "connection_exhaustion", "db", {}, 90, 300,
            ("db", "order", "payment", "auth", "worker", "frontend", "gateway"), ("db", "order", "frontend", "gateway"),
            (("rollback_config", "db"),),
            "db (Azure) connections pin at the new limit; GCP callers time out; AWS gateway latency follows.",
            suite="multicloud", clouds=MULTICLOUD,
        ),
        Scenario(
            "multicloud-disk-filling", "Multi-cloud: Azure database disk filling (prevent before failure)",
            "An unconsumed replication slot makes WAL pile up on the Azure-hosted database at ~4.5%/min. Nothing is "
            "user-visible yet; early warning projects when the disk fills and proposes the fix in advance.",
            "disk_exhaustion", "db", {}, 90, 300,
            ("db",), ("db",),
            (("rollback_config", "db"),),
            "db disk climbs linearly after the replication-slot change; the time-to-full estimate comes before any alarm.",
            suite="multicloud", clouds=MULTICLOUD,
        ),
        Scenario(
            "multicloud-control", "Multi-cloud control run (no fault)",
            "Same three-cloud placement, normal traffic, benign deploys. Measures false alarms and false early warnings.",
            None, None, {}, 90, 300, suite="multicloud", clouds=MULTICLOUD,
        ),
    ]
}

DECOY_SERVICES = ["frontend", "gateway", "cache", "auth", "order", "payment"]


def _fault_list(sc: Scenario) -> list[tuple[str, str, int, dict, tuple, tuple]]:
    """(fault key, target, onset tick, params, valid actions, affected) for every fault in the scenario."""
    if not sc.fault:
        return []
    out = [(sc.fault, sc.target, sc.onset_tick, sc.fault_params, sc.valid_actions, sc.expected_affected)]
    out += [(x.fault, x.target, x.onset_tick, x.fault_params, x.valid_actions, x.expected_affected) for x in sc.extra_faults]
    return out


def build_simulator(scenario_id: str, seed: int = 7, **kwargs) -> Simulator:
    sc = SCENARIOS[scenario_id]
    faults = [FAULTS[key](target, onset, **params) for key, target, onset, params, _, _ in _fault_list(sc)]
    targets = {f.service for f in faults}
    # Benign changes ("decoys") so change correlation is not trivially right.
    rng = np.random.default_rng(seed * 7919 + 13)
    decoys = []
    candidates = [s for s in DECOY_SERVICES if s not in targets]
    for _ in range(sc.n_decoys):
        tick = int(rng.integers(20, sc.duration_ticks - 20))
        svc = str(rng.choice(candidates))
        decoys.append((tick, svc, str(rng.choice(["deploy", "config"]))))
    if rng.random() < 0.5:  # one decoy close to the onset
        decoys.append((sc.onset_tick + int(rng.integers(-6, 4)), str(rng.choice(candidates)), "deploy"))
    kwargs.setdefault("noise", sc.noise)
    kwargs.setdefault("hiccup_rate", sc.hiccup_rate)
    if sc.clouds:
        kwargs.setdefault("clouds", dict(sc.clouds))
    return Simulator(seed=seed, faults=faults, decoys=decoys, **kwargs)


def ground_truth(scenario_id: str) -> dict:
    sc = SCENARIOS[scenario_id]
    faults = [{"root": target, "fault_class": FAULTS[key](target, onset, **params).fault_class, "onset_tick": onset,
               "valid_actions": [list(a) for a in valid], "affected": list(aff)}
              for key, target, onset, params, valid, aff in _fault_list(sc)]
    return {
        "scenario_id": sc.id,
        "root_node_key": sc.target,
        "fault_class": faults[0]["fault_class"] if faults else None,
        "onset_tick": sc.onset_tick if sc.fault else None,
        "affected": sorted({n for f in faults for n in f["affected"]}),
        "valid_actions": [a for f in faults for a in f["valid_actions"]],
        "faults": faults,
    }


def scenario_public(sc: Scenario) -> dict:
    """What the UI may show *before* an investigation (no spoilers beyond the description)."""
    return {"id": sc.id, "title": sc.title, "description": sc.description, "duration_ticks": sc.duration_ticks,
            "onset_tick": sc.onset_tick, "has_fault": sc.fault is not None, "suite": sc.suite,
            "fault_count": len(_fault_list(sc)), "clouds": sorted({c for _, c in sc.clouds})}
