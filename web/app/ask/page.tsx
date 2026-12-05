"use client";

import { Bot, Check, History, Loader2, Plus, Send, ShieldAlert, Trash2, User, Wrench, X } from "lucide-react";
import Link from "next/link";
import { Fragment, useEffect, useRef, useState } from "react";
import { Badge, Button, Card, Empty, ErrorNote } from "@/components/ui";
import { api, post } from "@/lib/api";
import { useEnv } from "@/lib/env-context";
import { usePoll } from "@/lib/hooks";

type Citation = { ref: string; label: string; link: string | null };
type ToolCall = { tool: string; args: Record<string, unknown>; ok: boolean; ms?: number; error?: string };
type Reply = {
  mode: "llm" | "deterministic";
  model: string | null;
  answer: string;
  citations: Citation[];
  rejected_citations: string[];
  tool_calls: ToolCall[];
  stopped: string;
  note?: string;
  conversation_id?: string;
  pending_fixes?: Fix[];
};
type Fix = {
  approval_id: string;
  level: number;
  action: { id: string; params: Record<string, unknown> };
  risk: number;
  incident_id: string;
  incident_title: string;
  root: string | null;
};
type Decision = "approved" | "rejected" | "busy";
type FixGroup = { key: string; main: Fix; dups: Fix[] };

function groupFixes(list: Fix[]): FixGroup[] {
  const out = new Map<string, FixGroup>();
  for (const f of list) {
    const key = JSON.stringify([f.action.id, f.action.params, f.root]);
    const g = out.get(key);
    if (g) g.dups.push(f);
    else out.set(key, { key, main: f, dups: [] });
  }
  return [...out.values()];
}
type Conv = { id: string; title: string; updated_at: string; messages: number };
type Msg =
  | { role: "user"; content: string }
  | { role: "assistant"; content: string; reply: Reply }
  | { role: "status"; content: string; tone: "ok" | "info" | "bad" };

const FINAL = ["RESOLVED", "ROLLED_BACK", "ESCALATED", "CLOSED"];
const STATUS_TEXT: Record<string, [string, "ok" | "info" | "bad"]> = {
  EXECUTING: ["Applying the fix now…", "info"],
  VERIFYING: ["Fix applied. Checking recovery from live metrics (this waits a few minutes for fresh data)…", "info"],
  RESOLVED: ["Done: the system is healthy again. Verification passed and the incident is resolved.", "ok"],
  ROLLED_BACK: ["The fix did not bring the system back, so it was undone automatically (rolled back).", "bad"],
  ESCALATED: ["No safe automatic fix is left; this incident needs a person.", "bad"],
  PLANNING: ["The fix did not work; looking for the next option.", "bad"],
};

const STARTERS = [
  "Abhi kya toot raha hai?",
  "Ye problem kyun hui, aur kya fix hai?",
  "Fix karo",
  "What changed in the last hour?",
  "Which services depend on the database?",
];

function Inline({ text, cites }: { text: string; cites: Map<string, Citation> }) {
  // **bold** and [ref] chips; everything else is plain text (no HTML from the model is ever rendered)
  const parts = text.split(/(\*\*[^*]+\*\*|\[(?:incident|evidence|metric|service|logs|change|runbook):[^\]\n]+\])/g);
  return (
    <>
      {parts.map((p, i) => {
        if (p.startsWith("**") && p.endsWith("**")) return <strong key={i}>{p.slice(2, -2)}</strong>;
        const m = p.match(/^\[(.+)\]$/);
        const c = m && cites.get(m[1]);
        if (c) {
          const chip = (
            <span title={c.label} className="mx-0.5 inline-flex items-center rounded border border-accent/30 bg-accent/10 px-1 py-px font-mono text-[10px] text-accent">
              {c.ref}
            </span>
          );
          return c.link ? <Link key={i} href={c.link} className="hover:underline">{chip}</Link> : <Fragment key={i}>{chip}</Fragment>;
        }
        return <Fragment key={i}>{p}</Fragment>;
      })}
    </>
  );
}

