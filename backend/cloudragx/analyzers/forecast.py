"""Forecasters: linear trend-to-limit (resource exhaustion) and Holt smoothing (SLO breach).

Risk scores come from a Gaussian approximation of slope uncertainty. They are *not* calibrated
probabilities (``calibrated=False``) until the research harness evaluates calibration.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np

MODEL_VERSION = "0.1.0"


@dataclass
class Forecast:
    node: str
    metric: str
    prediction_type: str
    model_id: str
    horizon_s: int
    limit: float
    current: float
    eta_s: float | None
    risk_score: float
    uncertainty: float
    points: list[tuple[float, float, float, float]]  # (t, mean, lo, hi)
    features: dict


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def trend_to_limit(ts: np.ndarray, v: np.ndarray, limit: float, horizon_s: int, node: str, metric: str,
                   min_points: int = 12) -> Forecast | None:
    if len(v) < min_points:
        return None
    t0 = ts[-1]
    x = ts - t0
    A = np.vstack([x, np.ones_like(x)]).T
    coef, *_ = np.linalg.lstsq(A, v, rcond=None)
    slope, intercept = float(coef[0]), float(coef[1])
    resid = v - (slope * x + intercept)
    sigma = float(np.std(resid)) + 1e-9
    sxx = float(((x - x.mean()) ** 2).sum()) + 1e-9
    slope_se = sigma / math.sqrt(sxx)
    current = intercept
    eta = (limit - current) / slope if slope > 1e-9 and current < limit else (0.0 if current >= limit else None)
    # P(value at horizon >= limit) under slope ~ N(slope, se) and noise sigma
    mean_h = current + slope * horizon_s
    sd_h = math.sqrt((slope_se * horizon_s) ** 2 + sigma**2)
    risk = 1 - _phi((limit - mean_h) / sd_h) if sd_h > 0 else float(mean_h >= limit)
    steps = np.linspace(0, horizon_s, 7)
    pts = [(float(t0 + s), current + slope * s, current + slope * s - 1.96 * math.sqrt((slope_se * s) ** 2 + sigma**2),
            current + slope * s + 1.96 * math.sqrt((slope_se * s) ** 2 + sigma**2)) for s in steps]
    return Forecast(node, metric, "saturation", "linear_trend", horizon_s, limit, current,
                    None if eta is None else float(eta), float(risk), float(slope_se * horizon_s), pts,
                    {"slope_per_min": slope * 60, "sigma": sigma, "n": int(len(v))})


def holt(ts: np.ndarray, v: np.ndarray, limit: float, horizon_s: int, node: str, metric: str,
         alpha: float = 0.5, beta: float = 0.15) -> Forecast | None:
    if len(v) < 12:
        return None
    level, trend = float(v[0]), float(v[1] - v[0])
    resid = []
    for y in v[1:]:
        pred = level + trend
        resid.append(y - pred)
        new_level = alpha * y + (1 - alpha) * (level + trend)
        trend = beta * (new_level - level) + (1 - beta) * trend
        level = new_level
    dt = float(np.median(np.diff(ts))) or 10.0
    h = horizon_s / dt
    sigma = float(np.std(resid[-30:])) + 1e-9
    mean_h = level + trend * h
    sd_h = sigma * math.sqrt(1 + h * alpha**2)
    risk = 1 - _phi((limit - mean_h) / sd_h)
    eta = None
    if level >= limit:
        eta = 0.0
    elif trend > 0:
        eta = (limit - level) / trend * dt
    pts = []
    for k in np.linspace(0, h, 7):
        sd = sigma * math.sqrt(1 + k * alpha**2)
        m = level + trend * k
        pts.append((float(ts[-1] + k * dt), m, m - 1.96 * sd, m + 1.96 * sd))
    return Forecast(node, metric, "slo_breach", "holt_linear", horizon_s, limit, level, eta, float(risk), sd_h, pts,
                    {"trend_per_min": trend / dt * 60, "sigma": sigma})


def resource_limits(graph_node: dict, metric: str) -> float | None:
    cfg = graph_node.get("attrs", {}).get("config", {})
    return {"memory": 100.0, "cpu": 97.0, "queue_depth": 20000.0, "disk": 100.0,
            "db_connections": float(cfg.get("max_connections", 0)) or None}.get(metric)


def forecast_env(store, env_id: str, graph, now: datetime, horizon_s: int = 900,
                 slo: dict | None = None) -> list[Forecast]:
    out = []
    start = now - timedelta(minutes=8)
    for n in graph.service_nodes():
        nd = graph.node(n)
        for metric in ("memory", "queue_depth", "db_connections", "cpu", "disk"):
            limit = resource_limits(nd, metric)
            if limit is None:
                continue
            ts, v = store.series(env_id, n, metric, start, now)
            if not len(v):
                continue
            f = trend_to_limit(ts, v, limit, horizon_s, n, metric)
            if f and f.risk_score > 0.05:
                out.append(f)
    for (node, metric), limit in (slo or {}).items():
        ts, v = store.series(env_id, node, metric, now - timedelta(minutes=15), now)
        f = holt(ts, v, limit, horizon_s, node, metric)
        if f and f.risk_score > 0.05:
            out.append(f)
    return out
