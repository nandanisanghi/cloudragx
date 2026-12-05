"use client";

import { useEffect, useState } from "react";
import { CurveChart } from "@/components/charts";
import { Badge, Button, Card, Empty, ErrorNote, fmtDur, pct } from "@/components/ui";
import { post } from "@/lib/api";
import { useEnv } from "@/lib/env-context";
import { usePoll } from "@/lib/hooks";
import type { Incident } from "@/lib/types";

type LabOption = { action: { id: string; params: Record<string, unknown> }; expected_improvement: number; interval: number[]; time_to_recover_s: number | null; durable: boolean; risk: number; cost_delta_per_hour: number; reversible: boolean; utility: number; rationale: string[]; curve: { t_s: number; deficit: number }[] };
type LabResp = { node: string; fault_class: string; at: string; assumptions: string[]; current_deficit: number; options: LabOption[]; model_fit: Record<string, { baseline: Record<string, number>; current: Record<string, number> }> };

const FAULTS = ["memory_leak", "connection_exhaustion", "bad_deployment", "queue_backlog", "cpu_saturation", "error_spike", "latency_regression"];

export default function Lab() {
  const { env } = useEnv();
  const incs = usePoll<{ items: Incident[] }>(env ? `/incidents?env_id=${env.id}&limit=50` : null, 10000);
  const [incId, setIncId] = useState("");
  const [node, setNode] = useState("");
  const [fc, setFc] = useState("");
  const [res, setRes] = useState<LabResp | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inc = incs.data?.items.find((i) => i.id === incId);

  useEffect(() => {
    if (!incId && incs.data?.items.length) setIncId(incs.data.items[0].id);
  }, [incs.data, incId]);
  useEffect(() => {
    setNode(inc?.root_node_key ?? "");
    setFc(inc?.fault_class ?? "");
    setRes(null);
  }, [inc?.id, inc?.root_node_key, inc?.fault_class]);

  async function run() {
    setBusy(true);
    setErr(null);
    try {
      setRes(await post<LabResp>(`/simulations/${incId}`, { node: node || null, fault_class: fc || null }));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  if (!env) return <Empty>Select or create an environment.</Empty>;
  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Recovery Simulation Lab</h1>
        <p className="text-xs text-muted">Counterfactual what-if: each strategy is applied to an isolated branch of the twin and rolled forward with a model fitted from telemetry. Nothing is executed here.</p>
      </div>
      <Card title="Scenario">
        <div className="flex flex-wrap items-end gap-3 text-sm">
          <label className="flex flex-col gap-1"><span className="text-xs text-muted">Incident</span>
            <select value={incId} onChange={(e) => setIncId(e.target.value)} className="max-w-xs rounded border border-line bg-panel-2 px-2 py-1">
              {incs.data?.items.map((i) => <option key={i.id} value={i.id}>{i.title} ({i.status})</option>)}
            </select>
          </label>
          <label className="flex flex-col gap-1"><span className="text-xs text-muted">Hypothesised origin</span>
            <input value={node} onChange={(e) => setNode(e.target.value)} className="w-32 rounded border border-line bg-panel-2 px-2 py-1" />
          </label>
          <label className="flex flex-col gap-1"><span className="text-xs text-muted">Fault class</span>
            <select value={fc} onChange={(e) => setFc(e.target.value)} className="rounded border border-line bg-panel-2 px-2 py-1">
              <option value="">(from diagnosis)</option>{FAULTS.map((f) => <option key={f}>{f}</option>)}
            </select>
          </label>
          <Button variant="primary" onClick={run} disabled={!incId || busy}>{busy ? "Simulating…" : "Run what-if"}</Button>
        </div>
        <div className="mt-2"><ErrorNote error={err} /></div>
      </Card>
      {!res ? <Empty>Pick an incident and run the Lab. Try changing the hypothesised origin to see how recommendations change when the diagnosis is wrong.</Empty> : (
        <>
          <Card title={`Strategies for ${res.fault_class.replaceAll("_", " ")} at ${res.node}`} actions={<><Badge tone="info">predicted</Badge><span className="text-xs text-muted">current deficit {res.current_deficit}</span></>}>
            <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
              {res.options.map((o, i) => (
                <div key={i} className={`rounded-lg border p-3 ${i === 0 ? "border-accent" : "border-line"} bg-panel-2`}>
                  <div className="flex items-center justify-between"><span className="font-mono text-sm">{o.action.id}</span>{i === 0 && <Badge tone="info">best utility</Badge>}</div>
                  <div className="text-xs text-muted">{JSON.stringify(o.action.params)}</div>
                  <div className="mt-2 grid grid-cols-2 gap-1 text-xs">
                    <span className="text-muted">improvement</span><span>{pct(o.expected_improvement, 0)} [{pct(o.interval[0], 0)}–{pct(o.interval[1], 0)}]</span>
                    <span className="text-muted">time to recover</span><span>{fmtDur(o.time_to_recover_s)}</span>
                    <span className="text-muted">risk</span><span>{o.risk.toFixed(2)}</span>
                    <span className="text-muted">cost Δ</span><span>${o.cost_delta_per_hour.toFixed(2)}/h</span>
                    <span className="text-muted">durable / reversible</span><span>{o.durable ? "yes" : "no"} / {o.reversible ? "yes" : "no"}</span>
                    <span className="text-muted">utility</span><span className="font-semibold">{o.utility.toFixed(3)}</span>
                  </div>
                  <ul className="mt-2 list-disc pl-4 text-[11px] text-muted">{o.rationale.map((r) => <li key={r}>{r}</li>)}</ul>
                </div>
              ))}
            </div>
          </Card>
          <Card title="Projected recovery curves (health deficit, lower is better)">
            <CurveChart height={260} curves={res.options.slice(0, 6).map((o) => ({ name: `${o.action.id}${o.action.params.replicas ? `×${o.action.params.replicas}` : ""}`, points: o.curve }))} />
          </Card>
          <Card title="Model fit and assumptions">
            <ul className="list-disc pl-4 text-xs text-muted">{res.assumptions.map((a) => <li key={a}>{a}</li>)}</ul>
            <pre className="mt-2 max-h-56 overflow-auto rounded bg-panel-2 p-2 text-[11px]">{JSON.stringify(res.model_fit, (k, v) => (typeof v === "number" ? Number(v.toFixed(3)) : v), 1)}</pre>
          </Card>
        </>
      )}
    </div>
  );
}
