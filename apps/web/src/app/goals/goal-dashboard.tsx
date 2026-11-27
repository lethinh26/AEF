"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { GoalDetail, GoalStatus, type Mutation } from "./goal-detail";
import { GoalEditor } from "./goal-editor";
import { GoalApiError, type Goal, type GoalSpec, formatTime, goalPath, goalRequest } from "./goal-api";
import "./goals.css";

const PAGE_SIZE = 50;
type GoalList = { goals: Goal[]; count: number };
type ListResult = { key: string; data?: GoalList; error?: GoalApiError };
type DetailResult = { key: string; data?: Goal; etag?: string | null; error?: GoalApiError };
type PendingMutation = { request: Mutation; key: string; fingerprint: string };

function normalizeError(error: unknown) {
  return error instanceof GoalApiError ? error : new GoalApiError(0, "Could not reach the Goal API.");
}

function ErrorMessage({ error }: { error: GoalApiError }) {
  return <div className="goal-error" role="alert">
    <strong>{error.status === 401 ? "Authentication required" : error.status === 403 ? "Access denied" : error.status === 412 ? "Goal changed" : "Request failed"}</strong>
    <p>{error.message}</p>
    {(error.code || error.correlationId) && <small>{error.code}{error.correlationId && ` · Correlation: ${error.correlationId}`}</small>}
  </div>;
}

