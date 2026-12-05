"""RCAEval adapter: file format, metric mapping, scoring, and an end-to-end replay on a tiny synthetic case.

The real datasets are not in the repository (download them with the commands in
docs/research/results-v0.9-rcaeval.md); these
tests only pin the adapter's behaviour on files laid out the way RCAEval lays them out.
"""

from datetime import UTC, datetime, timedelta

import numpy as np

from cloudragx.analyzers.base import BASELINES
from cloudragx.analyzers.detect import robust_z_detector
from cloudragx.research import rcaeval as R
from cloudragx.telemetry.schema import MetricPoint
from cloudragx.telemetry.store import MemoryStore

INJ = 1_700_000_000
SERVICES = ("frontend", "checkoutservice", "paymentservice", "emailservice")


def write_case(root, root_service="paymentservice", fault="cpu", rep="1", pre=900, post=600, seed=0):
    """RE1-style case: data.csv (1 s samples, duplicated time column) + inject_time.txt."""
    rng = np.random.default_rng(seed)
    d = root / "RE1-OB" / "RE1-OB" / f"{root_service}_{fault}" / rep
    d.mkdir(parents=True)
    cols = ["time"] + [f"{s}_cpu" for s in SERVICES] + [f"{s}_latency" for s in SERVICES] + ["main_cpu", "time"]
    lines = [",".join(cols)]
    for i in range(pre + post):
        t = INJ - pre + i
        on = t >= INJ
        cpu = [20 + rng.normal(0, 1) + (60 if on and s == root_service else 0) for s in SERVICES]
        # latency rises at the root, then (30 s later) at its callers
        lat = []
        for s in SERVICES:
            bump = 0.0
            if on and s == root_service:
                bump = 0.2
            elif t >= INJ + 30 and s in ("checkoutservice", "frontend"):
                bump = 0.15
            lat.append(0.01 + rng.normal(0, 0.0005) + bump)
        lines.append(",".join(str(x) for x in [t, *cpu, *lat, 5.0, t]))
    (d / "data.csv").write_text("\n".join(lines))
    (d / "inject_time.txt").write_text(f"{INJ}\n")
    return d


def test_case_labels_and_split(tmp_path):
    write_case(tmp_path, rep="1")
    write_case(tmp_path, root_service="emailservice", fault="mem", rep="2")
    cases = R.list_cases(tmp_path, "RE1-OB")
    assert [(c.service, c.fault, c.rep, c.inject_time) for c in cases] == [
        ("emailservice", "mem", "2", INJ), ("paymentservice", "cpu", "1", INJ)]
    assert [c.split for c in cases] == ["test", "dev"]
    assert cases[1].case_id == "RE1-OB/paymentservice_cpu/1"


def test_metric_mapping_drops_non_services_and_converts_latency(tmp_path):
    d = write_case(tmp_path)
    series = R.load_metrics(d / "data.csv")
    assert ("main", "cpu") not in series  # load generator, never a root cause
    assert {m for _, m in series} == {"cpu", "p95_ms"}
    _, lat = series[("frontend", "p95_ms")]
    assert 5 < float(np.median(lat[:100])) < 15  # seconds -> milliseconds


def test_resample_stamps_bucket_end():
    t = np.arange(0, 20, dtype=float)
    out = R.resample({("a", "cpu"): (t, t)}, step_s=10)
    ts, v = out[("a", "cpu")]
    assert list(ts) == [10.0, 20.0]  # a 10 s mean is only known once its window has closed
    assert list(v) == [4.5, 14.5]


def test_scoring_matches_rcaeval_definitions():
    rows = [{"true_service": "a", "ranks": ["a", "b"]}, {"true_service": "b", "ranks": ["a", "c", "b"]},
            {"true_service": "c", "ranks": []}]
    assert R.ac_at(rows, 1) == 1 / 3
    assert R.ac_at(rows, 3) == 2 / 3
    assert abs(R.avg_at(rows, 5) - (1 / 3 + 1 / 3 + 2 / 3 + 2 / 3 + 2 / 3) / 5) < 1e-12
    assert R.service_ranks(["cart_cpu", "main_mem", "cart_latency", "redis_mem"]) == ["cart", "redis"]


def test_ties_score_as_expected_value_not_name_order():
    # "a" and "b" tie at the top: whichever the name order puts first, each gets half credit at k=1
    first = {"true_service": "a", "ranks": ["a", "b", "c"], "keys": [[0, 0.9], [0, 0.9], [0, 0.1]]}
    second = {**first, "true_service": "b"}
    assert R.hit_at(first, 1) == R.hit_at(second, 1) == 0.5
    assert R.hit_at(first, 2) == 1.0
    assert R.tied_top1(first)
    untied = {**first, "keys": [[0, 0.9], [0, 0.5], [0, 0.1]]}
    assert R.hit_at(untied, 1) == 1.0 and not R.tied_top1(untied)


def test_replay_ranks_injected_service_first(tmp_path):
    d = write_case(tmp_path)
    case = R.list_cases(tmp_path, "RE1-OB")[0]
    series = R.resample(R.load_metrics(d / "data.csv"))
    services = sorted({s for s, _ in series})
    edges = [("frontend", "checkoutservice"), ("checkoutservice", "paymentservice"),
             ("checkoutservice", "emailservice")]
    out = R.diagnose(series, case.inject_time, R.build_graph(services, edges), BASELINES["D_dependency"])
    assert out["detected"]
    assert 0 < out["detection_delay_s"] <= 120
    assert out["ranks"][0] == "paymentservice"
    assert sorted(out["ranks"]) == sorted(services)  # always a full ranking
    assert not out["fallback_decided_top1"]


def test_no_detection_still_gives_full_ranking(tmp_path):
    d = write_case(tmp_path)
    case = R.list_cases(tmp_path, "RE1-OB")[0]
    series = R.resample(R.load_metrics(d / "data.csv"))
    flat = {k: (t, np.where(t > case.inject_time, np.median(v[t <= case.inject_time]), v)) for k, (t, v) in series.items()}
    services = sorted({s for s, _ in flat})
    out = R.diagnose(flat, case.inject_time, R.build_graph(services, []), BASELINES["D_dependency"])
    assert not out["detected"]
    assert out["fallback_decided_top1"]
    assert sorted(out["ranks"]) == services


def test_detector_options_default_to_previous_behaviour():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    st = MemoryStore()
    rng = np.random.default_rng(1)
    st.write_metrics("e", [MetricPoint(t0 + timedelta(seconds=10 * i), "s", "cpu", 0.3 + rng.normal(0, 0.01)
                                       + (0.5 if i >= 340 else 0)) for i in range(360)])
    now = t0 + timedelta(seconds=3590)
    # simulator floor for cpu is 2.5 (percent); a 0.5-core step in cores is invisible under it ...
    assert robust_z_detector(st, "e", ["s"], now, metrics=("cpu",)) == []
    # ... and visible once the floors are dropped for unknown units
    found = robust_z_detector(st, "e", ["s"], now, metrics=("cpu",), min_scale={})
    assert [a.metric for a in found] == ["cpu"]
    # pinning the baseline end before the step gives the same onset
    pinned = robust_z_detector(st, "e", ["s"], now, metrics=("cpu",), min_scale={},
                               baseline_end=t0 + timedelta(seconds=3390))
    assert pinned[0].onset == found[0].onset
