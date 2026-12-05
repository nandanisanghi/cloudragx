"""SLOs, burn rates and per-service health checks (used by detection, UI and verification)."""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

DEFAULT_SLOS = [
    {"id": "gateway-availability", "node": "gateway", "metric": "error_rate", "objective": 0.99, "limit": 0.01},
    {"id": "gateway-latency", "node": "gateway", "metric": "p95_ms", "objective": 0.99, "limit": 400.0},
]


def slo_limits(slos=DEFAULT_SLOS) -> dict[tuple[str, str], float]:
    return {(s["node"], s["metric"]): s["limit"] for s in slos}


def slo_status(store, env_id: str, now: datetime, slos=DEFAULT_SLOS) -> list[dict]:
    out = []
    for s in slos:
        res = {"id": s["id"], "node": s["node"], "metric": s["metric"], "limit": s["limit"], "objective": s["objective"]}
        for label, mins in (("5m", 5), ("1h", 60)):
            ts, v = store.series(env_id, s["node"], s["metric"], now - timedelta(minutes=mins), now)
            if len(v):
                good = float(np.mean(v <= s["limit"]))
                res[f"compliance_{label}"] = round(good, 4)
                res[f"burn_rate_{label}"] = round((1 - good) / (1 - s["objective"]), 2)
                res["current"] = round(float(v[-1]), 4)
        res["breached"] = res.get("burn_rate_5m", 0) > 1 and res.get("burn_rate_1h", 0) > 1
        out.append(res)
    return out


def baseline_value(store, env_id: str, node: str, metric: str, before: datetime, minutes: int = 30) -> float | None:
    ts, v = store.series(env_id, node, metric, before - timedelta(minutes=minutes), before)
    return float(np.median(v)) if len(v) else None


def health_check(store, env_id: str, node: str, now: datetime, baseline_before: datetime, window_s: int = 120) -> dict:
    """Is ``node`` back to its pre-incident behaviour? Compares the recent window with the baseline."""
    checks = []
    ok_all = True
    # absolute "healthy with headroom" ceilings: a service busier than before (e.g. after a traffic surge) but within
    # these limits is healthy, so verification does not demand a return to the exact pre-incident load
    healthy_ceiling = {"saturation": 0.85, "memory": 80.0, "disk": 80.0}
    for metric, abs_tol, rel_tol in (("error_rate", 0.01, 2.0), ("p95_ms", 60.0, 1.75), ("saturation", 0.1, 1.4),
                                      ("queue_depth", 500.0, 2.0), ("memory", 10.0, 1.3), ("disk", 8.0, 1.15),
                                      ("packet_loss", 0.01, 2.0), ("hit_rate", -0.1, 1.0)):
        base = baseline_value(store, env_id, node, metric, baseline_before)
        ts, v = store.series(env_id, node, metric, now - timedelta(seconds=window_s), now)
        if base is None or not len(v):
            continue
        cur = float(np.median(v))
        if abs_tol < 0:  # higher is better (hit rate): must not fall more than |abs_tol| below baseline
            limit = base + abs_tol
            ok = cur >= limit
        else:
            limit = max(base * rel_tol, base + abs_tol, healthy_ceiling.get(metric, 0.0))
            ok = cur <= limit
        ok_all &= ok
        checks.append({"node": node, "metric": metric, "baseline": round(base, 4), "current": round(cur, 4),
                       "limit": round(limit, 4), "ok": bool(ok)})
    return {"node": node, "ok": ok_all, "checks": checks}


def service_health(latest: dict[str, float], anomalous: bool) -> str:
    if not latest:
        return "unknown"
    err, p95, sat = latest.get("error_rate", 0), latest.get("p95_ms", 0), latest.get("saturation", 0)
    if err > 0.1 or p95 > 2000 or sat > 1.3:
        return "critical"
    if anomalous or err > 0.02 or p95 > 800 or sat > 0.95:
        return "degraded"
    return "healthy"
