"use client";

import { useEffect, useRef, useState } from "react";
import { ControlError, controlRequest } from "./control-api";

export function useControlData<T>(path: string, revision: number) {
  const key = `${path}:${revision}`;
  const [result, setResult] = useState<{ key: string; data?: T; error?: string }>();
  useEffect(() => {
    const controller = new AbortController();
    void controlRequest<T>(path, { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) setResult({ key, data });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setResult({ key, error: error instanceof Error ? error.message : "Request failed" });
    });
    return () => controller.abort();
  }, [path, key]);
  return result?.key === key ? result : undefined;
}

type Mutation = { path: string; method: "POST" | "PUT" | "PATCH"; body?: unknown; etag?: string };
export function useControlMutation(refresh: () => void) {
  const pending = useRef<{ mutation: Mutation; key: string } | null>(null);
  const running = useRef(false);
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  async function run(mutation: Mutation) {
    if (running.current) return false;
    if (pending.current && JSON.stringify(pending.current.mutation) !== JSON.stringify(mutation)) {
      setError("Retry the previous operation before starting another.");
      return false;
    }
    if (!pending.current) {
      if (typeof crypto.randomUUID !== "function") { setError("HTTPS or localhost required."); return false; }
      pending.current = { mutation, key: crypto.randomUUID() };
    }
    running.current = true;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const headers = new Headers({ "Idempotency-Key": pending.current.key });
      if (mutation.etag) headers.set("If-Match", mutation.etag);
      if (mutation.body !== undefined) headers.set("Content-Type", "application/json");
      await controlRequest(mutation.path, {
        method: mutation.method, headers,
        body: mutation.body === undefined ? undefined : JSON.stringify(mutation.body),
      });
      pending.current = null;
      setUncertain(false);
      setMessage("Request recorded. Current server state refreshed.");
      refresh();
      return true;
    } catch (caught) {
      const failure = caught instanceof ControlError ? caught : new ControlError(0, "Request outcome unknown.");
      const unknown = failure.status === 0 || failure.status >= 500 || uncertain;
      if (!unknown) pending.current = null;
      setUncertain(unknown);
      setError(failure.message);
      refresh();
      return false;
    } finally {
      running.current = false;
      setBusy(false);
    }
  }
  return {
    run, busy, uncertain, message, error,
    retry: () => pending.current && run(pending.current.mutation),
  };
}

export function MutationNotice({ mutation }: { mutation: ReturnType<typeof useControlMutation> }) {
  return <>
    {mutation.message && <p className="goal-success" role="status">{mutation.message}</p>}
    {mutation.error && <p className="goal-error" role="alert">{mutation.error}</p>}
    {mutation.uncertain && <div className="goal-warning">Request outcome unknown. New changes are paused.
      <button className="secondary-action" disabled={mutation.busy} onClick={() => { void mutation.retry(); }}>Retry exact request</button>
    </div>}
  </>;
}

export function LoadNotice({ result }: { result?: { error?: string; data?: unknown } }) {
  if (!result) return <p className="goal-muted" role="status">Loading authorized data…</p>;
  if (result.error) return <p className="goal-error" role="alert">{result.error}</p>;
  return null;
}
