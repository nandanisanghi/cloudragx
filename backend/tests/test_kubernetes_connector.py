"""Kubernetes connector mapping, against a fake (recorded-shape) cluster: no network, no cluster needed."""

from datetime import UTC, datetime, timedelta

from cloudragx.connectors.kubernetes import KubernetesConnector, cpu_cores, mem_bytes, parse_prometheus

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _deploy(name, kind=None, calls=(), image="shop/app:1.0", replicas=2, env=None, ignore=False):
    labels = {"app": name, **({"cloudragx.io/kind": kind} if kind else {}), **({"cloudragx.io/ignore": "true"} if ignore else {})}
    envs = [{"name": "CALLS", "value": ",".join(f"http://{c}:8080/" for c in calls)}]
    envs += [{"name": k, "value": v} for k, v in (env or {}).items()]
    envs.append({"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}})
    return {"kind": "Deployment", "metadata": {"name": name, "labels": labels},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}, "annotations": {"cloudragx.io/metrics-port": "8080"}},
                                  "spec": {"containers": [{"name": "app", "image": image, "env": envs,
                                                           "resources": {"limits": {"cpu": "250m", "memory": "100Mi"}}}]}}}}


class FakeSource:
    def __init__(self):
        self.deps = [_deploy("gateway", "api_gateway", ["frontend"]), _deploy("frontend", calls=["order"]),
                     _deploy("order", calls=["payment", "orders-db"]), _deploy("payment"),
                     _deploy("orders-db", replicas=1), _deploy("loadgen", calls=["gateway"], ignore=True)]
        self.counters = {}
        self.restarts = {}
        self.events_list = []
        self.oom = {}

    def nodes(self):
        def mk(n, cp=False):
            return {"metadata": {"name": n, "labels": {"node-role.kubernetes.io/control-plane": ""} if cp else {}},
                                          "spec": {}, "status": {"allocatable": {"cpu": "4", "memory": "8Gi"},
                                                                 "conditions": [{"type": "Ready", "status": "True"}]}}
        return [mk("cp", True), mk("w1"), mk("w2")]

    def workloads(self, ns):
        return self.deps

    def services(self, ns):
        return [{"metadata": {"name": d["metadata"]["name"]}, "spec": {"selector": {"app": d["metadata"]["name"]}}}
                for d in self.deps]

    def pods(self, ns):
        out = []
        for d in self.deps:
            n = d["metadata"]["name"]
            for i in range(d["spec"]["replicas"]):
                pn = f"{n}-{i}"
                term = {"terminated": {"reason": "OOMKilled", "finishedAt": self.oom[pn]}} if pn in self.oom else {}
                out.append({"metadata": {"name": pn, "labels": {"app": n}}, "spec": {"nodeName": f"w{i % 2 + 1}"},
                            "status": {"phase": "Running", "containerStatuses": [
                                {"name": "app", "ready": True, "restartCount": self.restarts.get(pn, 0), "lastState": term}]}})
        return out

    def events(self, ns):
        return self.events_list

    def node_stats(self, node):
        return {"node": {"cpu": {"usageNanoCores": 400_000_000}, "memory": {"workingSetBytes": 2 * 2**30}},
                "pods": [{"podRef": {"namespace": "shop", "name": p["metadata"]["name"]},
                          "cpu": {"usageNanoCores": 50_000_000}, "memory": {"workingSetBytes": 40 * 2**20}}
                         for p in self.pods("shop") if p["spec"]["nodeName"] == node]}

    def pod_metrics(self, ns, pod, port):
        ok, err = self.counters.get(pod, (0, 0))
        return (f'http_requests_total{{code="200"}} {ok}\nhttp_requests_total{{code="500"}} {err}\n'
                f'http_request_duration_seconds{{quantile="0.95"}} 0.012\n')


def test_quantity_parsing():
    assert cpu_cores("250m") == 0.25 and cpu_cores("2") == 2.0 and cpu_cores("500000n") == 0.0005
    assert mem_bytes("100Mi") == 100 * 2**20 and mem_bytes("1G") == 1e9
    p = parse_prometheus('# x\nhttp_requests_total{code="200",path="/"} 10\nhttp_requests_total{code="503"} 2\n'
                         'http_request_duration_seconds{quantile="0.95"} 0.2\n')
    assert p == {"ok": 10.0, "err": 2.0, "p95_s": 0.2}


def test_discovery_builds_twin_inventory():
    c = KubernetesConnector(FakeSource(), ["shop"])
    inv = c.discover()
    kinds = {n["key"]: n["kind"] for n in inv["nodes"]}
    assert kinds["gateway"] == "api_gateway" and kinds["orders-db"] == "database" and kinds["w1"] == "k8s_node"
    assert "cp" not in kinds and "loadgen" not in kinds  # control plane and ignored workloads are left out
    calls = {(e["src"], e["dst"]) for e in inv["edges"] if e["kind"] == "calls"}
    assert calls == {("gateway", "frontend"), ("frontend", "order"), ("order", "payment"), ("order", "orders-db")}
    runs = {(e["src"], e["dst"]) for e in inv["edges"] if e["kind"] == "runs_on"}
    assert ("order", "w1") in runs and ("order", "w2") in runs
    order = next(n for n in inv["nodes"] if n["key"] == "order")
    assert order["attrs"]["version"] == "1.0" and "DB_PASSWORD" not in order["attrs"]["config"]  # secrets never read


