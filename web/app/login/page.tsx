"use client";

import { Activity } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Button, ErrorNote } from "@/components/ui";
import { post, setToken } from "@/lib/api";

export default function Login() {
  const router = useRouter();
  const [email, setEmail] = useState("admin@cloudragx.local");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await post<{ access_token: string }>("/auth/login", { email, password });
      setToken(r.access_token);
      router.replace("/");
    } catch (err) {
      setError(err instanceof Error ? err.message : "login failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center px-4">
      <form onSubmit={submit} className="w-full max-w-sm space-y-4 rounded-2xl border border-line bg-panel p-6">
        <div className="flex items-center gap-2">
          <Activity className="h-6 w-6 text-accent" />
          <div>
            <div className="font-bold">CloudRAG X</div>
            <div className="text-xs text-muted">Autonomous cloud reliability intelligence</div>
          </div>
        </div>
        <label className="block text-sm">
          <span className="text-muted">Email</span>
          <input value={email} onChange={(e) => setEmail(e.target.value)} className="mt-1 w-full rounded-md border border-line bg-panel-2 px-3 py-2" autoComplete="username" />
        </label>
        <label className="block text-sm">
          <span className="text-muted">Password</span>
          <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} className="mt-1 w-full rounded-md border border-line bg-panel-2 px-3 py-2" autoComplete="current-password" />
        </label>
        <ErrorNote error={error} />
        <Button variant="primary" className="w-full justify-center" disabled={busy}>
          {busy ? "Signing in…" : "Sign in"}
        </Button>
        <p className="text-xs text-muted">Local default admin is set by CLOUDRAGX_ADMIN_EMAIL / CLOUDRAGX_ADMIN_PASSWORD.</p>
      </form>
    </div>
  );
}
