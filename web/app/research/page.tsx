"use client";

import { FastForward, Pause, Play, RotateCcw, SkipForward, Repeat } from "lucide-react";
import { useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Badge, Button, Card, Empty, ErrorNote, fmtDur, statusTone } from "@/components/ui";
import { post } from "@/lib/api";
import { useEnv } from "@/lib/env-context";
import { usePoll } from "@/lib/hooks";

type Scenario = { id: string; title: string; description: string; duration_ticks: number; onset_tick: number; has_fault: boolean; suite?: string; fault_count?: number };
type Run = { id: string; name: string; status: string; started_at: string; finished_at: string | null; synthetic: boolean; git_sha: string; config: { seeds: number[]; baselines: string[]; ablations: string[] }; summary: Record<string, Record<string, number | null>> };

const BASELINES = ["A_threshold", "B_statistical", "C_no_dependency", "D_dependency", "E_full"];
const ABLATIONS = ["no_graph", "no_temporal", "no_changes", "no_forecast", "no_lab", "no_retrieval", "no_rerank"];
const COLS: [string, string][] = [
  ["detection_f1", "detection F1"], ["false_positives_per_control_run", "FP / control run"], ["mean_detection_delay_s", "detect delay (s)"],
  ["rca_top1", "RCA top-1"], ["rca_top3", "RCA top-3"], ["fault_class_macro_f1", "class macro-F1"], ["evidence_precision", "evidence prec."],
  ["recovery_success_rate", "recovery"], ["mean_mttr_s", "MTTR (s)"], ["unnecessary_action_rate", "unnecessary actions"], ["rollback_rate", "rollback rate"],
];

