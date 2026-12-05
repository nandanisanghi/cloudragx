"""Read-only Google Cloud connector (one project).

Discovery uses Cloud Asset Inventory (one search returns every resource with its full configuration), metrics come
from Cloud Monitoring and changes from Cloud Audit Logs (Admin Activity) plus discovery diffs. Credentials come from
Application Default Credentials (``gcloud auth application-default login``, a service account or workload identity);
CloudRAG X never stores them. The identity needs only **Cloud Asset Viewer**, **Monitoring Viewer** and
**Logs Viewer** (``roles/cloudasset.viewer``, ``roles/monitoring.viewer``, ``roles/logging.viewer``).

What becomes what
  Cloud Run service, Cloud Function (gen 1)   service (worker when it consumes a Pub/Sub subscription)
  Compute Engine instance (not a GKE node)    service
  Cloud SQL instance                          database
  Memorystore for Redis                       cache
  Pub/Sub subscription                        message_queue (push subscriptions call their endpoint)
  API Gateway gateway                         api_gateway
  GKE clusters are left to the Kubernetes connector.
Dependencies: host names in Cloud Run / Cloud Function environment values (scanned, never stored), push endpoints,
event triggers, and the label ``cloudragx-depends-on`` (GCP labels allow no commas or colons: separate names with
``__``, e.g. ``orders-db__payments``). Label ``cloudragx-kind`` overrides the kind, ``cloudragx-ignore=true`` skips.

Status: the mapping is tested with recorded-shape fixtures; ``LiveGcpSource`` has not been run against a real
project by this project yet (see docs/multicloud.md).
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from cloudragx.connectors.cloud_common import BaseCloudConnector, CloudResource, host_of

ASSET_TYPES = ("run.googleapis.com/Service", "cloudfunctions.googleapis.com/CloudFunction", "compute.googleapis.com/Instance",
               "sqladmin.googleapis.com/Instance", "redis.googleapis.com/Instance", "pubsub.googleapis.com/Subscription",
               "apigateway.googleapis.com/Gateway")


class GcpSource(Protocol):
    def resources(self) -> list[dict]: ...  # {"name", "asset_type", "display_name", "location", "labels", "resource"}
    def time_series(self, metric_type: str, resource_filter: str, aligner: str, reducer: str | None,
                    start: datetime, end: datetime, period_s: int) -> dict[datetime, float]: ...
    def audit(self, start: datetime, end: datetime) -> list[dict]: ...  # id, time, method, resource, actor


def _m(metric, aligner, ours, scale=1.0, reducer="REDUCE_SUM", extra=""):
    return {"metric": metric, "aligner": aligner, "reducer": reducer, "ours": ours, "scale": scale, "extra": extra}


PLANS = {
    "run": [_m("run.googleapis.com/request_count", "ALIGN_RATE", "_rps"),
            _m("run.googleapis.com/request_count", "ALIGN_RATE", "_err_ps", extra='metric.labels.response_code_class="5xx"'),
            _m("run.googleapis.com/request_latencies", "ALIGN_PERCENTILE_95", "p95_ms", reducer="REDUCE_MAX"),
            _m("run.googleapis.com/container/cpu/utilizations", "ALIGN_PERCENTILE_50", "cpu", 100.0, "REDUCE_MEAN"),
            _m("run.googleapis.com/container/memory/utilizations", "ALIGN_PERCENTILE_50", "memory", 100.0, "REDUCE_MEAN"),
            _m("run.googleapis.com/container/instance_count", "ALIGN_MEAN", "replicas")],
    "function": [_m("cloudfunctions.googleapis.com/function/execution_count", "ALIGN_RATE", "_rps"),
                 _m("cloudfunctions.googleapis.com/function/execution_count", "ALIGN_RATE", "_err_ps",
                    extra='metric.labels.status!="ok"'),
                 _m("cloudfunctions.googleapis.com/function/execution_times", "ALIGN_PERCENTILE_95", "p95_ms", 1e-6,
                    "REDUCE_MAX")],
    "gce": [_m("compute.googleapis.com/instance/cpu/utilization", "ALIGN_MEAN", "cpu", 100.0, "REDUCE_MEAN")],
    "sql": [_m("cloudsql.googleapis.com/database/cpu/utilization", "ALIGN_MEAN", "cpu", 100.0, "REDUCE_MEAN"),
            _m("cloudsql.googleapis.com/database/memory/utilization", "ALIGN_MEAN", "memory", 100.0, "REDUCE_MEAN"),
            _m("cloudsql.googleapis.com/database/disk/utilization", "ALIGN_MEAN", "disk", 100.0, "REDUCE_MEAN"),
            _m("cloudsql.googleapis.com/database/network/connections", "ALIGN_MEAN", "db_connections")],
    "redis": [_m("redis.googleapis.com/stats/memory/usage_ratio", "ALIGN_MEAN", "memory", 100.0, "REDUCE_MEAN"),
              _m("redis.googleapis.com/stats/cache_hit_ratio", "ALIGN_MEAN", "hit_rate", 1.0, "REDUCE_MEAN")],
    "subscription": [_m("pubsub.googleapis.com/subscription/num_undelivered_messages", "ALIGN_MEAN", "queue_depth")],
    "gateway": [_m("apigateway.googleapis.com/proxy/request_count", "ALIGN_RATE", "_rps"),
                _m("apigateway.googleapis.com/proxy/request_count", "ALIGN_RATE", "_err_ps",
                   extra='metric.labels.response_code_class="5xx"'),
                _m("apigateway.googleapis.com/proxy/request_latencies", "ALIGN_PERCENTILE_95", "p95_ms", reducer="REDUCE_MAX")],
}

# Admin Activity audit-log methods -> change kinds
METHODS = {
    "google.cloud.run.v1.Services.ReplaceService": "deploy", "google.cloud.run.v2.Services.UpdateService": "deploy",
    "google.cloud.functions.v1.CloudFunctionsService.UpdateFunction": "deploy",
    "cloudsql.instances.update": "config", "cloudsql.instances.patch": "config", "cloudsql.instances.restart": "restart",
    "google.cloud.redis.v1.CloudRedis.UpdateInstance": "config",
    "google.pubsub.v1.Subscriber.UpdateSubscription": "config",
    "google.cloud.apigateway.v1.ApiGatewayService.UpdateGateway": "config",
    "v1.compute.instances.setMachineType": "config", "v1.compute.instances.reset": "restart",
    "v1.compute.instances.stop": "config", "v1.compute.firewalls.patch": "config", "v1.compute.firewalls.insert": "config",
}


class GcpConnector(BaseCloudConnector):
    cloud = "gcp"
    depends_tag, kind_tag, ignore_tag, list_sep = "cloudragx-depends-on", "cloudragx-kind", "cloudragx-ignore", "__"

    def __init__(self, source: GcpSource, project_id: str, max_metrics: int = 200):
        super().__init__(source, "", max_metrics)
        self.project_id = project_id

    def _resources(self) -> list[CloudResource]:
        out = []
        for a in self.source.resources():
            t, d = a.get("asset_type", ""), a.get("resource") or {}
            labels, loc = a.get("labels") or {}, a.get("location", "")
            name = a.get("display_name") or a["name"].rsplit("/", 1)[-1]
            base = {"gcp_type": t, "region": loc}
            ident = {"id": a["name"].lstrip("/").split("/", 1)[-1], "name": name, "location": loc}
            if t == "run.googleapis.com/Service":
                tmpl = d.get("template") or (d.get("spec") or {}).get("template", {}).get("spec") or {}
                containers = tmpl.get("containers") or []
                status = d.get("status") or {}
                rev = d.get("latestReadyRevision") or status.get("latestReadyRevisionName") or ""
                url = d.get("uri") or status.get("url")
                ident["env"] = [e.get("value", "") for c in containers for e in c.get("env") or []]
                out.append(CloudResource(name, "service", "run", ident, {
                    **base, "version": rev.rsplit("/", 1)[-1] or ",".join(c.get("image", "") for c in containers),
                    "config": {"image": ",".join(sorted(c.get("image", "") for c in containers)),
                               "max_instances": (tmpl.get("scaling") or {}).get("maxInstanceCount"),
                               "env_vars": sorted(e.get("name", "") for c in containers for e in c.get("env") or [])}},
                    labels, {h for h in [host_of(url)] if h}))
            elif t == "cloudfunctions.googleapis.com/CloudFunction":
                trig = d.get("eventTrigger") or {}
                ident["env"] = list((d.get("environmentVariables") or {}).values())
                ident["trigger"] = trig.get("resource", "")
                out.append(CloudResource(name, "worker" if trig else "service", "function", ident, {
                    **base, "version": str(d.get("versionId") or d.get("buildId") or ""),
                    "config": {"runtime": d.get("runtime"), "memory_mb": d.get("availableMemoryMb"),
                               "timeout": d.get("timeout"), "max_instances": d.get("maxInstances")}},
                    labels, {h for h in [host_of((d.get("httpsTrigger") or {}).get("url"))] if h}))
            elif t == "compute.googleapis.com/Instance":
                if "goog-gke-node" in labels:
                    continue
                ident["instance_id"] = str(d.get("id", ""))
                out.append(CloudResource(name, "service", "gce", ident, {
                    **base, "version": "", "config": {"machine_type": str(d.get("machineType", "")).rsplit("/", 1)[-1]},
                    "replicas": 1}, labels))
            elif t == "sqladmin.googleapis.com/Instance":
                ips = [ip.get("ipAddress") for ip in d.get("ipAddresses") or [] if ip.get("ipAddress")]
                ident["database_id"] = f"{self.project_id}:{name}"
                out.append(CloudResource(name, "database", "sql", ident, {
                    **base, "version": d.get("databaseVersion", ""),
                    "config": {"tier": (d.get("settings") or {}).get("tier"),
                               "disk_gb": (d.get("settings") or {}).get("dataDiskSizeGb"),
                               "flags": {f.get("name"): f.get("value") for f in (d.get("settings") or {}).get("databaseFlags") or []}}},
                    labels, {x.lower() for x in [d.get("connectionName"), *ips] if x}))
            elif t == "redis.googleapis.com/Instance":
                ident["instance_id"] = ident["id"].split("/", 1)[-1] if ident["id"].startswith("redis") else ident["id"]
                out.append(CloudResource(name, "cache", "redis", ident, {
                    **base, "version": d.get("redisVersion", ""),
                    "config": {"tier": d.get("tier"), "memory_gb": d.get("memorySizeGb"),
                               "maxmemory_policy": (d.get("redisConfigs") or {}).get("maxmemory-policy")}},
                    labels, {x for x in [d.get("host")] if x}))
            elif t == "pubsub.googleapis.com/Subscription":
                ident["push"] = (d.get("pushConfig") or {}).get("pushEndpoint", "")
                ident["topic"] = d.get("topic", "")
                out.append(CloudResource(name, "message_queue", "subscription", ident, {
                    **base, "version": "", "config": {"ack_deadline_s": d.get("ackDeadlineSeconds"),
                                                      "topic": str(d.get("topic", "")).rsplit("/", 1)[-1]}}, labels))
            elif t == "apigateway.googleapis.com/Gateway":
                out.append(CloudResource(name, "api_gateway", "gateway", ident, {
                    **base, "version": str(d.get("apiConfig", "")).rsplit("/", 1)[-1], "config": {}},
                    labels, {x for x in [d.get("defaultHostname")] if x}))
        return out

    def _edges(self, res: dict[str, CloudResource]) -> list[tuple[str, str, str, dict]]:
        out = []
        by_topic: dict[str, list[str]] = {}
        for k, r in res.items():
            if r.rtype == "subscription" and r.ident.get("topic"):
                by_topic.setdefault(r.ident["topic"].rsplit("/", 1)[-1], []).append(k)
        for k, r in res.items():
            if r.rtype == "subscription" and r.ident.get("push"):
                dst = self._resolve_host(host_of(r.ident["push"]) or "")
                if dst:  # the push target consumes this subscription
                    out.append((dst, k, "consumes_from", {"source": "push_subscription"}))
                    res[dst].kind = res[dst].tags.get(self.kind_tag) or "worker"
            if r.rtype == "function" and r.ident.get("trigger"):
                for sub in by_topic.get(r.ident["trigger"].rsplit("/", 1)[-1], []):
                    out.append((k, sub, "consumes_from", {"source": "event_trigger"}))
        return out

    def _refs(self, r: CloudResource) -> list[str]:
        return list(r.ident.pop("env", []))  # values scanned for host names, then dropped

    def _plan(self, r: CloudResource) -> list[dict]:
        return PLANS.get(r.rtype, [])

    def _filter(self, r: CloudResource) -> str:
        i = r.ident
        return {
            "run": f'resource.type="cloud_run_revision" AND resource.labels.service_name="{i["name"]}"',
            "function": f'resource.type="cloud_function" AND resource.labels.function_name="{i["name"]}"',
            "gce": f'resource.type="gce_instance" AND resource.labels.instance_id="{i.get("instance_id", "")}"',
            "sql": f'resource.type="cloudsql_database" AND resource.labels.database_id="{i.get("database_id", "")}"',
            "redis": f'resource.type="redis_instance" AND resource.labels.instance_id="{i.get("instance_id", "")}"',
            "subscription": f'resource.type="pubsub_subscription" AND resource.labels.subscription_id="{i["name"]}"',
            "gateway": f'resource.type="apigateway.googleapis.com/Gateway" AND resource.labels.gateway_id="{i["name"]}"',
        }[r.rtype]

    def _read(self, r: CloudResource, plan: dict, start: datetime, end: datetime) -> dict[datetime, float]:
        flt = self._filter(r) + (f" AND {plan['extra']}" if plan["extra"] else "")
        return self.source.time_series(plan["metric"], flt, plan["aligner"], plan["reducer"], start, end, self.period)

    def _audit(self, start: datetime, end: datetime) -> list[dict]:
        out = []
        for e in self.source.audit(start, end):
            kind = METHODS.get(e.get("method", ""))
            if kind:
                out.append({"id": e["id"], "time": e["time"], "kind": kind, "resource": e.get("resource", ""),
                            "operation": e["method"].rsplit(".", 1)[-1], "actor": e.get("actor")})
        return out

    def monthly_cost_estimate(self, interval_s: float) -> dict:
        return {"metrics_per_poll": len(self.metric_queries()), "usd_per_month": 0.0,
                "note": "Cloud Monitoring read API calls are free; Asset Inventory and Logging reads are within free quotas"}


# ---------------------------------------------------------------------------------------------- live source
class LiveGcpSource:  # pragma: no cover - needs a project; mapping is tested with fixtures
    """Cloud Asset Viewer + Monitoring Viewer + Logs Viewer. Imports the SDK lazily: ``uv sync --extra gcp``."""

    def __init__(self, project_id: str):
        try:
            from google.cloud import asset_v1, logging, monitoring_v3
        except ImportError as e:
            raise RuntimeError("Google Cloud SDK not installed: run `uv sync --extra gcp` in backend/") from e
        self.project = project_id
        self.assets = asset_v1.AssetServiceClient()
        self.mon = monitoring_v3.MetricServiceClient()
        self.logs = logging.Client(project=project_id)
        self._m = monitoring_v3

    def resources(self) -> list[dict]:
        from google.protobuf.json_format import MessageToDict

        out = []
        req = {"scope": f"projects/{self.project}", "asset_types": list(ASSET_TYPES),
               "read_mask": "name,assetType,displayName,location,labels,versionedResources"}
        for r in self.assets.search_all_resources(request=req):
            res = {}
            for vr in r.versioned_resources:
                res = MessageToDict(vr._pb.resource) if hasattr(vr, "_pb") else dict(vr.resource)
            out.append({"name": r.name, "asset_type": r.asset_type, "display_name": r.display_name,
                        "location": r.location, "labels": dict(r.labels), "resource": res})
        return out

    def time_series(self, metric_type, resource_filter, aligner, reducer, start, end, period_s):
        m = self._m
        interval = m.TimeInterval(start_time=start, end_time=end)
        agg = m.Aggregation(alignment_period={"seconds": period_s},
                            per_series_aligner=getattr(m.Aggregation.Aligner, aligner),
                            cross_series_reducer=getattr(m.Aggregation.Reducer, reducer or "REDUCE_NONE"))
        out: dict = {}
        for ts in self.mon.list_time_series(request={"name": f"projects/{self.project}",
                                                     "filter": f'metric.type="{metric_type}" AND {resource_filter}',
                                                     "interval": interval, "aggregation": agg,
                                                     "view": m.ListTimeSeriesRequest.TimeSeriesView.FULL}):
            for p in ts.points:
                v = p.value.double_value or float(p.value.int64_value)
                out[p.interval.end_time] = out.get(p.interval.end_time, 0.0) + v
        return out

    def audit(self, start, end):
        flt = (f'logName="projects/{self.project}/logs/cloudaudit.googleapis.com%2Factivity" '
               f'AND timestamp>="{start.isoformat()}" AND timestamp<="{end.isoformat()}"')
        out = []
        for e in self.logs.list_entries(filter_=flt, page_size=500):
            p = e.payload if isinstance(e.payload, dict) else {}
            out.append({"id": e.insert_id, "time": e.timestamp, "method": p.get("methodName", ""),
                        "resource": p.get("resourceName", ""),
                        "actor": (p.get("authenticationInfo") or {}).get("principalEmail")})
        return out
