"""Early-warning (prior-fault) detection: catch an incipient fault *before* any alarm fires.

The regular detectors (robust z > 5 for 3 points, static thresholds) fire once a fault already hurts. Many faults
announce themselves earlier as a small, sustained drift: a leak, a filling disk or queue, a creeping error rate after
a deploy. This module looks only at series that have *not* alarmed yet and combines independent weak signals:

  * EWMA control chart (lambda 0.2, L 3): sustained shifts of about one robust sigma
  * one-sided CUSUM (k 0.5, h 5): accumulated small deviations; also dates when the drift started
  * Mann-Kendall trend test + Theil-Sen slope: a significant monotonic trend in the bad direction, and the time left
    until the metric reaches its limit (robust to spikes, unlike least squares)
  * precursors: a deploy/config change on the same node shortly before the drift, and a rising rate of WARN/ERROR logs

Signals are fused with a noisy-OR, ``risk = 1 - prod(1 - p_i)``, and a warning needs at least two of them
(corroboration keeps diurnal swings and single noisy signals quiet). Only a warning with a significant trend that
reaches a hard limit inside the horizon is *preventive*: it opens an incident so the normal pipeline (RCA, Lab,
policy, approval) can fix it before users notice. Risk scores are uncalibrated (see the research note).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np

from cloudragx.analyzers.base import AnomalyCandidate
from cloudragx.analyzers.detect import DOWN_ONLY, MIN_SCALE, THRESHOLDS
from cloudragx.analyzers.forecast import resource_limits
from cloudragx.telemetry.store import from_epoch

WATCH = ("memory", "disk", "queue_depth", "db_connections", "error_rate", "p95_ms", "saturation", "cpu", "hit_rate")
# Metrics that follow traffic: judged on their residual after regressing on the node's own request rate, so a daily
# traffic swing is not a drift. They get no time-to-limit (a residual has no limit) and so are never preventive.
LOAD_DRIVEN = {"cpu", "saturation", "p95_ms", "db_connections"}
MIN_BASELINE = 40
P = {"ewma": 0.2, "cusum": 0.25, "trend": 0.25, "change": 0.2, "logs": 0.2}
WARN_RISK = 0.5  # shown as a watch-level early warning
PREVENT_RISK = 0.75  # opens a preventive incident (needs a limit crossing inside the horizon)
MODEL_ID = "early_warning_fusion"


@dataclass
class EarlyWarning:
    node: str
    metric: str
    risk: float
    onset: datetime
    value: float
    baseline: float
    limit: float | None
    eta_s: float | None
    signals: list[dict] = field(default_factory=list)
    preventive: bool = False

    @property
    def direction(self) -> str:
        return "down" if self.metric in DOWN_ONLY else "up"

    def summary(self) -> str:
        eta = f"; reaches {self.limit:g} in ~{self.eta_s / 60:.0f} min" if self.eta_s is not None else ""
        return f"{self.node}.{self.metric} drifting ({', '.join(s['kind'] for s in self.signals)}){eta}"

    def to_candidate(self) -> AnomalyCandidate:
        return AnomalyCandidate(self.node, self.metric, "early_warning", self.onset, round(self.risk * 10, 3),
                                self.value, self.baseline, self.direction,
                                {"predicted": True, "risk": round(self.risk, 3), "eta_s": self.eta_s,
                                 "limit": self.limit, "signals": self.signals})

    def to_dict(self) -> dict:
        return {"node": self.node, "metric": self.metric, "risk": round(self.risk, 3), "onset": self.onset.isoformat(),
                "value": self.value, "baseline": self.baseline, "limit": self.limit, "eta_s": self.eta_s,
                "signals": self.signals, "preventive": self.preventive, "summary": self.summary()}


# ---------------------------------------------------------------------------------------------- statistics
def ewma(x: np.ndarray, lam: float = 0.2) -> float:
    z = 0.0
    for v in x:
        z = lam * v + (1 - lam) * z
    return z


def ewma_limit(lam: float = 0.2, L: float = 3.0) -> float:
    """Asymptotic control limit of an EWMA of unit-variance data."""
    return L * math.sqrt(lam / (2 - lam))


def cusum(x: np.ndarray, k: float = 0.5, h: float = 5.0) -> tuple[bool, int]:
    """One-sided upper CUSUM of standardised data. Returns (alarm now, index where the current run started)."""
    s, start = 0.0, 0
    for i, v in enumerate(x):
        if s == 0.0:
            start = i
        s = max(0.0, s + v - k)
    return s > h, start


def mann_kendall_z(x: np.ndarray) -> float:
    """Mann-Kendall trend statistic (normal approximation, no tie correction)."""
    n = len(x)
    if n < 6:
        return 0.0
    diff = np.sign(x[None, :] - x[:, None])
    s = float(np.triu(diff, 1).sum())
    var = n * (n - 1) * (2 * n + 5) / 18.0
    if s > 0:
        return (s - 1) / math.sqrt(var)
    if s < 0:
        return (s + 1) / math.sqrt(var)
    return 0.0


def theil_sen(t: np.ndarray, x: np.ndarray) -> tuple[float, float]:
    """Median of pairwise slopes, and the robust level at the last timestamp."""
    i, j = np.triu_indices(len(x), 1)
    dt = t[j] - t[i]
    ok = dt > 0
    slope = float(np.median((x[j] - x[i])[ok] / dt[ok])) if ok.any() else 0.0
    level = float(np.median(x - slope * (t - t[-1])))
    return slope, level


# ---------------------------------------------------------------------------------------------- one series
def scan_series(ts: np.ndarray, v: np.ndarray, b_end: float, metric: str, limit: float | None, horizon_s: float,
                z_thr: float = 5.0, floors: dict | None = None) -> dict | None:
    """Metric-level signals for one series, or None when there is no drift or the series already alarmed."""
    floors = MIN_SCALE if floors is None else floors
    base, rmask = v[ts <= b_end], ts > b_end
    rt, rv = ts[rmask], v[rmask]
    if len(base) < MIN_BASELINE or len(rv) < 5:
        return None
    med = float(np.median(base))
    scale = max(1.4826 * float(np.median(np.abs(base - med))), floors.get(metric, 1e-3), abs(med) * 0.02)
    sign = -1.0 if metric in DOWN_ONLY else 1.0
    x = sign * (rv - med) / scale
    if len(x) >= 3 and (x[-3:] > z_thr).all():
        return None  # the regular detector owns this one: it is an alarm, not a precursor
    signals, onset_i = [], None
    # a 5-point running median removes blips of one or two samples (a rolling deploy, a GC pause) that would
    # otherwise charge the CUSUM for many minutes; a real drift survives it
    pad = np.concatenate([x[:1], x[:1], x, x[-1:], x[-1:]])
    x = np.array([np.median(pad[i:i + 5]) for i in range(len(x))])
    e = ewma(x)
    if e > ewma_limit():
        signals.append({"kind": "ewma", "p": P["ewma"], "detail": f"EWMA {e:.2f} sigma above baseline"})
    alarm, start = cusum(x)
    if alarm:
        signals.append({"kind": "cusum", "p": P["cusum"], "detail": f"CUSUM drift since {from_epoch(rt[start]).strftime('%H:%M:%S')}"})
        onset_i = start
    tail_t, tail_x = rt[-30:], sign * rv[-30:]
    mk = mann_kendall_z(tail_x)
    # the slope that matters for time-to-limit is the drift's own: fit it from where CUSUM dates the drift (a window
    # that is half flat baseline would halve the slope and push the time-to-limit out)
    seg = len(rt) - onset_i if onset_i is not None else 0
    fit_t, fit_x = (rt[onset_i:], sign * rv[onset_i:]) if seg >= 6 else (tail_t, tail_x)
    slope, level = theil_sen(fit_t[-30:], fit_x[-30:])
    eta = None
    if mk > 2.33 and slope > 0:  # one-sided p < 0.01
        p = P["trend"]
        if limit is not None:
            gap = sign * limit - level
            eta = 0.0 if gap <= 0 else gap / slope
            if eta <= horizon_s:
                p = 0.5 + 0.45 * (1 - eta / horizon_s)
        signals.append({"kind": "trend", "p": round(p, 3),
                        "detail": f"Mann-Kendall z={mk:.1f}, Theil-Sen slope {sign * slope * 60:+.3g}/min"
                                  + (f", limit {limit:g} in ~{eta / 60:.0f} min" if eta is not None else "")})
        if onset_i is None:
            onset_i = max(0, len(rt) - len(tail_t))
    if not signals:
        return None
    return {"signals": signals, "eta_s": None if eta is None or eta > horizon_s else round(eta, 1),
            "onset": float(rt[onset_i or 0]), "value": float(rv[-1]), "baseline": med}


def _limit(graph_node: dict, metric: str) -> float | None:
    lim = resource_limits(graph_node, metric)
    if lim is not None and metric in ("memory", "cpu", "disk"):
        lim = min(lim, 95.0)  # warn before the hard 100 %
    return lim if lim is not None else THRESHOLDS.get(metric)


FAMILY = {"ewma": "shift", "cusum": "shift"}  # EWMA and CUSUM see the same shift: one piece of evidence, not two


def families(signals: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for s in signals:
        f = FAMILY.get(s["kind"], s["kind"])
        out[f] = max(out.get(f, 0.0), s["p"])
    return out


def fuse(signals: list[dict]) -> float:
    """Noisy-OR over independent evidence families."""
    return 1.0 - math.prod(1.0 - p for p in families(signals).values())


# ---------------------------------------------------------------------------------------------- environment
def early_warnings(store, env_id: str, graph, now: datetime, horizon_s: int = 900, baseline_s: int = 3600,
                   recent_s: int = 300, floors: dict | None = None) -> list[EarlyWarning]:
    """Early warnings for every service node, strongest first."""
    out: list[EarlyWarning] = []
    b_start, b_end = now - timedelta(seconds=baseline_s), (now - timedelta(seconds=recent_s)).timestamp()
    changes = None
    for n in graph.service_nodes():
        nd = graph.node(n)
        rps = None
        for metric in WATCH:
            ts, v = store.series(env_id, n, metric, b_start, now)
            if len(v) < MIN_BASELINE:
                continue
            limit, raw = _limit(nd, metric), v
            if metric in LOAD_DRIVEN:
                if rps is None:
                    rps = store.series(env_id, n, "rps", b_start, now)
                v = load_residual(ts, v, *rps, b_end)
                if v is None:
                    continue
                limit = None
            res = scan_series(ts, v, b_end, metric, limit, horizon_s, floors=floors)
            if res is None:
                continue
            res["value"] = float(raw[-1])
            if metric in LOAD_DRIVEN:
                res["baseline"] = float(np.median(raw[ts <= b_end]))
                res["signals"] = [{**s, "detail": s["detail"] + " (traffic-adjusted)"} for s in res["signals"]]
            sig = list(res["signals"])
            if changes is None:
                changes = store.changes(env_id, now - timedelta(minutes=30), now)
            # a precursor change lands shortly before the drift starts (5 min before to 1 min after)
            recent_change = [c for c in changes if c.service == n and c.kind in ("deploy", "config")
                             and res["onset"] - 300 <= c.ts.timestamp() <= res["onset"] + 60]
            if recent_change:
                c = recent_change[-1]
                sig.append({"kind": "change", "p": P["change"], "detail": f"{c.description} at {c.ts.strftime('%H:%M:%S')}"})
            ratio = _log_ratio(store, env_id, n, now, recent_s)
            if ratio is not None and ratio >= 3.0:
                sig.append({"kind": "logs", "p": P["logs"], "detail": f"WARN/ERROR log rate x{ratio:.1f} vs before"})
            risk = fuse(sig)
            if len(families(sig)) < 2 or risk < WARN_RISK:
                continue
            preventive = res["eta_s"] is not None and risk >= PREVENT_RISK
            out.append(EarlyWarning(n, metric, round(risk, 4), from_epoch(res["onset"]), res["value"], res["baseline"],
                                    limit, res["eta_s"], sig, preventive))
    out.sort(key=lambda w: (-w.risk, w.node, w.metric))
    return out


def load_residual(ts: np.ndarray, v: np.ndarray, rts: np.ndarray, rv: np.ndarray, b_end: float) -> np.ndarray | None:
    """``v`` minus what the baseline's linear fit on request rate predicts (workload-normalised residual).

    Returns the raw series when the node reports no request rate, None when the two series cannot be aligned."""
    if not len(rv):
        return v
    idx = np.searchsorted(rts, ts)
    idx = np.clip(idx, 0, len(rts) - 1)
    if np.abs(rts[idx] - ts).max() > 30:  # sampled at different times: no reliable pairing
        return None
    x = rv[idx]
    bm = ts <= b_end
    if bm.sum() < MIN_BASELINE or np.std(x[bm]) < 1e-9:
        return v
    A = np.vstack([x[bm], np.ones(int(bm.sum()))]).T
    (b, a), *_ = np.linalg.lstsq(A, v[bm], rcond=None)
    return v - (a + b * x) + float(np.median(v[bm]))  # keep the original level so floors and limits still read right


def _log_ratio(store, env_id: str, node: str, now: datetime, recent_s: int) -> float | None:
    a = now - timedelta(minutes=35)
    logs = store.search_logs(env_id, a, now, node, "WARN", None, 1000)
    if not logs:
        return None
    cut = now - timedelta(seconds=recent_s)
    recent = sum(1 for r in logs if r.ts >= cut)
    before = len(logs) - recent
    rate_before = before / ((35 * 60 - recent_s) / 60) if before else 0.1
    return (recent / (recent_s / 60)) / rate_before