export default function Research() {
  const { env, reload, setEnvId } = useEnv();
  const scenarios = usePoll<Scenario[]>("/scenarios", 0);
  const runs = usePoll<Run[]>("/evaluations", 5000);
  const [seed, setSeed] = useState(7);
  const [auto, setAuto] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [sel, setSel] = useState<string | null>(null);
  const [exp, setExp] = useState({ seeds: "401,402,403", baselines: [...BASELINES], ablations: [] as string[] });
  const run = runs.data?.find((r) => r.id === sel) ?? runs.data?.find((r) => r.status === "completed");

  async function act(fn: () => Promise<unknown>) {
    setErr(null);
    try {
      await fn();
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Scenarios &amp; Research</h1>
      <ErrorNote error={err} />
      {env && env.mode === "simulated" && (
        <Card title={<span>Current environment: {env.name} <Badge tone={statusTone(env.running ? "running" : "x")}>{env.running ? "running" : env.status}</Badge></span>}>
          <div className="flex flex-wrap items-center gap-2">
            <Button onClick={() => act(() => post(`/environments/${env.id}/start`))} disabled={env.running}><Play className="h-4 w-4" />Start</Button>
            <Button onClick={() => act(() => post(`/environments/${env.id}/pause`))} disabled={!env.running}><Pause className="h-4 w-4" />Pause</Button>
            <Button onClick={() => act(() => post(`/environments/${env.id}/step?ticks=30`))} disabled={env.running} title="advance 5 simulated minutes instantly"><SkipForward className="h-4 w-4" />+5 sim-min</Button>
            <Button onClick={() => act(() => post(`/environments/${env.id}/reset`))}><RotateCcw className="h-4 w-4" />Reset</Button>
            <Button onClick={() => act(() => post(`/environments/${env.id}/replay`))}><Repeat className="h-4 w-4" />Replay</Button>
            <Button variant="primary" disabled={!env.scenario?.has_fault || (env.tick ?? 0) >= (env.scenario?.onset_tick ?? 0) - 4}
              title="skip the 15-minute warm-up and go straight to just before the fault"
              onClick={() => act(() => post(`/environments/${env.id}/jump`))}><FastForward className="h-4 w-4" />Jump to fault</Button>
            <label className="flex items-center gap-1 text-xs text-muted">speed
              <select value={env.ticks_per_second ?? 2} onChange={(e) => act(() => post(`/environments/${env.id}/speed?tps=${e.target.value}`))}
                className="rounded border border-line bg-panel-2 px-1 py-0.5 text-ink">
                {[0.5, 1, 2, 4, 8].map((v) => <option key={v} value={v}>{v} tick/s ({v * 10}× real time)</option>)}
              </select>
            </label>
            <span className="text-xs text-muted">tick {env.tick ?? 0}{env.scenario ? ` · fault injected at tick ${env.scenario.onset_tick}` : ""} · 1 tick = 10 simulated seconds</span>
          </div>
        </Card>
      )}
      <Card title="Scenario library" actions={
        <div className="flex items-center gap-3 text-xs">
          <label className="flex items-center gap-1">seed <input type="number" value={seed} onChange={(e) => setSeed(Number(e.target.value))} className="w-16 rounded border border-line bg-panel-2 px-1 py-0.5" /></label>
          <label className="flex items-center gap-1"><input type="checkbox" checked={auto} onChange={(e) => setAuto(e.target.checked)} /> auto-remediate (L3)</label>
        </div>
      }>
        {(["core", "hard", "multicloud"] as const).map((suite) => (
        <div key={suite} className="mb-4 last:mb-0">
        <div className="mb-2 text-xs text-muted">{suite === "core" ? "Demo scenarios: one clear fault each" : suite === "hard" ? "Hard benchmark: gradual, flapping, low-severity, noisy and two-fault cases"
          : "Multi-cloud: edge on AWS, services on Google Cloud, data on Azure; cross-cloud root causes and early warnings"}</div>
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {scenarios.data?.filter((s) => (s.suite ?? "core") === suite).map((s) => (
            <div key={s.id} className="flex flex-col justify-between rounded-lg border border-line bg-panel-2 p-3">
              <div>
                <div className="flex items-center justify-between"><span className="font-medium">{s.title}</span><span className="flex gap-1">{suite === "hard" && <Badge tone="violet">hard</Badge>}{suite === "multicloud" && <Badge tone="info">3 clouds</Badge>}{s.has_fault ? <Badge tone="bad">{(s.fault_count ?? 1) > 1 ? `${s.fault_count} faults` : "fault"}</Badge> : <Badge tone="ok">control</Badge>}</span></div>
                <p className="mt-1 text-xs text-muted">{s.description}</p>
              </div>
              <Button className="mt-3 self-start" variant="primary" onClick={() => act(async () => {
                const e = await post<{ id: string }>("/environments", { name: `${s.id}-${seed}`, scenario_id: s.id, seed, auto_remediate: auto, start: true });
                setEnvId(e.id);
              })}><Play className="h-4 w-4" />Launch</Button>
            </div>
          ))}
        </div>
        </div>
        ))}
      </Card>

      <Card title="Experiments" actions={<Badge tone="violet">synthetic results</Badge>}>
        <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
          <div className="space-y-3 text-sm">
            <label className="block text-xs text-muted">Seeds (held-out test seeds are 401–410)
              <input value={exp.seeds} onChange={(e) => setExp({ ...exp, seeds: e.target.value })} className="mt-1 w-full rounded border border-line bg-panel-2 px-2 py-1 text-ink" />
            </label>
            <div><div className="text-xs text-muted">Baselines</div>{BASELINES.map((b) => (
              <label key={b} className="mr-3 inline-flex items-center gap-1 text-xs"><input type="checkbox" checked={exp.baselines.includes(b)} onChange={(e) => setExp({ ...exp, baselines: e.target.checked ? [...exp.baselines, b] : exp.baselines.filter((x) => x !== b) })} />{b}</label>
            ))}</div>
            <div><div className="text-xs text-muted">Ablations of E_full</div>{ABLATIONS.map((b) => (
              <label key={b} className="mr-3 inline-flex items-center gap-1 text-xs"><input type="checkbox" checked={exp.ablations.includes(b)} onChange={(e) => setExp({ ...exp, ablations: e.target.checked ? [...exp.ablations, b] : exp.ablations.filter((x) => x !== b) })} />{b}</label>
            ))}</div>
            <Button variant="primary" onClick={() => act(async () => {
              const r = await post<{ id: string }>("/evaluations", { name: "ui-experiment", seeds: exp.seeds.split(",").map((x) => Number(x.trim())).filter(Boolean), baselines: exp.baselines, ablations: exp.ablations });
              setSel(r.id);
              runs.refresh();
            })}>Run experiment</Button>
            <ul className="space-y-1 text-xs">
              {runs.data?.map((r) => (
                <li key={r.id}><button onClick={() => setSel(r.id)} className={`flex w-full justify-between rounded px-2 py-1 ${run?.id === r.id ? "bg-accent/15" : "hover:bg-white/5"}`}><span>{r.name} · {new Date(r.started_at).toLocaleTimeString()}</span><Badge tone={statusTone(r.status)}>{r.status}</Badge></button></li>
              ))}
            </ul>
          </div>
          <div className="min-w-0">
            {!run ? <Empty>No completed experiment yet. Each case runs a full scenario headless (~1 s); results are joined with sealed ground truth.</Empty> : run.status !== "completed" ? <Empty>Running… ({run.status})</Empty> : (
              <div className="space-y-3">
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead className="text-left text-muted"><tr><th className="py-1">config</th>{COLS.map(([, l]) => <th key={l} className="px-1">{l}</th>)}</tr></thead>
                    <tbody>{Object.entries(run.summary).map(([cfg, m]) => (
                      <tr key={cfg} className="border-t border-line">
                        <td className="py-1 font-mono">{cfg}</td>
                        {COLS.map(([k]) => <td key={k} className="px-1 tabular-nums">{m[k] === null || m[k] === undefined ? "—" : k.endsWith("_s") ? fmtDur(m[k] as number) : String(m[k])}</td>)}
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
                <ResponsiveContainer width="100%" height={240}>
                  <BarChart data={Object.entries(run.summary).map(([cfg, m]) => ({ cfg, "RCA top-1": m.rca_top1, recovery: m.recovery_success_rate, "detection F1": m.detection_f1 }))}>
                    <CartesianGrid stroke="#233049" strokeDasharray="3 3" vertical={false} />
                    <XAxis dataKey="cfg" stroke="#8b98b4" fontSize={10} />
                    <YAxis stroke="#8b98b4" fontSize={11} domain={[0, 1]} />
                    <Tooltip contentStyle={{ background: "#161f33", border: "1px solid #233049", fontSize: 12 }} />
                    <Legend wrapperStyle={{ fontSize: 11 }} />
                    <Bar dataKey="detection F1" fill="#4f8cff" />
                    <Bar dataKey="RCA top-1" fill="#8b5cf6" />
                    <Bar dataKey="recovery" fill="#22c55e" />
                  </BarChart>
                </ResponsiveContainer>
                <p className="text-[11px] text-muted">Synthetic: produced by the built-in simulator, git {run.git_sha}, seeds {run.config.seeds?.join(", ")}. Not evidence of production performance.</p>
              </div>
            )}
          </div>
        </div>
      </Card>
    </div>
  );
}
