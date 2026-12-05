"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, streamUrl } from "./api";

/** Fetch + poll. Re-fetches when `deps` change, every `ms`, and when `refresh()` is called. */
export function usePoll<T>(path: string | null, ms = 5000, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const pathRef = useRef(path);
  pathRef.current = path;

  const refresh = useCallback(async () => {
    const p = pathRef.current;
    if (!p) return;
    setLoading(true);
    try {
      const d = await api<T>(p);
      if (pathRef.current === p) {
        setData(d);
        setError(null);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    setData(null);
    refresh();
    if (!path || ms <= 0) return;
    const id = setInterval(refresh, ms);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, ms, ...deps]);

  return { data, error, loading, refresh, setData };
}

/** Subscribe to the ledger over SSE; calls `onEvent` for every event. */
export function useLedger(envId: string | undefined, onEvent: (type: string, data: unknown) => void) {
  const cb = useRef(onEvent);
  cb.current = onEvent;
  useEffect(() => {
    if (!envId) return;
    const es = new EventSource(streamUrl(envId));
    const handler = (e: MessageEvent) => {
      try {
        cb.current((e as MessageEvent & { type: string }).type, JSON.parse(e.data));
      } catch {
        /* ignore malformed */
      }
    };
    const types = [
      "incident.opened", "incident.status_changed", "anomaly.detected", "investigation.completed", "plan.created",
      "policy.evaluated", "approval.requested", "approval.approved", "approval.rejected", "execution.succeeded",
      "execution.failed", "verification.passed", "verification.failed", "verification.extended", "twin.synced",
      "environment.reset", "environment.start", "environment.pause", "environment.step", "environment.replay",
    ];
    types.forEach((t) => es.addEventListener(t, handler));
    return () => es.close();
  }, [envId]);
}
