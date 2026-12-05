"""Discrete-time dynamics engine for a virtual microservice system.

One tick = ``dt`` simulated seconds. Each tick:
  demand -> request rates (propagated along call edges) -> utilisation -> latency/errors
  (propagated back up the call tree) -> resources (cpu, memory, connections, queues) -> telemetry.

The engine is deterministic for a given seed. It exposes only telemetry, change events and
inventory to the rest of the platform; faults and their parameters stay hidden here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np

from cloudragx.simulator.faults import Fault
from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint, Span


@dataclass
class ServiceState:
    name: str
    kind: str
    replicas: int
    cap_per_replica: float
    base_latency_ms: float
    base_error: float
    mem_base: float
    host: str | None
    cost_per_replica_hr: float
    version: str = "v1.0.0"
    config: dict = field(default_factory=dict)
    # dynamic
    rps: float = 0.0
    rho: float = 0.0
    own_latency: float = 0.0
    latency: float = 0.0
    own_error: float = 0.0
    error: float = 0.0
    cpu: float = 0.0
    memory: float = 0.0
    leak: float = 0.0
    restarts: int = 0
    down_ticks: int = 0
    down_replicas: int = 0
    connections: float = 0.0
    queue_depth: float = 0.0
    hit_rate: float = 0.0
    disk_used_gb: float = 0.0
    history: list = field(default_factory=list)  # [(kind, key, old, new)] for rollbacks


# (caller, callee, kind, fanout)  kind: calls | publishes_to | consumes_from
DEFAULT_EDGES = [
    ("gateway", "frontend", "calls", 1.0),
    ("frontend", "auth", "calls", 0.6),
    ("frontend", "order", "calls", 0.35),
    ("order", "payment", "calls", 0.5),
    ("order", "db", "calls", 2.0),
    ("order", "cache", "calls", 1.5),
    ("order", "queue", "publishes_to", 1.0),
    ("payment", "db", "calls", 1.0),
    ("auth", "cache", "calls", 1.0),
    ("auth", "db", "calls", 0.3),
    ("worker", "queue", "consumes_from", 1.0),
    ("worker", "db", "calls", 1.0),
    ("payment", "payment-gw", "calls", 1.0),  # external card processor
    ("cache", "db", "fronts", 1.0),  # cache misses fall through to the database
]
FLOW_KINDS = ("calls", "publishes_to")

# multi-cloud placement: one managed Kubernetes cluster per cloud
CLOUD_REGION = {"aws": "us-east-1", "azure": "eastus", "gcp": "us-central1"}
CLOUD_PLATFORM = {"aws": "EKS", "azure": "AKS", "gcp": "GKE"}
CLOUD_INSTANCE = {"aws": "m6i.xlarge", "azure": "Standard_D4s_v5", "gcp": "e2-standard-4"}


def default_services() -> dict[str, ServiceState]:
    S = ServiceState
    svcs = [
        S("gateway", "api_gateway", 3, 200, 4, 0.001, 35, "node-a", 0.08, "v5.2.0"),
        S("frontend", "service", 3, 180, 12, 0.001, 40, "node-a", 0.10, "v8.1.3"),
        S("auth", "service", 2, 160, 18, 0.001, 38, "node-a", 0.10, "v2.9.0", {"bcrypt_cost": 10}),
        S("order", "service", 3, 70, 25, 0.002, 40, "node-b", 0.12, "v2.4.0"),
        S("payment", "service", 2, 60, 40, 0.002, 40, "node-b", 0.12, "v3.1.0"),
        S("worker", "worker", 3, 90, 30, 0.001, 40, "node-b", 0.10, "v1.7.2", {"batch_size": 100}),
        S("db", "database", 1, 1500, 3, 0.0005, 55, "node-c", 0.90, "pg-16.4",
          {"max_connections": 400, "disk_gb": 200, "replication_slot": None}),
        S("cache", "cache", 2, 3000, 1, 0.0002, 50, "node-c", 0.15, "redis-7.4", {"maxmemory_mb": 2048, "ttl_s": 300}),
        S("payment-gw", "external_api", 1, 100000, 120, 0.002, 0, None, 0.0, "provider-api-2024",
          {"endpoint": "primary"}),
        S("queue", "message_queue", 1, 5000, 2, 0.0001, 30, "node-c", 0.20, "rabbitmq-3.13"),
    ]
    return {s.name: s for s in svcs}


def _lat_curve(rho: float) -> float:
    if rho < 0.9:
        return 1.0 / (1.0 - rho)
    return min(10.0 + 60.0 * (rho - 0.9), 250.0)


@dataclass
class TickOutput:
    t: datetime
    metrics: list[MetricPoint]
    logs: list[LogRecord]
    spans: list[Span]
    changes: list[ChangeEvent]


class Simulator:
    BACKPRESSURE_DEPTH = 3000.0
    TIMEOUT_MS = 3000.0

    def __init__(self, seed: int = 7, start: datetime | None = None, dt: float = 10.0, base_rps: float = 300.0,
                 faults: list[Fault] | None = None, decoys: list[tuple[int, str, str]] | None = None,
                 period_s: float = 3600.0, traces_per_tick: int = 2, noise: float = 1.0, hiccup_rate: float = 0.0,
                 clouds: dict[str, str] | None = None):
        self.seed = seed
        self.clouds = dict(clouds or {})  # host -> cloud (multi-cloud placement); empty = single cluster
        self.noise = noise  # multiplies every random fluctuation (1.0 = normal)
        self.hiccup_rate = hiccup_rate  # per-tick chance of a benign 1-2 tick latency spike (GC pause, noisy neighbour)
        self._hiccups: dict[str, list[float]] = {}
        self.rng = np.random.default_rng(seed)
        self.start = start or datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
        self.dt = dt
        self.base_rps = base_rps
        self.period_s = period_s
        self.tick = 0
        self.services = default_services()
        self.edges = list(DEFAULT_EDGES)
        self.faults: list[Fault] = faults or []
        self.decoys = sorted(decoys or [])
        self.shed_fraction = 0.0
        self.demand_factor = 1.0
        self.node_loss: dict[str, float] = {}
        self.cordoned: set[str] = set()
        self.svc("db").disk_used_gb = 124.0
        self.traces_per_tick = traces_per_tick
        self._pending_changes: list[ChangeEvent] = []
        self._pending_logs: list[LogRecord] = []
        self._order = self._topo_order()
        self._trace_seq = 0
        self.action_log: list[dict] = []

    # ------------------------------------------------------------------ helpers
    @property
    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.tick * self.dt)

    def svc(self, name: str) -> ServiceState:
        return self.services[name]

    def callees(self, name: str):
        return [(b, k, f) for a, b, k, f in self.edges if a == name]

    def _topo_order(self) -> list[str]:
        # order such that callers come before callees (for rate propagation)
        indeg = {n: 0 for n in self.services}
        for _a, b, k, _ in self.edges:
            if k in FLOW_KINDS:
                indeg[b] += 1
        order, ready = [], [n for n, d in indeg.items() if d == 0]
        while ready:
            n = ready.pop(0)
            order.append(n)
            for b, k, _ in self.callees(n):
                if k not in FLOW_KINDS:
                    continue
                indeg[b] -= 1
                if indeg[b] == 0:
                    ready.append(b)
        return order

    def _cap_factor(self, name):
        f = 1.0
        for fl in self.faults:
            if fl.active:
                f *= fl.cap_factor(name)
        return f

    def _fault_err(self, name):
        return sum(fl.extra_error(name) for fl in self.faults if fl.active)

    def _fault_lat(self, name):
        f = 1.0
        for fl in self.faults:
            if fl.active:
                f *= fl.latency_factor(name)
        return f

    # ------------------------------------------------------------------ change API (used by faults + actuator)
    def deploy(self, service: str, version: str, actor: str = "ci") -> ChangeEvent:
        s = self.svc(service)
        old = s.version
        s.history.append(("version", "version", old, version))
        s.version = version
        s.down_replicas, s.down_ticks = 1, 2  # rolling update
        ev = ChangeEvent(self.now, service, "deploy", f"deploy {service} {old} -> {version}",
                         {"version": old}, {"version": version}, actor)
        self._pending_changes.append(ev)
        self._log(service, "INFO", f"rolled out {service} {version} ({s.replicas} replicas)")
        return ev

    def change_config(self, service: str, key: str, value, actor: str = "ops") -> ChangeEvent:
        s = self.svc(service)
        old = s.config.get(key)
        s.history.append(("config", key, old, value))
        s.config[key] = value
        ev = ChangeEvent(self.now, service, "config", f"config {service}.{key}: {old} -> {value}",
                         {key: old}, {key: value}, actor)
        self._pending_changes.append(ev)
        return ev

    def _log(self, service, sev, msg, trace_id=""):
        self._pending_logs.append(LogRecord(self.now, service, sev, msg, trace_id=trace_id))

    ALL_HOSTS = ("node-a", "node-b", "node-c")

    def hosts(self) -> list[str]:
        return list(self.ALL_HOSTS)

    # ------------------------------------------------------------------ inventory (what discovery sees)
    def cloud_of(self, service: str) -> str | None:
        if not self.clouds:
            return None
        s = self.services.get(service)
        if s is None:
            return self.clouds.get(service)
        return self.clouds.get(s.host) if s.host else "external"

    def inventory(self) -> dict:
        nodes = []
        for s in self.services.values():
            cloud = self.cloud_of(s.name)
            nodes.append({"key": s.name, "kind": s.kind, "name": s.name,
                          "attrs": {"replicas": s.replicas, "version": s.version, "config": dict(s.config),
                                    "host": s.host, "cost_per_replica_hr": s.cost_per_replica_hr,
                                    **({"external": True} if s.kind == "external_api" else {}),
                                    **({"cloud": cloud, "region": CLOUD_REGION.get(cloud)} if cloud else {}),
                                    "namespace": "shop", "criticality": CRITICALITY.get(s.name, 0.5)}})
        for h in self.hosts():
            cloud = self.clouds.get(h)
            nodes.append({"key": h, "kind": "k8s_node", "name": h,
                          "attrs": {"instance_type": CLOUD_INSTANCE.get(cloud, "m6i.xlarge"), "cordoned": h in self.cordoned,
                                    **({"cloud": cloud, "region": CLOUD_REGION[cloud],
                                        "platform": CLOUD_PLATFORM[cloud]} if cloud else {}),
                                    "criticality": 0.8}})

        def cross(a, b):
            ca, cb = self.cloud_of(a), self.cloud_of(b)
            return {"cross_cloud": True} if ca and cb and ca != cb and "external" not in (ca, cb) else {}

        edges = [{"src": a, "dst": b, "kind": k, "attrs": {"fanout": f, **cross(a, b)}} for a, b, k, f in self.edges]
        edges += [{"src": s.name, "dst": s.host, "kind": "runs_on", "attrs": {}} for s in self.services.values() if s.host]
        return {"nodes": nodes, "edges": edges}

    # ------------------------------------------------------------------ actuator
    def apply_action(self, action: str, params: dict) -> dict:
        """Remediation entry point. Returns {'ok', 'message', 'pre_state', 'inverse'}."""
        svc_name = params.get("service")
        if svc_name is not None and svc_name not in self.services:
            return {"ok": False, "message": f"unknown service {svc_name}"}
        node = params.get("node")
        if node is not None and node not in self.ALL_HOSTS:
            return {"ok": False, "message": f"unknown node {node}"}
        pre = {}
        inverse = None
        if action == "scale_service":
            s = self.svc(svc_name)
            n = int(params["replicas"])
            if not 1 <= n <= 30:
                return {"ok": False, "message": "replicas out of range 1..30"}
            pre = {"replicas": s.replicas}
            inverse = {"id": "scale_service", "params": {"service": svc_name, "replicas": s.replicas}}
            self._pending_changes.append(ChangeEvent(self.now, svc_name, "scale", f"scale {svc_name} {s.replicas} -> {n}",
                                                     {"replicas": s.replicas}, {"replicas": n}, "cloudragx"))
            s.replicas = n
        elif action == "restart_service":
            s = self.svc(svc_name)
            pre = {"restarts": s.restarts}
            s.leak = 0.0
            s.down_replicas, s.down_ticks = max(1, s.replicas // 3), 2
            self._pending_changes.append(ChangeEvent(self.now, svc_name, "restart", f"rolling restart {svc_name}",
                                                     {}, {}, "cloudragx"))
        elif action == "rollback_deployment":
            s = self.svc(svc_name)
            last = next((h for h in reversed(s.history) if h[0] == "version"), None)
            if last is None:
                return {"ok": False, "message": f"no previous release recorded for {svc_name}"}
            pre = {"version": s.version}
            inverse = {"id": "redeploy", "params": {"service": svc_name, "version": s.version}}
            s.history.remove(last)
            old = s.version
            s.version = last[2]
            s.down_replicas, s.down_ticks = 1, 2
            self._pending_changes.append(ChangeEvent(self.now, svc_name, "rollback", f"rollback {svc_name} {old} -> {s.version}",
                                                     {"version": old}, {"version": s.version}, "cloudragx"))
        elif action == "redeploy":
            s = self.svc(svc_name)
            pre = {"version": s.version}
            self.deploy(svc_name, params["version"], actor="cloudragx")
        elif action == "rollback_config":
            s = self.svc(svc_name)
            last = next((h for h in reversed(s.history) if h[0] == "config"), None)
            if last is None:
                return {"ok": False, "message": f"no previous config recorded for {svc_name}"}
            _, key, old, new = last
            pre = {key: new}
            inverse = {"id": "set_config", "params": {"service": svc_name, "key": key, "value": new}}
            s.history.remove(last)
            s.config[key] = old
            self._pending_changes.append(ChangeEvent(self.now, svc_name, "rollback", f"revert config {svc_name}.{key}: {new} -> {old}",
                                                     {key: new}, {key: old}, "cloudragx"))
        elif action == "set_config":
            pre = {params["key"]: self.svc(svc_name).config.get(params["key"])}
            self.change_config(svc_name, params["key"], params["value"], actor="cloudragx")
        elif action == "drain_node":
            if node in self.cordoned:
                return {"ok": False, "message": f"{node} already drained"}
            others = [h for h in self.ALL_HOSTS if h != node and h not in self.cordoned]
            if not others:
                return {"ok": False, "message": "no schedulable node left"}
            moved = {}
            for i, s in enumerate(x for x in self.services.values() if x.host == node):
                moved[s.name] = node
                s.host = others[i % len(others)]
                s.down_replicas, s.down_ticks = 1, 2
            self.cordoned.add(node)
            pre = {"placement": moved}
            inverse = {"id": "restore_placement", "params": {"node": node, "placement": moved}}
            self._pending_changes.append(ChangeEvent(self.now, node, "drain", f"cordon + drain {node}: moved {', '.join(moved)}",
                                                     {"pods": sorted(moved)}, {}, "cloudragx"))
        elif action == "restore_placement":
            self.cordoned.discard(node)
            for name, host in params.get("placement", {}).items():
                self.svc(name).host = host
            self._pending_changes.append(ChangeEvent(self.now, node, "uncordon", f"uncordon {node}, restore placement",
                                                     {}, {}, "cloudragx"))
        elif action == "failover_dependency":
            s = self.svc(svc_name)
            if s.kind != "external_api":
                return {"ok": False, "message": f"{svc_name} is not an external dependency"}
            cur = s.config.get("endpoint", "primary")
            new = "secondary" if cur == "primary" else "primary"
            pre = {"endpoint": cur}
            inverse = {"id": "set_config", "params": {"service": svc_name, "key": "endpoint", "value": cur}}
            s.config["endpoint"] = new
            self._pending_changes.append(ChangeEvent(self.now, svc_name, "failover", f"failover {svc_name}: {cur} -> {new}",
                                                     {"endpoint": cur}, {"endpoint": new}, "cloudragx"))
        elif action == "scale_tier":
            factor = float(params.get("factor", 2))
            names = list(params.get("services", []))
            if not names or not 1 < factor <= 4 or any(n not in self.services for n in names):
                return {"ok": False, "message": "scale_tier needs known services and 1 < factor <= 4"}
            old = {n: self.svc(n).replicas for n in names}
            for n in names:
                self.svc(n).replicas = min(30, max(1, round(old[n] * factor)))
            pre = {"replicas": old}
            inverse = {"id": "set_replicas", "params": {"replicas": old}}
            self._pending_changes.append(ChangeEvent(self.now, names[0], "scale", f"scale tier x{factor:g}: {', '.join(names)}",
                                                     {"replicas": old}, {n: self.svc(n).replicas for n in names}, "cloudragx"))
        elif action == "set_replicas":
            for n, r in params.get("replicas", {}).items():
                self.svc(n).replicas = int(r)
        elif action == "expand_volume":
            s = self.svc(svc_name)
            if "disk_gb" not in s.config:
                return {"ok": False, "message": f"{svc_name} has no volume"}
            old = s.config["disk_gb"]
            new = int(params.get("size_gb") or old * 2)
            if new <= old or new > 4000:
                return {"ok": False, "message": "size_gb must grow the volume and stay <= 4000"}
            pre = {"disk_gb": old}
            s.config["disk_gb"] = new
            self._pending_changes.append(ChangeEvent(self.now, svc_name, "resize", f"expand {svc_name} volume {old} -> {new} GB",
                                                     {"disk_gb": old}, {"disk_gb": new}, "cloudragx"))
        elif action == "shed_load":
            f = float(params.get("fraction", 0.2))
            if not 0 <= f <= 0.5:
                return {"ok": False, "message": "fraction must be within 0..0.5"}
            pre = {"fraction": self.shed_fraction}
            inverse = {"id": "shed_load", "params": {"fraction": self.shed_fraction}}
            self.shed_fraction = f
        else:
            return {"ok": False, "message": f"unsupported action {action}"}
        for fl in self.faults:
            if fl.active:
                fl.on_action(self, action, params)
        self.action_log.append({"tick": self.tick, "action": action, "params": params})
        return {"ok": True, "message": f"{action} applied", "pre_state": pre, "inverse": inverse}

    # ------------------------------------------------------------------ dynamics
    def step(self) -> TickOutput:
        self.tick += 1
        t = self.now
        rng = self.rng
        for fl in self.faults:
            fl.maybe_start(self)
            if fl.active:
                fl.apply(self)
        while self.decoys and self.decoys[0][0] <= self.tick:
            _, svc, kind = self.decoys.pop(0)
            if kind == "deploy":
                s = self.svc(svc)
                major, minor, patch = (s.version.lstrip("v").split(".") + ["0", "0"])[:3]
                try:
                    self.deploy(svc, f"v{major}.{minor}.{int(patch) + 1}", actor="ci/deploy-bot")
                except ValueError:
                    self.deploy(svc, s.version + "-p1", actor="ci/deploy-bot")
            else:
                key = next(iter(self.svc(svc).config), "log_level")
                old = self.svc(svc).config.get(key, 1)
                new = old + 1 if isinstance(old, int) else "debug"
                self.change_config(svc, key, new, actor="ops/config-push")

        if self.hiccup_rate and rng.random() < self.hiccup_rate:
            victim = str(rng.choice([n for n, sv in self.services.items() if sv.kind != "external_api"]))
            self._hiccups[victim] = [float(rng.uniform(2.0, 4.0)) for _ in range(int(rng.integers(1, 3)))]

        # 1. demand and rates
        diurnal = 1.0 + 0.25 * math.sin(2 * math.pi * (self.tick * self.dt) / self.period_s)
        demand = self.base_rps * diurnal * self.demand_factor * float(rng.lognormal(0, 0.03 * self.noise))
        served = demand * (1 - self.shed_fraction)
        rps = {n: 0.0 for n in self.services}
        rps["gateway"] = served
        q = self.svc("queue")
        w = self.svc("worker")
        for n in self._order:
            for b, k, f in self.callees(n):
                if k not in FLOW_KINDS:
                    continue
                rps[b] += rps[n] * f
        # worker consumes: capacity-limited
        w_up = max(w.replicas - (w.down_replicas if w.down_ticks > 0 else 0), 0)
        w_cap = w_up * w.cap_per_replica * self._cap_factor("worker")
        publish = rps["queue"]
        consumed = min(w_cap, q.queue_depth / self.dt + publish)
        q.queue_depth = max(0.0, q.queue_depth + (publish - consumed) * self.dt)
        rps["worker"] = consumed
        rps["db"] += consumed * 1.0  # worker -> db per message
        # cache: hit rate falls when the memory budget shrinks; misses become expensive DB queries
        c = self.svc("cache")
        c.hit_rate = min(0.97, 0.92 * min(1.0, c.config.get("maxmemory_mb", 2048) / 1600) ** 0.5 * float(rng.normal(1, 0.005)))
        rps["db"] += rps["cache"] * (1 - c.hit_rate) * 4.0
        # disk: a retained replication slot pins WAL so the volume fills up; dropping it frees WAL quickly
        d = self.svc("db")
        if d.config.get("replication_slot"):
            d.disk_used_gb += 0.75 * float(rng.uniform(0.85, 1.15))
        elif d.disk_used_gb > 124.0:
            d.disk_used_gb = max(124.0, d.disk_used_gb - 6.0)
        d.disk_used_gb += float(rng.normal(0, 0.05))

        # 2. utilisation and own latency/error
        for name, s in self.services.items():
            s.rps = rps[name]
            up = max(s.replicas - (s.down_replicas if s.down_ticks > 0 else 0), 0)
            cap = max(up * s.cap_per_replica * self._cap_factor(name), 1e-6)
            rho = s.rps / cap if name != "worker" else (consumed / max(w_cap, 1e-6))
            pool_pressure = 0.0
            if name == "db":
                demand_conn = s.rps * 0.3 + 10 + float(rng.normal(0, 2 * self.noise))
                maxc = float(s.config.get("max_connections", 400))
                pool_pressure = demand_conn / maxc
                s.connections = min(demand_conn, maxc)
            s.rho = max(rho, pool_pressure)
            lat = s.base_latency_ms * _lat_curve(min(rho, 0.999) if name == "worker" else rho) * self._fault_lat(name)
            err = s.base_error + max(0.0, rho - 1.0) * 0.5 + self._fault_err(name)
            if pool_pressure > 1.0:
                lat += min((pool_pressure - 1.0) * 2500.0, 5000.0)
                err += min((pool_pressure - 1.0) * 0.8, 0.6)
            loss = self.node_loss.get(s.host, 0.0) if s.host else 0.0
            if loss > 0:  # packet loss -> TCP retransmits and resets
                lat += 2500.0 * loss
                err += 0.5 * loss
            if s.kind == "external_api" and s.config.get("endpoint") == "secondary":
                lat *= 1.3  # backup provider is a bit slower
            if name == "db":
                pct = s.disk_used_gb / max(s.config.get("disk_gb", 200), 1) * 100
                if pct > 95:
                    lat += 150.0
                    err += min(0.15 + (pct - 95) * 0.06, 0.6)
            if name == "order" and q.queue_depth > self.BACKPRESSURE_DEPTH:
                lat += min(q.queue_depth / self.BACKPRESSURE_DEPTH, 20) * 40.0
                err += min((q.queue_depth / self.BACKPRESSURE_DEPTH - 1) * 0.02, 0.15)
            # memory
            s.memory = s.mem_base + 10 * min(rho, 1.5) + s.leak + float(rng.normal(0, 0.6 * self.noise))
            if s.memory > 80:
                lat *= 1 + (s.memory - 80) / 20 * 3.0  # GC pressure
            if s.memory >= 100:
                s.restarts += 1
                s.leak *= 0.35
                s.down_replicas, s.down_ticks = 1, 3
                err += 0.18  # in-flight requests killed
                self._log(name, "FATAL", f"container {name}-{rng.integers(1000, 9999)} OOMKilled (exit code 137), restarting")
                s.memory = 100.0
            if s.down_ticks > 0:
                s.down_ticks -= 1
            hic = self._hiccups.get(name)
            if hic:
                lat *= hic.pop()
                err += 0.01
                if not hic:
                    del self._hiccups[name]
            s.own_latency = lat * float(rng.lognormal(0, 0.06 * self.noise))
            s.own_error = min(max(err * float(rng.lognormal(0, 0.1 * self.noise)), 0.0), 1.0)
            s.cpu = min(100.0, 8 + 75 * min(rho, 1.2) + float(rng.normal(0, 1.5 * self.noise)))  # rho excludes pool wait

        # 3. propagate latency/error up the call tree (callees first)
        for name in reversed(self._order):
            s = self.services[name]
            total_lat, ok = s.own_latency, 1.0 - s.own_error
            for b, k, f in self.callees(name):
                if k not in FLOW_KINDS:
                    continue
                c = self.services[b]
                wgt = min(f, 1.0)
                total_lat += 0.7 * wgt * c.latency
                ok *= 1.0 - 0.85 * wgt * c.error
            if total_lat > self.TIMEOUT_MS:
                ok *= 1.0 - min((total_lat - self.TIMEOUT_MS) / self.TIMEOUT_MS, 0.5)
                total_lat = self.TIMEOUT_MS + (total_lat - self.TIMEOUT_MS) * 0.1
            s.latency = total_lat
            s.error = 1.0 - ok
        w.latency = w.own_latency + 0.7 * self.svc("db").latency
        w.error = 1 - (1 - w.own_error) * (1 - 0.85 * self.svc("db").error)
        g = self.svc("gateway")
        if self.shed_fraction > 0:
            g.error = 1 - (1 - g.error) * (1 - self.shed_fraction)

        return TickOutput(t, self._metrics(t), self._logs(t), self._spans(t), self._drain_changes())

    # ------------------------------------------------------------------ telemetry emission
    def _metrics(self, t) -> list[MetricPoint]:
        out = []
        for n, s in self.services.items():
            vals = {"cpu": s.cpu, "memory": min(s.memory, 100.0), "rps": s.rps, "p95_ms": s.latency,
                    "error_rate": s.error, "saturation": s.rho, "restarts": float(s.restarts), "replicas": float(s.replicas)}
            if n == "db":
                vals["db_connections"] = s.connections
            if n == "queue":
                vals["queue_depth"] = s.queue_depth
            if n == "cache":
                vals["hit_rate"] = s.hit_rate
            if n == "db":
                vals["disk"] = min(100.0, s.disk_used_gb / max(s.config.get("disk_gb", 200), 1) * 100)
            if s.kind == "external_api":
                for k in ("cpu", "memory", "saturation", "restarts", "replicas"):
                    vals.pop(k, None)
            out += [MetricPoint(t, n, m, round(float(v), 5)) for m, v in vals.items()]
        hosts: dict[str, list[float]] = {h: [] for h in self.ALL_HOSTS}
        for s in self.services.values():
            if s.host:
                hosts[s.host].append(s.cpu)
        for h, cpus in hosts.items():
            out.append(MetricPoint(t, h, "cpu", round(float(np.mean(cpus)) * 0.7 if cpus else 3.0, 3)))
            loss = self.node_loss.get(h, 0.0) + abs(float(self.rng.normal(0, 0.0005)))
            out.append(MetricPoint(t, h, "packet_loss", round(loss, 5)))
        return out

    def _logs(self, t) -> list[LogRecord]:
        rng = self.rng
        logs, self._pending_logs = self._pending_logs, []
        for n, s in self.services.items():
            if rng.random() < 0.3:
                logs.append(LogRecord(t, n, "INFO", f"handled {int(s.rps * self.dt)} requests in last {int(self.dt)}s"))
            n_err = min(int(round(s.own_error * 40)), 6)
            for _ in range(n_err):
                logs.append(LogRecord(t, n, "ERROR", self._error_message(n, s)))
            if s.latency > 600 and rng.random() < 0.7:
                logs.append(LogRecord(t, n, "WARN", f"slow request: {n} p95 {int(s.latency)} ms exceeds 600 ms budget"))
            # symptom logs from callers
            for b, k, _ in self.callees(n):
                c = self.services[b]
                if k == "calls" and c.error > 0.05 and rng.random() < 0.8:
                    logs.append(LogRecord(t, n, "ERROR", f"call to {b} failed: upstream returned 503 ({int(c.latency)} ms)"))
                elif k == "calls" and c.latency > 1500 and rng.random() < 0.6:
                    logs.append(LogRecord(t, n, "WARN", f"timeout waiting for {b} after {int(c.latency)} ms"))
        c = self.svc("cache")
        if c.hit_rate < 0.7 and rng.random() < 0.8:
            logs.append(LogRecord(t, "cache", "WARN", f"evicted_keys rising: hit ratio {c.hit_rate:.2f}, used_memory near maxmemory {c.config.get('maxmemory_mb')}mb"))
        d = self.svc("db")
        pct = d.disk_used_gb / max(d.config.get("disk_gb", 200), 1) * 100
        if pct > 85 and rng.random() < 0.6:
            logs.append(LogRecord(t, "db", "WARN", f"data volume {pct:.0f}% full; WAL retained by replication slot {d.config.get('replication_slot')}"))
        for h, loss in self.node_loss.items():
            if loss > 0.02 and rng.random() < 0.7:
                logs.append(LogRecord(t, h, "WARN", f"kernel: eth0 tx retransmits elevated, packet loss {loss:.1%}"))
        if self.demand_factor > 1.3 and rng.random() < 0.6:
            logs.append(LogRecord(t, "gateway", "WARN", f"request rate {int(self.svc('gateway').rps)}/s above autoscaling target"))
        q = self.svc("queue")
        if q.queue_depth > self.BACKPRESSURE_DEPTH / 2:
            logs.append(LogRecord(t, "worker", "WARN", f"consumer lag {int(q.queue_depth)} messages on orders.created"))
            logs.append(LogRecord(t, "queue", "WARN", f"queue orders.created depth {int(q.queue_depth)} above watermark"))
        return logs

    def _error_message(self, n, s) -> str:
        rng = self.rng
        if s.host and self.node_loss.get(s.host, 0) > 0.02:
            return rng.choice([f"connection reset by peer while reading from {s.host}",
                               f"read tcp 10.0.{rng.integers(1, 9)}.{rng.integers(2, 250)}:8080: i/o timeout"])
        if s.kind == "external_api":
            return f"provider API {s.config.get('endpoint')} returned 503 Service Unavailable (request id {rng.integers(10**6, 10**7)})"
        if n == "db" and s.disk_used_gb / max(s.config.get("disk_gb", 200), 1) > 0.95:
            return "PANIC: could not write to file \"pg_wal/xlogtemp\": No space left on device"
        if n == "db":
            if s.connections >= s.config.get("max_connections", 400) * 0.98:
                return "FATAL: remaining connection slots are reserved for non-replication superuser connections"
            return "canceling statement due to statement timeout"
        if n == "payment" and s.version >= "v3.2":
            return f"NullPointerException at ChargeHandler.process(ChargeHandler.java:{rng.integers(100, 400)}) [{s.version}]"
        if n in ("order", "payment", "auth", "worker") and self.svc("db").error > 0.05:
            return "could not acquire connection from pool within 5000 ms"
        if s.rho > 1.0:
            return f"request rejected: worker pool exhausted ({s.rho:.2f} utilisation)"
        return f"internal error processing request id={rng.integers(10**8, 10**9)}"

    def _spans(self, t) -> list[Span]:
        rng = self.rng
        spans: list[Span] = []
        for _ in range(self.traces_per_tick):
            self._trace_seq += 1
            tid = f"{self.seed:04x}{self._trace_seq:012x}"
            seq = [0]

            def visit(name, parent, start, depth, tid=tid, seq=seq):
                seq[0] += 1
                sid = f"{seq[0]:08x}"
                s = self.services[name]
                dur = s.latency * float(rng.uniform(0.35, 1.0))
                err = bool(rng.random() < s.error)
                spans.append(Span(tid, sid, parent, name, f"{name}.handle", start, round(dur, 2), err))
                if depth > 5:
                    return
                for b, k, f in self.callees(name):
                    if k != "calls":
                        continue
                    if f < 1 and rng.random() > f:
                        continue
                    c = self.services[b]
                    cdur = c.latency * float(rng.uniform(0.35, 1.0))
                    spans.append(Span(tid, f"{sid}c{b[:3]}", sid, name, f"call {b}", start, round(cdur, 2),
                                      bool(rng.random() < c.error), peer=b))
                    visit(b, f"{sid}c{b[:3]}", start, depth + 1)

            visit("gateway", "", t, 0)
        return spans

    def _drain_changes(self):
        ch, self._pending_changes = self._pending_changes, []
        return ch


CRITICALITY = {"gateway": 1.0, "frontend": 0.9, "payment": 0.95, "order": 0.9, "auth": 0.85, "db": 1.0,
               "cache": 0.6, "queue": 0.7, "worker": 0.6}
