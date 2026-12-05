"use client";

import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api } from "./api";
import type { Env } from "./types";

type Ctx = { envs: Env[]; env: Env | null; setEnvId: (id: string) => void; reload: () => Promise<void> };
const EnvCtx = createContext<Ctx>({ envs: [], env: null, setEnvId: () => {}, reload: async () => {} });

export function EnvProvider({ children }: { children: React.ReactNode }) {
  const [envs, setEnvs] = useState<Env[]>([]);
  const [envId, setEnvIdState] = useState<string | null>(null);

  const reload = useCallback(async () => {
    try {
      const list = (await api<Env[]>("/environments")).filter((e) => e.status !== "deleted");
      setEnvs(list);
      setEnvIdState((cur) => {
        let saved: string | null = null;
        try {
          saved = localStorage.getItem("cragx.env");
        } catch {
          /* ignore */
        }
        const want = cur ?? saved;
        return list.find((e) => e.id === want)?.id ?? list[0]?.id ?? null;
      });
    } catch {
      /* unauthenticated: shell redirects */
    }
  }, []);

  useEffect(() => {
    reload();
    const id = setInterval(reload, 4000);
    return () => clearInterval(id);
  }, [reload]);

  const setEnvId = (id: string) => {
    setEnvIdState(id);
    try {
      localStorage.setItem("cragx.env", id);
    } catch {
      /* ignore */
    }
  };

  return (
    <EnvCtx.Provider value={{ envs, env: envs.find((e) => e.id === envId) ?? null, setEnvId, reload }}>
      {children}
    </EnvCtx.Provider>
  );
}

export const useEnv = () => useContext(EnvCtx);
