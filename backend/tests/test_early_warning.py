"""Early-warning (prior-fault) detection: statistics, fusion, and lead time on simulated faults."""

from dataclasses import replace

import numpy as np
import pytest

from cloudragx.analyzers.base import BASELINES
from cloudragx.analyzers.detect import detect
from cloudragx.analyzers.early_warning import (
    cusum,
    early_warnings,
    fuse,
    load_residual,
    mann_kendall_z,
    scan_series,
    theil_sen,
)
from cloudragx.simulator.scenarios import SCENARIOS, build_simulator
from cloudragx.telemetry.store import MemoryStore
from cloudragx.twin.graph import GraphView

RNG = np.random.default_rng(0)


def _series(n_base=60, n_recent=30, drift=0.0, step=0.0, noise=1.0, level=50.0):
    ts = np.arange(n_base + n_recent, dtype=float) * 10.0
    v = level + RNG.normal(0, noise, len(ts))
    v[n_base:] += step + drift * np.arange(n_recent)
    return ts, v, ts[n_base - 1]


def test_statistics():
    assert mann_kendall_z(np.arange(20.0)) > 5 and mann_kendall_z(np.arange(20.0)[::-1]) < -5
    slope, level = theil_sen(np.arange(10.0), 3 * np.arange(10.0) + 1)
    assert slope == pytest.approx(3.0) and level == pytest.approx(28.0)
    alarm, start = cusum(np.r_[np.zeros(10), np.full(10, 1.5)])
    assert alarm and start == 10
    assert not cusum(np.zeros(30))[0]


def test_flat_series_gives_nothing():
    ts, v, b_end = _series()
    assert scan_series(ts, v, b_end, "memory", 95.0, 900) is None


def test_slow_ramp_is_caught_with_time_to_limit():
    ts, v, b_end = _series(drift=0.25, noise=0.8)  # +1.5 %/min: far below a 5-sigma alarm at first
    res = scan_series(ts, v, b_end, "memory", 70.0, 900)
    kinds = {s["kind"] for s in res["signals"]}
    assert {"cusum", "trend"} <= kinds
    assert res["eta_s"] is not None and 0 < res["eta_s"] <= 900


def test_series_already_alarmed_is_left_to_the_detectors():
    ts, v, b_end = _series(step=40.0)
    assert scan_series(ts, v, b_end, "memory", 95.0, 900) is None


def test_two_sample_blip_does_not_charge_the_cusum():
    ts, v, b_end = _series(noise=0.5)
    v[-12:-10] += 30.0  # a rolling restart, then back to normal
    res = scan_series(ts, v, b_end, "memory", 95.0, 900)
    assert res is None or "cusum" not in {s["kind"] for s in res["signals"]}


def test_fusion_counts_ewma_and_cusum_as_one_family():
    shift = [{"kind": "ewma", "p": 0.2}, {"kind": "cusum", "p": 0.25}]
    assert fuse(shift) == pytest.approx(0.25)
    assert fuse(shift + [{"kind": "trend", "p": 0.25}]) == pytest.approx(1 - 0.75 * 0.75)


def test_load_residual_removes_traffic_driven_swings():
    ts = np.arange(120, dtype=float) * 10
    rps = 100 + 60 * np.sin(ts / 600)
    cpu = 10 + 0.3 * rps + RNG.normal(0, 0.3, len(ts))
    r = load_residual(ts, cpu, ts, rps, ts[89])
    assert np.std(r) < np.std(cpu) / 5


def _run(sid, seed):
    sc = SCENARIOS[sid]
    sim, st = build_simulator(sid, seed=seed), MemoryStore()
    first_warn = first_alarm = None
    preventive_on_control = 0
    for _ in range(sc.duration_ticks):
        out = sim.step()
        st.write_metrics("e", out.metrics, "simulated")
        st.write_logs("e", out.logs, "simulated")
        if out.changes:
            st.write_changes("e", out.changes, "simulated")
        if sim.tick % 3:
            continue
        g = GraphView(**sim.inventory())
        ws = early_warnings(st, "e", g, out.t)
        if sc.target is None:
            preventive_on_control += sum(w.preventive for w in ws)
            continue
        if first_warn is None and any(w.node == sc.target for w in ws):
            first_warn = sim.tick
        if first_alarm is None and any(a.node == sc.target for a in detect(st, "e", g.service_nodes(), out.t,
                                                                            ("threshold", "robust_z"))):
            first_alarm = sim.tick
        if first_warn and first_alarm:
            break
    return first_warn, first_alarm, preventive_on_control


@pytest.mark.parametrize("sid", ["hard-slow-leak", "multicloud-disk-filling"])
def test_warns_before_the_alarm_on_gradual_faults(sid):
    warn, alarm, _ = _run(sid, 101)
    assert warn is not None and alarm is not None and warn < alarm


def test_no_preventive_warning_on_control_runs():
    for sid in ("control", "multicloud-control"):
        assert _run(sid, 101)[2] == 0


def test_benchmark_configs_keep_early_warning_off():
    assert all(not c.use_early_warning for c in BASELINES.values())
    assert replace(BASELINES["E_full"], use_early_warning=True).use_early_warning
