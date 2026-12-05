"use client";

import { Background, Controls, type Edge, MarkerType, type Node, ReactFlow } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useSearchParams } from "next/navigation";
import { Suspense, useMemo, useState } from "react";
import { MetricChart } from "@/components/charts";
import { Badge, Button, Card, Empty, OriginBadge, fmtTime } from "@/components/ui";
import { api } from "@/lib/api";
import { useEnv } from "@/lib/env-context";
import { useLedger, usePoll } from "@/lib/hooks";

type GNode = { key: string; kind: string; name: string; origin: string; attrs: Record<string, unknown>; state: Record<string, number>; health: string; anomalous: boolean; criticality: number };
type GEdge = { src: string; dst: string; kind: string; attrs: Record<string, unknown> };
type Graph = { nodes: GNode[]; edges: GEdge[]; at: string; graph_hash: string; sync: { last: string | null; stale: boolean } };
type Blast = { origin: string; affected: { node: string; status: string; hops: number; impact: number; path: string[]; eta_s: number | null }[]; assumptions: string[] };

const CLOUD: Record<string, { label: string; bg: string; fg: string }> = {
  aws: { label: "AWS", bg: "#3b2a0a", fg: "#ffb547" },
  azure: { label: "Azure", bg: "#0b2a45", fg: "#5cb8ff" },
  gcp: { label: "GCP", bg: "#0d3320", fg: "#5ee08f" },
};
const HEALTH_COLOR: Record<string, string> ={ healthy: "#22c55e", degraded: "#f59e0b", critical: "#ef4444", unknown: "#8b98b4" };
const EDGE_COLOR: Record<string, string> = { calls: "#4f8cff", publishes_to: "#8b5cf6", consumes_from: "#a78bfa", fronts: "#06b6d4", runs_on: "#334155" };
type OpenInc = { id: string; title: string; status: string; root_node_key: string | null; affected: string[] };

function layout(nodes: GNode[], edges: GEdge[]) {
  const svc = nodes.filter((n) => n.kind !== "k8s_node");
  const level: Record<string, number> = {};
  const calls = edges.filter((e) => e.kind === "calls" || e.kind === "publishes_to");
  const indeg: Record<string, number> = Object.fromEntries(svc.map((n) => [n.key, 0]));
  calls.forEach((e) => (indeg[e.dst] = (indeg[e.dst] ?? 0) + 1));
  const queue = svc.filter((n) => !indeg[n.key]).map((n) => n.key);
  queue.forEach((k) => (level[k] = 0));
  for (let i = 0; i < queue.length; i++) {
    const k = queue[i];
    for (const e of calls.filter((x) => x.src === k)) {
      level[e.dst] = Math.max(level[e.dst] ?? 0, level[k] + 1);
      if (!queue.includes(e.dst)) queue.push(e.dst);
    }
  }
  // consumers sit beside what they consume
  edges.filter((e) => e.kind === "consumes_from").forEach((e) => (level[e.src] = level[e.dst] ?? 3));
  const rows: Record<number, string[]> = {};
  svc.forEach((n) => (rows[level[n.key] ?? 0] ??= []).push(n.key));
  const pos: Record<string, { x: number; y: number }> = {};
  Object.entries(rows).forEach(([lv, keys]) => keys.sort().forEach((k, i) => (pos[k] = { x: i * 210 - ((keys.length - 1) * 210) / 2, y: Number(lv) * 120 })));
  const hosts = nodes.filter((n) => n.kind === "k8s_node");
  const maxLv = Math.max(0, ...Object.keys(rows).map(Number));
  hosts.forEach((h, i) => (pos[h.key] = { x: i * 260 - ((hosts.length - 1) * 260) / 2, y: (maxLv + 1.5) * 120 }));
  return pos;
}

