"""Anomaly detectors: static thresholds, robust rolling z-score, multivariate Isolation Forest."""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

from cloudragx.analyzers.base import AnomalyCandidate
from cloudragx.telemetry.store import from_epoch

MONITORED = ("p95_ms", "error_rate", "cpu", "memory", "saturation", "db_connections", "queue_depth", "disk", "hit_rate")
INFRA_MONITORED = ("packet_loss",)  # k8s nodes
TWO_SIDED = {"db_connections"}
DOWN_ONLY = {"hit_rate"}  # lower is worse

# Minimum robust scale per metric so tiny-variance series don't explode the z-score.
MIN_SCALE = {"p95_ms": 6.0, "error_rate": 0.004, "cpu": 2.5, "memory": 1.5, "saturation": 0.04,
             "db_connections": 6.0, "queue_depth": 60.0, "disk": 0.6, "hit_rate": 0.02, "packet_loss": 0.004}

THRESHOLDS = {"error_rate": 0.05, "p95_ms": 1000.0, "cpu": 90.0, "memory": 90.0, "saturation": 1.0,
              "queue_depth": 5000.0, "disk": 90.0, "packet_loss": 0.05}
RPS_RATIO = 1.4  # ingress demand change detector (ratio to baseline median)


FLAP_M, FLAP_N = 6, 12  # intermittent rule: 6 of the last 12 samples (2 simulated minutes) beyond the z threshold


class DetectorWindow:
    def __init__(self, baseline_s: int = 3600, recent_s: int = 300, gap_s: int = 60):
        self.baseline_s, self.recent_s, self.gap_s = baseline_s, recent_s, gap_s


def _run_onset(ts: np.ndarray, mask: np.ndarray) -> float | None:
    """Start of the trailing run of True values in ``mask``."""
    if len(mask) == 0 or not mask[-1]:
        return None
    i = len(mask) - 1
    while i > 0 and mask[i - 1]:
        i -= 1
    return float(ts[i])


def threshold_detector(store, env_id: str, services: list[str], now: datetime, consecutive: int = 2) -> list[AnomalyCandidate]:
    out = []
    start = now - timedelta(minutes=30)
    for svc in services:
        for metric, thr in THRESHOLDS.items():
            ts, v = store.series(env_id, svc, metric, start, now)
            if len(v) < consecutive:
                continue
            mask = v > thr
            if mask[-consecutive:].all():
                onset = _run_onset(ts, mask)
                out.append(AnomalyCandidate(svc, metric, "threshold", from_epoch(onset), float(v[-1] / thr), float(v[-1]), thr))
        ts, r = store.series(env_id, svc, "restarts", now - timedelta(minutes=10), now)
        if len(r) >= 2 and r[-1] > r[0]:
            first = int(np.argmax(r > r[0]))
            out.append(AnomalyCandidate(svc, "restarts", "threshold", from_epoch(ts[first]), float(r[-1] - r[0]) + 1.0,
                                        float(r[-1]), float(r[0])))
    return out


def robust_z_detector(store, env_id: str, services: list[str], now: datetime, z_thr: float = 5.0, k: int = 3,
                      window: DetectorWindow | None = None, metrics: tuple[str, ...] = MONITORED,
                      min_scale: dict[str, float] | None = None,
                      baseline_end: datetime | None = None) -> list[AnomalyCandidate]:
    """``min_scale`` overrides the per-metric scale floors (they assume simulator units; pass ``{}`` for telemetry in
    unknown units, leaving only the robust spread and 2 % of the median). ``baseline_end`` pins the end of the
    baseline window instead of deriving it from ``now`` (replaying a dataset whose fault time is known)."""
    w = window or DetectorWindow()
    floors = MIN_SCALE if min_scale is None else min_scale
    out = []
    b_start, b_end = now - timedelta(seconds=w.baseline_s), now - timedelta(seconds=w.recent_s + w.gap_s)
    if baseline_end is not None:
        b_end = baseline_end
    for svc in services:
        for metric in metrics:
            ts, v = store.series(env_id, svc, metric, b_start, now)
            if len(v) < 30:
                continue
            bmask = ts <= b_end.timestamp()
            base = v[bmask]
            if len(base) < 20:
                continue
            med = float(np.median(base))
            scale = max(1.4826 * float(np.median(np.abs(base - med))), floors.get(metric, 1e-3), abs(med) * 0.02)
            z = (v - med) / scale
            two = metric in TWO_SIDED
            if metric in DOWN_ONLY:
                z = -z
            exceed = (np.abs(z) > z_thr) if two else (z > z_thr)
            if len(exceed) < k:
                continue
            details = {"scale": scale}
            if exceed[-k:].all():
                soft = (np.abs(z) > z_thr * 0.5) if two else (z > z_thr * 0.5)
                onset = _run_onset(ts, soft) or float(ts[-k])
            elif (len(exceed) >= FLAP_N and exceed[-FLAP_N:].sum() >= FLAP_M and exceed[-3:].any()
                  and (np.abs(z[-FLAP_N:]) < z_thr * 0.5).sum() >= 3):
                # intermittent: bursts that come and go never give k consecutive points, but M of the last N do.
                # Between bursts the metric must drop clearly back to baseline; a slow drift hovering around the
                # threshold is not a flapping fault.
                onset = float(ts[len(ts) - FLAP_N + int(np.argmax(exceed[-FLAP_N:]))])
                details["intermittent"] = True
            else:
                continue
            down = (z[-1] > 0) if metric in DOWN_ONLY else (z[-1] < 0)
            hot = np.abs(z[-FLAP_N:])[exceed[-FLAP_N:]] if details.get("intermittent") else np.abs(z[-k:])
            out.append(AnomalyCandidate(svc, metric, "robust_z", from_epoch(onset), float(min(np.median(hot), 99.0)),
                                        float(v[-1]), med, "down" if down else "up", details))
        # demand changes: request rate relative to its own recent median (diurnal-robust enough at 1.4x)
        if "rps" not in metrics and metrics is MONITORED:
            ts, v = store.series(env_id, svc, "rps", b_start, now)
            base = v[ts <= b_end.timestamp()] if len(v) else v
            if len(base) >= 20:
                med = float(np.median(base)) or 1e-6
                ratio = v / med
                if len(ratio) >= k and (ratio[-k:] > RPS_RATIO).all():
                    onset = _run_onset(ts, ratio > 1.15) or float(ts[-k])
                    out.append(AnomalyCandidate(svc, "rps", "ratio", from_epoch(onset), float(min(ratio[-1] * 5, 99.0)),
                                                float(v[-1]), med, "up", {"ratio": float(ratio[-1])}))
        ts, r = store.series(env_id, svc, "restarts", now - timedelta(minutes=10), now)
        if len(r) >= 2 and r[-1] > r[0]:
            first = int(np.argmax(r > r[0]))
            out.append(AnomalyCandidate(svc, "restarts", "robust_z", from_epoch(ts[first]), 10.0 + float(r[-1] - r[0]),
                                        float(r[-1]), float(r[0])))
    return out


