"""ClickHouse implementation of the TelemetryStore interface (data plane for real volumes)."""

from __future__ import annotations

import json
from collections import defaultdict

import numpy as np

from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint, Span
from cloudragx.telemetry.store import _SEV, log_template

DDL = [
    """CREATE TABLE IF NOT EXISTS metrics (
        env_id LowCardinality(String), service LowCardinality(String), metric LowCardinality(String),
        ts DateTime64(3, 'UTC'), value Float64, origin LowCardinality(String)
    ) ENGINE = MergeTree PARTITION BY toDate(ts) ORDER BY (env_id, service, metric, ts) TTL toDateTime(ts) + INTERVAL 30 DAY""",
    """CREATE TABLE IF NOT EXISTS logs (
        env_id LowCardinality(String), service LowCardinality(String), ts DateTime64(3, 'UTC'),
        severity LowCardinality(String), sev_num UInt8, message String, template String, trace_id String,
        attrs String, origin LowCardinality(String)
    ) ENGINE = MergeTree PARTITION BY toDate(ts) ORDER BY (env_id, service, ts) TTL toDateTime(ts) + INTERVAL 14 DAY""",
    """CREATE TABLE IF NOT EXISTS spans (
        env_id LowCardinality(String), trace_id String, span_id String, parent_id String,
        service LowCardinality(String), peer LowCardinality(String), operation String,
        start DateTime64(3, 'UTC'), duration_ms Float64, error UInt8, origin LowCardinality(String)
    ) ENGINE = MergeTree PARTITION BY toDate(start) ORDER BY (env_id, start) TTL toDateTime(start) + INTERVAL 7 DAY""",
    """CREATE TABLE IF NOT EXISTS changes (
        env_id LowCardinality(String), service LowCardinality(String), ts DateTime64(3, 'UTC'),
        kind LowCardinality(String), description String, before String, after String, actor String,
        origin LowCardinality(String)
    ) ENGINE = MergeTree ORDER BY (env_id, ts)""",
]


