"""Read-only Azure connector (one subscription, optional resource-group filter).

Discovery uses Azure Resource Graph (one query returns every resource with its properties), metrics come from Azure
Monitor, changes from the Activity Log plus discovery diffs. Credentials come from ``DefaultAzureCredential``
(``az login``, a managed identity or environment variables); CloudRAG X never stores them. The identity needs only
the built-in **Reader** and **Monitoring Reader** roles. App settings and connection strings are *not* read (that
needs write-level ``list`` permissions and returns secrets), so dependencies come from Application Gateway backends,
the ``cloudragx:depends-on`` tag and, across clouds, from host names other connectors see.

What becomes what
  App Service / Function app (Microsoft.Web/sites)        service (CPU/memory from its App Service plan)
  Virtual machine                                         service
  Azure SQL database, PostgreSQL flexible server, Cosmos  database
  Azure Cache for Redis                                   cache
  Service Bus namespace                                   message_queue
  Application Gateway, API Management                     api_gateway (calls its backends)
  AKS clusters are left to the Kubernetes connector.

Status: the mapping is tested with recorded-shape fixtures; ``LiveAzureSource`` has not been run against a real
subscription by this project yet (see docs/multicloud.md).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol

from cloudragx.connectors.cloud_common import BaseCloudConnector, CloudResource, host_of


class AzureSource(Protocol):
    def resources(self) -> list[dict]: ...  # Resource Graph rows: id, name, type, kind, location, tags, properties, sku
    def metrics(self, resource_id: str, name: str, aggregation: str, start: datetime, end: datetime,
                interval_s: int) -> dict[datetime, float]: ...
    def activity(self, start: datetime, end: datetime) -> list[dict]: ...  # id, time, operation, resource_id, caller, status


def _m(name, agg, ours, scale=1.0, on="self"):
    return {"name": name, "agg": agg, "ours": ours, "scale": scale, "on": on}


PLANS = {
    "site": [_m("Requests", "Total", "_requests"), _m("Http5xx", "Total", "_errors"),
             _m("HttpResponseTime", "Average", "p95_ms", 1000.0),  # average, not p95: the closest Azure exposes per site
             _m("CpuPercentage", "Average", "cpu", on="plan"), _m("MemoryPercentage", "Average", "memory", on="plan")],
    "vm": [_m("Percentage CPU", "Average", "cpu")],
    "sqldb": [_m("cpu_percent", "Average", "cpu"), _m("storage_percent", "Maximum", "disk"),
              _m("sessions_percent", "Average", "saturation", 0.01), _m("connection_successful", "Total", "_requests"),
              _m("connection_failed", "Total", "_errors")],
    "postgres": [_m("cpu_percent", "Average", "cpu"), _m("memory_percent", "Average", "memory"),
                 _m("storage_percent", "Maximum", "disk"), _m("active_connections", "Average", "db_connections")],
    "cosmos": [_m("TotalRequests", "Count", "_requests"), _m("NormalizedRUConsumption", "Maximum", "saturation", 0.01),
               _m("ServerSideLatency", "Average", "p95_ms")],
    "redis": [_m("percentProcessorTime", "Maximum", "cpu"), _m("usedmemorypercentage", "Maximum", "memory"),
              _m("cachehits", "Total", "_hits"), _m("cachemisses", "Total", "_misses")],
    "servicebus": [_m("ActiveMessages", "Average", "queue_depth"), _m("IncomingRequests", "Total", "_requests"),
                   _m("ServerErrors", "Total", "_errors")],
    "appgw": [_m("TotalRequests", "Total", "_requests"), _m("FailedRequests", "Total", "_errors"),
              _m("ApplicationGatewayTotalTime", "Average", "p95_ms")],
    "apim": [_m("Requests", "Total", "_requests"), _m("Duration", "Average", "p95_ms")],
}

# Activity Log write operations -> change kinds (lower case; the log mixes cases)
OPERATIONS = {
    "microsoft.web/sites/deployments/write": "deploy", "microsoft.web/sites/extensions/write": "deploy",
    "microsoft.web/sites/slots/slotsswap/action": "deploy", "microsoft.web/sites/slotsswap/action": "deploy",
    "microsoft.web/sites/config/write": "config", "microsoft.web/sites/write": "config",
    "microsoft.web/sites/restart/action": "restart", "microsoft.web/serverfarms/write": "scale",
    "microsoft.sql/servers/databases/write": "config", "microsoft.sql/servers/firewallrules/write": "config",
    "microsoft.dbforpostgresql/flexibleservers/write": "config",
    "microsoft.dbforpostgresql/flexibleservers/configurations/write": "config",
    "microsoft.dbforpostgresql/flexibleservers/restart/action": "restart",
    "microsoft.cache/redis/write": "config", "microsoft.cache/redis/forcereboot/action": "restart",
    "microsoft.documentdb/databaseaccounts/write": "config",
    "microsoft.servicebus/namespaces/queues/write": "config", "microsoft.servicebus/namespaces/write": "config",
    "microsoft.network/applicationgateways/write": "config", "microsoft.apimanagement/service/write": "config",
    "microsoft.compute/virtualmachines/write": "config", "microsoft.compute/virtualmachines/restart/action": "restart",
    "microsoft.network/networksecuritygroups/securityrules/write": "config",
}


class AzureConnector(BaseCloudConnector):
    cloud = "azure"

    def __init__(self, source: AzureSource, subscription_id: str, resource_groups: list[str] | None = None,
                 max_metrics: int = 200):
        super().__init__(source, "", max_metrics)
        self.subscription_id = subscription_id
        self.resource_groups = {g.lower() for g in (resource_groups or [])}

    def _in_scope(self, row: dict) -> bool:
        if not self.resource_groups:
            return True
        rg = str(row.get("resourceGroup") or _rg(row.get("id", ""))).lower()
        return rg in self.resource_groups

    def _resources(self) -> list[CloudResource]:
        out = []
        for row in self.source.resources():
            if not self._in_scope(row):
                continue
            t, p, rid = str(row.get("type", "")).lower(), row.get("properties") or {}, row["id"]
            tags, name, loc = row.get("tags") or {}, row["name"], row.get("location", "")
            sku = row.get("sku") or {}
            base = {"azure_type": t, "region": loc, "resource_group": _rg(rid)}
            if t == "microsoft.web/sites":
                sc = p.get("siteConfig") or {}  # a queue-triggered function app: tag it cloudragx:kind=worker
                out.append(CloudResource(name, "service", "site", {"id": rid, "plan": p.get("serverFarmId")}, {
                    **base, "version": sc.get("linuxFxVersion") or sc.get("windowsFxVersion") or "",
                    "config": {"plan": str(p.get("serverFarmId") or "").rsplit("/", 1)[-1], "state": p.get("state"),
                               "kind": row.get("kind")}, "replicas": (sku or {}).get("capacity")},
                    tags, {h.lower() for h in [p.get("defaultHostName"), *(p.get("hostNames") or [])] if h}))
            elif t == "microsoft.compute/virtualmachines":
                hw = (p.get("hardwareProfile") or {}).get("vmSize")
                out.append(CloudResource(name, "service", "vm", {"id": rid}, {
                    **base, "version": ((p.get("storageProfile") or {}).get("imageReference") or {}).get("version", ""),
                    "config": {"vm_size": hw}, "replicas": 1}, tags))
            elif t == "microsoft.sql/servers/databases":
                if name.lower() == "master":
                    continue
                server = rid.split("/servers/", 1)[1].split("/", 1)[0]
                out.append(CloudResource(name, "database", "sqldb", {"id": rid}, {
                    **base, "version": f"azure-sql {sku.get('name', '')}".strip(),
                    "config": {"sku": sku.get("name"), "tier": sku.get("tier"), "capacity": sku.get("capacity"),
                               "max_size_gb": round((p.get("maxSizeBytes") or 0) / 2**30, 1) or None}},
                    tags, {f"{server}.database.windows.net".lower()}))
            elif t == "microsoft.dbforpostgresql/flexibleservers":
                out.append(CloudResource(name, "database", "postgres", {"id": rid}, {
                    **base, "version": f"postgres {p.get('version', '')}".strip(),
                    "config": {"sku": sku.get("name"), "storage_gb": (p.get("storage") or {}).get("storageSizeGB")}},
                    tags, {h.lower() for h in [p.get("fullyQualifiedDomainName")] if h}))
            elif t == "microsoft.documentdb/databaseaccounts":
                ep = host_of(p.get("documentEndpoint"))
                out.append(CloudResource(name, "database", "cosmos", {"id": rid}, {
                    **base, "version": "cosmos", "config": {"consistency": (p.get("consistencyPolicy") or {}).get("defaultConsistencyLevel")}},
                    tags, {ep} if ep else set()))
            elif t == "microsoft.cache/redis":
                out.append(CloudResource(name, "cache", "redis", {"id": rid}, {
                    **base, "version": f"redis {p.get('redisVersion', '')}".strip(),
                    "config": {"sku": (p.get("sku") or sku).get("name"), "capacity": (p.get("sku") or sku).get("capacity"),
                               "maxmemory_policy": (p.get("redisConfiguration") or {}).get("maxmemory-policy")}},
                    tags, {h.lower() for h in [p.get("hostName")] if h}))
            elif t == "microsoft.servicebus/namespaces":
                ep = host_of(p.get("serviceBusEndpoint"))
                out.append(CloudResource(name, "message_queue", "servicebus", {"id": rid}, {
                    **base, "version": "servicebus", "config": {"sku": sku.get("name")}}, tags, {ep} if ep else set()))
            elif t == "microsoft.network/applicationgateways":
                backends = [a.get("fqdn") or a.get("ipAddress") for pool in p.get("backendAddressPools") or []
                            for a in (pool.get("properties") or {}).get("backendAddresses") or []]
                out.append(CloudResource(name, "api_gateway", "appgw", {"id": rid, "backends": [b for b in backends if b]}, {
                    **base, "version": "", "config": {"sku": (p.get("sku") or {}).get("name"),
                                                      "capacity": (p.get("sku") or {}).get("capacity")}}, tags))
            elif t == "microsoft.apimanagement/service":
                ep = host_of(p.get("gatewayUrl"))
                out.append(CloudResource(name, "api_gateway", "apim", {"id": rid}, {
                    **base, "version": "", "config": {"sku": sku.get("name")}}, tags, {ep} if ep else set()))
        return out

    def _refs(self, r: CloudResource) -> list[str]:
        return list(r.ident.get("backends", []))

    def _plan(self, r: CloudResource) -> list[dict]:
        return PLANS.get(r.rtype, [])

    def _read(self, r: CloudResource, plan: dict, start: datetime, end: datetime) -> dict[datetime, float]:
        target = r.ident.get("plan") if plan["on"] == "plan" else r.ident["id"]
        if not target:
            return {}
        return self.source.metrics(target, plan["name"], plan["agg"], start, end, self.period)

    def _audit(self, start: datetime, end: datetime) -> list[dict]:
        out = []
        for e in self.source.activity(start, end):
            op = str(e.get("operation", "")).lower()
            if op not in OPERATIONS or str(e.get("status", "Succeeded")).lower() not in ("succeeded", "success"):
                continue
            rid = str(e.get("resource_id", ""))
            if self.resource_groups and _rg(rid).lower() not in self.resource_groups:
                continue
            out.append({"id": e.get("id") or f"{op}/{rid}/{e.get('time')}", "time": e["time"], "kind": OPERATIONS[op],
                        "resource": rid, "operation": op.rsplit("/", 2)[-2] + "/" + op.rsplit("/", 1)[-1],
                        "actor": e.get("caller")})
        return out

    def monthly_cost_estimate(self, interval_s: float) -> dict:
        return {"metrics_per_poll": len(self.metric_queries()), "usd_per_month": 0.0,
                "note": "Azure Monitor metric reads and Resource Graph queries are free within API limits"}


def _rg(resource_id: str) -> str:
    parts = str(resource_id).split("/")
    low = [x.lower() for x in parts]
    return parts[low.index("resourcegroups") + 1] if "resourcegroups" in low else ""


# ---------------------------------------------------------------------------------------------- live source
class LiveAzureSource:  # pragma: no cover - needs a subscription; mapping is tested with fixtures
    """Reader + Monitoring Reader only. Imports the Azure SDK lazily: ``uv sync --extra azure``."""

    def __init__(self, subscription_id: str, resource_groups: list[str] | None = None):
        try:
            from azure.identity import DefaultAzureCredential
            from azure.mgmt.monitor import MonitorManagementClient
            from azure.mgmt.resourcegraph import ResourceGraphClient
            from azure.monitor.query import MetricsQueryClient
        except ImportError as e:
            raise RuntimeError("Azure SDK not installed: run `uv sync --extra azure` in backend/") from e
        cred = DefaultAzureCredential(exclude_interactive_browser_credential=True)
        self.sub, self.groups = subscription_id, [g for g in (resource_groups or []) if g]
        self.graph = ResourceGraphClient(cred)
        self.mq = MetricsQueryClient(cred)
        self.mon = MonitorManagementClient(cred, subscription_id)

    def resources(self) -> list[dict]:
        from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions

        q = "Resources | project id, name, type, kind, location, resourceGroup, tags, properties, sku"
        if self.groups:
            names = ", ".join("'" + g.replace("'", "") + "'" for g in self.groups)
            q = f"Resources | where resourceGroup in~ ({names}) | project id, name, type, kind, location, resourceGroup, tags, properties, sku"
        out, skip = [], None
        while True:
            opts = QueryRequestOptions(result_format="objectArray", skip_token=skip, top=1000)
            r = self.graph.resources(QueryRequest(subscriptions=[self.sub], query=q, options=opts))
            out += list(r.data or [])
            skip = r.skip_token
            if not skip:
                return out

    def metrics(self, resource_id, name, aggregation, start, end, interval_s):
        from azure.monitor.query import MetricAggregationType

        agg = {"Total": MetricAggregationType.TOTAL, "Average": MetricAggregationType.AVERAGE,
               "Maximum": MetricAggregationType.MAXIMUM, "Minimum": MetricAggregationType.MINIMUM,
               "Count": MetricAggregationType.COUNT}[aggregation]
        r = self.mq.query_resource(resource_id, metric_names=[name], timespan=(start, end),
                                   granularity=timedelta(seconds=interval_s), aggregations=[agg])
        out = {}
        for m in r.metrics:
            for ts in m.timeseries:
                for d in ts.data:
                    v = getattr(d, aggregation.lower(), None)
                    if v is not None:
                        out[d.timestamp] = out.get(d.timestamp, 0.0) + float(v) if aggregation in ("Total", "Count") else float(v)
        return out

    def activity(self, start, end):
        flt = f"eventTimestamp ge '{start.isoformat()}' and eventTimestamp le '{end.isoformat()}'"
        sel = "eventTimestamp,operationName,resourceId,caller,status,eventDataId"
        out = []
        for e in self.mon.activity_logs.list(filter=flt, select=sel):
            out.append({"id": e.event_data_id, "time": e.event_timestamp, "operation": e.operation_name.value if e.operation_name else "",
                        "resource_id": e.resource_id, "caller": e.caller, "status": e.status.value if e.status else ""})
        return out
