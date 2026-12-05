"""Recovery Lab on a queue backlog: the backlog lives on the queue, the fix on its consumers."""

from datetime import UTC, datetime, timedelta

from cloudragx.lab.model import _depth_after, run_lab
from cloudragx.telemetry.schema import MetricPoint
from cloudragx.telemetry.store import MemoryStore
from cloudragx.twin.graph import GraphView

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _graph():
    return GraphView(
        [{"key": "order", "kind": "service", "attrs": {"replicas": 3}},
         {"key": "queue", "kind": "message_queue", "attrs": {}},
         {"key": "worker", "kind": "worker", "attrs": {"replicas": 3, "cost_per_replica_hr": 0.1}}],
        [{"src": "order", "dst": "queue", "kind": "publishes_to"},
         {"src": "worker", "dst": "queue", "kind": "consumes_from"}])


def _store(onset, now):
    """Consumers slowed at onset: 3 workers drain 75/s while 130/s arrive, so the queue grows 55/s."""
    st = MemoryStore()
    pts = []
    t = onset - timedelta(minutes=30)
    while t <= now:
        after = t >= onset
        el = (t - onset).total_seconds()
        pts += [MetricPoint(t, "worker", "rps", 75.0 if after else 130.0),
                MetricPoint(t, "worker", "saturation", 1.0 if after else 0.55),
                MetricPoint(t, "worker", "replicas", 3),
                MetricPoint(t, "queue", "rps", 130.0),
                MetricPoint(t, "queue", "queue_depth", 55.0 * el if after else 20.0)]
        t += timedelta(seconds=10)
    st.write_metrics("e", pts)
    return st


def test_consumer_fit_uses_the_queue_and_rejects_a_scale_up_that_cannot_drain_in_time():
    onset, now = T0, T0 + timedelta(minutes=2, seconds=30)
    lab = run_lab(_store(onset, now), "e", _graph(), "worker", "queue_backlog", 0.5, [], onset, now, seed=1)
    fit = lab["model_fit"]["worker"]
    assert fit["current"]["queue_depth"] > 7000  # recent depth, not a lagging 2-minute median
    assert fit["queue_slope_per_s"] > 40
    opts = {o.action["params"].get("replicas"): o for o in lab["options"] if o.action["id"] == "scale_service"}
    # x2 (6 replicas): 150/s out vs 130/s in drains ~20/s -> thousands left at verification; x3 clears it
    assert opts[9].utility > opts[6].utility
    assert opts[6].time_to_recover_s is None or opts[6].time_to_recover_s > 300


def test_depth_after_horizon():
    from cloudragx.lab.model import ServiceFit

    f = ServiceFit("worker", {"queue_depth": 0}, {"queue_depth": 6000, "rps": 75}, queue_slope_per_s=55)
    assert _depth_after(f, 2, 300) == 6000 + (130 - 150) * 300  # 0: drains exactly by then
    assert _depth_after(f, 3, 300) == 0
    f.queue_inflow = 140  # measured publish rate higher than consumption + growth
    assert _depth_after(f, 2, 300) == 6000 - 10 * 300
