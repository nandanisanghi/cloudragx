"""Observed telemetry survives an API restart; observed environments resume collecting on start."""

import time
from datetime import UTC, datetime, timedelta

from cloudragx.telemetry.durable import DurableStore
from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint, Span
from cloudragx.telemetry.store import MemoryStore


def _now():
    return datetime.now(UTC).replace(microsecond=0)


def test_observed_data_survives_reopen_and_simulated_does_not(tmp_path):
    path = str(tmp_path / "t.telemetry.db")
    t = _now() - timedelta(minutes=10)
    st = DurableStore(path)
    st.write_metrics("e", [MetricPoint(t + timedelta(seconds=i * 10), "order", "rps", 10.0 + i) for i in range(30)])
    st.write_metrics("e", [MetricPoint(t, "psp", "error_rate", 0.2)], "inferred")
    st.write_metrics("sim", [MetricPoint(t, "order", "rps", 1.0)], "simulated")
    st.write_logs("e", [LogRecord(t, "order", "WARN", "pool exhausted after 1200 ms", attrs={"pod": "order-1"})])
    st.write_spans("e", [Span("ab", "01", "", "order", "GET", t, 12.5, True, "payment")])
    st.write_changes("e", [ChangeEvent(t, "payment", "deploy", "deploy payment 1.0 -> 1.1", {"v": "1.0"},
                                       {"v": "1.1"}, "kubectl")])
    st.close()

    st = DurableStore(path)  # "restart"
    ts, vals = st.series("e", "order", "rps", t - timedelta(minutes=1), _now())
    assert len(ts) == 30 and vals[0] == 10.0 and vals[-1] == 39.0
    assert st.latest("e")["psp"]["error_rate"] == 0.2
    assert st.list_series("sim") == []  # simulations restart from their seed; nothing kept
    (lg,) = st.search_logs("e", t - timedelta(minutes=1), _now())
    assert lg.attrs == {"pod": "order-1"} and lg.template == "pool exhausted after <*> ms"
    assert st.call_stats("e", t - timedelta(minutes=1), _now())[0]["callee"] == "payment"
    (ch,) = st.changes("e", t - timedelta(minutes=1), _now())
    assert ch.after == {"v": "1.1"} and ch.actor == "kubectl"

    st.drop_env("e")
    st.close()
    assert DurableStore(path).list_series("e") == []


def test_rewriting_a_timestamp_replaces_the_point(tmp_path):
    """A connector that backfills again after a restart (AWS: 3 h of CloudWatch) must not double the series."""
    t = _now() - timedelta(minutes=5)
    for st in (MemoryStore(), DurableStore(str(tmp_path / "d.db"))):
        pts = [MetricPoint(t + timedelta(minutes=i), "fn", "rps", float(i)) for i in range(5)]
        st.write_metrics("e", pts)
        st.write_metrics("e", pts[:3] + [MetricPoint(t + timedelta(minutes=1), "fn", "rps", 9.0)])
        ts, vals = st.series("e", "fn", "rps", t, _now())
        assert list(vals) == [0.0, 9.0, 2.0, 3.0, 4.0]


def test_retention_drops_old_rows(tmp_path):
    path = str(tmp_path / "r.db")
    st = DurableStore(path, retention_hours=1)
    old, new = _now() - timedelta(hours=3), _now() - timedelta(minutes=1)
    st.write_metrics("e", [MetricPoint(old, "a", "cpu", 1.0), MetricPoint(new, "a", "cpu", 2.0)])
    st.close()
    _, vals = DurableStore(path, retention_hours=1).series("e", "a", "cpu", old - timedelta(hours=1), _now())
    assert list(vals) == [2.0]


def test_store_selection_follows_settings(tmp_path):
    from cloudragx.core.config import Settings
    from cloudragx.telemetry.clickhouse import make_store, telemetry_path

    s = Settings(database_url=f"sqlite:///{tmp_path}/app.db")
    assert telemetry_path(s) == f"{tmp_path}/app.telemetry.db"
    assert isinstance(make_store(s), DurableStore)
    assert type(make_store(Settings(database_url=f"sqlite:///{tmp_path}/x.db", telemetry_backend="memory"))) is MemoryStore


def test_running_observed_environment_resumes_after_restart(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cloudragx.api.app import create_app
    from cloudragx.api.routers import envs
    from cloudragx.connectors.kubernetes import KubernetesConnector
    from cloudragx.core.config import Settings
    from cloudragx.db.models import Environment, Organization
    from tests.test_kubernetes_connector import FakeSource

    monkeypatch.setattr(envs, "_connector", lambda env: (KubernetesConnector(FakeSource(), ["shop"]), 3600.0))
    settings = Settings(database_url=f"sqlite:///{tmp_path}/a.db")
    app = create_app(settings)
    with TestClient(app):
        with app.state.db.session() as s:
            org = s.query(Organization).first()
            running = Environment(org_id=org.id, name="k8s", mode="observed", mutability="read_only", status="running",
                                  config={"kubernetes": {"namespaces": ["shop"]}})
            paused = Environment(org_id=org.id, name="k8s-paused", mode="observed", mutability="read_only",
                                 status="paused", config={"kubernetes": {"namespaces": ["shop"]}})
            s.add_all([running, paused])
            s.flush()
            rid, pid = running.id, paused.id
    app.state.store.close()

    app2 = create_app(settings)  # the API restarts
    with TestClient(app2):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (app2.state.runtimes.get(rid) and app2.state.runtimes.get(rid).tick):
            time.sleep(0.05)
        rt = app2.state.runtimes.get(rid)
        assert rt is not None and rt.running and rt.tick >= 1
        assert app2.state.runtimes.get(pid) is None  # a paused environment stays paused
        with app2.state.db.session() as s:
            assert s.get(Environment, rid).status == "running"
        assert app2.state.store.list_series(rid)  # it collected again after the restart
