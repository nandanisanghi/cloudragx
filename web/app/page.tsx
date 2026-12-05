"use client";

import Link from "next/link";
import { Bars, ForecastChart, MetricChart } from "@/components/charts";
import { Badge, Card, Empty, ErrorNote, Stat, fmtDur, fmtTime, pct, statusTone } from "@/components/ui";
import { useEnv } from "@/lib/env-context";
import { useLedger, usePoll } from "@/lib/hooks";
import type { Incident } from "@/lib/types";

type Dash = {
  now: string;
  health: Record<string, string>;
  health_counts: Record<string, number>;
  open_incidents: Incident[];
  slos: { id: string; current?: number; limit: number; compliance_1h?: number; burn_rate_5m?: number; breached: boolean; metric: string }[];
  predictions: { id: string; node_key: string; metric: string; prediction_type: string; risk_score: number; eta_s: number | null; limit: number; model_id: string; calibrated: boolean; uncertainty: number }[];
  anomaly_trend: { minutes_ago: number; count: number }[];
  active_anomalies: number;
  reliability: { incidents_total: number; incidents_open: number; mttd_s: number | null; mttr_s: number | null; auto_remediated: number; escalated: number; note: string };
};

type Pred = {
  id: string; node_key: string; metric: string; prediction_type: string; forecast: number[][]; limit: number; risk_score: number; eta_s: number | null; predicted_at: string;
  features: { summary?: string; preventive?: boolean; signals?: { kind: string; detail: string }[] };
};