class ClickHouseStore:
    def __init__(self, host: str, port: int, user: str, password: str, database: str):
        import clickhouse_connect

        admin = clickhouse_connect.get_client(host=host, port=port, username=user, password=password)
        admin.command(f"CREATE DATABASE IF NOT EXISTS {database}")
        self.c = clickhouse_connect.get_client(host=host, port=port, username=user, password=password, database=database)
        for stmt in DDL:
            self.c.command(stmt)

    # metrics
    def write_metrics(self, env_id, points: list[MetricPoint], origin="observed"):
        if points:
            self.c.insert("metrics", [[env_id, p.service, p.metric, p.ts, float(p.value), origin] for p in points],
                          column_names=["env_id", "service", "metric", "ts", "value", "origin"])

    def series(self, env_id, service, metric, start, end):
        r = self.c.query(
            "SELECT toUnixTimestamp64Milli(ts)/1000.0, value FROM metrics WHERE env_id={e:String} AND service={s:String}"
            " AND metric={m:String} AND ts BETWEEN {a:DateTime64(3)} AND {b:DateTime64(3)} ORDER BY ts",
            parameters={"e": env_id, "s": service, "m": metric, "a": start, "b": end},
        )
        if not r.result_rows:
            return np.array([]), np.array([])
        arr = np.array(r.result_rows, dtype=float)
        return arr[:, 0], arr[:, 1]

    def latest(self, env_id):
        r = self.c.query(
            "SELECT service, metric, argMax(value, ts) FROM metrics WHERE env_id={e:String} GROUP BY service, metric",
            parameters={"e": env_id},
        )
        out: dict = defaultdict(dict)
        for svc, m, v in r.result_rows:
            out[svc][m] = v
        return dict(out)

    def list_series(self, env_id):
        r = self.c.query("SELECT DISTINCT service, metric FROM metrics WHERE env_id={e:String} ORDER BY 1, 2",
                         parameters={"e": env_id})
        return [tuple(x) for x in r.result_rows]

    # logs
    def write_logs(self, env_id, logs: list[LogRecord], origin="observed"):
        if logs:
            self.c.insert("logs", [[env_id, r.service, r.ts, r.severity, _SEV.get(r.severity, 1), r.message,
                                    r.template or log_template(r.message), r.trace_id, json.dumps(r.attrs), origin]
                                   for r in logs],
                          column_names=["env_id", "service", "ts", "severity", "sev_num", "message", "template",
                                        "trace_id", "attrs", "origin"])

    def search_logs(self, env_id, start, end, service=None, severity=None, q=None, limit=200):
        where = ["env_id={e:String}", "ts BETWEEN {a:DateTime64(3)} AND {b:DateTime64(3)}", "sev_num >= {sv:UInt8}"]
        p = {"e": env_id, "a": start, "b": end, "sv": _SEV.get((severity or "DEBUG").upper(), 0), "l": limit}
        if service:
            where.append("service={s:String}")
            p["s"] = service
        if q:
            where.append("positionCaseInsensitive(message, {q:String}) > 0")
            p["q"] = q
        r = self.c.query(f"SELECT ts, service, severity, message, template, trace_id, attrs FROM logs WHERE {' AND '.join(where)}"
                         " ORDER BY ts DESC LIMIT {l:UInt32}", parameters=p)
        return [LogRecord(ts=row[0], service=row[1], severity=row[2], message=row[3], template=row[4],
                          trace_id=row[5], attrs=json.loads(row[6] or "{}")) for row in r.result_rows]

    def log_patterns(self, env_id, start, end, service=None, min_severity="WARN", limit=20):
        p = {"e": env_id, "a": start, "b": end, "sv": _SEV.get(min_severity, 2), "l": limit}
        extra = ""
        if service:
            extra = " AND service={s:String}"
            p["s"] = service
        r = self.c.query("SELECT service, template, count(), min(ts), any(severity) FROM logs WHERE env_id={e:String}"
                         " AND ts BETWEEN {a:DateTime64(3)} AND {b:DateTime64(3)} AND sev_num >= {sv:UInt8}" + extra +
                         " GROUP BY service, template ORDER BY count() DESC LIMIT {l:UInt32}", parameters=p)
        return [{"service": s, "template": t, "count": n, "first_seen": f.isoformat(), "severity": sv}
                for s, t, n, f, sv in r.result_rows]

    # spans
    def write_spans(self, env_id, spans: list[Span], origin="observed"):
        if spans:
            self.c.insert("spans", [[env_id, s.trace_id, s.span_id, s.parent_id, s.service, s.peer, s.operation,
                                     s.start, s.duration_ms, int(s.error), origin] for s in spans],
                          column_names=["env_id", "trace_id", "span_id", "parent_id", "service", "peer", "operation",
                                        "start", "duration_ms", "error", "origin"])

    def call_stats(self, env_id, start, end):
        r = self.c.query("SELECT service, peer, count(), avg(duration_ms), avg(error) FROM spans WHERE env_id={e:String}"
                         " AND peer != '' AND start BETWEEN {a:DateTime64(3)} AND {b:DateTime64(3)} GROUP BY service, peer"
                         " ORDER BY 1, 2", parameters={"e": env_id, "a": start, "b": end})
        return [{"caller": a, "callee": b, "count": n, "avg_ms": ms, "error_rate": er} for a, b, n, ms, er in r.result_rows]

    def span_red(self, env_id, start, end):
        r = self.c.query("SELECT service, peer, count(), sum(error), quantile(0.95)(duration_ms) FROM spans"
                         " WHERE env_id={e:String} AND start BETWEEN {a:DateTime64(3)} AND {b:DateTime64(3)}"
                         " GROUP BY service, peer ORDER BY 1, 2", parameters={"e": env_id, "a": start, "b": end})
        return [{"service": a, "peer": b, "count": n, "errors": int(er), "p95_ms": float(p)}
                for a, b, n, er, p in r.result_rows]

    def traces(self, env_id, start, end, service=None, limit=20):
        p = {"e": env_id, "a": start, "b": end, "l": limit}
        extra = ""
        if service:
            extra = " AND service={s:String}"
            p["s"] = service
        ids = self.c.query("SELECT trace_id FROM spans WHERE env_id={e:String} AND start BETWEEN {a:DateTime64(3)} AND"
                           " {b:DateTime64(3)}" + extra + " GROUP BY trace_id ORDER BY min(start) DESC LIMIT {l:UInt32}",
                           parameters=p).result_rows
        if not ids:
            return []
        r = self.c.query("SELECT trace_id, span_id, parent_id, service, operation, start, duration_ms, error, peer FROM spans"
                         " WHERE env_id={e:String} AND trace_id IN {ids:Array(String)}",
                         parameters={"e": env_id, "ids": [i[0] for i in ids]})
        by: dict = defaultdict(list)
        for row in r.result_rows:
            by[row[0]].append(Span(*row[:7], error=bool(row[7]), peer=row[8]))
        return list(by.values())

    # changes
    def write_changes(self, env_id, changes: list[ChangeEvent], origin="observed"):
        if changes:
            self.c.insert("changes", [[env_id, c.service, c.ts, c.kind, c.description, json.dumps(c.before),
                                       json.dumps(c.after), c.actor, origin] for c in changes],
                          column_names=["env_id", "service", "ts", "kind", "description", "before", "after", "actor", "origin"])

    def changes(self, env_id, start, end, service=None):
        p = {"e": env_id, "a": start, "b": end}
        extra = ""
        if service:
            extra = " AND service={s:String}"
            p["s"] = service
        r = self.c.query("SELECT ts, service, kind, description, before, after, actor FROM changes WHERE env_id={e:String}"
                         " AND ts BETWEEN {a:DateTime64(3)} AND {b:DateTime64(3)}" + extra + " ORDER BY ts", parameters=p)
        return [ChangeEvent(ts=a, service=b, kind=c, description=d, before=json.loads(e), after=json.loads(f), actor=g)
                for a, b, c, d, e, f, g in r.result_rows]

    def drop_env(self, env_id):
        for t in ("metrics", "logs", "spans", "changes"):
            self.c.command(f"ALTER TABLE {t} DELETE WHERE env_id = %(e)s", parameters={"e": env_id})


def make_store(settings) -> object:
    if settings.telemetry_backend == "clickhouse":
        return ClickHouseStore(settings.clickhouse_host, settings.clickhouse_port, settings.clickhouse_user,
                               settings.clickhouse_password, settings.clickhouse_database)
    from cloudragx.telemetry.store import MemoryStore

    if settings.telemetry_backend == "memory":
        return MemoryStore()
    from cloudragx.telemetry.durable import DurableStore

    return DurableStore(telemetry_path(settings), retention_hours=settings.telemetry_retention_hours)


def telemetry_path(settings) -> str:
    if settings.telemetry_path:
        return settings.telemetry_path
    url = settings.database_url
    if url.startswith("sqlite:///") and not url.endswith(":memory:"):
        db = url[len("sqlite:///"):]
        return (db[:-3] if db.endswith(".db") else db) + ".telemetry.db"
    return "./cloudragx-telemetry.db"
