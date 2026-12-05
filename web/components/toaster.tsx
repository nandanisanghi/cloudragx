"use client";

import clsx from "clsx";
import { CheckCircle2, Loader2, ShieldAlert, Siren, X } from "lucide-react";
import Link from "next/link";
import { useCallback, useRef, useState } from "react";
import { useEnv } from "@/lib/env-context";
import { useLedger } from "@/lib/hooks";

type Tone = "bad" | "warn" | "info" | "ok";
type Toast = { id: number; tone: Tone; title: string; body?: string; href?: string; link?: string };
type Ev = { incident_id?: string | null; payload?: Record<string, unknown> };

const LIFE: Record<Tone, number> = { ok: 9000, info: 7000, warn: 20000, bad: 15000 };
const ICON = { bad: Siren, warn: ShieldAlert, info: Loader2, ok: CheckCircle2 };
const STYLE: Record<Tone, string> = {
  bad: "border-bad/50 bg-bad/15",
  warn: "border-warn/50 bg-warn/15",
  info: "border-accent/40 bg-panel-2",
  ok: "border-ok/50 bg-ok/15",
};

function act(a: unknown): string {
  const x = (a ?? {}) as { id?: string; params?: Record<string, unknown> };
  const target = x.params?.service ?? x.params?.node ?? "";
  return `${x.id ?? "action"}${target ? ` on ${target}` : ""}`;
}

/** Turns ledger events into short notifications: what broke, what needs approval, what was done, and the outcome. */
function toToast(type: string, e: Ev): Omit<Toast, "id"> | null {
  const p = e.payload ?? {};
  const inc = e.incident_id ? `/incidents/${e.incident_id}` : undefined;
  switch (type) {
    case "incident.opened":
      if (p.predicted)
        return { tone: "warn", title: "Fault predicted: acting before it happens", body: `${p.first_node} ${p.metric} is heading for its limit`, href: inc, link: "Open incident" };
      return { tone: "bad", title: "Problem detected", body: `Anomaly on ${p.first_node} (${p.metric})`, href: inc, link: "Open incident" };
    case "prediction.early_warning":
      return { tone: "warn", title: p.preventive ? "Early warning: failure expected soon" : "Early warning: drift detected",
        body: String(p.summary ?? `${p.node}.${p.metric}`), href: "/", link: "See early warnings" };
    case "approval.requested":
      return { tone: "warn", title: "Fix waiting for your approval", body: act(p.action), href: "/ask", link: "Review in Ask" };
    case "execution.succeeded":
      return { tone: "info", title: "Fix applied", body: String(p.message ?? act(p.action)), href: inc, link: "Watch recovery" };
    case "execution.failed":
      return { tone: "bad", title: "Fix could not be applied", body: String(p.message ?? act(p.action)), href: inc, link: "Details" };
    case "incident.status_changed":
      if (p.to === "DIAGNOSED")
        return { tone: "info", title: "Root cause found", body: `${String(p.fault_class ?? "").replace(/_/g, " ")} at ${p.root}`, href: inc, link: "Evidence" };
      if (p.to === "RESOLVED")
        return { tone: "ok", title: "Resolved: system healthy again", body: String(p.reason ?? "post-fix checks passed"), href: inc, link: "Incident" };
      if (p.to === "ROLLED_BACK")
        return { tone: "bad", title: "Fix did not work: undone automatically", body: String(p.reason ?? ""), href: inc, link: "Incident" };
      if (p.to === "ESCALATED")
        return { tone: "warn", title: "Needs a person", body: String(p.reason ?? "no safe automatic fix"), href: inc, link: "Incident" };
      return null;
    default:
      return null;
  }
}

export function Toaster() {
  const { env } = useEnv();
  const [toasts, setToasts] = useState<Toast[]>([]);
  const next = useRef(1);

  const dismiss = useCallback((id: number) => setToasts((cur) => cur.filter((t) => t.id !== id)), []);

  useLedger(env?.id, (type, data) => {
    const t = toToast(type, data as Ev);
    if (!t) return;
    const id = next.current++;
    setToasts((cur) => [...cur, { ...t, id }].slice(-4)); // a fast-forwarded scenario can emit many at once
    setTimeout(() => dismiss(id), LIFE[t.tone]);
  });

  if (!toasts.length) return null;
  return (
    <div className="pointer-events-none fixed bottom-4 right-4 z-50 flex w-[360px] max-w-[calc(100vw-2rem)] flex-col gap-2" aria-live="polite">
      {toasts.map((t) => {
        const Icon = ICON[t.tone];
        return (
          <div key={t.id} role="status" className={clsx("toast-in pointer-events-auto flex gap-3 rounded-lg border px-3 py-2.5 text-sm shadow-lg backdrop-blur", STYLE[t.tone])}>
            <Icon className={clsx("mt-0.5 h-4 w-4 shrink-0", t.tone === "info" && "animate-spin text-accent", t.tone === "ok" && "text-ok",
              t.tone === "bad" && "text-bad", t.tone === "warn" && "text-warn")} />
            <div className="min-w-0 flex-1">
              <div className="font-semibold">{t.title}</div>
              {t.body && <div className="truncate text-xs text-muted" title={t.body}>{t.body}</div>}
              {t.href && <Link href={t.href} className="text-xs text-accent hover:underline" onClick={() => dismiss(t.id)}>{t.link} →</Link>}
            </div>
            <button type="button" onClick={() => dismiss(t.id)} aria-label="Dismiss" className="self-start text-muted hover:text-ink"><X className="h-3.5 w-3.5" /></button>
          </div>
        );
      })}
    </div>
  );
}

