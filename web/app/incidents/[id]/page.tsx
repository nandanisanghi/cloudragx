"use client";

import clsx from "clsx";
import { useParams } from "next/navigation";
import { useState } from "react";
import { CurveChart } from "@/components/charts";
import { Badge, Button, Card, Empty, ErrorNote, OriginBadge, fmtDur, fmtTime, pct, statusTone } from "@/components/ui";
import { post } from "@/lib/api";
import { useLedger, usePoll } from "@/lib/hooks";
import type { Evidence, Hypothesis, Incident, LedgerEvent, PlanOption } from "@/lib/types";

type Step = { id: string; seq: number; tool: string; thought: string; args: Record<string, unknown>; result: Record<string, unknown>; evidence_ids: string[]; error: string | null; duration_ms: number };
type Detail = {
  incident: Incident & { details: { uncertainty?: string; blast_radius?: { affected: { node: string; status: string; path: string[]; impact: number }[]; assumptions: string[] } | null; changes?: { ts: string; service: string; description: string; actor: string }[]; recommendation?: unknown; policy?: { reasons: string[] } } };
  anomalies: { id: string; node_key: string; metric: string; method: string; onset: string; score: number; value: number; baseline: number; active: boolean }[];
  hypotheses: Hypothesis[];
  evidence: Evidence[];
  timeline: LedgerEvent[];
  investigation: { id: string; mode: string; status: string; steps_used: number; report: { summary?: string; uncertainty?: string; runbooks?: { title: string; citation: string }[]; next_tests?: string[]; stopped_reason?: string; rejected_citations?: string[]; language_note?: string } } | null;
  steps: Step[];
  plan: { assumptions: string[]; model_fit: Record<string, unknown> } | null;
  options: PlanOption[];
  approvals: { id: string; plan_option_id: string; status: string; level: number; decided_by: string | null; reason: string }[];
  executions: { id: string; kind: string; action: { id: string; params: Record<string, unknown> }; status: string; started_at: string; result: { message?: string }; inverse_action: unknown }[];
  verifications: { id: string; status: string; due_at: string; finished_at: string | null; checks: { node: string; metric: string; baseline?: number; current?: number; limit?: number; ok: boolean; check?: string }[] }[];
};

const FLOW = ["DETECTED", "TRIAGED", "INVESTIGATING", "DIAGNOSED", "PLANNING", "AWAITING_APPROVAL", "EXECUTING", "VERIFYING", "RESOLVED", "CLOSED"];

function actionLabel(a: { id: string; params: Record<string, unknown> }) {
  const p = Object.entries(a.params).map(([k, v]) => `${k}=${v}`).join(", ");
  return `${a.id}(${p})`;
}

