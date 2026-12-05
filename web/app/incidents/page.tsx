"use client";

import Link from "next/link";
import { useState } from "react";
import { Badge, Card, Empty, fmtDur, fmtTime, statusTone } from "@/components/ui";
import { useEnv } from "@/lib/env-context";
import { useLedger, usePoll } from "@/lib/hooks";
import type { Incident } from "@/lib/types";

export default function Incidents() {
  const { env } = useEnv();
  const [filter, setFilter] = useState("");
  const { data, refresh } = usePoll<{ items: Incident[]; total: number }>(env ? `/incidents?env_id=${env.id}&limit=100${filter ? `&status=${filter}` : ""}` : null, 5000, [filter]);
  useLedger(env?.id, (t) => t.startsWith("incident") && refresh());
  if (!env) return <Empty>Select or create an environment.</Empty>;
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold">Incident Command Center</h1>
        <select value={filter} onChange={(e) => setFilter(e.target.value)} className="rounded-md border border-line bg-panel-2 px-2 py-1 text-sm">
          <option value="">all</option><option value="open">open</option><option value="AWAITING_APPROVAL">awaiting approval</option><option value="RESOLVED">resolved</option><option value="ESCALATED">escalated</option><option value="CLOSED">closed</option>
        </select>
      </div>
      <Card>
        {data?.items.length ? (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-xs text-muted">
                <tr><th className="py-2">Incident</th><th>Status</th><th>Sev</th><th>Suspected root</th><th>Detected</th><th>Onset → detect</th><th>MTTR</th><th>Affected</th></tr>
              </thead>
              <tbody>
                {data.items.map((i) => (
                  <tr key={i.id} className="border-t border-line hover:bg-white/5">
                    <td className="py-2 pr-3"><Link href={`/incidents/${i.id}`} className="font-medium hover:text-accent">{i.title}</Link></td>
                    <td><Badge tone={statusTone(i.status)}>{i.status}</Badge></td>
                    <td><Badge tone={i.severity === "sev1" ? "bad" : i.severity === "sev2" ? "warn" : "muted"}>{i.severity}</Badge></td>
                    <td className="text-xs">{i.root_node_key ? <>{i.root_node_key} · {i.fault_class?.replaceAll("_", " ")}</> : "—"}</td>
                    <td className="text-xs tabular-nums">{fmtTime(i.detected_at)}</td>
                    <td className="text-xs tabular-nums">{fmtDur((new Date(i.detected_at).getTime() - new Date(i.onset).getTime()) / 1000)}</td>
                    <td className="text-xs tabular-nums">{i.resolved_at ? fmtDur((new Date(i.resolved_at).getTime() - new Date(i.onset).getTime()) / 1000) : "—"}</td>
                    <td className="text-xs">{i.affected.length}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <Empty>No incidents. Start a fault scenario from Scenarios &amp; Research.</Empty>}
      </Card>
    </div>
  );
}
