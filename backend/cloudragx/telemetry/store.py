"""Telemetry store interface + an in-memory implementation.

The in-memory store is the default for single-process runs, tests and the research harness.
``ClickHouseStore`` (clickhouse.py) implements the same interface for real volumes.
"""

from __future__ import annotations

import bisect
import re
import threading
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from typing import Protocol

import numpy as np

from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint, Span

_NUM = re.compile(r"\b(0x[0-9a-f]+|[0-9a-f]{8,}|\d+(\.\d+)?)\b", re.I)


def log_template(message: str) -> str:
    """Cheap template mining: mask numbers and hex ids (Drain-like grouping)."""
    return _NUM.sub("<*>", message)


def _ts(dt: datetime) -> float:
    return dt.timestamp()


class TelemetryStore(Protocol):
    def write_metrics(self, env_id: str, points: list[MetricPoint], origin: str = "observed") -> None: ...
    def series(self, env_id: str, service: str, metric: str, start: datetime, end: datetime) -> tuple[np.ndarray, np.ndarray]: ...
    def latest(self, env_id: str) -> dict[str, dict[str, float]]: ...
    def list_series(self, env_id: str) -> list[tuple[str, str]]: ...
    def write_logs(self, env_id: str, logs: list[LogRecord], origin: str = "observed") -> None: ...
    def search_logs(self, env_id: str, start: datetime, end: datetime, service: str | None = None,
                    severity: str | None = None, q: str | None = None, limit: int = 200) -> list[LogRecord]: ...
    def log_patterns(self, env_id: str, start: datetime, end: datetime, service: str | None = None,
                     min_severity: str = "WARN", limit: int = 20) -> list[dict]: ...
    def write_spans(self, env_id: str, spans: list[Span], origin: str = "observed") -> None: ...
    def call_stats(self, env_id: str, start: datetime, end: datetime) -> list[dict]: ...
    def span_red(self, env_id: str, start: datetime, end: datetime) -> list[dict]: ...
    def traces(self, env_id: str, start: datetime, end: datetime, service: str | None = None, limit: int = 20) -> list[list[Span]]: ...
    def write_changes(self, env_id: str, changes: list[ChangeEvent], origin: str = "observed") -> None: ...
    def changes(self, env_id: str, start: datetime, end: datetime, service: str | None = None) -> list[ChangeEvent]: ...
    def drop_env(self, env_id: str) -> None: ...


_SEV = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3, "FATAL": 4}


class _Series:
    __slots__ = ("ts", "vals", "cap")

    def __init__(self, cap: int):
        self.ts: list[float] = []
        self.vals: list[float] = []
        self.cap = cap

    def append(self, t: float, v: float) -> None:
        if self.ts and t <= self.ts[-1]:
            i = bisect.bisect_left(self.ts, t)
            if self.ts[i] == t:  # same timestamp again (re-backfill after a restart): keep the newest value
                self.vals[i] = v
                return
            self.ts.insert(i, t)
            self.vals.insert(i, v)
        else:
            self.ts.append(t)
            self.vals.append(v)
        if len(self.ts) > self.cap:
            drop = len(self.ts) - self.cap
            del self.ts[:drop]
            del self.vals[:drop]


