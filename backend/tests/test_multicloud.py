"""Azure and Google Cloud connectors (recorded-shape fixtures) and the multi-cloud join."""

from datetime import UTC, datetime, timedelta

import pytest

from cloudragx.connectors.azure import AzureConnector
from cloudragx.connectors.cloud_common import hostnames
from cloudragx.connectors.gcp import GcpConnector
from cloudragx.connectors.multicloud import MultiCloudConnector

SUB = "00000000-0000-0000-0000-000000000001"
RG = f"/subscriptions/{SUB}/resourceGroups/shop"
NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


class FakeAzure:
    def __init__(self):
        self.calls = []
        self.events = []

    def resources(self):
        return [
            {"id": f"{RG}/providers/Microsoft.Web/sites/orders-api", "name": "orders-api", "type": "Microsoft.Web/sites",
             "kind": "app,linux", "location": "eastus", "tags": {"cloudragx:depends-on": "orders-db,checkout"},
             "properties": {"defaultHostName": "orders-api.azurewebsites.net",
                            "serverFarmId": f"{RG}/providers/Microsoft.Web/serverfarms/plan1",
                            "siteConfig": {"linuxFxVersion": "DOCKER|shop/orders:1.4"}, "state": "Running"}},
            {"id": f"{RG}/providers/Microsoft.Sql/servers/shopsql/databases/orders-db", "name": "orders-db",
             "type": "microsoft.sql/servers/databases", "location": "eastus", "sku": {"name": "S1", "tier": "Standard"},
             "properties": {"maxSizeBytes": 268435456000}},
            {"id": f"{RG}/providers/Microsoft.Sql/servers/shopsql/databases/master", "name": "master",
             "type": "microsoft.sql/servers/databases", "properties": {}},
            {"id": f"{RG}/providers/Microsoft.Cache/Redis/shop-cache", "name": "shop-cache", "type": "Microsoft.Cache/Redis",
             "properties": {"hostName": "shop-cache.redis.cache.windows.net", "redisVersion": "6.0",
                            "sku": {"name": "Standard", "capacity": 1}}},
            {"id": f"{RG}/providers/Microsoft.Network/applicationGateways/edge", "name": "edge",
             "type": "Microsoft.Network/applicationGateways",
             "properties": {"sku": {"name": "Standard_v2", "capacity": 2}, "backendAddressPools": [
                 {"properties": {"backendAddresses": [{"fqdn": "orders-api.azurewebsites.net"}]}}]}},
            {"id": f"/subscriptions/{SUB}/resourceGroups/other/providers/Microsoft.Web/sites/x", "name": "x",
             "type": "Microsoft.Web/sites", "properties": {}},
            {"id": f"{RG}/providers/Microsoft.ContainerService/managedClusters/aks", "name": "aks",
             "type": "Microsoft.ContainerService/managedClusters", "properties": {}},
        ]

    def metrics(self, resource_id, name, aggregation, start, end, interval_s):
        self.calls.append((resource_id.rsplit("/", 1)[-1], name))
        ts = [NOW - timedelta(minutes=i) for i in range(3)]
        vals = {"Requests": 600.0, "Http5xx": 6.0, "HttpResponseTime": 0.12, "CpuPercentage": 40.0, "cpu_percent": 30.0,
                "cachehits": 90.0, "cachemisses": 10.0, "sessions_percent": 25.0}
        return {t: vals[name] for t in ts} if name in vals else {}

    def activity(self, start, end):
        return self.events