def test_collect_metrics_rates_and_resources():
    src = FakeSource()
    c = KubernetesConnector(src, ["shop"])
    c.discover()
    src.counters = {"payment-0": (100, 0), "payment-1": (100, 0)}
    c.collect(T0)
    src.counters = {"payment-0": (150, 50), "payment-1": (200, 0)}
    m, logs, ch = c.collect(T0 + timedelta(seconds=10))
    got = {(p.service, p.metric): p.value for p in m}
    assert got[("payment", "rps")] == 20.0 and got[("payment", "error_rate")] == 0.25  # 200 req in 10 s, 50 failed
    assert got[("payment", "p95_ms")] == 12.0
    assert got[("payment", "cpu")] == 20.0 and got[("payment", "memory")] == 40.0  # 50m of 250m; 40Mi of 100Mi
    assert got[("w1", "cpu")] == 10.0 and got[("payment", "replicas")] == 2.0
    assert not ch and not logs


def test_changes_and_warning_events():
    src = FakeSource()
    c = KubernetesConnector(src, ["shop"])
    c.discover()
    c.collect(T0)
    pay = next(d for d in src.deps if d["metadata"]["name"] == "payment")
    pay["spec"]["template"]["spec"]["containers"][0]["image"] = "shop/app:1.1"
    order = next(d for d in src.deps if d["metadata"]["name"] == "order")
    order["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "POOL", "value": "4"})
    order["spec"]["replicas"] = 3
    src.events_list = [{"metadata": {"uid": "e1"}, "type": "Warning", "reason": "BackOff",
                        "message": "Back-off restarting failed container", "involvedObject": {"name": "payment-0"},
                        "lastTimestamp": "2026-01-01T00:00:05Z"}]
    src.restarts = {"order-0": 2}
    src.oom = {"order-0": "2026-01-01T00:00:08Z"}
    c.discover()
    m, logs, ch = c.collect(T0 + timedelta(seconds=10))
    kinds = sorted((x.service, x.kind) for x in ch)
    assert kinds == [("order", "config"), ("order", "scale"), ("payment", "deploy")]
    assert next(x for x in ch if x.kind == "deploy").description == "deploy payment 1.0 -> 1.1"
    assert {(lg.service, lg.severity) for lg in logs} == {("payment", "WARN"), ("order", "FATAL")}
    assert {(p.service, p.metric): p.value for p in m}[("order", "restarts")] == 2.0
    _, logs2, ch2 = c.collect(T0 + timedelta(seconds=20))
    assert not logs2 and not ch2  # nothing is reported twice


def test_observed_runtime_end_to_end_with_fake_cluster():
    """Baseline -> bad image -> incident with the right root and a recommendation that is NOT executed ->
    a human rolls back -> incident resolved outside CloudRAG X, citing the rollback."""
    import random

    from sqlalchemy import select

    from cloudragx.analyzers.base import PipelineConfig
    from cloudragx.core.bootstrap import ensure_org, seed_knowledge
    from cloudragx.db.base import Database
    from cloudragx.db.models import Environment, Execution, Incident
    from cloudragx.incidents.engine import EngineOptions
    from cloudragx.runtime.observed_runtime import ObservedRuntime
    from cloudragx.telemetry.store import MemoryStore

    rnd = random.Random(3)
    src = FakeSource()
    db = Database("sqlite://")
    db.create_all()
    store = MemoryStore()
    with db.session() as s:
        org = ensure_org(s)
        seed_knowledge(s, org)
        env = Environment(org_id=org.id, name="k", mode="observed", mutability="read_only")
        s.add(env)
        s.flush()
        org_id, env_id = org.id, env.id
    rt = ObservedRuntime(db, store, org_id, env_id, KubernetesConnector(src, ["shop"]), PipelineConfig("live"),
                         EngineOptions(seed=1))
    tot: dict[str, list[float]] = {}
    pay = next(d for d in src.deps if d["metadata"]["name"] == "payment")

    def advance(n, start, err_on=None):
        for i in range(n):
            for d in src.deps:
                name = d["metadata"]["name"]
                for k in range(d["spec"]["replicas"]):
                    pn = f"{name}-{k}"
                    ok, err = tot.setdefault(pn, [0.0, 0.0])
                    reqs = 70 + rnd.randint(-5, 5)
                    bad = err_on and name in err_on
                    e = int(reqs * 0.3) if bad else rnd.randint(0, 1)
                    tot[pn] = [ok + reqs - e, err + e]
            src.counters = {k: tuple(v) for k, v in tot.items()}
            rt.step(T0 + timedelta(seconds=10 * (start + i)))
        return start + n

    t = advance(70, 0)
    with db.session() as s:
        assert s.scalar(select(Incident.id).where(Incident.env_id == env_id)) is None  # no false alarm on baseline
    pay["spec"]["template"]["spec"]["containers"][0]["image"] = "shop/app:1.1"
    t = advance(20, t, err_on={"payment", "order", "frontend", "gateway"})
    with db.session() as s:
        inc = s.scalar(select(Incident).where(Incident.env_id == env_id))
        assert inc.root_node_key == "payment" and inc.fault_class == "bad_deployment", inc.title
        assert inc.status == "ESCALATED" and inc.details["recommendation"]["id"] == "rollback_deployment"
        assert s.scalar(select(Execution.id).where(Execution.incident_id == inc.id)) is None  # nothing executed
        inc_id = inc.id
    pay["spec"]["template"]["spec"]["containers"][0]["image"] = "shop/app:1.0"  # the human rolls back
    advance(40, t)
    with db.session() as s:
        inc = s.get(Incident, inc_id)
        assert inc.status == "RESOLVED" and "deploy payment 1.1 -> 1.0" in inc.summary
        assert len(list(s.scalars(select(Incident.id).where(Incident.env_id == env_id)))) == 1  # no duplicates
