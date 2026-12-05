"use client";

import { Area, AreaChart, Bar, BarChart, CartesianGrid, Legend, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { usePoll } from "@/lib/hooks";
import { SERIES_COLORS } from "./ui";

type SeriesResp = { series: Record<string, [number, number][]> };

const axis = { stroke: "#8b98b4", fontSize: 11 };
const tip = { contentStyle: { background: "#161f33", border: "1px solid #233049", fontSize: 12 }, labelStyle: { color: "#8b98b4" } };

function merge(series: Record<string, [number, number][]>) {
  const byT = new Map<number, Record<string, number>>();
  for (const [k, pts] of Object.entries(series)) for (const [t, v] of pts) byT.set(t, { ...(byT.get(t) ?? { t }), [k]: v });
  return [...byT.values()].sort((a, b) => a.t - b.t);
}

export function MetricChart({ envId, metric, service, minutes = 30, height = 200, limit, refreshKey }: {
  envId: string; metric: string; service?: string; minutes?: number; height?: number; limit?: number; refreshKey?: unknown;
}) {
  const q = new URLSearchParams({ metric, minutes: String(minutes), ...(service ? { service } : {}) });
  const { data } = usePoll<SeriesResp>(`/telemetry/${envId}/series?${q}`, 5000, [refreshKey]);
  const rows = data ? merge(data.series) : [];
  const keys = data ? Object.keys(data.series) : [];
  if (!rows.length) return <div style={{ height }} className="flex items-center justify-center text-xs text-muted">no data yet</div>;
  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart data={rows} margin={{ top: 4, right: 8, left: -8, bottom: 0 }}>
        <CartesianGrid stroke="#233049" strokeDasharray="3 3" />
        <XAxis dataKey="t" tickFormatter={(t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} {...axis} minTickGap={40} />
        <YAxis {...axis} width={48} />
        <Tooltip {...tip} labelFormatter={(t) => new Date(Number(t)).toLocaleTimeString()} />
        {keys.length > 1 && <Legend wrapperStyle={{ fontSize: 11 }} />}
        {limit !== undefined && <ReferenceLine y={limit} stroke="#ef4444" strokeDasharray="4 4" />}
        {keys.map((k, i) => (
          <Line key={k} dataKey={k} dot={false} strokeWidth={1.6} stroke={SERIES_COLORS[i % SERIES_COLORS.length]} isAnimationActive={false} />
        ))}
      </LineChart>
    </ResponsiveContainer>
  );
}

export function Bars({ data, x, y, height = 140 }: { data: Record<string, unknown>[]; x: string; y: string; height?: number }) {
  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart data={data} margin={{ top: 4, right: 8, left: -16, bottom: 0 }}>
        <CartesianGrid stroke="#233049" strokeDasharray="3 3" vertical={false} />
        <XAxis dataKey={x} {...axis} />
        <YAxis {...axis} allowDecimals={false} />
        <Tooltip {...tip} />
        <Bar dataKey={y} fill="#8b5cf6" radius={[3, 3, 0, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

export function ForecastChart({ points, limit, height = 140 }: { points: number[][]; limit: number; height?: number }) {
  const rows = points.map(([t, m, lo, hi]) => ({ t: t * 1000, m, band: [lo, hi] }));
  return (
    <ResponsiveContainer width="100%" height={height}>
      <AreaChart data={rows} margin={{ top: 4, right: 8, left: -8, bottom: 0 }}>
        <CartesianGrid stroke="#233049" strokeDasharray="3 3" />
        <XAxis dataKey="t" tickFormatter={(t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} {...axis} />
        <YAxis {...axis} width={48} />
        <Tooltip {...tip} labelFormatter={(t) => new Date(Number(t)).toLocaleTimeString()} />
        <Area dataKey="band" stroke="none" fill="#4f8cff" fillOpacity={0.15} isAnimationActive={false} />
        <Line dataKey="m" stroke="#4f8cff" dot={false} isAnimationActive={false} />
        <ReferenceLine y={limit} stroke="#ef4444" strokeDasharray="4 4" label={{ value: "limit", fill: "#ef4444", fontSize: 10 }} />
      </AreaChart>
    </ResponsiveContainer>
  );
}

export function CurveChart({ curves, height = 200 }: { curves: { name: string; points: { t_s: number; deficit: number }[] }[]; height?: number }) {
  const byT = new Map<number, Record<string, number>>();
  curves.forEach((c) => c.points.forEach((p) => byT.set(p.t_s, { ...(byT.get(p.t_s) ?? { t: p.t_s / 60 }), [c.name]: p.deficit })));
  const rows = [...byT.values()].sort((a, b) => a.t - b.t);
  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart data={rows} margin={{ top: 4, right: 8, left: -8, bottom: 0 }}>
        <CartesianGrid stroke="#233049" strokeDasharray="3 3" />
        <XAxis dataKey="t" {...axis} unit="m" />
        <YAxis {...axis} width={40} />
        <Tooltip {...tip} />
        <Legend wrapperStyle={{ fontSize: 11 }} />
        {curves.map((c, i) => (
          <Line key={c.name} dataKey={c.name} dot={false} stroke={SERIES_COLORS[i % SERIES_COLORS.length]} strokeWidth={1.6} isAnimationActive={false} />
        ))}
      </LineChart>
    </ResponsiveContainer>
  );
}