class FakeGcp:
    def __init__(self, fail=False):
        self.fail = fail

    def resources(self):
        if self.fail:
            raise ConnectionError("down")
        return [
            {"name": "//run.googleapis.com/projects/shop-prod/locations/us-central1/services/checkout",
             "asset_type": "run.googleapis.com/Service", "display_name": "checkout", "location": "us-central1",
             "labels": {"cloudragx-depends-on": "payments"},
             "resource": {"uri": "https://checkout-abc-uc.a.run.app", "latestReadyRevision": "projects/p/revisions/checkout-00042",
                          "template": {"containers": [{"image": "gcr.io/shop/checkout:7", "env": [
                              {"name": "ORDERS_URL", "value": "https://orders-api.azurewebsites.net/v1"},
                              {"name": "DB_PASSWORD", "value": "s3cret-value"}]}]}}},
            {"name": "//run.googleapis.com/projects/shop-prod/locations/us-central1/services/payments",
             "asset_type": "run.googleapis.com/Service", "display_name": "payments", "location": "us-central1",
             "labels": {}, "resource": {"uri": "https://payments-abc-uc.a.run.app", "latestReadyRevision": "payments-00007"}},
            {"name": "//pubsub.googleapis.com/projects/shop-prod/subscriptions/receipts-sub",
             "asset_type": "pubsub.googleapis.com/Subscription", "display_name": "receipts-sub", "location": "global",
             "labels": {}, "resource": {"topic": "projects/shop-prod/topics/receipts",
                                        "pushConfig": {"pushEndpoint": "https://payments-abc-uc.a.run.app/push"}}},
            {"name": "//compute.googleapis.com/projects/shop-prod/zones/us-central1-a/instances/gke-node-1",
             "asset_type": "compute.googleapis.com/Instance", "display_name": "gke-node-1", "location": "us-central1-a",
             "labels": {"goog-gke-node": ""}, "resource": {}},
            {"name": "//sqladmin.googleapis.com/projects/shop-prod/instances/ledger",
             "asset_type": "sqladmin.googleapis.com/Instance", "display_name": "ledger", "location": "us-central1",
             "labels": {"cloudragx-ignore": "true"}, "resource": {}},
        ]

    def time_series(self, metric_type, resource_filter, aligner, reducer, start, end, period_s):
        if self.fail:
            raise ConnectionError("down")
        ts = [NOW - timedelta(minutes=i) for i in range(3)]
        if metric_type.endswith("request_count"):
            return {t: (0.5 if "5xx" in resource_filter else 10.0) for t in ts}
        if metric_type.endswith("request_latencies"):
            return {t: 80.0 for t in ts}
        if metric_type.endswith("memory/utilizations"):
            return {t: 0.42 for t in ts}
        return {}

    def audit(self, start, end):
        return [{"id": "a1", "time": NOW - timedelta(minutes=1), "method": "google.cloud.run.v2.Services.UpdateService",
                 "resource": "projects/shop-prod/locations/us-central1/services/checkout", "actor": "dev@example.com"},
                {"id": "a2", "time": NOW, "method": "google.cloud.run.v2.Services.GetService", "resource": "x"}]


def test_hostnames_extracts_names_only():
    assert hostnames("Server=tcp:shopsql.database.windows.net,1433;Password=x") == {"shopsql.database.windows.net"}
    assert hostnames("https://checkout-abc-uc.a.run.app/v1?x=1") == {"checkout-abc-uc.a.run.app"}
    assert hostnames("10.0.0.4") == set() and hostnames("plain") == set()


def test_azure_discovery_mapping_and_edges():
    c = AzureConnector(FakeAzure(), SUB, ["shop"])
    inv = c.discover()
    nodes = {n["key"]: n for n in inv["nodes"]}
    assert set(nodes) == {"orders-api", "orders-db", "shop-cache", "edge"}  # master, other RG and AKS skipped
    assert nodes["orders-api"]["kind"] == "service" and nodes["orders-db"]["kind"] == "database"
    assert nodes["shop-cache"]["kind"] == "cache" and nodes["edge"]["kind"] == "api_gateway"
    assert all(n["attrs"]["cloud"] == "azure" for n in nodes.values())
    edges = {(e["src"], e["dst"], e["kind"]) for e in inv["edges"]}
    assert ("edge", "orders-api", "calls") in edges  # Application Gateway backend pool
    assert ("orders-api", "orders-db", "calls") in edges  # declared tag
    assert c.unresolved == [("orders-api", "checkout", "calls")]  # names nothing in Azure: left for multi-cloud
    assert c.endpoints["shopsql.database.windows.net"] == "orders-db"


