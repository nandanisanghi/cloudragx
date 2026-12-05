"use client";

import Link from "next/link";
import { useState } from "react";
import { Badge, Button, Card, Empty, ErrorNote, fmtTime, statusTone } from "@/components/ui";
import { post } from "@/lib/api";
import { useEnv } from "@/lib/env-context";
import { useLedger, usePoll } from "@/lib/hooks";
import type { PlanOption } from "@/lib/types";

type Approval = { id: string; status: string; level: number; requested_at: string; decided_by: string | null; decided_at: string | null; reason: string; option: PlanOption; incident: { id: string; title: string; status: string } };
type Exec = { id: string; incident_id: string; kind: string; action: { id: string; params: Record<string, unknown> }; actuator: string; status: string; started_at: string; result: { message?: string }; inverse_action: { id: string } | null };

export default function Actions() {
  const { env } = useEnv();
  const pending = usePoll<Approval[]>("/approvals?status=pending", 4000);
  const decided = usePoll<Approval[]>("/approvals?status=", 10000);
  const execs = usePoll<Exec[]>(env ? `/remediation/executions?env_id=${env.id}` : null, 5000);
  const catalog = usePoll<Record<string, { title: string; level: number; risk: number; reversible: boolean; description: string }>>("/remediation/catalog", 0);
  const [err, setErr] = useState<string | null>(null);
  useLedger(env?.id, (t) => (t.startsWith("approval") || t.startsWith("execution")) && (pending.refresh(), execs.refresh()));

  async function decide(id: string, d: "approve" | "reject") {
    setErr(null);
    try {
      await post(`/approvals/${id}/${d}`, { reason: `${d} from remediation center` });
      pending.refresh();
      decided.refresh();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Remediation Center</h1>
      <ErrorNote error={err} />
      <Card title="Approval queue">
        {pending.data?.length ? (
          <ul className="divide-y divide-line">
            {pending.data.map((a) => (
              <li key={a.id} className="flex flex-wrap items-center justify-between gap-3 py-2">
                <div className="min-w-0 text-sm">
                  <div className="font-mono">{a.option.action.id} {JSON.stringify(a.option.action.params)}</div>
                  <div className="text-xs text-muted"><Link href={`/incidents/${a.incident.id}`} className="hover:text-accent">{a.incident.title}</Link> · L{a.level} · risk {a.option.risk.toFixed(2)} · expected {Math.round((a.option.expected.improvement ?? 0) * 100)}% · requested {fmtTime(a.requested_at)}</div>
                  <div className="text-[11px] text-muted">{a.option.policy.reasons?.join(" · ")}</div>
                </div>
                <div className="flex gap-2"><Button variant="primary" onClick={() => decide(a.id, "approve")}>Approve</Button><Button variant="danger" onClick={() => decide(a.id, "reject")}>Reject</Button></div>
              </li>
            ))}
          </ul>
        ) : <Empty>No pending approvals.</Empty>}
      </Card>
      <Card title="Execution history">
        {execs.data?.length ? (
          <table className="w-full text-xs">
            <thead className="text-left text-muted"><tr><th className="py-1">Time</th><th>Kind</th><th>Action</th><th>Actuator</th><th>Result</th><th>Inverse</th><th>Status</th></tr></thead>
            <tbody>{execs.data.map((x) => (
              <tr key={x.id} className="border-t border-line">
                <td className="py-1.5">{fmtTime(x.started_at)}</td>
                <td><Badge tone={x.kind === "rollback" ? "warn" : "info"}>{x.kind}</Badge></td>
                <td className="font-mono"><Link href={`/incidents/${x.incident_id}`} className="hover:text-accent">{x.action.id} {JSON.stringify(x.action.params)}</Link></td>
                <td>{x.actuator}</td>
                <td>{x.result?.message}</td>
                <td>{x.inverse_action ? x.inverse_action.id : "—"}</td>
                <td><Badge tone={statusTone(x.status)}>{x.status}</Badge></td>
              </tr>
            ))}</tbody>
          </table>
        ) : <Empty>No executions in this environment.</Empty>}
      </Card>
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Recent decisions">
          <ul className="space-y-1 text-xs">{decided.data?.filter((a) => a.status !== "pending").slice(0, 15).map((a) => (
            <li key={a.id} className="flex justify-between"><span>{a.option.action.id} · {a.decided_by} · {fmtTime(a.decided_at)}</span><Badge tone={statusTone(a.status)}>{a.status}</Badge></li>
          ))}</ul>
        </Card>
        <Card title="Action catalog (the only actions that can ever be executed)">
          <ul className="space-y-1.5 text-xs">{catalog.data && Object.entries(catalog.data).map(([k, v]) => (
            <li key={k}><span className="font-mono">{k}</span> <Badge>L{v.level}</Badge> <Badge>risk {v.risk}</Badge> {v.reversible ? <Badge tone="ok">reversible</Badge> : <Badge tone="warn">no inverse</Badge>}<div className="text-muted">{v.description}</div></li>
          ))}</ul>
        </Card>
      </div>
    </div>
  );
}