FEATURES = ("cpu", "memory", "p95_ms", "error_rate", "saturation")


def isolation_forest_detector(store, env_id: str, services: list[str], now: datetime, seed: int = 0,
                              k: int = 3) -> list[AnomalyCandidate]:
    from sklearn.ensemble import IsolationForest

    out = []
    start, b_end = now - timedelta(hours=1), now - timedelta(minutes=6)
    for svc in services:
        cols, ts_ref = [], None
        for m in FEATURES:
            ts, v = store.series(env_id, svc, m, start, now)
            if ts_ref is None:
                ts_ref = ts
            if len(v) != len(ts_ref) or len(v) < 40:
                cols = []
                break
            cols.append(v)
        if not cols:
            continue
        X = np.stack(cols, axis=1)
        base = X[ts_ref <= b_end.timestamp()]
        if len(base) < 30:
            continue
        mu, sd = base.mean(0), base.std(0) + 1e-6
        model = IsolationForest(n_estimators=100, contamination=0.01, random_state=seed).fit((base - mu) / sd)
        scores = model.decision_function((X - mu) / sd)
        mask = scores < -0.05
        if not mask[-k:].all():
            continue
        zs = np.abs((X[-1] - mu) / sd)
        j = int(np.argmax(zs))
        onset = _run_onset(ts_ref, mask)
        out.append(AnomalyCandidate(svc, FEATURES[j], "isolation_forest", from_epoch(onset), float(min(zs[j], 99.0)),
                                    float(X[-1, j]), float(mu[j]), details={"if_score": float(scores[-1])}))
    return out


def detect(store, env_id: str, services: list[str], now: datetime, detectors: tuple[str, ...],
           infra: list[str] | None = None) -> list[AnomalyCandidate]:
    found: list[AnomalyCandidate] = []
    if "threshold" in detectors:
        found += threshold_detector(store, env_id, list(services) + list(infra or []), now)
    if "robust_z" in detectors:
        found += robust_z_detector(store, env_id, services, now)
        if infra:
            found += robust_z_detector(store, env_id, list(infra), now, metrics=INFRA_MONITORED)
    if "isolation_forest" in detectors:
        found += isolation_forest_detector(store, env_id, services, now)
    best: dict[tuple[str, str], AnomalyCandidate] = {}
    for a in found:
        key = (a.node, a.metric)
        cur = best.get(key)
        if cur is None:
            best[key] = a
        else:
            # keep the earliest onset and the strongest score across detectors
            cur.onset = min(cur.onset, a.onset)
            if a.score > cur.score:
                cur.score, cur.method = a.score, a.method
    return list(best.values())


def refine_onset(store, env_id: str, node: str, metric: str, around: datetime, span_s: int = 120) -> datetime:
    """Single change-point (mean shift) search near a detected onset, for precise temporal ordering."""
    ts, v = store.series(env_id, node, metric, around - timedelta(seconds=span_s), around + timedelta(seconds=120))
    if len(v) < 8:
        return around
    # 5-point running median keeps steps and ramps but removes blips of one or two samples (e.g. a pod restart
    # during a benign rollout) that would otherwise pull the change-point earlier.
    pad = np.concatenate([v[:1], v[:1], v, v[-1:], v[-1:]])
    v = np.array([np.median(pad[i:i + 5]) for i in range(len(v))])
    best_i, best_cost = None, np.inf
    for i in range(3, len(v) - 2):
        a, b = v[:i], v[i:]
        cost = ((a - a.mean()) ** 2).sum() + ((b - b.mean()) ** 2).sum()
        if cost < best_cost:
            best_cost, best_i = cost, i
    if best_i is None:
        return around
    # Trust the change-point over the detector's soft-threshold run: a couple of noisy points just before a
    # step otherwise drag the onset earlier and steal temporal precedence from the true cause.
    return from_epoch(float(ts[best_i]))