def test_azure_metrics_and_activity_changes():
    src = FakeAzure()
    c = AzureConnector(src, SUB, ["shop"])
    c.discover()
    metrics, _, changes = c.collect(NOW)
    by = {(m.service, m.metric): m.value for m in metrics}
    assert by[("orders-api", "rps")] == pytest.approx(10.0) and by[("orders-api", "error_rate")] == pytest.approx(0.01)
    assert by[("orders-api", "p95_ms")] == pytest.approx(120.0)
    assert by[("orders-api", "cpu")] == 40.0 and ("plan1", "CpuPercentage") in src.calls  # plan metrics on the site
    assert by[("shop-cache", "hit_rate")] == pytest.approx(0.9)
    assert by[("orders-db", "saturation")] == pytest.approx(0.25)
    assert changes == []
    src.events = [{"id": "e1", "time": NOW, "operation": "Microsoft.Web/sites/slots/slotsswap/action",
                   "resource_id": f"{RG}/providers/Microsoft.Web/sites/orders-api/slots/staging", "caller": "ops@example.com",
                   "status": "Succeeded"},
                  {"id": "e2", "time": NOW, "operation": "Microsoft.Web/sites/read", "resource_id": f"{RG}/x"}]
    _, _, changes = c.collect(NOW + timedelta(minutes=1))
    assert [(ch.service, ch.kind) for ch in changes] == [("orders-api", "deploy")]
    again = c.collect(NOW + timedelta(minutes=2))[0]
    assert all(m.ts > NOW for m in again) or not again  # only new points


def test_gcp_discovery_mapping_edges_and_secrets_dropped():
    c = GcpConnector(FakeGcp(), "shop-prod")
    inv = c.discover()
    nodes = {n["key"]: n for n in inv["nodes"]}
    assert set(nodes) == {"checkout", "payments", "receipts-sub"}  # GKE node and ignored instance skipped
    assert nodes["receipts-sub"]["kind"] == "message_queue" and nodes["payments"]["kind"] == "worker"
    edges = {(e["src"], e["dst"], e["kind"]) for e in inv["edges"]}
    assert ("payments", "receipts-sub", "consumes_from") in edges  # push subscription
    assert ("checkout", "payments", "calls") in edges  # label
    assert c.external_hosts == {"checkout": {"orders-api.azurewebsites.net"}}
    assert "s3cret-value" not in str(inv) and "s3cret-value" not in str(c.resources)
    assert nodes["checkout"]["attrs"]["version"] == "checkout-00042"


def test_gcp_metrics_and_audit():
    c = GcpConnector(FakeGcp(), "shop-prod")
    c.discover()
    metrics, _, changes = c.collect(NOW)
    by = {(m.service, m.metric): m.value for m in metrics}
    assert by[("checkout", "rps")] == 10.0 and by[("checkout", "error_rate")] == pytest.approx(0.05)
    assert by[("checkout", "memory")] == pytest.approx(42.0) and by[("checkout", "p95_ms")] == 80.0
    assert [(ch.service, ch.kind) for ch in changes] == [("checkout", "deploy")]


class FakeAwsMember:
    """Shape of AwsConnector as the multi-cloud join sees it."""

    endpoints = {"shop-alb-123.us-east-1.elb.amazonaws.com": "edge"}
    external_hosts = {"web": {"checkout-abc-uc.a.run.app"}}
    unresolved = [("web", "orders-db", "calls")]
    workloads_by_key = {"edge": {}, "web": {}}

    def discover(self):
        return {"nodes": [{"key": "edge", "kind": "api_gateway", "name": "edge", "attrs": {}},
                          {"key": "web", "kind": "service", "name": "web", "attrs": {}}],
                "edges": [{"src": "edge", "dst": "web", "kind": "calls", "attrs": {}}]}

    def collect(self, now):
        from cloudragx.telemetry.schema import ChangeEvent, MetricPoint

        return [MetricPoint(now, "edge", "rps", 5.0)], [], [ChangeEvent(now, "edge", "config", "x", {}, {}, "aws")]


