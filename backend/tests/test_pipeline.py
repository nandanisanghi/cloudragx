"""End-to-end: simulator -> detection -> diagnosis -> Lab -> policy -> execution -> verification."""

import pytest

from cloudragx.analyzers.base import BASELINES
from cloudragx.research.harness import run_case, summarise
from cloudragx.simulator.scenarios import SCENARIOS

FAULTS = [k for k, v in SCENARIOS.items() if v.fault and v.suite == "core"]
HARD = [k for k, v in SCENARIOS.items() if v.fault and v.suite == "hard"]


def test_ten_demo_scenarios_exist():
    assert len(FAULTS) >= 10
    assert len(HARD) >= 6


@pytest.mark.parametrize("seed", [101, 102, 103])
@pytest.mark.parametrize("sid", FAULTS)
def test_full_pipeline_diagnoses_and_recovers(sid, seed):
    """Demo acceptance gate: detect, correct root + class, correct action, verified recovery, no false alarms."""
    r = run_case(sid, seed, BASELINES["E_full"])
    assert r["detected"], r
    assert r["false_positives"] == 0
    assert r["rca_top1"], r
    assert r["fault_class_ok"], r
    assert r["recovered"], r
    assert r["unnecessary_actions"] == 0


@pytest.mark.parametrize("seed", [101, 102])
@pytest.mark.parametrize("sid", HARD)
def test_hard_suite(sid, seed):
    """Gradual, flapping, low-severity, noisy and two-fault scenarios: every fault diagnosed and fixed."""
    r = run_case(sid, seed, BASELINES["E_full"])
    assert r["detected"] and r["false_positives"] == 0, r
    assert r["rca_top1"] and r["fault_class_ok"] and r["recovered"], r
    assert r["unnecessary_actions"] == 0, r


def test_two_faults_get_two_incidents():
    r = run_case("hard-double-staggered", 103, BASELINES["E_full"])
    assert r["incidents"] == 2 and r["roots_found_fraction"] == 1.0, r


@pytest.mark.parametrize("sid", ["control", "hard-noisy-control"])
def test_control_has_no_incidents(sid):
    r = run_case(sid, 101, BASELINES["E_full"])
    assert r["incidents"] == 0


def test_baseline_without_lab_uses_playbook():
    r = run_case("bad-deployment", 101, BASELINES["D_dependency"])
    assert r["detected"] and r["actions_taken"] >= 1


def test_summary_metrics():
    rows = [run_case("bad-deployment", 101, BASELINES["E_full"]), run_case("control", 101, BASELINES["E_full"])]
    m = summarise(rows)["E_full"]
    assert m["detection_recall"] == 1.0 and m["false_positives_total"] == 0 and m["rca_top1"] == 1.0
