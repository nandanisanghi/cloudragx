"use client";

import clsx from "clsx";
import { Activity, BookOpen, Boxes, FlaskConical, Gauge, LogOut, MessageSquare, Network, Settings, ShieldCheck, Siren, Waves } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { getToken, post, setToken } from "@/lib/api";
import { EnvProvider, useEnv } from "@/lib/env-context";
import { Toaster } from "./toaster";
import { Badge } from "./ui";

const NAV = [
  { href: "/", label: "Overview", icon: Gauge },
  { href: "/ask", label: "Ask", icon: MessageSquare },
  { href: "/twin", label: "Digital Twin", icon: Network },
  { href: "/signals", label: "Signals", icon: Waves },
  { href: "/incidents", label: "Incidents", icon: Siren },
  { href: "/lab", label: "Recovery Lab", icon: FlaskConical },
  { href: "/actions", label: "Actions", icon: ShieldCheck },
  { href: "/research", label: "Scenarios & Research", icon: Boxes },
  { href: "/knowledge", label: "Knowledge", icon: BookOpen },
  { href: "/settings", label: "Settings", icon: Settings },
];

function EnvPicker() {
  const { envs, env, setEnvId, reload } = useEnv();
  const [toggling, setToggling] = useState(false);
  if (!envs.length)
    return (
      <Link href="/research" className="text-sm text-accent hover:underline">
        Create a scenario environment →
      </Link>
    );
  return (
    <div className="flex min-w-0 items-center gap-3">
      <select
        value={env?.id ?? ""}
        onChange={(e) => setEnvId(e.target.value)}
        className="max-w-[260px] truncate rounded-md border border-line bg-panel-2 px-2 py-1 text-sm"
        aria-label="Environment"
      >
        {envs.map((e) => (
          <option key={e.id} value={e.id}>
            {e.name} · {e.scenario_id}
          </option>
        ))}
      </select>
      {env && (
        <div className="hidden items-center gap-2 text-xs text-muted md:flex">
          <Badge tone="violet">{env.mode}</Badge>
          <Badge tone={env.running ? "info" : "muted"}>{env.running ? "running" : env.status}</Badge>
          {env.mode === "observed" && (
            <button
              type="button"
              disabled={toggling}
              title={env.running ? "Stop collecting from this environment" : "Start collecting live data from this environment"}
              onClick={async () => {
                setToggling(true);
                try {
                  await post(`/environments/${env.id}/${env.running ? "pause" : "start"}`);
                  await reload();
                } finally {
                  setToggling(false);
                }
              }}
              className={clsx("rounded border px-2 py-0.5 text-xs", env.running ? "border-line text-muted hover:text-ink" : "border-ok/50 bg-ok/15 text-ok hover:bg-ok/25")}
            >
              {toggling ? "…" : env.running ? "Pause" : "▶ Start live"}
            </button>
          )}
          {env.tick !== null && (
            <span className="tabular-nums">
              {env.mode === "observed" ? `collections ${env.tick} · last ${env.sim_time ? new Date(env.sim_time).toLocaleTimeString() : "—"}`
                : <>tick {env.tick}{env.duration_ticks ? `/${env.duration_ticks}` : ""} · sim {env.sim_time ? new Date(env.sim_time).toLocaleTimeString() : "—"}</>}
            </span>
          )}
          {env.mode === "observed" ? (env.mutability === "mutable" ? <Badge tone="warn">approved fixes on</Badge> : <Badge tone="ok">read-only</Badge>) : env.auto_remediate ? <Badge tone="warn">auto-remediate L3</Badge> : <Badge>human approval</Badge>}
        </div>
      )}
    </div>
  );
}

export function Shell({ children }: { children: React.ReactNode }) {
  const path = usePathname();
  const router = useRouter();
  const [ready, setReady] = useState(false);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (path === "/login") return setReady(true);
    if (!getToken()) router.replace("/login");
    else setReady(true);
  }, [path, router]);

  if (path === "/login") return <>{children}</>;
  if (!ready) return null;

  return (
    <EnvProvider>
      <div className="flex min-h-screen">
        <aside className={clsx("fixed inset-y-0 left-0 z-30 w-60 border-r border-line bg-panel transition-transform md:static md:translate-x-0", open ? "translate-x-0" : "-translate-x-full")}>
          <div className="flex items-center gap-2 px-5 py-4">
            <Activity className="h-5 w-5 text-accent" />
            <div>
              <div className="text-sm font-bold tracking-tight">CloudRAG X</div>
              <div className="text-[10px] uppercase tracking-widest text-muted">Reliability Intelligence</div>
            </div>
          </div>
          <nav className="space-y-0.5 px-2">
            {NAV.map(({ href, label, icon: Icon }) => {
              const active = href === "/" ? path === "/" : path.startsWith(href);
              return (
                <Link
                  key={href}
                  href={href}
                  onClick={() => setOpen(false)}
                  className={clsx("flex items-center gap-2.5 rounded-md px-3 py-2 text-sm", active ? "bg-accent/15 text-ink" : "text-muted hover:bg-white/5 hover:text-ink")}
                >
                  <Icon className={clsx("h-4 w-4", active && "text-accent")} />
                  {label}
                </Link>
              );
            })}
          </nav>
          <button
            onClick={() => {
              setToken(null);
              router.replace("/login");
            }}
            className="absolute bottom-4 left-4 flex items-center gap-2 text-xs text-muted hover:text-ink"
          >
            <LogOut className="h-3.5 w-3.5" /> Sign out
          </button>
        </aside>
        <div className="flex min-w-0 flex-1 flex-col">
          <header className="sticky top-0 z-20 flex items-center gap-3 border-b border-line bg-bg/90 px-4 py-2.5 backdrop-blur">
            <button className="rounded border border-line px-2 py-1 text-sm md:hidden" onClick={() => setOpen(!open)} aria-label="Menu">
              ☰
            </button>
            <EnvPicker />
          </header>
          <main className="min-w-0 flex-1 p-4 md:p-6">{children}</main>
        </div>
      </div>
      <Toaster />
    </EnvProvider>
  );
}
