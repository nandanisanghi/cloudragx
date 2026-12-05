"""One digital twin across clouds: joins the AWS, Azure and GCP connectors of one environment.

* Discovery: each cloud's inventory is merged; every node carries ``attrs.cloud``. A key already used by an earlier
  cloud (order: aws, azure, gcp) is prefixed (``azure:orders``), so AWS keys never change and the AWS actuator keeps
  working on them.
* Cross-cloud edges (``attrs.cross_cloud = true``) come from three places:
    1. host names: a resource whose settings point at a host another cloud's resource answers on
       (e.g. an AWS Lambda env value naming ``orders.database.windows.net``) -> ``calls`` (or ``publishes_to`` a queue)
    2. declared dependencies that name no resource in their own cloud (tag ``cloudragx:depends-on=orders-db``)
    3. explicit ``links`` in the environment config: ``[{"src": "checkout", "dst": "orders-db", "kind": "calls"}]``
  OpenTelemetry traces add more edges on top (``add_traced_dependencies``), and they cross clouds naturally.
* Collection: every cloud is polled; a cloud that fails this round is reported in ``errors`` while the others keep
  feeding the twin (one provider outage must not blind the whole platform).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

CLOUD_ORDER = ("aws", "azure", "gcp")


class MultiCloudConnector:
    def __init__(self, members: dict[str, object], links: list[dict] | None = None):
        self.members = {c: members[c] for c in CLOUD_ORDER if c in members}
        self.links = list(links or [])
        self.key_map: dict[tuple[str, str], str] = {}  # (cloud, native key) -> twin key
        self.owner: dict[str, tuple[str, str]] = {}  # twin key -> (cloud, native key)
        self.workloads_by_key: dict[str, dict] = {}
        self.cross_edges: list[dict] = []
        self.errors: dict[str, str] = {}
        self._last: dict[str, dict] = {}

    @property
    def clouds(self) -> list[str]:
        return list(self.members)

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict:
        nodes, edges = [], []
        key_map: dict[tuple[str, str], str] = {}
        self.errors = {k: v for k, v in self.errors.items() if not k.startswith("discover:")}
        for cloud, conn in self.members.items():
            try:
                inv = conn.discover()
                self._last[cloud] = inv
            except Exception as e:  # keep the last good inventory of a cloud that is unreachable right now
                self.errors[f"discover:{cloud}"] = f"{type(e).__name__}"
                inv = self._last.get(cloud)
                if inv is None:
                    continue
            used = {v for v in key_map.values()}
            for n in inv["nodes"]:
                key = n["key"] if n["key"] not in used else f"{cloud}:{n['key']}"
                key_map[(cloud, n["key"])] = key
                nodes.append({**n, "key": key, "name": n.get("name", n["key"]),
                              "attrs": {**n.get("attrs", {}), "cloud": cloud}})
            for e in inv["edges"]:
                a, b = key_map.get((cloud, e["src"])), key_map.get((cloud, e["dst"]))
                if a and b:
                    edges.append({**e, "src": a, "dst": b})
        self.key_map = key_map
        self.owner = {v: k for k, v in key_map.items()}
        self.cross_edges = self._cross_edges()
        edges += self.cross_edges
        self.workloads_by_key = {}
        for cloud, conn in self.members.items():
            for k, w in getattr(conn, "workloads_by_key", {}).items():
                if (cloud, k) in key_map:
                    self.workloads_by_key[key_map[(cloud, k)]] = {**w, "cloud": cloud}
        return {"nodes": nodes, "edges": edges}

    def _cross_edges(self) -> list[dict]:
        out: dict[tuple, dict] = {}
        kinds = {}
        for cloud in self.members:
            for n in self._last.get(cloud, {}).get("nodes", []):
                kinds[self.key_map.get((cloud, n["key"]))] = n.get("kind")

        def add(src, dst, kind, **attrs):
            if src and dst and src != dst:
                out[(src, dst, kind)] = {"src": src, "dst": dst, "kind": kind,
                                         "attrs": {"fanout": 1.0, "cross_cloud": True, **attrs}}

        for cloud, conn in self.members.items():
            # 1. host names one cloud references and another cloud serves
            for key, hosts in (getattr(conn, "external_hosts", None) or {}).items():
                src = self.key_map.get((cloud, key))
                for h in hosts:
                    for other, oconn in self.members.items():
                        if other == cloud:
                            continue
                        eps = getattr(oconn, "endpoints", None) or {}
                        dk = eps.get(h) or next((k for ep, k in eps.items() if h.endswith("." + ep)), None)
                        dst = self.key_map.get((other, dk)) if dk else None
                        if dst:
                            add(src, dst, "publishes_to" if kinds.get(dst) == "message_queue" else "calls",
                                inferred="endpoint", host=h)
            # 2. declared dependencies on names outside their own cloud ("orders-db" or "azure:orders-db")
            for key, name, kind in getattr(conn, "unresolved", None) or []:
                src = self.key_map.get((cloud, key))
                dst = name if name in self.owner else next(
                    (self.key_map[(o, name)] for o in self.members if o != cloud and (o, name) in self.key_map), None)
                add(src, dst, kind, declared=True)
        # 3. explicit links from the environment config
        for link in self.links:
            if link.get("src") in self.owner and link.get("dst") in self.owner:
                add(link["src"], link["dst"], link.get("kind") or "calls", declared="config")
        return list(out.values())

    # ------------------------------------------------------------------ signals
    def collect(self, now: datetime | None = None):
        now = now or datetime.now(UTC)
        metrics, logs, changes = [], [], []
        ok = 0
        for cloud, conn in self.members.items():
            try:
                m, lg, ch = conn.collect(now)
            except Exception as e:
                self.errors[f"collect:{cloud}"] = f"{type(e).__name__}: {e}"[:200]
                continue
            self.errors.pop(f"collect:{cloud}", None)
            ok += 1
            rename = lambda k, c=cloud: self.key_map.get((c, k), k)  # noqa: E731
            metrics += [replace(p, service=rename(p.service)) for p in m]
            logs += [replace(r, service=rename(r.service)) for r in lg]
            changes += [replace(c, service=rename(c.service), actor=f"{cloud}:{c.actor}") for c in ch]
        if not ok and self.members:
            raise RuntimeError("no cloud could be read: " + "; ".join(f"{k}={v}" for k, v in self.errors.items()))
        return metrics, logs, changes

    def monthly_cost_estimate(self, interval_s: float) -> dict:
        per = {c: conn.monthly_cost_estimate(interval_s) for c, conn in self.members.items()
               if hasattr(conn, "monthly_cost_estimate")}
        return {"usd_per_month": round(sum(p.get("usd_per_month", 0.0) for p in per.values()), 2),
                "metrics_per_poll": sum(p.get("metrics_per_poll", 0) for p in per.values()), "per_cloud": per,
                "note": "sum of the per-cloud estimates"}

    def summary(self) -> dict:
        counts: dict[str, int] = {}
        for cloud, _ in self.owner.values():
            counts[cloud] = counts.get(cloud, 0) + 1
        return {"clouds": self.clouds, "resources": counts, "cross_cloud_edges": len(self.cross_edges),
                "errors": dict(self.errors)}
