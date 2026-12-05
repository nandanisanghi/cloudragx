"""OTLP ingestion, ingest-key auth, trace-derived dependencies and metrics."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from cloudragx.connectors.traces import add_traced_dependencies, trace_metrics
from cloudragx.telemetry.otlp import peer_name, spans_from_json
from cloudragx.telemetry.schema import Span
from cloudragx.telemetry.store import MemoryStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _otlp(service, spans):
    return {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                               "scopeSpans": [{"spans": spans}]}]}


def _span(kind, start_s, dur_ms, url=None, code=200, trace="ab" * 16, sid="01" * 8, parent=""):
    attrs = [{"key": "http.response.status_code", "value": {"intValue": str(code)}}]
    if url:
        attrs.append({"key": "url.full", "value": {"stringValue": url}})
    t0 = int((T0.timestamp() + start_s) * 1e9)
    return {"traceId": trace, "spanId": sid, "parentSpanId": parent, "name": "GET", "kind": kind,
            "startTimeUnixNano": str(t0), "endTimeUnixNano": str(t0 + int(dur_ms * 1e6)), "attributes": attrs,
            "status": {"code": 2 if code >= 500 else 1}}


def test_peer_names():
    assert peer_name({"url.full": "http://order:8080/x"}) == "order"
    assert peer_name({"server.address": "order.shop.svc.cluster.local"}) == "order"
    assert peer_name({"url.full": "http://psp.partners:8080/"}) == "psp"
    assert peer_name({"peer.service": "stripe"}) == "stripe"
    assert peer_name({"server.address": "api.stripe.com"}) == "api.stripe.com"
    assert peer_name({}) == ""


def test_spans_from_json():
    body = _otlp("payment", [_span(2, 0, 12.5), _span(3, 0.001, 8, url="http://psp.partners:8080/", code=503,
                                                     sid="02" * 8, parent="01" * 8),
                             _span("SPAN_KIND_CLIENT", 1, 3, url="http://payment:8080/", sid="03" * 8)])
    sp = spans_from_json(body)
    assert [(s.service, s.peer, s.error) for s in sp] == [("payment", "", False), ("payment", "psp", True),
                                                          ("payment", "", False)]  # a call to itself is not a peer
    assert sp[0].duration_ms == 12.5 and sp[1].parent_id == "01" * 8 and sp[0].start == T0


def test_traced_dependencies_and_external_metrics():
    st = MemoryStore()
    spans = []
    for i in range(30):
        t = T0 + timedelta(seconds=i)
        spans += [Span("t", f"a{i}", "", "order", "GET", t, 5, False, "payment"),
                  Span("t", f"b{i}", "", "payment", "GET", t, 40, i % 3 == 0, "psp"),
                  Span("t", f"c{i}", "", "payment", "GET /", t, 50, False, "")]
    st.write_spans("e", spans)
    now = T0 + timedelta(seconds=30)
    inv = {"nodes": [{"key": "order", "kind": "service"}, {"key": "payment", "kind": "service"}],
           "edges": [{"src": "order", "dst": "payment", "kind": "calls", "attrs": {"inferred": "env"}}]}
    out = add_traced_dependencies(st, "e", now, inv)
    nodes = {n["key"]: n for n in out["nodes"]}
    assert nodes["psp"]["kind"] == "external_api" and nodes["psp"]["attrs"]["discovered_from"] == "traces"
    edges = {(e["src"], e["dst"]): e["attrs"] for e in out["edges"]}
    assert edges[("order", "payment")] == {"inferred": "env", "traced": True}
    assert edges[("payment", "psp")]["source"] == "traces"
    m = {(p.service, p.metric): p.value for p in trace_metrics(st, "e", now, {"order", "payment"}, {"order"})}
    assert m[("psp", "error_rate")] == round(10 / 30, 5) and m[("psp", "p95_ms")] == 40.0
    assert ("payment", "rps") in m  # payment publishes no /metrics here, so its server spans stand in
    assert ("order", "rps") not in m  # instrumented workloads keep their own metrics


def test_otlp_receiver_requires_env_key(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDRAGX_DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    from cloudragx.api.app import create_app
    from cloudragx.core.config import Settings

    app = create_app(Settings())
    with TestClient(app) as c:
        tok = c.post("/api/v1/auth/login", json={"email": "admin@cloudragx.local", "password": "admin12345"}).json()["access_token"]
        h = {"authorization": f"Bearer {tok}"}
        sim = c.post("/api/v1/environments", json={"name": "s", "start": False}, headers=h).json()
        assert c.post(f"/api/v1/environments/{sim['id']}/ingest-key", headers=h).status_code == 409
        from cloudragx.db.models import Environment

        with app.state.db.session() as s:
            env = Environment(org_id=sim["org_id"], name="obs", mode="observed", mutability="read_only")
            s.add(env)
            s.flush()
            eid = env.id
        r = c.post(f"/api/v1/environments/{eid}/ingest-key", headers=h)
        key = r.json()["key"]
        assert r.json()["env"]["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/json"
        got = c.get(f"/api/v1/environments/{eid}", headers=h).json()
        assert got["otlp_ingest_configured"] and "otlp_key_sha256" not in got["config"]
        body = _otlp("order", [_span(3, 0, 5, url="http://payment:8080/")])
        assert c.post("/otlp/v1/traces", json=body).status_code == 401
        assert c.post("/otlp/v1/traces", json=body, headers={"authorization": "Bearer " + key[:-2] + "xx"}).status_code == 401
        assert c.post("/otlp/v1/traces", json=body, headers={"authorization": f"Bearer {tok}"}).status_code == 401
        assert c.post("/otlp/v1/traces", json=body, headers={"authorization": f"Bearer {key}"}).status_code == 200
        stats = app.state.store.call_stats(eid, T0 - timedelta(minutes=1), T0 + timedelta(minutes=1))
        assert stats and stats[0]["caller"] == "order" and stats[0]["callee"] == "payment"


def test_spans_from_protobuf():
    import pytest

    pytest.importorskip("opentelemetry.proto")
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.proto.trace.v1.trace_pb2 import Span as PSpan

    from cloudragx.telemetry.otlp import spans_from_protobuf

    req = ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    a = rs.resource.attributes.add()
    a.key, a.value.string_value = "service.name", "order"
    sp = rs.scope_spans.add().spans.add()
    sp.trace_id, sp.span_id, sp.kind = bytes.fromhex("ab" * 16), bytes.fromhex("01" * 8), PSpan.SPAN_KIND_CLIENT
    sp.start_time_unix_nano = int(T0.timestamp() * 1e9)
    sp.end_time_unix_nano = sp.start_time_unix_nano + 5_000_000
    at = sp.attributes.add()
    at.key, at.value.string_value = "server.address", "payment.shop.svc.cluster.local"
    sp.status.code = 2
    (s,) = spans_from_protobuf(req.SerializeToString())
    assert (s.service, s.peer, s.trace_id, s.duration_ms, s.error) == ("order", "payment", "ab" * 16, 5.0, True)