function FixCard({ g, decided, onDecide }: { g: FixGroup; decided?: Decision; onDecide: (g: FixGroup, d: "approve" | "reject") => void }) {
  const f = g.main;
  const params = Object.entries(f.action.params).map(([k, v]) => `${k}=${String(v)}`).join(" ");
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-md border border-line bg-panel-2 px-3 py-2">
      <Wrench className="h-4 w-4 shrink-0 text-accent" />
      <div className="min-w-0 flex-1 text-xs">
        <div><b className="text-sm">{f.action.id}</b> <span className="font-mono">{params}</span> <Badge>L{f.level}</Badge> <span className="text-muted">risk {f.risk.toFixed(2)}</span></div>
        <Link href={`/incidents/${f.incident_id}`} className="text-muted underline">{f.incident_title}</Link>
        {g.dups.length > 0 && <span className="text-muted"> · same fix proposed for {g.dups.length + 1} incidents</span>}
      </div>
      {decided === "approved" ? <Badge tone="ok">Approved: applying, then verifying</Badge>
        : decided === "rejected" ? <Badge>Rejected</Badge>
        : (
          <span className="flex gap-2">
            <Button variant="primary" disabled={decided === "busy"} onClick={() => onDecide(g, "approve")}><Check className="h-3.5 w-3.5" />Approve</Button>
            <Button variant="ghost" disabled={decided === "busy"} onClick={() => onDecide(g, "reject")}><X className="h-3.5 w-3.5" />Reject</Button>
          </span>
        )}
    </div>
  );
}

function Answer({ reply }: { reply: Reply }) {
  const cites = new Map(reply.citations.map((c) => [c.ref, c]));
  const lines = reply.answer.split("\n");
  return (
    <div className="space-y-1 text-sm leading-relaxed">
      {lines.map((l, i) =>
        /^\s*[-*] /.test(l) ? (
          <div key={i} className="flex gap-2 pl-1"><span className="text-muted">•</span><span><Inline text={l.replace(/^\s*[-*] /, "")} cites={cites} /></span></div>
        ) : l.trim() ? (
          <p key={i}><Inline text={l} cites={cites} /></p>
        ) : (
          <div key={i} className="h-1" />
        ),
      )}
      <div className="flex flex-wrap items-center gap-1.5 pt-2 text-[11px] text-muted">
        <Badge tone={reply.mode === "llm" ? "violet" : "muted"}>{reply.mode === "llm" ? reply.model : "keyword mode"}</Badge>
        {reply.stopped !== "answered" && <Badge tone="warn">{reply.stopped}</Badge>}
        {reply.rejected_citations.length > 0 && (
          <Badge tone="warn" title={reply.rejected_citations.join(", ")}>{reply.rejected_citations.length} unsupported citation(s) removed</Badge>
        )}
        {reply.tool_calls.length > 0 && (
          <details className="w-full">
            <summary className="cursor-pointer select-none"><Wrench className="mr-1 inline h-3 w-3" />{reply.tool_calls.length} tool call(s)</summary>
            <ol className="mt-1 space-y-0.5 font-mono">
              {reply.tool_calls.map((t, i) => (
                <li key={i} className={t.ok ? "" : "text-bad"}>
                  {i + 1}. {t.tool}({Object.entries(t.args).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(", ")}){t.ms !== undefined ? ` · ${t.ms} ms` : ""}{t.error ? ` · ${t.error}` : ""}
                </li>
              ))}
            </ol>
          </details>
        )}
        {reply.note && <p className="w-full text-[11px] italic">{reply.note}</p>}
      </div>
    </div>
  );
}