export function GoalDashboard() {
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState(0);
  const listKey = `${offset}:${revision}`;
  const [listResult, setListResult] = useState<ListResult | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [detailResult, setDetailResult] = useState<DetailResult | null>(null);
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [mutationError, setMutationError] = useState<GoalApiError | null>(null);
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const pending = useRef<PendingMutation | null>(null);
  const running = useRef(false);

  const list = listResult?.key === listKey ? listResult : null;
  const detailKey = selected ? `${selected}:${revision}` : null;
  const detail = detailResult?.key === detailKey ? detailResult : null;

  useEffect(() => {
    const controller = new AbortController();
    void goalRequest<GoalList>(`?limit=${PAGE_SIZE}&offset=${offset}`, { signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return;
      if (!Array.isArray(data.goals)) throw new GoalApiError(502, "Goal API returned an invalid goal list.");
      setListResult({ key: listKey, data });
      setSelected((previous) => previous && data.goals.some((goal) => goal.metadata.id === previous)
        ? previous : data.goals[0]?.metadata.id ?? null);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      setListResult({ key: listKey, error: normalizeError(error) });
      setSelected(null);
      setDetailResult(null);
    });
    return () => controller.abort();
  }, [offset, listKey]);

  useEffect(() => {
    if (!selected || !detailKey) return;
    const controller = new AbortController();
    void goalRequest<Goal>(goalPath(selected), { signal: controller.signal }).then(({ data, etag }) => {
      if (!controller.signal.aborted) setDetailResult({ key: detailKey, data, etag });
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      const failure = normalizeError(error);
      setDetailResult({ key: detailKey, error: failure });
      if (failure.status === 401 || failure.status === 403) {
        setListResult({ key: listKey, error: failure });
        setSelected(null);
        setCreating(false);
      }
    });
    return () => controller.abort();
  }, [selected, detailKey, listKey]);

  const refresh = useCallback(() => {
    setRevision((value) => value + 1);
    setConflict(false);
    setMutationError(null);
  }, []);

  const accessLost = useCallback(() => {
    setDetailResult(null);
    setListResult(null);
    setCreating(false);
    setRevision((value) => value + 1);
  }, []);

  async function mutate(request: Mutation): Promise<Goal | null> {
    if (running.current || conflict) return null;
    const fingerprint = JSON.stringify([request.path, request.method, request.etag, request.spec]);
    if (pending.current && pending.current.fingerprint !== fingerprint) {
      setMutationError(new GoalApiError(409, "A previous mutation has an unknown outcome. Retry that exact operation first."));
      return null;
    }
    let operation = pending.current;
    const wasUncertain = uncertain;
    if (!operation) {
      // Every distinct intentional mutation has a new key; an ambiguous
      // timeout retains the exact key, method, ETag and payload for recovery.
      if (typeof crypto.randomUUID !== "function") {
        setMutationError(new GoalApiError(400, "A secure browser context (HTTPS or localhost) is required to create a request ID."));
        return null;
      }
      operation = { request, fingerprint, key: crypto.randomUUID() };
      pending.current = operation;
    }
    running.current = true;
    setBusy(true);
    setMessage("");
    setMutationError(null);
    try {
      const headers = new Headers({ "Idempotency-Key": operation.key });
      if (request.etag) headers.set("If-Match", request.etag);
      if (request.spec) headers.set("Content-Type", "application/json");
      const result = await goalRequest<Goal>(request.path, {
        method: request.method,
        headers,
        body: request.spec ? JSON.stringify({ spec: request.spec }) : undefined,
      });
      if (!result.data.metadata?.id) throw new GoalApiError(502, "Mutation response was incomplete. Retry the same request.");
      pending.current = null;
      setUncertain(false);
      setMessage(result.replayed ? `${request.label}: previous request confirmed. Loading current state.` : `${request.label}: saved. Loading current state.`);
      if (request.path === "") {
        setOffset(0);
        setCreating(false);
      }
      setSelected(result.data.metadata.id);
      setRevision((value) => value + 1);
      setConflict(false);
      return result.data;
    } catch (caught) {
      const error = normalizeError(caught);
      // A rejected replay after authentication/scope changes does not prove
      // that the previous ambiguous operation was rolled back.
      const unknown = error.status === 0 || error.status >= 500 ||
        (wasUncertain && (error.status === 401 || error.status === 403));
      if (!unknown) pending.current = null;
      setUncertain(unknown);
      setMutationError(error);
      if (error.status === 412) setConflict(true);
      // A new identity/tenant must re-fetch authorized data before rendering.
      if (error.status === 401) accessLost();
      return null;
    } finally {
      running.current = false;
      setBusy(false);
    }
  }

  async function create(spec: GoalSpec) {
    await mutate({ path: "", method: "POST", spec, label: "Create goal" });
  }

  function selectGoal(id: string) {
    setSelected(id);
    setCreating(false);
    setConflict(false);
    setMutationError(null);
    setMessage("");
  }

  const goals = list?.data?.goals ?? [];
  const pageBlocked = busy || uncertain;
  const listReady = Boolean(list?.data);

  return (
    <main className="data-page goal-os">
      <header className="data-page-header">
        <div><Link className="back-link" href="/">← AEO workspace</Link>
          <span className="section-kicker">GOAL OPERATING SYSTEM</span>
          <h1>Engineering goals</h1>
          <p>Define owner-controlled charters, evaluate measurement evidence, and manage the lifecycle of your engineering objectives.</p>
        </div>
        <div className="goal-header-actions">
          <button type="button" className="secondary-action" disabled={busy} onClick={refresh}>Refresh</button>
          <button type="button" className="primary-action" disabled={!listReady || pageBlocked || creating} onClick={() => {
            setCreating(true); setMutationError(null); setMessage(""); setConflict(false);
          }}>+ New goal</button>
        </div>
      </header>

      {message && <p role="status" className="goal-success">{message}</p>}
      {mutationError && <ErrorMessage error={mutationError} />}
      {uncertain && <div className="goal-warning goal-banner" role="status">
        <div><strong>Request outcome unknown</strong><p>Retry the exact operation to avoid duplicates. Other writes are paused until it is reconciled.</p></div>
        <button type="button" className="secondary-action" disabled={busy} onClick={() => {
          if (pending.current) void mutate(pending.current.request);
        }}>{busy ? "Checking…" : "Retry previous request"}</button>
      </div>}
      {conflict && <div className="goal-warning goal-banner">
        <div><strong>Concurrent change detected</strong><p>The charter may have changed. Reload the current version; unsaved editor changes will be discarded.</p></div>
        <button type="button" className="secondary-action" disabled={pageBlocked} onClick={refresh}>Reload current version</button>
      </div>}
      {!list && <section className="data-empty-state" role="status"><h2>Loading goals…</h2><p>Retrieving the authorized workspace goals.</p></section>}
      {list?.error && <section className="goal-panel">
        <ErrorMessage error={list.error} />
        {list.error.status === 401 && <p className="goal-muted">Sign in through the configured OIDC access gateway and select a tenant, then retry. This page never stores an access token.</p>}
        {list.error.status === 403 && <p className="goal-muted">An active membership in the selected tenant is required.</p>}
        <button type="button" className="secondary-action" disabled={busy} onClick={refresh}>Retry loading goals</button>
      </section>}
      {listReady && <>
        <section className="source-overview-row" aria-label="Goals on this page">
          <div className="source-overview-card"><span className="data-label">GOALS ON THIS PAGE</span><strong>{goals.length}</strong><small>Owner-scoped results</small></div>
          <div className="source-overview-card"><span className="data-label">ACTIVE ON THIS PAGE</span><strong>{goals.filter((g) => g.status.lifecycle === "active").length}</strong><small>Lifecycle status, not a write permit</small></div>
          <div className="source-overview-card"><span className="data-label">NEED EVIDENCE OR REVIEW</span><strong>{goals.filter((g) => !g.health.healthy && g.status.lifecycle !== "closed").length}</strong><small>Current page · API health snapshots</small></div>
        </section>

        <div className="goal-workspace">
          <section className="goal-panel goal-index" aria-labelledby="goal-index-title">
            <div className="goal-panel-header"><div><h2 id="goal-index-title">Your goals</h2><span className="goal-muted">{goals.length ? `${offset + 1}–${offset + goals.length}` : "No results"}</span></div></div>
            <div className="goal-list">
              {goals.map((goal) => <button type="button" className={`goal-list-row${!creating && selected === goal.metadata.id ? " goal-list-selected" : ""}`} key={goal.metadata.id}
                aria-current={!creating && selected === goal.metadata.id ? "true" : undefined}
                disabled={pageBlocked} onClick={() => selectGoal(goal.metadata.id)}>
                <div className="goal-list-meta"><GoalStatus state={goal.status.lifecycle} /><span>v{goal.metadata.version}</span></div>
                <strong>{goal.spec.objective}</strong>
                <span className="goal-muted">{goal.health.healthy ? "Evidence healthy" : "Evidence not healthy"} · {goal.spec.asset_scope.length} asset(s)</span>
                <small>Evaluated {formatTime(goal.health.evaluated_at)}</small>
              </button>)}
              {goals.length === 0 && <p className="goal-muted goal-list-empty">No goals are returned for this page. Create a new charter to get started.</p>}
            </div>
            <div className="goal-pagination">
              <button type="button" className="secondary-action" disabled={offset === 0 || pageBlocked} onClick={() => { setOffset(Math.max(0, offset - PAGE_SIZE)); setCreating(false); }}>Previous</button>
              <button type="button" className="secondary-action" disabled={goals.length < PAGE_SIZE || pageBlocked} onClick={() => { setOffset(offset + PAGE_SIZE); setCreating(false); }}>Next</button>
            </div>
          </section>
          <div className="goal-workspace-main">
            {creating ? <GoalEditor mode="create" busy={busy} blocked={uncertain} error={mutationError?.message ?? ""} onSave={create} onCancel={() => setCreating(false)} />
              : !selected ? <section className="data-empty-state"><h2>{goals.length === 0 ? "Start with a goal" : "Select a goal"}</h2><p>Charters define the objective, scope, measurement and governance boundaries.</p></section>
              : !detail ? <section className="data-empty-state" role="status"><h2>Loading charter…</h2><p>Reading the current revision and its measurement evidence.</p></section>
              : detail.error ? <section className="goal-panel"><ErrorMessage error={detail.error} /><button type="button" className="secondary-action" disabled={pageBlocked} onClick={refresh}>Reload goals</button></section>
              : detail.data ? <GoalDetail key={detailKey} goal={detail.data} etag={detail.etag ?? null} busy={busy} blocked={conflict || uncertain} error={mutationError?.message ?? ""} mutate={mutate} onRefresh={refresh} onAccessLost={accessLost} />
              : null}
          </div>
        </div>
      </>}
    </main>
  );
}
