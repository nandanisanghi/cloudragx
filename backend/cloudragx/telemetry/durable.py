"""Durable single-process telemetry store: the in-memory store, plus a local SQLite file for real data.

Observed (and inferred) telemetry from connectors cannot be regenerated, so it is written through to SQLite and
reloaded when the API starts: detector baselines, charts, traces and change history survive a restart.
Simulated telemetry stays memory-only (a simulation restarts from its seed anyway).

Reads are served from memory, so query speed is unchanged. For real volumes use ClickHouse instead.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint, Span
from cloudragx.telemetry.store import MemoryStore, log_template

log = logging.getLogger("cloudragx.telemetry.durable")

PERSISTED = ("observed", "inferred")
DDL = [
    """CREATE TABLE IF NOT EXISTS metrics (env_id TEXT, service TEXT, metric TEXT, ts REAL, value REAL,
       PRIMARY KEY (env_id, service, metric, ts)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS logs (env_id TEXT, service TEXT, ts REAL, severity TEXT, message TEXT,
       template TEXT, trace_id TEXT, attrs TEXT)""",
    "CREATE INDEX IF NOT EXISTS logs_env_ts ON logs (env_id, ts)",
    """CREATE TABLE IF NOT EXISTS spans (env_id TEXT, trace_id TEXT, span_id TEXT, parent_id TEXT, service TEXT,
       operation TEXT, start REAL, duration_ms REAL, error INTEGER, peer TEXT)""",
    "CREATE INDEX IF NOT EXISTS spans_env_start ON spans (env_id, start)",
    """CREATE TABLE IF NOT EXISTS changes (env_id TEXT, service TEXT, ts REAL, kind TEXT, description TEXT,
       before TEXT, after TEXT, actor TEXT)""",
    "CREATE INDEX IF NOT EXISTS changes_env_ts ON changes (env_id, ts)",
]


def _dt(t: float) -> datetime:
    return datetime.fromtimestamp(t, UTC)


class DurableStore(MemoryStore):
    """MemoryStore + write-through of observed data to SQLite, reloaded on start.

    Retention: metrics and logs ``retention_hours`` (default 24 h), spans ``span_hours`` (default 2 h; traces are
    bulky and only recent ones drive dependencies), changes 7 days.
    """

    PRUNE_EVERY_S = 600

    def __init__(self, path: str, retention_hours: float = 24.0, span_hours: float = 2.0, **kw):
        super().__init__(**kw)
        self.path = path
        self.retention = timedelta(hours=retention_hours)
        self.span_retention = timedelta(hours=span_hours)
        self._db_lock = threading.Lock()
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        for stmt in DDL:
            self._con.execute(stmt)
        self._last_prune = 0.0
        self._prune(force=True)
        self._load()

    # ------------------------------------------------------------------ persistence
    def _exec_many(self, sql: str, rows: list) -> None:
        if not rows:
            return
        with self._db_lock:
            self._con.execute("BEGIN")
            try:
                self._con.executemany(sql, rows)
                self._con.execute("COMMIT")
            except Exception:
                self._con.execute("ROLLBACK")
                raise
        self._prune()

    def _prune(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_prune < self.PRUNE_EVERY_S:
            return
        self._last_prune = now
        cut, span_cut = now - self.retention.total_seconds(), now - self.span_retention.total_seconds()
        with self._db_lock:
            self._con.execute("DELETE FROM metrics WHERE ts < ?", (cut,))
            self._con.execute("DELETE FROM logs WHERE ts < ?", (cut,))
            self._con.execute("DELETE FROM spans WHERE start < ?", (span_cut,))
            self._con.execute("DELETE FROM changes WHERE ts < ?", (now - 7 * 86400,))

    def _load(self) -> None:
        t0 = time.monotonic()
        with self._db_lock:
            q = self._con.execute
            metrics = q("SELECT env_id, service, metric, ts, value FROM metrics ORDER BY ts").fetchall()
            logs = q("SELECT env_id, service, ts, severity, message, template, trace_id, attrs FROM logs ORDER BY ts").fetchall()
            spans = q("SELECT env_id, trace_id, span_id, parent_id, service, operation, start, duration_ms, error, peer"
                      " FROM spans ORDER BY start").fetchall()
            changes = q("SELECT env_id, service, ts, kind, description, before, after, actor FROM changes ORDER BY ts").fetchall()
        by_env: dict[str, list] = {}
        for e, svc, m, ts, v in metrics:
            by_env.setdefault(e, []).append(MetricPoint(ts=_dt(ts), service=svc, metric=m, value=v))
        for e, pts in by_env.items():
            MemoryStore.write_metrics(self, e, pts)
        for e, svc, ts, sev, msg, tpl, tid, attrs in logs:
            MemoryStore.write_logs(self, e, [LogRecord(ts=_dt(ts), service=svc, severity=sev, message=msg, template=tpl or "",
                                                       trace_id=tid or "", attrs=json.loads(attrs or "{}"))])
        for e, tid, sid, pid, svc, op, st, dur, err, peer in spans:
            MemoryStore.write_spans(self, e, [Span(tid, sid, pid, svc, op, _dt(st), dur, bool(err), peer)])
        for e, svc, ts, kind, desc, before, after, actor in changes:
            MemoryStore.write_changes(self, e, [ChangeEvent(ts=_dt(ts), service=svc, kind=kind, description=desc,
                                                            before=json.loads(before or "{}"),
                                                            after=json.loads(after or "{}"), actor=actor)])
        if metrics or logs or spans or changes:
            log.info("restored observed telemetry from %s: %d points, %d logs, %d spans, %d changes in %.1fs",
                     self.path, len(metrics), len(logs), len(spans), len(changes), time.monotonic() - t0)

    # ------------------------------------------------------------------ writes
    def write_metrics(self, env_id, points, origin="observed"):
        super().write_metrics(env_id, points, origin)
        if origin in PERSISTED:
            self._exec_many("INSERT OR REPLACE INTO metrics VALUES (?,?,?,?,?)",
                            [(env_id, p.service, p.metric, p.ts.timestamp(), float(p.value)) for p in points])

    def write_logs(self, env_id, logs, origin="observed"):
        super().write_logs(env_id, logs, origin)
        if origin in PERSISTED:
            self._exec_many("INSERT INTO logs VALUES (?,?,?,?,?,?,?,?)",
                            [(env_id, r.service, r.ts.timestamp(), r.severity, r.message,
                              r.template or log_template(r.message), r.trace_id, json.dumps(r.attrs or {}, default=str))
                             for r in logs])

    def write_spans(self, env_id, spans, origin="observed"):
        super().write_spans(env_id, spans, origin)
        if origin in PERSISTED:
            self._exec_many("INSERT INTO spans VALUES (?,?,?,?,?,?,?,?,?,?)",
                            [(env_id, s.trace_id, s.span_id, s.parent_id, s.service, s.operation, s.start.timestamp(),
                              s.duration_ms, int(s.error), s.peer) for s in spans])

    def write_changes(self, env_id, changes, origin="observed"):
        super().write_changes(env_id, changes, origin)
        if origin in PERSISTED:
            self._exec_many("INSERT INTO changes VALUES (?,?,?,?,?,?,?,?)",
                            [(env_id, c.service, c.ts.timestamp(), c.kind, c.description,
                              json.dumps(c.before or {}, default=str), json.dumps(c.after or {}, default=str), c.actor)
                             for c in changes])

    def drop_env(self, env_id):
        super().drop_env(env_id)
        with self._db_lock:
            for t in ("metrics", "logs", "spans", "changes"):
                self._con.execute(f"DELETE FROM {t} WHERE env_id = ?", (env_id,))  # noqa: S608 (fixed table names)

    def close(self) -> None:
        with self._db_lock:
            self._con.close()