export default function Ask() {
  const { env } = useEnv();
  const status = usePoll<{ llm_available: boolean; model: string | null }>("/assistant/status", 60000);
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [cid, setCid] = useState<string | null>(null);
  const [convs, setConvs] = useState<Conv[]>([]);
  const pending = usePoll<Fix[]>(env ? `/assistant/pending?env_id=${encodeURIComponent(env.id)}` : null, 5000, [env?.id]);
  const fixes = pending.data ?? [];
  const [decisions, setDecisions] = useState<Record<string, Decision>>({});

  function say(content: string, tone: "ok" | "info" | "bad") {
    setMsgs((cur) => [...cur, { role: "status", content, tone }]);
  }

  async function follow(incidentId: string, title: string) {
    // report the incident's progress in the chat until it settles (the fix itself runs in CloudRAG X, not here)
    let last = "";
    for (let i = 0; i < 240; i++) {
      await new Promise((r) => setTimeout(r, 7500));
      let st = "";
      try {
        st = (await api<{ incident: { status: string } }>(`/incidents/${incidentId}`)).incident.status;
      } catch {
        continue;
      }
      if (st !== last && STATUS_TEXT[st]) say(`${title}: ${STATUS_TEXT[st][0]}`, STATUS_TEXT[st][1]);
      last = st;
      if (FINAL.includes(st)) return;
    }
  }

  async function decide(g: FixGroup, d: "approve" | "reject") {
    const f = g.main;
    setErr(null);
    setDecisions((cur) => ({ ...cur, [f.approval_id]: "busy" }));
    try {
      await post(`/approvals/${f.approval_id}/${d}`, { reason: `${d} from Ask` });
      for (const x of g.dups) {
        // the same fix for duplicate incidents of one fault: one approval is enough, the rest are closed as duplicates
        await post(`/approvals/${x.approval_id}/reject`, { reason: `duplicate of ${f.approval_id} (${d}d from Ask)` }).catch(() => undefined);
      }
      setDecisions((cur) => ({ ...cur, [f.approval_id]: d === "approve" ? "approved" : "rejected" }));
      say(d === "approve"
        ? `Approved ${f.action.id} for "${f.incident_title}". CloudRAG X will apply it and verify recovery; progress appears here.`
        : `Rejected ${f.action.id}. CloudRAG X will look for another option or leave it to a person.`, "info");
      pending.refresh();
      if (d === "approve") follow(f.incident_id, f.incident_title);
    } catch (e) {
      setDecisions((cur) => {
        const next = { ...cur };
        delete next[f.approval_id];
        return next;
      });
      setErr(e instanceof Error ? e.message : String(e));
    }
  }
  const end = useRef<HTMLDivElement>(null);

  async function loadConvs(envId: string) {
    try {
      setConvs(await api<Conv[]>(`/assistant/conversations?env_id=${encodeURIComponent(envId)}`));
    } catch {
      setConvs([]);
    }
  }

  useEffect(() => {
    end.current?.scrollIntoView({ behavior: "smooth" });
  }, [msgs, busy]);
  useEffect(() => {
    // a conversation belongs to one environment
    setMsgs([]);
    setCid(null);
    if (env) loadConvs(env.id);
  }, [env?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  async function openConv(id: string) {
    setErr(null);
    try {
      const c = await api<{ messages: { role: "user" | "assistant"; content: string; reply: Reply | null }[] }>(
        `/assistant/conversations/${id}`,
      );
      setMsgs(c.messages.map((m): Msg => (m.role === "assistant" && m.reply ? { role: "assistant", content: m.content, reply: m.reply } : { role: "user", content: m.content })));
      setCid(id);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  async function deleteConv(id: string) {
    try {
      await api(`/assistant/conversations/${id}`, { method: "DELETE" });
      if (id === cid) {
        setMsgs([]);
        setCid(null);
      }
      if (env) loadConvs(env.id);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  async function send(text: string) {
    const q = text.trim();
    if (!q || !env || busy) return;
    setErr(null);
    setInput("");
    const history = msgs.flatMap((m) => (m.role === "status" ? [] : [{ role: m.role, content: m.content }]));
    setMsgs((cur) => [...cur, { role: "user", content: q }]);
    setBusy(true);
    try {
      const reply = await post<Reply>("/assistant/chat", { env_id: env.id, message: q, history, conversation_id: cid });
      setMsgs((cur) => [...cur, { role: "assistant", content: reply.answer, reply }]);
      if (reply.conversation_id) {
        setCid(reply.conversation_id);
        loadConvs(env.id);
      }
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const lastAssistant = msgs.map((m) => m.role).lastIndexOf("assistant");

  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-4">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold">Ask</h1>
          <p className="text-xs text-muted">
            Questions about {env ? <b>{env.name}</b> : "the selected environment"}, answered from read-only tools. Every claim links to the data it came from; the assistant cannot change anything.
          </p>
        </div>
        <div className="flex items-center gap-2">
          {status.data && (
            <Badge tone={status.data.llm_available ? "violet" : "muted"} title={status.data.llm_available ? "Claude answers and picks the tools" : "Set CLOUDRAGX_ANTHROPIC_API_KEY for conversational answers"}>
              {status.data.llm_available ? status.data.model : "keyword mode (no API key)"}
            </Badge>
          )}
          {msgs.length > 0 && (
            <Button variant="ghost" onClick={() => { setMsgs([]); setCid(null); }}><Plus className="h-3.5 w-3.5" />New chat</Button>
          )}
          {cid && <Button variant="ghost" onClick={() => deleteConv(cid)} title="Delete this conversation"><Trash2 className="h-3.5 w-3.5" />Delete</Button>}
        </div>
      </div>
      <ErrorNote error={err} />
      {env && fixes.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 rounded-md border border-warn/40 bg-warn/10 px-3 py-2 text-sm">
          <ShieldAlert className="h-4 w-4 text-warn" />
          <span><b>{groupFixes(fixes).length}</b> fix{groupFixes(fixes).length > 1 ? "es" : ""} waiting for your approval.</span>
          <span className="ml-auto"><Button variant="primary" onClick={() => send("Fix karo")} disabled={busy}>Review in chat</Button></span>
        </div>
      )}
      {env && convs.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <span className="flex items-center gap-1 text-muted"><History className="h-3.5 w-3.5" />Saved:</span>
          {convs.slice(0, 8).map((c) => (
            <span key={c.id} className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 ${c.id === cid ? "border-accent/50 bg-accent/10" : "border-line"}`}>
              <button type="button" onClick={() => openConv(c.id)} title={new Date(c.updated_at).toLocaleString()} className="max-w-[220px] truncate hover:underline">
                {c.title || "(untitled)"}
              </button>
              <button type="button" onClick={() => deleteConv(c.id)} aria-label="Delete conversation" className="text-muted hover:text-bad"><X className="h-3 w-3" /></button>
            </span>
          ))}
        </div>
      )}
      {!env ? (
        <Empty>Create or select an environment first (Scenarios &amp; Research, or Settings for AWS / Kubernetes).</Empty>
      ) : (
        <Card>
          <div className="min-h-[300px] space-y-4">
            {msgs.length === 0 && !busy && (
              <div className="space-y-3 py-6 text-center">
                <Bot className="mx-auto h-8 w-8 text-accent" />
                <p className="text-sm text-muted">Try one of these, or type your own question.</p>
                <div className="flex flex-wrap justify-center gap-2">
                  {STARTERS.map((s) => <Button key={s} onClick={() => send(s)}>{s}</Button>)}
                </div>
              </div>
            )}
            {msgs.map((m, i) => m.role === "status" ? (
              <div key={i} className={`ml-10 flex items-start gap-2 rounded-md border px-3 py-2 text-sm ${m.tone === "ok" ? "border-ok/40 bg-ok/10" : m.tone === "bad" ? "border-bad/40 bg-bad/10" : "border-line bg-panel-2"}`}>
                {m.tone === "ok" ? <Check className="mt-0.5 h-4 w-4 shrink-0 text-ok" /> : m.tone === "bad" ? <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-bad" /> : <Loader2 className="mt-0.5 h-4 w-4 shrink-0 animate-spin text-accent" />}
                <span>{m.content}</span>
              </div>
            ) : (
              <div key={i} className="flex gap-3">
                <div className={`mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full ${m.role === "user" ? "bg-white/10" : "bg-accent/20"}`}>
                  {m.role === "user" ? <User className="h-4 w-4" /> : <Bot className="h-4 w-4 text-accent" />}
                </div>
                <div className="min-w-0 flex-1 pt-0.5">
                  {m.role === "user" ? <p className="whitespace-pre-wrap text-sm">{m.content}</p> : (
                    <>
                      <Answer reply={m.reply} />
                      {i === lastAssistant && (m.reply.pending_fixes ?? []).length > 0 && (
                        <div className="mt-3 space-y-2">
                          <p className="text-xs font-medium text-muted">Waiting for your approval:</p>
                          {groupFixes((m.reply.pending_fixes ?? []).filter((f) => decisions[f.approval_id] || fixes.some((x) => x.approval_id === f.approval_id))).map((g) => (
                            <FixCard key={g.key} g={g} decided={decisions[g.main.approval_id]} onDecide={decide} />
                          ))}
                        </div>
                      )}
                    </>
                  )}
                </div>
              </div>
            ))}
            {busy && (
              <div className="flex items-center gap-2 pl-10 text-sm text-muted">
                <Loader2 className="h-4 w-4 animate-spin" /> Looking at the system…
              </div>
            )}
            <div ref={end} />
          </div>
          <form
            className="mt-4 flex items-end gap-2 border-t border-line pt-3"
            onSubmit={(e) => {
              e.preventDefault();
              send(input);
            }}
          >
            <textarea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  send(input);
                }
              }}
              rows={2}
              maxLength={4000}
              placeholder="e.g. payment API slow kyun hai?"
              aria-label="Your question"
              className="min-h-[44px] flex-1 resize-none rounded-md border border-line bg-panel-2 px-3 py-2 text-sm"
            />
            <Button type="submit" variant="primary" disabled={busy || !input.trim()}><Send className="h-4 w-4" />Ask</Button>
          </form>
        </Card>
      )}
    </div>
  );
}
