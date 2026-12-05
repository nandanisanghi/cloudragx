"""Read-only Kubernetes connector: discovery into the twin, and K8s-native signals into the telemetry store.

Two layers:
  * ``KubeSource``: the only code that talks to the cluster. Every call is a GET (list/read/proxy-get). It never
    creates, patches or deletes anything. Run it with the read-only identity in ``deploy/kind/rbac-reader.yaml`` so
    the cluster enforces that too.
  * ``KubernetesConnector``: pure mapping from plain dicts to the twin inventory, ``MetricPoint``s, ``LogRecord``s
    and ``ChangeEvent``s. It is unit-tested with recorded fixtures (no cluster needed).

What is observed
  workloads   Deployments and StatefulSets -> service nodes (kind from label ``cloudragx.io/kind`` or a name heuristic)
  hosts       Nodes -> ``k8s_node`` with cordoned/ready; pods' placement -> ``runs_on`` edges
  calls       label/annotation ``cloudragx.io/depends-on`` ("a,b:fronts"), else inferred from env values that name
              another Service (``http://order:8080``, ``order.shop.svc``) -> ``calls`` edges marked ``inferred``
  metrics     cpu / memory (% of limit) from the kubelet ``/stats/summary``; restarts and ready replicas from pod
              status; rps / error_rate / p95_ms from each pod's Prometheus ``/metrics`` (``http_requests_total{code}``
              and ``http_request_duration_seconds{quantile="0.95"}``) when the pod template has the annotation
              ``cloudragx.io/metrics-port``
  logs        Warning events and OOMKilled terminations
  changes     image tag change -> deploy, env/resources change -> config, replica change -> scale
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint

KIND_LABEL = "cloudragx.io/kind"
DEPENDS = "cloudragx.io/depends-on"
IGNORE = "cloudragx.io/ignore"
METRICS_PORT = "cloudragx.io/metrics-port"
KNOWN_KINDS = {"api_gateway", "service", "worker", "database", "cache", "message_queue", "external_api"}


class KubeSource(Protocol):
    def nodes(self) -> list[dict]: ...
    def workloads(self, namespace: str) -> list[dict]: ...  # deployments + statefulsets, with "kind"
    def services(self, namespace: str) -> list[dict]: ...
    def pods(self, namespace: str) -> list[dict]: ...
    def events(self, namespace: str) -> list[dict]: ...
    def node_stats(self, node: str) -> dict | None: ...
    def pod_metrics(self, namespace: str, pod: str, port: str) -> str | None: ...


# ---------------------------------------------------------------------------------------------- parsing helpers
_CPU = re.compile(r"^(\d+(?:\.\d+)?)(m|n|u)?$")
_MEM = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}


def cpu_cores(q: str | None) -> float | None:
    if not q:
        return None
    m = _CPU.match(str(q))
    if not m:
        return None
    v = float(m.group(1))
    return v / {"m": 1e3, "u": 1e6, "n": 1e9}.get(m.group(2) or "", 1)


def mem_bytes(q: str | None) -> float | None:
    if not q:
        return None
    s = str(q)
    for suf, mult in sorted(_MEM.items(), key=lambda kv: -len(kv[0])):
        if s.endswith(suf):
            return float(s[: -len(suf)]) * mult
    try:
        return float(s)
    except ValueError:
        return None


def image_tag(image: str) -> str:
    tail = image.rsplit("/", 1)[-1]
    return tail.split(":", 1)[1] if ":" in tail else "latest"


def parse_prometheus(text: str) -> dict[str, float]:
    """Just the series the connector uses: request counters by code and the 0.95 latency quantile (seconds)."""
    out = {"ok": 0.0, "err": 0.0, "p95_s": None}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        try:
            name_labels, value = line.rsplit(" ", 1)
            v = float(value)
        except ValueError:
            continue
        if name_labels.startswith("http_requests_total"):
            code = re.search(r'code="(\d+)"', name_labels)
            if code:
                out["err" if code.group(1).startswith("5") else "ok"] += v
        elif name_labels.startswith("http_request_duration_seconds") and 'quantile="0.95"' in name_labels:
            out["p95_s"] = v
    return out


def guess_kind(name: str, workload_kind: str) -> str:
    n = name.lower()
    if any(k in n for k in ("redis", "cache", "memcache")):
        return "cache"
    if any(k in n for k in ("kafka", "rabbit", "queue", "nats", "sqs")):
        return "message_queue"
    if workload_kind == "StatefulSet" or any(k in n for k in ("postgres", "mysql", "mongo", "-db", "db-", "database")):
        return "database"
    if any(k in n for k in ("gateway", "ingress", "edge", "proxy")):
        return "api_gateway"
    if "worker" in n or "consumer" in n:
        return "worker"
    return "service"


def _when(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------------------------- connector
@dataclass
class _PodSample:
    t: datetime
    ok: float
    err: float


@dataclass
class KubernetesConnector:
    source: KubeSource
    namespaces: list[str]
    _prev_req: dict[str, _PodSample] = field(default_factory=dict)
    _prev_spec: dict[str, dict] = field(default_factory=dict)
    _seen_events: set[str] = field(default_factory=set)
    _seen_ooms: set[str] = field(default_factory=set)
    _last_collect: datetime | None = None
    workloads_by_key: dict[str, dict] = field(default_factory=dict)
    pods_by_key: dict[str, list[dict]] = field(default_factory=dict)

    def _key(self, ns: str, name: str) -> str:
        return name if len(self.namespaces) == 1 else f"{ns}/{name}"

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict:
        """Snapshot of the cluster as twin inventory ({nodes, edges}); also refreshes pod -> workload mapping."""
        nodes, edges = [], []
        self.workloads_by_key, self.pods_by_key = {}, {}
        svc_names: dict[str, str] = {}  # dns-ish name -> workload key
        for ns in self.namespaces:
            pods = self.source.pods(ns)
            services = self.source.services(ns)
            for w in self.source.workloads(ns):
                meta = w["metadata"]
                labels = meta.get("labels") or {}
                if labels.get(IGNORE) == "true" or (meta.get("annotations") or {}).get(IGNORE) == "true":
                    continue
                key = self._key(ns, meta["name"])
                sel = (w["spec"].get("selector") or {}).get("matchLabels") or {}
                wp = [p for p in pods if sel and all((p["metadata"].get("labels") or {}).get(k) == v for k, v in sel.items())]
                self.workloads_by_key[key] = {**w, "_ns": ns}
                self.pods_by_key[key] = wp
                for s in services:
                    ssel = s["spec"].get("selector") or {}
                    if ssel and all((w["spec"]["template"]["metadata"].get("labels") or {}).get(k) == v for k, v in ssel.items()):
                        svc_names[s["metadata"]["name"]] = key
                svc_names.setdefault(meta["name"], key)
        hosts = []
        for n in self.source.nodes():
            labels = n["metadata"].get("labels") or {}
            if "node-role.kubernetes.io/control-plane" in labels:
                continue
            ready = any(c["type"] == "Ready" and c["status"] == "True" for c in (n.get("status") or {}).get("conditions", []))
            hosts.append(n["metadata"]["name"])
            nodes.append({"key": n["metadata"]["name"], "kind": "k8s_node", "name": n["metadata"]["name"], "origin": "observed",
                          "attrs": {"instance_type": labels.get("node.kubernetes.io/instance-type", "unknown"),
                                    "cordoned": bool((n.get("spec") or {}).get("unschedulable")), "ready": ready,
                                    "criticality": 0.8}})
        for key, w in self.workloads_by_key.items():
            meta, spec = w["metadata"], w["spec"]
            tmpl = spec["template"]
            labels = meta.get("labels") or {}
            kind = labels.get(KIND_LABEL) if labels.get(KIND_LABEL) in KNOWN_KINDS else guess_kind(meta["name"], w["kind"])
            c0 = tmpl["spec"]["containers"][0]
            env = {e["name"]: e.get("value") for e in c0.get("env", []) if "value" in e}  # secretKeyRef etc. skipped
            placement: dict[str, int] = {}
            for p in self.pods_by_key[key]:
                h = (p.get("spec") or {}).get("nodeName")
                if h:
                    placement[h] = placement.get(h, 0) + 1
            host = max(placement, key=placement.get) if placement else None
            nodes.append({"key": key, "kind": kind, "name": meta["name"], "origin": "observed",
                          "attrs": {"replicas": spec.get("replicas", 1), "version": image_tag(c0["image"]),
                                    "image": c0["image"], "config": env, "host": host, "placement": placement,
                                    "namespace": w["_ns"], "workload": w["kind"],
                                    "criticality": float(labels.get("cloudragx.io/criticality", 0.5))}})
            for h in placement:
                edges.append({"src": key, "dst": h, "kind": "runs_on", "attrs": {"pods": placement[h]}})
            declared = labels.get(DEPENDS) or (meta.get("annotations") or {}).get(DEPENDS)
            deps: list[tuple[str, str, dict]] = []
            if declared:
                for item in declared.replace(" ", "").split(","):
                    if item:
                        dst, _, ek = item.partition(":")
                        deps.append((dst, ek or "calls", {"declared": True}))
            else:
                for v in env.values():
                    for name in re.findall(r"(?:https?://)?([a-z0-9]([-a-z0-9]*[a-z0-9])?)(?:\.[a-z0-9-]+)*(?::\d+)", v or ""):
                        if name[0] in svc_names:
                            deps.append((name[0], "calls", {"inferred": "env"}))
            for dst, ek, attrs in deps:
                dkey = svc_names.get(dst, dst if dst in self.workloads_by_key else None)
                if dkey and dkey != key:
                    edges.append({"src": key, "dst": dkey, "kind": ek, "attrs": {"fanout": 1.0, **attrs}})
        # de-duplicate edges
        uniq = {(e["src"], e["dst"], e["kind"]): e for e in edges}
        return {"nodes": nodes, "edges": list(uniq.values())}

    # ------------------------------------------------------------------ signals
    def collect(self, now: datetime | None = None) -> tuple[list[MetricPoint], list[LogRecord], list[ChangeEvent]]:
        now = now or datetime.now(UTC)
        metrics: list[MetricPoint] = []
        logs: list[LogRecord] = []
        changes = self._changes(now)
        pod_usage: dict[tuple[str, str], tuple[float | None, float | None]] = {}
        node_alloc = {n["metadata"]["name"]: n for n in self.source.nodes()}
        for host, n in node_alloc.items():
            if "node-role.kubernetes.io/control-plane" in (n["metadata"].get("labels") or {}):
                continue
            st = self.source.node_stats(host)
            if not st:
                continue
            alloc = (n.get("status") or {}).get("allocatable", {})
            cores, mem = cpu_cores(alloc.get("cpu")), mem_bytes(alloc.get("memory"))
            nc = (st.get("node") or {}).get("cpu", {}).get("usageNanoCores")
            nm = (st.get("node") or {}).get("memory", {}).get("workingSetBytes")
            if nc is not None and cores:
                metrics.append(MetricPoint(now, host, "cpu", round(100 * nc / 1e9 / cores, 3)))
            if nm is not None and mem:
                metrics.append(MetricPoint(now, host, "memory", round(100 * nm / mem, 3)))
            for p in st.get("pods", []):
                ref = p.get("podRef", {})
                pod_usage[(ref.get("namespace"), ref.get("name"))] = (
                    (p.get("cpu") or {}).get("usageNanoCores"), (p.get("memory") or {}).get("workingSetBytes"))
        for key, w in self.workloads_by_key.items():
            ns = w["_ns"]
            pods = self.pods_by_key.get(key, [])
            c0 = w["spec"]["template"]["spec"]["containers"][0]
            lim = c0.get("resources", {}).get("limits", {}) or c0.get("resources", {}).get("requests", {})
            cpu_lim, mem_lim = cpu_cores(lim.get("cpu")), mem_bytes(lim.get("memory"))
            restarts, ready, cpu_used, mem_pct = 0, 0, 0.0, []
            ok_rate = err_rate = 0.0
            p95s = []
            port = ((w["spec"]["template"]["metadata"].get("annotations") or {}).get(METRICS_PORT))
            have_rate = False
            for p in pods:
                pname = p["metadata"]["name"]
                for cs in (p.get("status") or {}).get("containerStatuses", []) or []:
                    restarts += cs.get("restartCount", 0)
                    ready += 1 if cs.get("ready") else 0
                    term = ((cs.get("lastState") or {}).get("terminated") or {})
                    if term.get("reason") == "OOMKilled":
                        oid = f"{pname}/{cs['name']}/{term.get('finishedAt')}"
                        if oid not in self._seen_ooms:
                            self._seen_ooms.add(oid)
                            if self._last_collect is not None:
                                logs.append(LogRecord(_when(term.get("finishedAt")) or now, key, "FATAL",
                                                      f"container {pname}/{cs['name']} OOMKilled (exit code 137), restarting",
                                                      "container <*> OOMKilled (exit code <*>), restarting"))
                cu, mu = pod_usage.get((ns, pname), (None, None))
                if cu is not None:
                    cpu_used += cu / 1e9
                if mu is not None and mem_lim:
                    mem_pct.append(100 * mu / mem_lim)
                if port and (p.get("status") or {}).get("phase") == "Running":
                    text = self.source.pod_metrics(ns, pname, port)
                    if text is None:
                        continue
                    pm = parse_prometheus(text)
                    prev = self._prev_req.get(pname)
                    self._prev_req[pname] = _PodSample(now, pm["ok"], pm["err"])
                    if pm["p95_s"] is not None:
                        p95s.append(pm["p95_s"] * 1000)
                    if prev and (now - prev.t).total_seconds() > 0 and pm["ok"] >= prev.ok and pm["err"] >= prev.err:
                        dt = (now - prev.t).total_seconds()
                        ok_rate += (pm["ok"] - prev.ok) / dt
                        err_rate += (pm["err"] - prev.err) / dt
                        have_rate = True
            metrics.append(MetricPoint(now, key, "restarts", float(restarts)))
            metrics.append(MetricPoint(now, key, "replicas", float(ready)))
            if cpu_lim and pods:
                cpu_pct = 100 * cpu_used / (cpu_lim * len(pods))
                metrics.append(MetricPoint(now, key, "cpu", round(cpu_pct, 3)))
                metrics.append(MetricPoint(now, key, "saturation", round(cpu_pct / 100, 4)))
            if mem_pct:
                metrics.append(MetricPoint(now, key, "memory", round(max(mem_pct), 3)))
            if have_rate:
                tot = ok_rate + err_rate
                metrics.append(MetricPoint(now, key, "rps", round(tot, 3)))
                metrics.append(MetricPoint(now, key, "error_rate", round(err_rate / tot, 5) if tot > 0 else 0.0))
            if p95s:
                metrics.append(MetricPoint(now, key, "p95_ms", round(max(p95s), 3)))
        logs += self._events(now)
        self._last_collect = now
        return metrics, logs, changes

    def _events(self, now: datetime) -> list[LogRecord]:
        out = []
        pod_owner = {p["metadata"]["name"]: k for k, ps in self.pods_by_key.items() for p in ps}
        for ns in self.namespaces:
            for e in self.source.events(ns):
                uid = e["metadata"].get("uid") or e["metadata"]["name"]
                stamp = f"{uid}/{e.get('count', 1)}"
                if stamp in self._seen_events:
                    continue
                self._seen_events.add(stamp)
                if self._last_collect is None or e.get("type") != "Warning":
                    continue  # first pass is history; only warnings are signals
                obj = e.get("involvedObject", {})
                svc = pod_owner.get(obj.get("name")) or (self._key(ns, obj["name"]) if obj.get("name") in
                                                        {w["metadata"]["name"] for w in self.workloads_by_key.values()} else None)
                if svc is None:
                    continue
                ts = _when(e.get("lastTimestamp") or e.get("eventTime")) or now
                out.append(LogRecord(ts, svc, "WARN", f"{e.get('reason')}: {e.get('message', '')}".strip(),
                                     f"{e.get('reason')}: <*>"))
        return out

    def _changes(self, now: datetime) -> list[ChangeEvent]:
        out = []
        for key, w in self.workloads_by_key.items():
            c0 = w["spec"]["template"]["spec"]["containers"][0]
            spec = {"image": c0["image"], "replicas": w["spec"].get("replicas", 1),
                    "env": {e["name"]: e.get("value") for e in c0.get("env", []) if "value" in e},
                    "resources": c0.get("resources", {})}
            prev = self._prev_spec.get(key)
            self._prev_spec[key] = spec
            if prev is None:
                continue
            if prev["image"] != spec["image"]:
                out.append(ChangeEvent(now, key, "deploy", f"deploy {key} {image_tag(prev['image'])} -> {image_tag(spec['image'])}",
                                       {"version": image_tag(prev["image"])}, {"version": image_tag(spec["image"])},
                                       "kubernetes"))
            env_diff = {k for k in set(prev["env"]) | set(spec["env"]) if prev["env"].get(k) != spec["env"].get(k)}
            if env_diff or prev["resources"] != spec["resources"]:
                before = {k: prev["env"].get(k) for k in env_diff}
                after = {k: spec["env"].get(k) for k in env_diff}
                if prev["resources"] != spec["resources"]:
                    before["resources"], after["resources"] = prev["resources"], spec["resources"]
                desc = ", ".join(f"{k}: {before[k]} -> {after[k]}" for k in sorted(env_diff)) or "resources changed"
                out.append(ChangeEvent(now, key, "config", f"config {key}: {desc}", before, after, "kubernetes"))
            if prev["replicas"] != spec["replicas"]:
                out.append(ChangeEvent(now, key, "scale", f"scale {key} {prev['replicas']} -> {spec['replicas']}",
                                       {"replicas": prev["replicas"]}, {"replicas": spec["replicas"]}, "kubernetes"))
        return out


# ---------------------------------------------------------------------------------------------- live source
class LiveKubeSource:  # pragma: no cover - exercised against kind, not in unit tests
    """Thin wrapper over the official client. GET requests only."""

    def __init__(self, kubeconfig: str | None = None, context: str | None = None, in_cluster: bool = False):
        from kubernetes import client, config

        api = config.new_client_from_config(config_file=kubeconfig, context=context) if not in_cluster else None
        if in_cluster:
            config.load_incluster_config()
            api = client.ApiClient()
        self.api = api
        self.core = client.CoreV1Api(api)
        self.apps = client.AppsV1Api(api)

    def _plain(self, obj) -> dict:
        return self.api.sanitize_for_serialization(obj)

    def nodes(self):
        return [self._plain(n) for n in self.core.list_node().items]

    def workloads(self, namespace):
        out = []
        for d in self.apps.list_namespaced_deployment(namespace).items:
            out.append({**self._plain(d), "kind": "Deployment"})
        for s in self.apps.list_namespaced_stateful_set(namespace).items:
            out.append({**self._plain(s), "kind": "StatefulSet"})
        return out

    def services(self, namespace):
        return [self._plain(s) for s in self.core.list_namespaced_service(namespace).items]

    def pods(self, namespace):
        return [self._plain(p) for p in self.core.list_namespaced_pod(namespace).items]

    def events(self, namespace):
        return [self._plain(e) for e in self.core.list_namespaced_event(namespace).items]

    def node_stats(self, node):
        import ast
        import json

        try:
            raw = self.core.connect_get_node_proxy_with_path(node, "stats/summary", _request_timeout=3)
        except Exception:
            return None
        if isinstance(raw, dict):
            return raw
        try:
            return json.loads(raw)
        except ValueError:  # some client versions hand back the repr of a dict
            return ast.literal_eval(raw)

    def pod_metrics(self, namespace, pod, port):
        try:
            return self.core.connect_get_namespaced_pod_proxy_with_path(f"{pod}:{port}", namespace, "metrics",
                                                                        _request_timeout=3)
        except Exception:
            return None