export default function IncidentRoom() {
  const { id } = useParams<{ id: string }>();
  const { data, error, refresh } = usePoll<Detail>(`/incidents/${id}`, 4000);
  useLedger(data?.incident.env_id, (_t, ev) => (ev as LedgerEvent).incident_id === id && refresh());
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [closeForm, setCloseForm] = useState({ confirmed_root: "", confirmed_fault_class: "", notes: "" });

  if (!data) return <ErrorNote error={error} />;
  const inc = data.incident;
  const ev = Object.fromEntries(data.evidence.map((e) => [e.id, e]));
  const pending = data.approvals.find((a) => a.status === "pending");
  const flowIdx = FLOW.indexOf(inc.status);

  async function decide(approvalId: string, d: "approve" | "reject") {
    setBusy(true);
    setMsg(null);
    try {
      await post(`/approvals/${approvalId}/${d}`, { reason: d === "approve" ? "approved from incident room" : "rejected from incident room" });
      setMsg(d === "approve" ? "Approved. The engine executes on its next tick, then verifies recovery from telemetry." : "Rejected. The engine will consider the next option.");
      refresh();
    } catch (e) {
      setMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">{inc.title}</h1>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted">
            <Badge tone={statusTone(inc.status)}>{inc.status}</Badge>
            <Badge tone={inc.severity === "sev1" ? "bad" : "warn"}>{inc.severity}</Badge>
            <span>onset {fmtTime(inc.onset)} · detected {fmtTime(inc.detected_at)} (+{fmtDur((+new Date(inc.detected_at) - +new Date(inc.onset)) / 1000)})</span>
            {inc.resolved_at && <span>· resolved {fmtTime(inc.resolved_at)} (MTTR {fmtDur((+new Date(inc.resolved_at) - +new Date(inc.onset)) / 1000)})</span>}
            <span>· attempts {inc.attempts}</span>
          </div>
        </div>
      </div>

      <div className="flex flex-wrap gap-1">
        {FLOW.map((s, i) => (
          <span key={s} className={clsx("rounded px-2 py-0.5 text-[10px] font-medium", i < flowIdx ? "bg-accent/20 text-accent" : i === flowIdx ? "bg-accent text-white" : "bg-panel-2 text-muted")}>{s}</span>
        ))}
        {["ESCALATED", "ROLLED_BACK"].includes(inc.status) && <span className="rounded bg-bad px-2 py-0.5 text-[10px] font-medium text-white">{inc.status}</span>}
      </div>

      {pending && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-warn/40 bg-warn/10 p-4">
          <div className="text-sm">
            <div className="font-semibold text-warn">Approval required (L{pending.level})</div>
            <div className="mt-0.5">{actionLabel(data.options.find((o) => o.id === pending.plan_option_id)!.action)} — runs against the <b>simulator</b> only.</div>
          </div>
          <div className="flex gap-2">
            <Button variant="primary" disabled={busy} onClick={() => decide(pending.id, "approve")}>Approve</Button>
            <Button variant="danger" disabled={busy} onClick={() => decide(pending.id, "reject")}>Reject</Button>
          </div>
        </div>
      )}
      {Boolean(inc.details?.recommendation) && (
        <div className="rounded-xl border border-accent/40 bg-accent/10 p-4 text-sm">
          <div className="font-semibold text-accent">Recommended action, not executed</div>
          <div className="mt-0.5">{actionLabel(inc.details.recommendation as Parameters<typeof actionLabel>[0])}</div>
          <div className="mt-1 text-xs text-muted">{inc.details.policy?.reasons?.join("; ")}. Apply it yourself if you agree; CloudRAG X keeps watching and closes the incident once health checks pass.</div>
        </div>
      )}
      {msg && <div className="rounded-md border border-line bg-panel-2 px-3 py-2 text-sm">{msg}</div>}

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="min-w-0 space-y-4 xl:col-span-2">
          <Card title="Diagnosis" actions={data.investigation && <Badge tone="info">{data.investigation.mode} investigator · {data.investigation.steps_used} steps</Badge>}>
            <p className="text-sm">{inc.summary || "Investigation pending (the engine waits ~60 s for symptoms to settle)."}</p>
            {inc.details?.uncertainty && <p className="mt-2 text-xs text-warn">{inc.details.uncertainty}</p>}
            {data.investigation?.report.language_note && <p className="mt-1 text-[11px] text-muted">{data.investigation.report.language_note}</p>}
          </Card>

          <Card title="Root-cause hypotheses">
            {data.hypotheses.length ? (
              <div className="space-y-2">
                {data.hypotheses.map((h) => (
                  <div key={h.id} className="rounded-lg border border-line bg-panel-2">
                    <button className="flex w-full items-center justify-between gap-3 px-3 py-2 text-left" onClick={() => setOpen(open === h.id ? null : h.id)}>
                      <div className="min-w-0">
                        <div className="text-sm font-medium">#{h.rank} {h.node_key} · {h.fault_class.replaceAll("_", " ")}</div>
                        <div className="truncate text-xs text-muted">{h.description}</div>
                      </div>
                      <div className="flex shrink-0 items-center gap-2">
                        <div className="h-1.5 w-24 rounded bg-bg"><div className="h-1.5 rounded bg-accent" style={{ width: `${Math.min(h.score, 1) * 100}%` }} /></div>
                        <span className="w-10 text-right text-xs tabular-nums">{h.score.toFixed(2)}</span>
                        <Badge tone={h.status.startsWith("confirmed") ? "ok" : h.status === "rejected" ? "bad" : "muted"}>{h.status}</Badge>
                      </div>
                    </button>
                    {open === h.id && (
                      <div className="space-y-2 border-t border-line px-3 py-2 text-xs">
                        <div className="flex flex-wrap gap-2">{Object.entries(h.components).map(([k, v]) => <Badge key={k} tone="info">{k} {v.toFixed(2)}</Badge>)}</div>
                        <div><div className="mb-1 font-semibold text-ok">Supporting evidence</div>
                          <ul className="space-y-0.5">{h.supporting.map((eid) => ev[eid] && <li key={eid} className="flex gap-2"><Badge>{ev[eid].kind}</Badge><span>{ev[eid].summary}</span></li>)}</ul></div>
                        {h.contradicting.length > 0 && <div><div className="mb-1 font-semibold text-bad">Contradicting evidence</div>
                          <ul className="space-y-0.5">{h.contradicting.map((eid) => ev[eid] && <li key={eid}>{ev[eid].summary}</li>)}</ul></div>}
                        {h.tests.length > 0 && <div><div className="mb-1 font-semibold">Tests that would confirm</div><ul className="list-disc pl-4">{h.tests.map((t) => <li key={t}>{t}</li>)}</ul></div>}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            ) : <Empty>No hypotheses yet.</Empty>}
          </Card>

          <Card title="Recovery options (Lab)" actions={<Badge tone="info">predicted</Badge>}>
            {data.options.length ? (
              <>
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead className="text-left text-muted"><tr><th className="py-1">#</th><th>Action</th><th>Expected improvement</th><th>TTR</th><th>Risk</th><th>Cost Δ/h</th><th>Durable</th><th>Utility</th><th>Policy</th><th>Status</th></tr></thead>
                    <tbody>{data.options.map((o) => (
                      <tr key={o.id} className="border-t border-line align-top">
                        <td className="py-1.5">{o.rank}</td>
                        <td className="font-mono">{actionLabel(o.action)}<div className="font-sans text-[10px] text-muted">{o.expected.rationale?.join("; ") ?? o.expected.note}</div></td>
                        <td>{pct(o.expected.improvement, 0)} {o.expected.interval && <span className="text-muted">[{pct(o.expected.interval[0], 0)}–{pct(o.expected.interval[1], 0)}]</span>}</td>
                        <td>{fmtDur(o.expected.time_to_recover_s)}</td>
                        <td>{o.risk.toFixed(2)}</td>
                        <td>${o.cost_delta_per_hour.toFixed(2)}</td>
                        <td>{o.expected.durable === false ? "no" : "yes"}</td>
                        <td className="tabular-nums">{o.utility.toFixed(2)}</td>
                        <td>{o.policy?.decision ? <Badge tone={statusTone(o.policy.decision)} title={o.policy.reasons?.join("\n")}>{o.policy.decision} L{o.policy.level}</Badge> : "—"}</td>
                        <td><Badge tone={statusTone(o.status)}>{o.status}</Badge></td>
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
                {data.options.some((o) => o.expected.curve) && (
                  <div className="mt-3"><div className="mb-1 text-xs text-muted">Projected health deficit (lower is better) over the next 10 minutes</div>
                    <CurveChart curves={data.options.filter((o) => o.expected.curve).slice(0, 5).map((o) => ({ name: `${o.action.id}${o.action.params.replicas ? `×${o.action.params.replicas}` : ""}`, points: o.expected.curve! }))} />
                  </div>
                )}
                {data.plan?.assumptions?.length ? <ul className="mt-2 list-disc pl-4 text-[11px] text-muted">{data.plan.assumptions.map((a) => <li key={a}>{a}</li>)}</ul> : null}
              </>
            ) : <Empty>No plan yet.</Empty>}
          </Card>

          <Card title="Execution & verification">
            {data.executions.length ? (
              <ul className="space-y-2 text-xs">
                {data.executions.map((x) => (
                  <li key={x.id} className="flex items-center justify-between gap-2 rounded bg-panel-2 px-2 py-1.5">
                    <span><Badge tone={x.kind === "rollback" ? "warn" : "info"}>{x.kind}</Badge> <span className="font-mono">{actionLabel(x.action)}</span> · {fmtTime(x.started_at)} · {x.result?.message}</span>
                    <Badge tone={statusTone(x.status)}>{x.status}</Badge>
                  </li>
                ))}
                {data.verifications.map((v) => (
                  <li key={v.id} className="rounded border border-line p-2">
                    <div className="mb-1 flex items-center justify-between"><span>Verification due {fmtTime(v.due_at)}</span><Badge tone={statusTone(v.status)}>{v.status}</Badge></div>
                    <div className="grid gap-1 sm:grid-cols-2">{v.checks.map((c, i) => (
                      <div key={i} className={clsx("rounded px-2 py-0.5", c.ok ? "bg-ok/10" : "bg-bad/10")}>{c.node}.{c.metric} {c.check ?? ""} {c.current !== undefined && <>now {c.current} ≤ {c.limit} (base {c.baseline})</>}</div>
                    ))}</div>
                  </li>
                ))}
              </ul>
            ) : <Empty>Nothing executed yet.</Empty>}
          </Card>

          <Card title="Investigation trace (tool calls)">
            {data.steps.length ? (
              <ol className="space-y-1 text-xs">
                {data.steps.map((s) => (
                  <li key={s.id} className="rounded bg-panel-2 px-2 py-1.5">
                    <div className="flex items-center justify-between"><span><b>{s.seq}. {s.tool}</b> <span className="font-mono text-muted">{JSON.stringify(s.args)}</span></span><span className="text-muted">{s.duration_ms.toFixed(0)} ms · {s.evidence_ids.length} evidence</span></div>
                    {s.thought && <div className="text-muted">{s.thought}</div>}
                    {s.error && <div className="text-bad">{s.error}</div>}
                  </li>
                ))}
              </ol>
            ) : <Empty>No steps yet.</Empty>}
            {data.investigation?.report.runbooks?.length ? (
              <div className="mt-3 text-xs"><div className="mb-1 font-semibold">Runbooks consulted</div>{data.investigation.report.runbooks.map((r) => <div key={r.citation} className="text-accent">{r.citation}</div>)}</div>
            ) : null}
          </Card>
        </div>

        <div className="min-w-0 space-y-4">
          <Card title="Blast radius">
            {inc.details?.blast_radius ? (
              <ul className="space-y-1 text-xs">
                {inc.details.blast_radius.affected.map((a) => (
                  <li key={a.node} className="flex items-center justify-between gap-2"><span className="truncate">{a.path.join(" → ")}</span><OriginBadge origin={a.status} /></li>
                ))}
              </ul>
            ) : <Empty>Computed during investigation.</Empty>}
          </Card>
          <Card title="Anomalies">
            <ul className="space-y-1 text-xs">{data.anomalies.map((a) => (
              <li key={a.id} className="flex items-center justify-between"><span>{fmtTime(a.onset)} <b>{a.node_key}</b>.{a.metric}</span><span className="flex items-center gap-1 text-muted">{a.method} <Badge tone={a.active ? "bad" : "muted"}>{a.score.toFixed(1)}</Badge></span></li>
            ))}</ul>
          </Card>
          <Card title="Changes before onset">
            {inc.details?.changes?.length ? <ul className="space-y-1 text-xs">{inc.details.changes.map((c, i) => <li key={i}><span className="text-muted">{fmtTime(c.ts)}</span> {c.description} <span className="text-muted">({c.actor})</span></li>)}</ul> : <Empty>none recorded</Empty>}
          </Card>
          <Card title="Timeline (ledger)">
            <ol className="max-h-96 space-y-1 overflow-auto text-xs">
              {data.timeline.map((e) => (
                <li key={e.id} className="flex gap-2"><span className="w-16 shrink-0 text-muted">{fmtTime(e.sim_time ?? e.created_at)}</span><span><b>{e.type}</b> {e.type === "incident.status_changed" ? `${e.payload.from} → ${e.payload.to}${e.payload.reason ? ` (${e.payload.reason})` : ""}` : ""}{e.type === "anomaly.detected" ? `${e.payload.node}.${e.payload.metric}` : ""} {e.actor !== "system" && <span className="text-muted">by {e.actor}</span>}</span></li>
              ))}
            </ol>
          </Card>
          {["RESOLVED", "ESCALATED"].includes(inc.status) && (
            <Card title="Close with confirmed root cause">
              <div className="space-y-2 text-sm">
                <input placeholder="confirmed root (e.g. payment)" value={closeForm.confirmed_root} onChange={(e) => setCloseForm({ ...closeForm, confirmed_root: e.target.value })} className="w-full rounded border border-line bg-panel-2 px-2 py-1" />
                <input placeholder="fault class (e.g. bad_deployment)" value={closeForm.confirmed_fault_class} onChange={(e) => setCloseForm({ ...closeForm, confirmed_fault_class: e.target.value })} className="w-full rounded border border-line bg-panel-2 px-2 py-1" />
                <textarea placeholder="notes" value={closeForm.notes} onChange={(e) => setCloseForm({ ...closeForm, notes: e.target.value })} className="w-full rounded border border-line bg-panel-2 px-2 py-1" rows={3} />
                <Button variant="primary" disabled={!closeForm.confirmed_root || !closeForm.confirmed_fault_class} onClick={async () => { await post(`/incidents/${id}/close`, closeForm); refresh(); }}>Close incident</Button>
                <p className="text-[11px] text-muted">Closing writes an incident report into the knowledge base and records whether the diagnosis was correct.</p>
              </div>
            </Card>
          )}
        </div>
      </div>
    </div>
  );
}