export default function Overview() {
  const { env } = useEnv();
  const { data, error, refresh } = usePoll<Dash>(env ? `/dashboard/${env.id}` : null, 4000);
  useLedger(env?.id, () => refresh());
  const allPreds = usePoll<Pred[]>(env ? `/predictions?env_id=${env.id}&minutes=2` : null, 8000);
  const preds = { data: allPreds.data?.filter((p) => p.prediction_type !== "early_warning") };
  // early warnings stay listed for 15 min (newest per node.metric) so "warned first, alarm later" remains visible
  const ewPoll = usePoll<Pred[]>(env ? `/predictions?env_id=${env.id}&minutes=15` : null, 8000);
  const early = Object.values(Object.fromEntries((ewPoll.data ?? []).filter((p) => p.prediction_type === "early_warning")
    .reverse().map((p) => [`${p.node_key}.${p.metric}`, p]))).sort((a, b) => b.predicted_at.localeCompare(a.predicted_at));
  const fresh = (p: Pred) => data?.now && new Date(data.now).getTime() - new Date(p.predicted_at).getTime() < 120_000;

  if (!env) return <Empty>No environment yet. Go to <Link href="/research" className="text-accent">Scenarios &amp; Research</Link> to create a simulated one.</Empty>;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h1 className="text-xl font-semibold">Overview</h1>
        <span className="text-xs text-muted">{env?.mode === "observed" ? "time" : "sim time"} {fmtTime(data?.now)} · all data in this environment is <Badge tone="violet">{env?.mode === "observed" ? "observed (live)" : "simulated"}</Badge></span>
      </div>
      <ErrorNote error={error} />
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-6">
        <Stat label="Open incidents" value={data?.reliability.incidents_open ?? "—"} tone={data?.reliability.incidents_open ? "bad" : "ok"} />
        <Stat label="Active anomalies" value={data?.active_anomalies ?? "—"} tone={data?.active_anomalies ? "warn" : undefined} />
        <Stat label="Healthy services" value={`${data?.health_counts.healthy ?? 0}/${Object.keys(data?.health ?? {}).length}`} />
        <Stat label="MTTD" value={fmtDur(data?.reliability.mttd_s)} sub="onset → detection" />
        <Stat label="MTTR" value={fmtDur(data?.reliability.mttr_s)} sub="onset → verified recovery" />
        <Stat label="Auto-remediated" value={data?.reliability.auto_remediated ?? 0} sub={`${data?.reliability.escalated ?? 0} escalated`} />
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card title="Service health" className="lg:col-span-1">
          <div className="grid grid-cols-3 gap-2">
            {Object.entries(data?.health ?? {}).map(([svc, h]) => (
              <Link href={`/twin?node=${svc}`} key={svc} className="rounded-lg border border-line bg-panel-2 px-2 py-2 text-center hover:border-accent/50">
                <div className="truncate text-xs font-medium">{svc}</div>
                <div className="mt-1"><Badge tone={statusTone(h)}>{h}</Badge></div>
              </Link>
            ))}
          </div>
        </Card>
        <Card title="SLOs (gateway)" className="lg:col-span-1">
          <div className="space-y-3">
            {data?.slos.map((s) => (
              <div key={s.id} className="flex items-center justify-between gap-2 text-sm">
                <div>
                  <div className="font-medium">{s.id}</div>
                  <div className="text-xs text-muted">now {s.metric === "error_rate" ? pct(s.current) : `${Math.round(s.current ?? 0)} ms`} · limit {s.metric === "error_rate" ? pct(s.limit) : `${s.limit} ms`}</div>
                </div>
                <div className="text-right">
                  <Badge tone={s.breached ? "bad" : "ok"}>{s.breached ? "burning" : "ok"}</Badge>
                  <div className="text-xs text-muted">1h {pct(s.compliance_1h)} · burn {s.burn_rate_5m ?? "—"}x</div>
                </div>
              </div>
            ))}
          </div>
        </Card>
        <Card title="Anomalies (last hour, 5-min buckets)">
          <Bars data={(data?.anomaly_trend ?? []).map((b) => ({ ago: `-${b.minutes_ago}m`, count: b.count }))} x="ago" y="count" />
        </Card>
      </div>

      <Card title="Early warnings (prior-fault detection)" actions={<span className="text-xs text-muted">drifts caught before any alarm</span>}>
        {early.length ? (
          <ul className="divide-y divide-line">
            {early.slice(0, 5).map((p) => (
              <li key={p.id} className="py-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <Link href={`/twin?node=${p.node_key}`} className="hover:text-accent"><b>{p.node_key}</b>.{p.metric}
                    <span className="ml-2 text-xs text-muted">{fresh(p) ? "now" : `seen ${fmtTime(p.predicted_at)}`}</span></Link>
                  <span className="flex gap-1">
                    {p.features.preventive ? <Badge tone="bad">fails in ~{Math.max(1, Math.round((p.eta_s ?? 0) / 60))} min: preventive fix</Badge>
                      : p.eta_s != null ? <Badge tone="warn">limit in ~{Math.round(p.eta_s / 60)} min</Badge> : <Badge tone="warn">drifting</Badge>}
                    <Badge tone="violet" title="noisy-OR of independent signals; not a calibrated probability">risk {p.risk_score.toFixed(2)}</Badge>
                  </span>
                </div>
                <div className="mt-1 flex flex-wrap gap-1">
                  {(p.features.signals ?? []).map((s, i) => <span key={i} className="rounded bg-panel-2 px-1.5 py-0.5 text-[11px] text-muted" title={s.detail}>{s.kind}</span>)}
                </div>
              </li>
            ))}
          </ul>
        ) : <Empty>No early warnings in the last 15 min: nothing is drifting toward a fault. (EWMA, CUSUM, Mann-Kendall trend, change and log precursors are checked on every scan.)</Empty>}
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Gateway p95 latency (ms)"><MetricChart envId={env.id} metric="p95_ms" service="gateway" limit={400} /></Card>
        <Card title="Gateway error rate"><MetricChart envId={env.id} metric="error_rate" service="gateway" limit={0.01} /></Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Active incidents" actions={<Link href="/incidents" className="text-xs text-accent">all incidents →</Link>}>
          {data?.open_incidents.length ? (
            <ul className="divide-y divide-line">
              {data.open_incidents.map((i) => (
                <li key={i.id} className="flex items-center justify-between gap-3 py-2">
                  <Link href={`/incidents/${i.id}`} className="min-w-0">
                    <div className="truncate text-sm font-medium hover:text-accent">{i.title}</div>
                    <div className="text-xs text-muted">detected {fmtTime(i.detected_at)} · {i.affected.length} services</div>
                  </Link>
                  <div className="flex shrink-0 gap-1"><Badge tone="bad">{i.severity}</Badge><Badge tone={statusTone(i.status)}>{i.status}</Badge></div>
                </li>
              ))}
            </ul>
          ) : <Empty>No open incidents.</Empty>}
        </Card>
        <Card title="Predicted risks (next 15 min)">
          {preds.data?.length ? (
            <div className="space-y-3">
              {preds.data.slice(0, 3).map((p) => (
                <div key={p.id}>
                  <div className="flex items-center justify-between text-sm">
                    <span><b>{p.node_key}</b>.{p.metric}</span>
                    <Badge tone={p.risk_score > 0.5 ? "bad" : "warn"} title="model risk score; not a calibrated probability">risk {p.risk_score.toFixed(2)}</Badge>
                  </div>
                  <ForecastChart points={p.forecast} limit={p.limit} height={110} />
                </div>
              ))}
              <p className="text-[11px] text-muted">Risk scores are uncalibrated model outputs (linear trend / Holt). Shaded band: 95% interval.</p>
            </div>
          ) : <Empty>No resource is trending toward a limit.</Empty>}
        </Card>
      </div>
    </div>
  );
}