class MemoryStore:
    def __init__(self, series_cap: int = 50_000, log_cap: int = 200_000, span_cap: int = 100_000):
        self._lock = threading.RLock()
        self._series: dict[str, dict[tuple[str, str], _Series]] = defaultdict(dict)
        self._logs: dict[str, deque[LogRecord]] = defaultdict(lambda: deque(maxlen=log_cap))
        self._spans: dict[str, deque[Span]] = defaultdict(lambda: deque(maxlen=span_cap))
        self._changes: dict[str, list[ChangeEvent]] = defaultdict(list)
        self._series_cap = series_cap

    # metrics -----------------------------------------------------------------
    def write_metrics(self, env_id, points, origin="observed"):
        with self._lock:
            env = self._series[env_id]
            for p in points:
                s = env.get((p.service, p.metric))
                if s is None:
                    s = env[(p.service, p.metric)] = _Series(self._series_cap)
                s.append(_ts(p.ts), float(p.value))

    def series(self, env_id, service, metric, start, end):
        with self._lock:
            s = self._series.get(env_id, {}).get((service, metric))
            if s is None:
                return np.array([]), np.array([])
            i = bisect.bisect_left(s.ts, _ts(start))
            j = bisect.bisect_right(s.ts, _ts(end))
            return np.array(s.ts[i:j]), np.array(s.vals[i:j])

    def latest(self, env_id):
        out: dict[str, dict[str, float]] = defaultdict(dict)
        with self._lock:
            for (svc, m), s in self._series.get(env_id, {}).items():
                if s.vals:
                    out[svc][m] = s.vals[-1]
        return dict(out)

    def list_series(self, env_id):
        with self._lock:
            return sorted(self._series.get(env_id, {}).keys())

    # logs --------------------------------------------------------------------
    def write_logs(self, env_id, logs, origin="observed"):
        with self._lock:
            buf = self._logs[env_id]
            for rec in logs:
                if not rec.template:
                    rec.template = log_template(rec.message)
                buf.append(rec)

    def _logs_in(self, env_id, start, end):
        return [r for r in self._logs.get(env_id, ()) if start <= r.ts <= end]

    def search_logs(self, env_id, start, end, service=None, severity=None, q=None, limit=200):
        with self._lock:
            rows = self._logs_in(env_id, start, end)
        minsev = _SEV.get((severity or "DEBUG").upper(), 0)
        ql = q.lower() if q else None
        out = [
            r for r in rows
            if (service is None or r.service == service)
            and _SEV.get(r.severity, 1) >= minsev
            and (ql is None or ql in r.message.lower())
        ]
        return out[-limit:][::-1]

    def log_patterns(self, env_id, start, end, service=None, min_severity="WARN", limit=20):
        minsev = _SEV.get(min_severity, 2)
        with self._lock:
            rows = [r for r in self._logs_in(env_id, start, end)
                    if (service is None or r.service == service) and _SEV.get(r.severity, 1) >= minsev]
        c: Counter = Counter()
        first: dict = {}
        sev: dict = {}
        for r in rows:
            k = (r.service, r.template)
            c[k] += 1
            first.setdefault(k, r.ts)
            sev[k] = r.severity
        return [
            {"service": k[0], "template": k[1], "count": n, "first_seen": first[k].isoformat(), "severity": sev[k]}
            for k, n in c.most_common(limit)
        ]

    # traces ------------------------------------------------------------------
    def write_spans(self, env_id, spans, origin="observed"):
        with self._lock:
            self._spans[env_id].extend(spans)

    def call_stats(self, env_id, start, end):
        with self._lock:
            rows = [s for s in self._spans.get(env_id, ()) if start <= s.start <= end and s.peer]
        agg: dict[tuple[str, str], list] = defaultdict(lambda: [0, 0.0, 0])
        for s in rows:
            a = agg[(s.service, s.peer)]
            a[0] += 1
            a[1] += s.duration_ms
            a[2] += int(s.error)
        return [
            {"caller": k[0], "callee": k[1], "count": v[0], "avg_ms": v[1] / v[0], "error_rate": v[2] / v[0]}
            for k, v in sorted(agg.items())
        ]

    def span_red(self, env_id, start, end):
        """Rate/errors/duration per (service, peer); peer "" = spans served by the service itself."""
        with self._lock:
            rows = [x for x in self._spans.get(env_id, ()) if start <= x.start <= end]
        agg: dict[tuple[str, str], list] = defaultdict(list)
        for x in rows:
            agg[(x.service, x.peer)].append(x)
        return [{"service": k[0], "peer": k[1], "count": len(v), "errors": sum(x.error for x in v),
                 "p95_ms": float(np.percentile([x.duration_ms for x in v], 95))} for k, v in sorted(agg.items())]

    def traces(self, env_id, start, end, service=None, limit=20):
        with self._lock:
            rows = [s for s in self._spans.get(env_id, ()) if start <= s.start <= end]
        by: dict[str, list[Span]] = defaultdict(list)
        for s in rows:
            by[s.trace_id].append(s)
        out = [sp for sp in by.values() if service is None or any(x.service == service for x in sp)]
        out.sort(key=lambda sp: min(x.start for x in sp), reverse=True)
        return out[:limit]

    # changes -----------------------------------------------------------------
    def write_changes(self, env_id, changes, origin="observed"):
        with self._lock:
            self._changes[env_id].extend(changes)
            self._changes[env_id].sort(key=lambda c: c.ts)

    def changes(self, env_id, start, end, service=None):
        with self._lock:
            return [c for c in self._changes.get(env_id, ())
                    if start <= c.ts <= end and (service is None or c.service == service)]

    def drop_env(self, env_id):
        with self._lock:
            self._series.pop(env_id, None)
            self._logs.pop(env_id, None)
            self._spans.pop(env_id, None)
            self._changes.pop(env_id, None)


def from_epoch(t: float) -> datetime:
    return datetime.fromtimestamp(t, UTC)
