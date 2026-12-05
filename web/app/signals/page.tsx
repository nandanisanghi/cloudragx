"use client";

import { useState } from "react";
import { MetricChart } from "@/components/charts";
import { Badge, Card, Empty, fmtTime } from "@/components/ui";
import { useEnv } from "@/lib/env-context";
import { usePoll } from "@/lib/hooks";

const METRICS = ["p95_ms", "error_rate", "rps", "cpu", "memory", "saturation", "db_connections", "queue_depth", "disk", "hit_rate", "packet_loss", "restarts", "replicas"];
const SERVICES = ["", "gateway", "frontend", "auth", "order", "payment", "payment-gw", "worker", "db", "cache", "queue", "node-a", "node-b", "node-c"];

type Log = { ts: string; service: string; severity: string; message: string; trace_id: string };
type Pattern = { service: string; template: string; count: number; first_seen: string; severity: string };
type Trace = { trace_id: string; root: string; start: string; duration_ms: number; error: boolean; spans: { span_id: string; parent_id: string; service: string; operation: string; duration_ms: number; error: boolean; peer: string }[] };
type Change = { ts: string; service: string; kind: string; description: string; actor: string };

export default function Signals() {
  const { env } = useEnv();
  const [metric, setMetric] = useState("p95_ms");
  const [service, setService] = useState("");
  const [minutes, setMinutes] = useState(30);
  const [severity, setSeverity] = useState("WARN");
  const [q, setQ] = useState("");
  const [tab, setTab] = useState<"logs" | "patterns" | "traces" | "changes">("logs");
  const svcQ = service ? `&service=${service}` : "";
  const logs = usePoll<Log[]>(env && tab === "logs" ? `/telemetry/${env.id}/logs?severity=${severity}&minutes=${minutes}${svcQ}${q ? `&q=${encodeURIComponent(q)}` : ""}&limit=300` : null, 5000, [tab]);
  const patterns = usePoll<Pattern[]>(env && tab === "patterns" ? `/telemetry/${env.id}/log-patterns?minutes=${minutes}${svcQ}` : null, 5000, [tab]);
  const traces = usePoll<Trace[]>(env && tab === "traces" ? `/telemetry/${env.id}/traces?minutes=5${svcQ}` : null, 8000, [tab]);
  const changes = usePoll<Change[]>(env && tab === "changes" ? `/telemetry/${env.id}/changes?minutes=${Math.max(minutes, 60)}` : null, 5000, [tab]);
  const [openTrace, setOpenTrace] = useState<string | null>(null);

  if (!env) return <Empty>Select or create an environment.</Empty>;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold">Observability Center</h1>
        <div className="flex flex-wrap gap-2 text-sm">
          <select value={metric} onChange={(e) => setMetric(e.target.value)} className="rounded-md border border-line bg-panel-2 px-2 py-1">{METRICS.map((m) => <option key={m}>{m}</option>)}</select>
          <select value={service} onChange={(e) => setService(e.target.value)} className="rounded-md border border-line bg-panel-2 px-2 py-1">{SERVICES.map((s) => <option key={s} value={s}>{s || "all services"}</option>)}</select>
          <select value={minutes} onChange={(e) => setMinutes(Number(e.target.value))} className="rounded-md border border-line bg-panel-2 px-2 py-1">{[15, 30, 60, 180].map((m) => <option key={m} value={m}>last {m} min</option>)}</select>
        </div>
      </div>
      <Card title={<span>{metric} {service ? `· ${service}` : "· all services"} <Badge tone="violet">simulated</Badge></span>}>
        <MetricChart envId={env.id} metric={metric} service={service || undefined} minutes={minutes} height={280} refreshKey={`${metric}${service}${minutes}`} />
      </Card>
      <Card title={
        <div className="flex gap-1">
          {(["logs", "patterns", "traces", "changes"] as const).map((t) => (
            <button key={t} onClick={() => setTab(t)} className={`rounded px-2 py-1 text-xs ${tab === t ? "bg-accent/20 text-ink" : "text-muted hover:text-ink"}`}>{t}</button>
          ))}
        </div>
      } actions={tab === "logs" && (
        <div className="flex gap-2">
          <select value={severity} onChange={(e) => setSeverity(e.target.value)} className="rounded border border-line bg-panel-2 px-2 py-0.5 text-xs">{["DEBUG", "INFO", "WARN", "ERROR", "FATAL"].map((s) => <option key={s}>{s}</option>)}</select>
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="search text" className="w-40 rounded border border-line bg-panel-2 px-2 py-0.5 text-xs" />
        </div>
      )}>
        {tab === "logs" && (
          <div className="max-h-[420px] overflow-auto font-mono text-[11px]">
            {logs.data?.length ? logs.data.map((l, i) => (
              <div key={i} className="flex gap-2 border-b border-line/50 py-0.5">
                <span className="shrink-0 text-muted">{fmtTime(l.ts)}</span>
                <span className={`w-12 shrink-0 ${l.severity === "ERROR" || l.severity === "FATAL" ? "text-bad" : l.severity === "WARN" ? "text-warn" : "text-muted"}`}>{l.severity}</span>
                <span className="w-16 shrink-0 text-accent">{l.service}</span>
                <span className="break-all">{l.message}</span>
              </div>
            )) : <Empty>No matching logs.</Empty>}
          </div>
        )}
        {tab === "patterns" && (
          <table className="w-full text-xs">
            <thead className="text-left text-muted"><tr><th className="py-1">service</th><th>template</th><th>count</th><th>first seen</th></tr></thead>
            <tbody>{patterns.data?.map((p, i) => (
              <tr key={i} className="border-t border-line/60"><td className="py-1 text-accent">{p.service}</td><td className="font-mono">{p.template}</td><td>{p.count}</td><td>{fmtTime(p.first_seen)}</td></tr>
            ))}</tbody>
          </table>
        )}
        {tab === "traces" && (
          <div className="space-y-1 text-xs">
            {traces.data?.map((t) => (
              <div key={t.trace_id} className="rounded border border-line">
                <button onClick={() => setOpenTrace(openTrace === t.trace_id ? null : t.trace_id)} className="flex w-full items-center justify-between px-2 py-1.5 text-left">
                  <span className="font-mono">{t.trace_id.slice(-10)} · {t.root} · {t.spans.length} spans</span>
                  <span className="flex items-center gap-2">{t.error && <Badge tone="bad">error</Badge>}<span className="tabular-nums">{Math.round(t.duration_ms)} ms</span></span>
                </button>
                {openTrace === t.trace_id && (
                  <div className="space-y-0.5 border-t border-line p-2">
                    {t.spans.map((s) => {
                      const w = Math.max(2, (s.duration_ms / Math.max(t.duration_ms, 1)) * 100);
                      return (
                        <div key={s.span_id} className="flex items-center gap-2">
                          <span className="w-40 shrink-0 truncate">{s.operation}</span>
                          <div className="h-2 flex-1 rounded bg-panel-2"><div className={`h-2 rounded ${s.error ? "bg-bad" : "bg-accent"}`} style={{ width: `${Math.min(w, 100)}%` }} /></div>
                          <span className="w-16 text-right tabular-nums">{Math.round(s.duration_ms)}ms</span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )) ?? <Empty>No traces.</Empty>}
          </div>
        )}
        {tab === "changes" && (
          <ul className="space-y-1 text-xs">
            {changes.data?.length ? changes.data.map((c, i) => (
              <li key={i} className="flex items-center gap-2 border-b border-line/50 py-1">
                <span className="w-16 text-muted">{fmtTime(c.ts)}</span>
                <Badge tone={c.kind === "deploy" ? "info" : c.kind === "config" ? "violet" : "muted"}>{c.kind}</Badge>
                <span className="flex-1">{c.description}</span>
                <span className="text-muted">{c.actor}</span>
              </li>
            )) : <Empty>No changes in window.</Empty>}
          </ul>
        )}
      </Card>
    </div>
  );
}
