"""What traces add to an observed environment.

* Dependencies: every caller -> callee pair seen in client spans becomes a ``calls`` edge. Edges also found in
  config get ``traced: True``; edges only traces reveal get ``source: traces``.
* Services outside the watched cluster: a callee that is not a discovered workload (a SaaS API, a service in an
  unwatched namespace) becomes an ``external_api`` node, so a third-party failure can be named as the root cause.
* Metrics where there are none: rps / error_rate / p95_ms for external services (from their callers' client spans)
  and for workloads that publish no Prometheus metrics (from their own server spans). These are marked as derived
  from traces. With sampling, rps is the *sampled* rate: a relative signal, not an absolute one.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from cloudragx.telemetry.schema import MetricPoint

EDGE_WINDOW = timedelta(minutes=15)
RED_WINDOW = timedelta(seconds=30)
MIN_SPANS = 5  # fewer spans than this in the window is too noisy to report


def add_traced_dependencies(store, env_id: str, now: datetime, inventory: dict) -> dict:
    nodes = list(inventory["nodes"])
    known = {n["key"] for n in nodes}
    edges = {(e["src"], e["dst"], e["kind"]): dict(e) for e in inventory["edges"]}
    for r in store.call_stats(env_id, now - EDGE_WINDOW, now):
        a, b = r["caller"], r["callee"]
        if a not in known or not b or a == b:
            continue  # only edges from things we can see; ignore self-calls
        if b not in known:
            nodes.append({"key": b, "kind": "external_api", "name": b, "origin": "inferred",
                          "attrs": {"external": True, "discovered_from": "traces", "criticality": 0.7}})
            known.add(b)
        k = (a, b, "calls")
        if k in edges:
            edges[k] = {**edges[k], "attrs": {**edges[k].get("attrs", {}), "traced": True}}
        else:
            edges[k] = {"src": a, "dst": b, "kind": "calls", "attrs": {"fanout": 1.0, "source": "traces"}}
    return {"nodes": nodes, "edges": list(edges.values())}


def trace_metrics(store, env_id: str, now: datetime, workloads: set[str], instrumented: set[str]) -> list[MetricPoint]:
    rows = store.span_red(env_id, now - RED_WINDOW, now)
    secs = RED_WINDOW.total_seconds()
    out: list[MetricPoint] = []
    ext: dict[str, list[dict]] = {}
    for r in rows:
        if r["peer"] and r["peer"] not in workloads:
            ext.setdefault(r["peer"], []).append(r)
        elif not r["peer"] and r["service"] in workloads and r["service"] not in instrumented and r["count"] >= MIN_SPANS:
            out += _red(now, r["service"], r["count"], r["errors"], r["p95_ms"], secs)
    for peer, rs in ext.items():
        n = sum(r["count"] for r in rs)
        if n >= MIN_SPANS:
            out += _red(now, peer, n, sum(r["errors"] for r in rs), max(r["p95_ms"] for r in rs), secs)
    return out


def _red(now, service, n, errors, p95, secs) -> list[MetricPoint]:
    return [MetricPoint(now, service, "rps", round(n / secs, 3)),
            MetricPoint(now, service, "error_rate", round(errors / n, 5)),
            MetricPoint(now, service, "p95_ms", round(p95, 3))]
