"use client";

import clsx from "clsx";
import type { ButtonHTMLAttributes, ReactNode } from "react";

export function Card({ title, actions, children, className }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={clsx("rounded-xl border border-line bg-panel", className)}>
      {(title || actions) && (
        <header className="flex items-center justify-between gap-3 border-b border-line px-4 py-2.5">
          <h2 className="text-sm font-semibold text-ink">{title}</h2>
          <div className="flex items-center gap-2">{actions}</div>
        </header>
      )}
      <div className="p-4">{children}</div>
    </section>
  );
}

export function Button({ variant = "default", className, ...props }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "default" | "primary" | "danger" | "ghost" }) {
  return (
    <button
      {...props}
      className={clsx(
        "inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition disabled:cursor-not-allowed disabled:opacity-40",
        variant === "primary" && "bg-accent text-white hover:bg-accent/85",
        variant === "danger" && "bg-bad/90 text-white hover:bg-bad",
        variant === "default" && "border border-line bg-panel-2 text-ink hover:border-accent/60",
        variant === "ghost" && "text-muted hover:text-ink",
        className,
      )}
    />
  );
}

const TONES: Record<string, string> = {
  ok: "bg-ok/15 text-ok border-ok/30",
  warn: "bg-warn/15 text-warn border-warn/30",
  bad: "bg-bad/15 text-bad border-bad/30",
  info: "bg-accent/15 text-accent border-accent/30",
  violet: "bg-violet/15 text-violet border-violet/30",
  muted: "bg-white/5 text-muted border-line",
};

export function Badge({ tone = "muted", children, title }: { tone?: keyof typeof TONES | string; children: ReactNode; title?: string }) {
  return (
    <span title={title} className={clsx("inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-medium", TONES[tone] ?? TONES.muted)}>
      {children}
    </span>
  );
}

export function statusTone(status: string): string {
  if (["RESOLVED", "CLOSED", "healthy", "passed", "succeeded", "approved", "completed", "allow"].includes(status)) return "ok";
  if (["ESCALATED", "critical", "failed", "rejected", "deny", "verified_failed"].includes(status)) return "bad";
  if (["AWAITING_APPROVAL", "degraded", "pending", "require_approval", "waiting", "ROLLED_BACK"].includes(status)) return "warn";
  if (["INVESTIGATING", "DIAGNOSED", "PLANNING", "EXECUTING", "VERIFYING", "running"].includes(status)) return "info";
  return "muted";
}

export function OriginBadge({ origin }: { origin: string }) {
  const tone = origin === "observed" ? "ok" : origin === "simulated" ? "violet" : origin === "predicted" ? "info" : "warn";
  return <Badge tone={tone} title="where this fact came from">{origin}</Badge>;
}

export function Stat({ label, value, sub, tone }: { label: string; value: ReactNode; sub?: ReactNode; tone?: string }) {
  return (
    <div className="rounded-xl border border-line bg-panel px-4 py-3">
      <div className="text-xs uppercase tracking-wide text-muted">{label}</div>
      <div className={clsx("mt-1 text-2xl font-semibold tabular-nums", tone === "bad" && "text-bad", tone === "ok" && "text-ok", tone === "warn" && "text-warn")}>{value}</div>
      {sub && <div className="mt-0.5 text-xs text-muted">{sub}</div>}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="rounded-lg border border-dashed border-line p-6 text-center text-sm text-muted">{children}</div>;
}

export function ErrorNote({ error }: { error: string | null }) {
  if (!error) return null;
  return <div className="rounded-md border border-bad/40 bg-bad/10 px-3 py-2 text-sm text-bad">{error}</div>;
}

export function fmtTime(iso?: string | null) {
  if (!iso) return "—";
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function fmtDur(s?: number | null) {
  if (s === null || s === undefined) return "—";
  if (s < 90) return `${Math.round(s)}s`;
  if (s < 5400) return `${(s / 60).toFixed(1)}m`;
  return `${(s / 3600).toFixed(1)}h`;
}

export function pct(x?: number | null, d = 1) {
  return x === null || x === undefined ? "—" : `${(x * 100).toFixed(d)}%`;
}

export const SERIES_COLORS = ["#4f8cff", "#8b5cf6", "#22c55e", "#f59e0b", "#ef4444", "#06b6d4", "#ec4899", "#a3e635", "#f97316", "#94a3b8"];