function TwinInner() {
  const { env } = useEnv();
  const params = useSearchParams();
  const [selected, setSelected] = useState<string | null>(params.get("node"));
  const [minutesAgo, setMinutesAgo] = useState(0);
  const [showHosts, setShowHosts] = useState(true);
  const [blast, setBlast] = useState<Blast | null>(null);
  const at = useMemo(() => {
    if (!minutesAgo || !env?.sim_time) return "";
    return `?at=${encodeURIComponent(new Date(new Date(env.sim_time).getTime() - minutesAgo * 60000).toISOString())}`;
  }, [minutesAgo, env?.sim_time]);
  const { data, refresh } = usePoll<Graph>(env ? `/digital-twin/${env.id}/graph${at}` : null, minutesAgo ? 0 : 3000, [at]);
  useLedger(env?.id, (t) => t === "twin.synced" && refresh());
  const incs = usePoll<{ items: OpenInc[] }>(env ? `/incidents?env_id=${env.id}&status=open&limit=5` : null, 3000);
  const openIncs = incs.data?.items ?? [];
  const incSet = new Set(openIncs.flatMap((i) => [...(i.affected ?? []), ...(i.root_node_key ? [i.root_node_key] : [])]));
  const rootSet = new Set(openIncs.map((i) => i.root_node_key).filter(Boolean) as string[]);
  const incKey = openIncs.map((i) => `${i.id}:${i.root_node_key}:${(i.affected ?? []).join(",")}`).join("|");
  const detail = usePoll<{ node: GNode; neighbours: { upstream: string[]; downstream: string[] }; history: { valid_from: string; valid_to: string | null; attrs: Record<string, unknown> }[]; state: Record<string, number>; anomalies: { id: string; metric: string; method: string; score: number; onset: string; active: boolean }[]; dependents: Record<string, number> }>(
    env && selected ? `/digital-twin/${env.id}/nodes/${selected}` : null, 5000, [selected]);

  const { nodes, edges } = useMemo(() => {
    if (!data) return { nodes: [] as Node[], edges: [] as Edge[] };
    const visible = data.nodes.filter((n) => showHosts || n.kind !== "k8s_node");
    const pos = layout(data.nodes, data.edges);
    const blastSet = new Map(blast?.affected.map((a) => [a.node, a.status]) ?? []);
    const ns: Node[] = visible.map((n) => {
      const inBlast = blastSet.get(n.key);
      const ring = blast?.origin === n.key || (!blast && rootSet.has(n.key)) ? "#ef4444"
        : inBlast === "observed" || (!blast && incSet.has(n.key)) ? "#f59e0b" : inBlast === "predicted" ? "#4f8cff" : "transparent";
      return {
        id: n.key,
        position: pos[n.key] ?? { x: 0, y: 0 },
        data: {
          label: (
            <div className="text-left">
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold">{n.name}</span>
                <span className="flex items-center gap-1">
                  {typeof n.attrs?.cloud === "string" && CLOUD[n.attrs.cloud] && (
                    <span className="rounded px-1 text-[9px] font-semibold uppercase" style={{ background: CLOUD[n.attrs.cloud].bg, color: CLOUD[n.attrs.cloud].fg }}>{CLOUD[n.attrs.cloud].label}</span>
                  )}
                  <span className="h-2 w-2 rounded-full" style={{ background: HEALTH_COLOR[n.health] ?? "#8b98b4" }} />
                </span>
              </div>
              <div className="text-[10px] text-[#8b98b4]">{n.kind}{n.attrs?.replicas ? ` · ${n.attrs.replicas}×` : ""}{n.attrs?.version ? ` · ${n.attrs.version}` : ""}</div>
              {n.kind === "k8s_node" ? (
                <div className="mt-1 grid grid-cols-2 gap-x-2 text-[10px] tabular-nums text-[#c7d0e2]">
                  <span>cpu {Math.round(n.state.cpu ?? 0)}%</span>
                  <span className={(n.state.packet_loss ?? 0) > 0.02 ? "text-[#ef4444]" : ""}>loss {((n.state.packet_loss ?? 0) * 100).toFixed(1)}%</span>
                  {n.attrs?.cordoned ? <span className="col-span-2 text-[#f59e0b]">cordoned</span> : null}
                </div>
              ) : (
                <div className="mt-1 grid grid-cols-2 gap-x-2 text-[10px] tabular-nums text-[#c7d0e2]">
                  <span>p95 {Math.round(n.state.p95_ms ?? 0)}ms</span>
                  <span>err {((n.state.error_rate ?? 0) * 100).toFixed(1)}%</span>
                  {n.kind === "external_api" ? <span className="col-span-2">via {String((n.attrs?.config as Record<string, unknown>)?.endpoint ?? "")}</span> : <>
                    <span>cpu {Math.round(n.state.cpu ?? 0)}%</span>
                    <span>mem {Math.round(n.state.memory ?? 0)}%</span></>}
                  {n.state.hit_rate !== undefined && <span>hit {(n.state.hit_rate * 100).toFixed(0)}%</span>}
                  {n.state.disk !== undefined && <span className={n.state.disk > 85 ? "text-[#ef4444]" : ""}>disk {Math.round(n.state.disk)}%</span>}
                </div>
              )}
            </div>
          ),
        },
        style: {
          background: n.kind === "k8s_node" ? "#0f172a" : n.kind === "external_api" ? "#1a1530" : "#161f33",
          borderStyle: n.kind === "external_api" ? "dashed" : "solid",
          color: "#e6ebf5",
          border: `1px solid ${selected === n.key ? "#4f8cff" : n.anomalous ? "#ef4444" : "#233049"}`,
          boxShadow: `0 0 0 3px ${ring}`,
          borderRadius: 10,
          width: 170,
          fontSize: 12,
          padding: 8,
        },
      };
    });
    const ids = new Set(visible.map((n) => n.key));
    const es: Edge[] = data.edges
      .filter((e) => ids.has(e.src) && ids.has(e.dst))
      .map((e, i) => ({
        id: `${e.src}-${e.dst}-${e.kind}-${i}`,
        source: e.src,
        target: e.dst,
        label: e.attrs?.cross_cloud ? `cross-cloud${e.kind === "calls" ? "" : ` ${e.kind}`}` : e.kind === "calls" ? (e.attrs?.source === "traces" ? "traced" : undefined) : e.kind,
        animated: (incSet.has(e.src) && incSet.has(e.dst)) || (e.kind !== "runs_on" && (data.nodes.find((n) => n.key === e.dst)?.anomalous ?? false)),
        style: {
          stroke: incSet.has(e.src) && incSet.has(e.dst) ? "#ef4444" : EDGE_COLOR[e.kind] ?? "#4f8cff",
          strokeWidth: incSet.has(e.src) && incSet.has(e.dst) ? 2 : 1,
          // dotted: dependency known only from config, not yet confirmed by traces (observed environments)
          strokeDasharray: e.kind === "runs_on" ? "3 3" : e.attrs?.inferred && !e.attrs?.traced ? "1 4" : undefined,
        },
        labelStyle: { fill: "#8b98b4", fontSize: 10 },
        labelBgStyle: { fill: "#0a0f1c" },
        markerEnd: { type: MarkerType.ArrowClosed, color: EDGE_COLOR[e.kind] ?? "#4f8cff" },
      }));
    return { nodes: ns, edges: es };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, showHosts, selected, blast, incKey]);

  if (!env) return <Empty>Select or create an environment.</Empty>;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">Infrastructure Digital Twin</h1>
          {openIncs.map((inc) => <a key={inc.id} href={`/incidents/${inc.id}`} className="mr-2 mt-1 inline-block rounded border border-bad/40 bg-bad/10 px-2 py-0.5 text-xs text-bad">Live incident: {inc.title} · {inc.status}</a>)}
          {openIncs.length > 0 && <span className="text-xs text-muted">red = suspected origin, amber = affected</span>}
          <p className="text-xs text-muted">Bitemporal graph of resources, dependencies and runtime state · hash {data?.graph_hash.slice(0, 10)} · last sync {fmtTime(data?.sync.last)} {data?.sync.stale && <Badge tone="warn">stale</Badge>}</p>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <label className="flex items-center gap-2">
            <span className="text-muted">Time travel</span>
            <input type="range" min={0} max={60} step={1} value={minutesAgo} onChange={(e) => setMinutesAgo(Number(e.target.value))} />
            <span className="w-16 tabular-nums">{minutesAgo ? `-${minutesAgo} min` : "live"}</span>
          </label>
          <label className="flex items-center gap-1.5 text-muted"><input type="checkbox" checked={showHosts} onChange={(e) => setShowHosts(e.target.checked)} /> k8s nodes</label>
          {blast && <Button variant="ghost" onClick={() => setBlast(null)}>clear blast radius</Button>}
        </div>
      </div>
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(0,1fr)_380px]">
        <div className="h-[620px] overflow-hidden rounded-xl border border-line bg-panel">
          <ReactFlow nodes={nodes} edges={edges} fitView onNodeClick={(_, n) => setSelected(n.id)} proOptions={{ hideAttribution: true }} minZoom={0.3}>
            <Background color="#233049" gap={24} />
            <Controls showInteractive={false} />
          </ReactFlow>
        </div>
        <div className="min-w-0 space-y-4">
          {!selected || !detail.data ? (
            <Card title="Node details"><Empty>Click a node to inspect state, dependencies and history.</Empty></Card>
          ) : (
            <>
              <Card title={<span className="flex items-center gap-2">{detail.data.node.key} <OriginBadge origin={detail.data.node.origin} /></span>}
                actions={<Button onClick={async () => setBlast(await api<Blast>(`/blast-radius/${env.id}?node=${selected}`))}>Blast radius</Button>}>
                <div className="space-y-3 text-sm">
                  <div className="grid grid-cols-2 gap-2 text-xs">
                    {Object.entries(detail.data.state).map(([k, v]) => (
                      <div key={k} className="flex justify-between rounded bg-panel-2 px-2 py-1"><span className="text-muted">{k}</span><span className="tabular-nums">{Number(v).toFixed(k === "error_rate" ? 4 : 1)}</span></div>
                    ))}
                  </div>
                  <div className="text-xs"><span className="text-muted">Upstream (uses it): </span>{detail.data.neighbours.upstream.join(", ") || "—"}</div>
                  <div className="text-xs"><span className="text-muted">Downstream (it uses): </span>{detail.data.neighbours.downstream.join(", ") || "—"}</div>
                  <div className="text-xs"><span className="text-muted">Could affect: </span>{Object.keys(detail.data.dependents).join(", ") || "—"}</div>
                  <pre className="max-h-28 overflow-auto rounded bg-panel-2 p-2 text-[11px] text-muted">{JSON.stringify(detail.data.node.attrs, null, 1)}</pre>
                </div>
              </Card>
              {blast && (
                <Card title={`Blast radius from ${blast.origin}`}>
                  <ul className="space-y-1 text-xs">
                    {blast.affected.map((a) => (
                      <li key={a.node} className="flex items-center justify-between">
                        <span>{a.path.join(" → ")}</span>
                        <Badge tone={a.status === "observed" ? "warn" : "info"}>{a.status}{a.eta_s ? ` ~${a.eta_s}s` : ""}</Badge>
                      </li>
                    ))}
                  </ul>
                </Card>
              )}
              <Card title="p95 latency"><MetricChart envId={env.id} metric="p95_ms" service={selected} minutes={30} height={140} /></Card>
              <Card title="State history (bitemporal)">
                <ul className="max-h-48 space-y-1 overflow-auto text-xs">
                  {detail.data.history.slice().reverse().map((h) => (
                    <li key={h.valid_from} className="rounded bg-panel-2 px-2 py-1">
                      <span className="text-muted">{fmtTime(h.valid_from)} → {h.valid_to ? fmtTime(h.valid_to) : "now"}</span>{" "}
                      v{String(h.attrs.version ?? "")} · {String(h.attrs.replicas ?? "")}× · {JSON.stringify(h.attrs.config ?? {})}
                    </li>
                  ))}
                </ul>
              </Card>
              <Card title="Anomalies">
                {detail.data.anomalies.length ? (
                  <ul className="space-y-1 text-xs">{detail.data.anomalies.map((a) => (
                    <li key={a.id} className="flex justify-between"><span>{a.metric} · {a.method} · since {fmtTime(a.onset)}</span><Badge tone={a.active ? "bad" : "muted"}>{a.score.toFixed(1)}</Badge></li>
                  ))}</ul>
                ) : <Empty>none</Empty>}
              </Card>
            </>
          )}
        </div>
      </div>
      <div className="flex flex-wrap gap-3 text-xs text-muted">
        {Object.entries(HEALTH_COLOR).map(([k, c]) => <span key={k} className="flex items-center gap-1"><span className="h-2 w-2 rounded-full" style={{ background: c }} />{k}</span>)}
        {Object.entries(EDGE_COLOR).map(([k, c]) => <span key={k} className="flex items-center gap-1"><span className="h-0.5 w-4" style={{ background: c }} />{k}</span>)}
        <span>ring: <span className="text-bad">origin</span> / <span className="text-warn">observed impact</span> / <span className="text-accent">predicted impact</span></span>
        <span>origin badges show observed / simulated / predicted / inferred</span>
      </div>
    </div>
  );
}

export default function TwinPage() {
  return <Suspense><TwinInner /></Suspense>;
}
