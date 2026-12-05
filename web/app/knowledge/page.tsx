"use client";

import { useState } from "react";
import { Badge, Button, Card, Empty, ErrorNote } from "@/components/ui";
import { api, post } from "@/lib/api";
import { usePoll } from "@/lib/hooks";

type Doc = { id: string; title: string; kind: string; source: string; version: number; chunks: number; chars: number; created_at: string };
type Hit = { chunk_id: string; title: string; kind: string; heading: string; text: string; score: number; bm25: number; citation: string; version: number };

export default function Knowledge() {
  const docs = usePoll<Doc[]>("/knowledge/documents", 15000);
  const [q, setQ] = useState("database connections exhausted after config change");
  const [hybrid, setHybrid] = useState(true);
  const [rerank, setRerank] = useState(true);
  const [hits, setHits] = useState<Hit[] | null>(null);
  const [form, setForm] = useState({ title: "", content: "", kind: "runbook" });
  const [err, setErr] = useState<string | null>(null);

  async function search() {
    setErr(null);
    try {
      setHits(await api<Hit[]>(`/knowledge/search?q=${encodeURIComponent(q)}&hybrid=${hybrid}&rerank=${rerank}`));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Knowledge Center</h1>
        <p className="text-xs text-muted">Optional retrieval over runbooks and past incident reports (BM25 + vector, reciprocal-rank fusion, rerank). Retrieved text informs investigations but can never authorise an action.</p>
      </div>
      <ErrorNote error={err} />
      <Card title="Hybrid search">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <input value={q} onChange={(e) => setQ(e.target.value)} onKeyDown={(e) => e.key === "Enter" && search()} className="min-w-[280px] flex-1 rounded border border-line bg-panel-2 px-3 py-1.5" />
          <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={hybrid} onChange={(e) => setHybrid(e.target.checked)} />vector</label>
          <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={rerank} onChange={(e) => setRerank(e.target.checked)} />rerank</label>
          <Button variant="primary" onClick={search}>Search</Button>
        </div>
        {hits && (
          <ol className="mt-3 space-y-2">
            {hits.length ? hits.map((h, i) => (
              <li key={h.chunk_id} className="rounded-lg border border-line bg-panel-2 p-3 text-sm">
                <div className="flex items-center justify-between"><span className="font-medium">{i + 1}. {h.citation}</span><span className="flex gap-1"><Badge>{h.kind}</Badge><Badge tone="info">rrf {h.score}</Badge><Badge>bm25 {h.bm25}</Badge></span></div>
                <p className="mt-1 whitespace-pre-wrap text-xs text-muted">{h.text}</p>
              </li>
            )) : <Empty>No results.</Empty>}
          </ol>
        )}
      </Card>
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title={`Documents (${docs.data?.length ?? 0})`}>
          <ul className="divide-y divide-line text-sm">
            {docs.data?.map((d) => (
              <li key={d.id} className="flex items-center justify-between py-1.5">
                <span className="min-w-0 truncate">{d.title}</span>
                <span className="flex shrink-0 gap-1"><Badge tone={d.kind === "incident_report" ? "violet" : "info"}>{d.kind}</Badge><Badge>v{d.version}</Badge><Badge>{d.chunks} chunks</Badge></span>
              </li>
            ))}
          </ul>
        </Card>
        <Card title="Add runbook / document (markdown)">
          <div className="space-y-2 text-sm">
            <input placeholder="Title" value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} className="w-full rounded border border-line bg-panel-2 px-2 py-1" />
            <select value={form.kind} onChange={(e) => setForm({ ...form, kind: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1"><option>runbook</option><option>doc</option><option>incident_report</option></select>
            <textarea placeholder="# Heading\nContent…" rows={8} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} className="w-full rounded border border-line bg-panel-2 px-2 py-1 font-mono text-xs" />
            <Button variant="primary" disabled={!form.title || !form.content} onClick={async () => {
              setErr(null);
              try { await post("/knowledge/documents", form); setForm({ title: "", content: "", kind: "runbook" }); docs.refresh(); } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
            }}>Ingest</Button>
            <p className="text-[11px] text-muted">Re-ingesting a title creates a new version and replaces its chunks.</p>
          </div>
        </Card>
      </div>
    </div>
  );
}