def test_multicloud_join_renames_and_links_across_clouds():
    mc = MultiCloudConnector({"gcp": GcpConnector(FakeGcp(), "shop-prod"), "aws": FakeAwsMember(),
                              "azure": AzureConnector(FakeAzure(), SUB, ["shop"])},
                             links=[{"src": "receipts-sub", "dst": "orders-db", "kind": "depends_on"}])
    inv = mc.discover()
    keys = {n["key"]: n["attrs"]["cloud"] for n in inv["nodes"]}
    assert keys["edge"] == "aws" and keys["azure:edge"] == "azure"  # AWS keeps its keys; the later cloud is prefixed
    assert keys["checkout"] == "gcp" and keys["orders-db"] == "azure"
    cross = {(e["src"], e["dst"], e["kind"]) for e in inv["edges"] if e["attrs"].get("cross_cloud")}
    assert ("web", "checkout", "calls") in cross  # AWS env value -> Cloud Run URL
    assert ("checkout", "orders-api", "calls") in cross  # Cloud Run env value -> Azure App Service
    assert ("web", "orders-db", "calls") in cross  # AWS tag naming an Azure database
    assert ("orders-api", "checkout", "calls") in cross  # Azure tag naming a Cloud Run service
    assert ("receipts-sub", "orders-db", "depends_on") in cross  # explicit link
    assert ("azure:edge", "orders-api", "calls") in {(e["src"], e["dst"], e["kind"]) for e in inv["edges"]}
    m, _, ch = mc.collect(NOW)
    assert {p.service for p in m} >= {"edge", "checkout", "orders-api"}
    assert any(c.actor == "aws:aws" for c in ch) and mc.summary()["cross_cloud_edges"] == 5


def test_multicloud_keeps_going_when_one_cloud_fails():
    gcp = FakeGcp()
    mc = MultiCloudConnector({"azure": AzureConnector(FakeAzure(), SUB, ["shop"]), "gcp": GcpConnector(gcp, "shop-prod")})
    mc.discover()
    gcp.fail = True
    inv = mc.discover()  # GCP unreachable: its last inventory is kept
    assert "checkout" in {n["key"] for n in inv["nodes"]} and "discover:gcp" in mc.errors
    m, _, _ = mc.collect(NOW)  # GCP metric reads fail one by one inside its connector; Azure still reports
    assert any(p.service == "orders-api" for p in m)


def test_api_creates_multicloud_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDRAGX_DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    from fastapi.testclient import TestClient

    from cloudragx.api.app import create_app
    from cloudragx.api.routers import envs
    from cloudragx.core.config import Settings

    def member(cloud, a):
        return AzureConnector(FakeAzure(), SUB, ["shop"]) if cloud == "azure" else GcpConnector(FakeGcp(), a["project_id"])

    monkeypatch.setattr(envs, "_cloud_member", member)
    app = create_app(Settings())
    with TestClient(app) as c:
        tok = c.post("/api/v1/auth/login", json={"email": "admin@cloudragx.local", "password": "admin12345"}).json()["access_token"]
        h = {"authorization": f"Bearer {tok}"}
        bad = c.post("/api/v1/environments", json={"name": "x", "mode": "observed", "azure": {"subscription_id": SUB},
                                                   "links": [{"src": "a", "dst": "b"}]}, headers=h)
        assert bad.status_code == 422  # links need two clouds
        r = c.post("/api/v1/environments", json={"name": "mc", "mode": "observed", "start": False,
                                                 "azure": {"subscription_id": SUB, "resource_groups": ["shop"]},
                                                 "gcp": {"project_id": "shop-prod"}}, headers=h)
        assert r.status_code == 201, r.text
        env = r.json()
        assert env["multicloud"]["clouds"] == ["azure", "gcp"] and env["multicloud"]["cross_cloud_edges"] >= 2
        app.state.runtimes.get(env["id"]).step(now=NOW)
        g = c.get(f"/api/v1/digital-twin/{env['id']}/graph", headers=h).json()
        clouds = {n["key"]: n["attrs"].get("cloud") for n in g["nodes"]}
        assert clouds["checkout"] == "gcp" and clouds["orders-api"] == "azure"
        assert any(e["attrs"].get("cross_cloud") for e in g["edges"])
