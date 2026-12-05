"""Shared machinery for the Azure and GCP connectors (the AWS connector predates it and keeps its own).

A cloud connector has three parts:
  * a *source*: the only code that calls the provider, read-only (list resources, read metrics, read the audit log)
  * a *mapping*: provider resource -> twin node kind, metric plan, endpoints, edges
  * this base class: discovery bookkeeping, metric normalisation, discovery-diff changes and audit changes

Metric plans name our metrics directly (cpu, memory, p95_ms, ...) or use helper series that are combined here:
``_requests``/``_errors`` (counts per period) -> rps and error_rate, ``_rps``/``_err_ps`` (per-second rates) -> rps and
error_rate, ``_hits``/``_misses`` -> hit_rate.

Cross-cloud dependencies: every connector exposes ``endpoints`` (host names its resources answer on) and
``external_hosts`` (host names its resources' settings point at that it could not resolve itself) plus
``unresolved`` declared dependencies. ``MultiCloudConnector`` joins them into cross-cloud edges.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint

KNOWN_KINDS = {"api_gateway", "service", "worker", "database", "cache", "message_queue", "external_api"}
BACKFILL = timedelta(hours=3)
HOST_RE = re.compile(r"(?<![\w.-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}[a-z]{2,24})(?![\w-])", re.I)


def hostnames(text) -> set[str]:
    """Host names inside a string (URLs, connection strings, bare hosts). Only the names are kept."""
    return {m.lower().rstrip(".") for m in HOST_RE.findall(str(text or ""))}


def host_of(url: str | None) -> str | None:
    hs = hostnames(url)
    return next(iter(sorted(hs)), None)


@dataclass
class CloudResource:
    key: str
    kind: str
    rtype: str
    ident: dict
    attrs: dict
    tags: dict = field(default_factory=dict)
    endpoints: set = field(default_factory=set)


class BaseCloudConnector:
    cloud = "cloud"
    period = 60
    depends_tag = "cloudragx:depends-on"
    kind_tag = "cloudragx:kind"
    ignore_tag = "cloudragx:ignore"
    list_sep = ","

    def __init__(self, source, region: str = "", max_metrics: int = 200):
        self.source, self.region, self.max_metrics = source, region, max_metrics
        self.resources: dict[str, CloudResource] = {}
        self.workloads_by_key: dict[str, dict] = {}
        self.endpoints: dict[str, str] = {}
        self.external_hosts: dict[str, set[str]] = {}
        self.unresolved: list[tuple[str, str, str]] = []  # declared (src, dst name, kind) not found in this cloud
        self._prev: dict[str, dict] = {}
        self._last_ts: dict[tuple[str, str], datetime] = {}
        self._seen_audit: set[str] = set()
        self._last_collect: datetime | None = None

    # ------------------------------------------------------------------ to implement
    def _resources(self) -> list[CloudResource]:
        raise NotImplementedError

    def _edges(self, res: dict[str, CloudResource]) -> list[tuple[str, str, str, dict]]:
        return []

    def _refs(self, r: CloudResource) -> list[str]:
        """Strings (env values, backend addresses) to scan for host names; values are dropped after the scan."""
        return []

    def _plan(self, r: CloudResource) -> list[dict]:
        return []

    def _read(self, r: CloudResource, plan: dict, start: datetime, end: datetime) -> dict[datetime, float]:
        raise NotImplementedError

    def _audit(self, start: datetime, end: datetime) -> list[dict]:
        """[{"id", "time", "kind", "resource", "operation", "actor"}] write events already mapped to change kinds."""
        return []

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict:
        res: dict[str, CloudResource] = {}
        for r in self._resources():
            if str(r.tags.get(self.ignore_tag, "")).lower() == "true":
                continue
            if r.tags.get(self.kind_tag) in KNOWN_KINDS:
                r.kind = r.tags[self.kind_tag]
            if r.key in res:
                r.key = f"{r.key}-{r.rtype}"
            res[r.key] = r
        self.endpoints = {h: k for k, r in res.items() for h in r.endpoints}
        edges: dict[tuple, dict] = {}

        def edge(a, b, kind, **attrs):
            if a in res and b in res and a != b:
                edges[(a, b, kind)] = {"src": a, "dst": b, "kind": kind, "attrs": {"fanout": 1.0, **attrs}}

        for a, b, kind, attrs in self._edges(res):
            edge(a, b, kind, **attrs)
        self.external_hosts = {}
        for k, r in res.items():
            for text in self._refs(r):
                for h in hostnames(text):
                    dst = self._resolve_host(h)
                    if dst and dst != k:
                        edge(k, dst, "publishes_to" if res[dst].kind == "message_queue" else "calls", inferred="endpoint")
                    elif not dst:
                        self.external_hosts.setdefault(k, set()).add(h)
        self.unresolved = []
        for k, r in res.items():
            for item in str(r.tags.get(self.depends_tag) or "").replace(" ", "").split(self.list_sep):
                if not item:
                    continue
                dst, _, ek = item.partition(":")
                if dst in res:
                    edge(k, dst, ek or "calls", declared=True)
                else:
                    self.unresolved.append((k, dst, ek or "calls"))
        self.resources = res
        self.workloads_by_key = {k: {"rtype": r.rtype} for k, r in res.items()}
        nodes = [{"key": k, "kind": r.kind, "name": k, "origin": "observed",
                  "attrs": {**r.attrs, "cloud": self.cloud, "region": r.attrs.get("region") or self.region,
                            "criticality": _float(r.tags.get("cloudragx:criticality"), 0.5)}}
                 for k, r in res.items()]
        return {"nodes": nodes, "edges": list(edges.values())}

    def _resolve_host(self, h: str) -> str | None:
        if h in self.endpoints:
            return self.endpoints[h]
        return next((k for ep, k in self.endpoints.items() if h.endswith("." + ep)), None)

    # ------------------------------------------------------------------ cost
    def metric_queries(self) -> list[tuple[str, dict]]:
        out = [(k, p) for k, r in self.resources.items() for p in self._plan(r)]
        return out[: self.max_metrics]

    # ------------------------------------------------------------------ signals
    def collect(self, now: datetime | None = None) -> tuple[list[MetricPoint], list[LogRecord], list[ChangeEvent]]:
        now = now or datetime.now(UTC)
        first = self._last_collect is None
        start = now - BACKFILL if first else min(self._last_collect - timedelta(minutes=5), now - timedelta(minutes=5))
        raw: dict[str, dict[str, dict[datetime, float]]] = {}
        for key, plan in self.metric_queries():
            try:
                pts = self._read(self.resources[key], plan, start, now)
            except Exception:  # one missing metric must not stop the others
                pts = {}
            scale = plan.get("scale", 1.0)
            raw.setdefault(key, {})[plan["ours"]] = {_utc(ts): v * scale for ts, v in pts.items() if v is not None}
        metrics = self._fresh([p for key, series in raw.items() for p in derive(key, series, self.period)])
        changes = self._diff_changes(now) + self._audit_changes(start if not first else now - timedelta(minutes=30), now)
        self._last_collect = now
        return metrics, [], changes

    def _fresh(self, points: list[MetricPoint]) -> list[MetricPoint]:
        out = []
        for p in sorted(points, key=lambda p: p.ts):
            k = (p.service, p.metric)
            if k in self._last_ts and p.ts <= self._last_ts[k]:
                continue
            self._last_ts[k] = p.ts
            out.append(MetricPoint(p.ts, p.service, p.metric, round(float(p.value), 5)))
        return out

    def _diff_changes(self, now: datetime) -> list[ChangeEvent]:
        out = []
        for k, r in self.resources.items():
            cur = {"version": r.attrs.get("version"), "config": r.attrs.get("config"), "replicas": r.attrs.get("replicas")}
            prev = self._prev.get(k)
            self._prev[k] = cur
            if prev is None:
                continue
            if prev["version"] != cur["version"]:
                out.append(ChangeEvent(now, k, "deploy", f"deploy {k} {prev['version']} -> {cur['version']}",
                                       {"version": prev["version"]}, {"version": cur["version"]}, self.cloud))
            if prev["config"] != cur["config"]:
                pc, cc = prev["config"] or {}, cur["config"] or {}
                diff = sorted(x for x in set(pc) | set(cc) if pc.get(x) != cc.get(x))
                out.append(ChangeEvent(now, k, "config", f"config {k}: " + ", ".join(f"{x}: {pc.get(x)} -> {cc.get(x)}" for x in diff),
                                       {x: pc.get(x) for x in diff}, {x: cc.get(x) for x in diff}, self.cloud))
            if prev["replicas"] != cur["replicas"] and cur["replicas"] is not None:
                out.append(ChangeEvent(now, k, "scale", f"scale {k} {prev['replicas']} -> {cur['replicas']}",
                                       {"replicas": prev["replicas"]}, {"replicas": cur["replicas"]}, self.cloud))
        return out

    def _audit_changes(self, start: datetime, end: datetime) -> list[ChangeEvent]:
        out = []
        for e in self._audit(start, end):
            if e["id"] in self._seen_audit:
                continue
            self._seen_audit.add(e["id"])
            rid = str(e.get("resource") or "").lower()
            targets = [k for k, r in self.resources.items()
                       if rid and (rid == str(r.ident.get("id", "")).lower() or rid.startswith(str(r.ident.get("id", "~")).lower() + "/")
                                   or rid.endswith("/" + k.lower()))]
            for k in targets:
                out.append(ChangeEvent(_utc(e["time"]), k, e["kind"], f"{e['operation']} on {k} ({self.cloud} audit log)",
                                       {}, {"operation": e["operation"]}, str(e.get("actor") or "unknown")[:120]))
        return out


def derive(key: str, s: dict[str, dict[datetime, float]], period: float) -> list[MetricPoint]:
    out: list[MetricPoint] = []
    req, err = s.get("_requests"), s.get("_errors", {})
    if req:
        for ts, n in req.items():
            out.append(MetricPoint(ts, key, "rps", n / period))
            out.append(MetricPoint(ts, key, "error_rate", min(1.0, err.get(ts, 0.0) / n) if n else 0.0))
    rps, eps = s.get("_rps"), s.get("_err_ps", {})
    if rps:
        for ts, r in rps.items():
            out.append(MetricPoint(ts, key, "rps", r))
            out.append(MetricPoint(ts, key, "error_rate", min(1.0, eps.get(ts, 0.0) / r) if r else 0.0))
    hits, misses = s.get("_hits"), s.get("_misses", {})
    if hits:
        for ts, h in hits.items():
            tot = h + misses.get(ts, 0.0)
            if tot:
                out.append(MetricPoint(ts, key, "hit_rate", h / tot))
    for m, series in s.items():
        if not m.startswith("_") and not (m == "rps" and (req or rps)):
            out += [MetricPoint(ts, key, m, v) for ts, v in series.items()]
    return out


def _utc(ts) -> datetime:
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _float(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default
