"use client";

import { useEffect, useState } from "react";
import { GoalEditor } from "./goal-editor";
import { GoalEconomics } from "./goal-economics";
import { type Goal, type GoalAction, type GoalEvidence, type GoalSpec, type Lifecycle, formatTime, goalPath, goalRequest, GoalApiError } from "./goal-api";

export type Mutation = { path: string; method: "POST" | "PATCH"; etag?: string; spec?: GoalSpec; label: string };
export type Mutate = (request: Mutation) => Promise<Goal | null>;

const actions: Record<Lifecycle, GoalAction[]> = {
  draft: ["validate", "review", "close"],
  validating: ["activate", "review", "suspend", "close"],
  active: ["evaluate", "review", "suspend", "close"],
  degraded: ["activate", "evaluate", "review", "suspend", "close"],
  suspended: ["validate", "review", "close"],
  closed: [],
};
const actionLabels: Record<GoalAction, string> = {
  validate: "Validate charter", activate: "Activate", suspend: "Suspend",
  close: "Close goal", review: "Confirm review", evaluate: "Evaluate freshness",
};

const measurementLabels: Record<string, string> = {
  fresh: "Fresh", missing: "No measurement", stale: "Stale",
  insufficient_samples: "Insufficient samples", source_mismatch: "Source mismatch",
  window_mismatch: "Window mismatch", future_timestamp: "Future timestamp",
};

export function GoalStatus({ state }: { state: Lifecycle }) {
  return <span className={`goal-status goal-state-${state}`}>{state}</span>;
}

const numberFormat = new Intl.NumberFormat("en", { maximumSignificantDigits: 15 });
const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 8 });

function renderNumber(value: number | null) {
  return value === null ? "—" : numberFormat.format(value);
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return <div className="goal-fact"><dt>{label}</dt><dd>{children}</dd></div>;
}

function MeasurementTable({ goal }: { goal: Goal }) {
  const health = goal.health;
  return (
    <section className="goal-panel">
      <div className="goal-panel-header">
        <div><span className="section-kicker">CURRENT CHARTER v{goal.metadata.version}</span><h2>Measurement evidence</h2></div>
        <span className="goal-muted">As of {formatTime(health.evaluated_at)}</span>
      </div>
      <p className="goal-muted">Values are shown only when the API reports fresh, sufficient evidence. Health does not establish target attainment or authorize a write.</p>
      <div className="goal-table-scroll">
        <table className="goal-table">
          <thead><tr><th>Metric / source</th><th>Observed</th><th>Target</th><th>Samples</th><th>Freshness</th></tr></thead>
          <tbody>{health.measurements.map((m) => <tr key={m.metric_id}>
            <td><strong>{m.metric_id}</strong><small>{m.source}</small><small>Window: {m.window} · {goal.spec.measures.find((metric) => metric.id === m.metric_id)?.sli}</small></td>
            <td className="goal-number">{m.reason === "fresh" && health.scope_authorized ? renderNumber(m.value) : "—"}</td>
            <td className="goal-number">{renderNumber(m.target)}</td>
            <td className="goal-number">{m.sample_count ?? "—"} / {m.minimum_samples}</td>
            <td><span className={`goal-status ${m.reason === "fresh" ? "goal-state-active" : "goal-state-degraded"}`}>{measurementLabels[m.reason] ?? m.reason}</span><small>{formatTime(m.measured_at)}</small></td>
          </tr>)}</tbody>
        </table>
      </div>
      {health.measurements.length === 0 && <p className="goal-muted">No measurement evidence returned for this charter.</p>}
    </section>
  );
}

function GoalHistory({ goalId, revision, disabled, onAccessLost }: { goalId: string; revision: number; disabled: boolean; onAccessLost: () => void }) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<{ data?: GoalEvidence; error?: string } | null>(null);
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void goalRequest<GoalEvidence>(goalPath(goalId) + "/evidence?limit=50", { signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return;
      setResult({ data });
      setLoading(false);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof GoalApiError && (error.status === 401 || error.status === 403 || error.status === 404)) onAccessLost();
      setResult({ error: error instanceof Error ? error.message : "Could not load evidence history." });
      setLoading(false);
    });
    return () => controller.abort();
  }, [open, goalId, revision, onAccessLost]);

  return <section className="goal-panel">
    <div className="goal-panel-header"><div><span className="section-kicker">AUDIT & VERSION CONTROL</span><h2>Charter history</h2></div>
      <button type="button" className="secondary-action" aria-expanded={open} disabled={disabled} onClick={() => {
        if (open) setOpen(false);
        else { setResult(null); setLoading(true); setOpen(true); }
      }}>{open ? "Hide history" : "Load history"}</button>
    </div>
    {!open && <p className="goal-muted">Inspect immutable charter versions and the recorded decisions for this goal.</p>}
    {open && loading && <p role="status" className="goal-muted">Loading evidence history…</p>}
    {open && result?.error && <p role="alert" className="goal-error">{result.error} Close and reopen history to retry.</p>}
    {open && result?.data && <>
      {result.data.goal.row_version !== revision && <p className="goal-warning">The goal changed since this detail view was loaded. Refresh the goal before acting.</p>}
      {(result.data.measurement_evidence ?? []).map((measurement) => <details
        key={measurement.metric_id} className="goal-history-entry">
        <summary><strong>{measurement.metric_id} · CI population evidence</strong><span>{measurement.sample_count} runs · {measurement.window}</span></summary>
        <p>Calculated {formatTime(measurement.measured_at)} from the latest completed workflow attempts, per repository.</p>
        {measurement.ci_evidence.sources.map((source) => <div key={source.source_id}>
          <p><strong>{source.successful} / {source.total} successful</strong> · Poll {formatTime(source.collected_at)}</p>
          <p>Asset <code>{source.asset_id}</code></p>
          <p>Population digest <code>{source.population_digest}</code></p>
          <details><summary>{source.observation_ids.length} observation references</summary>
            <pre>{source.observation_ids.join("\n") || "No completed runs in this window."}</pre>
          </details>
        </div>)}
      </details>)}
      <div className="goal-history">
        <div><h3>Versions <small>Latest 50</small></h3>{result.data.versions.map((version) => <details key={version.version} className="goal-history-entry">
          <summary><strong>Charter v{version.version}</strong><span>{formatTime(version.created_at)}</span></summary>
          <p>Created by <code>{version.created_by}</code></p>
          <pre>{JSON.stringify(version.spec, null, 2)}</pre>
        </details>)}</div>
        <div><h3>Audit ledger <small>Latest 50</small></h3>{result.data.audit.length === 0 && <p className="goal-muted">No audit entries returned.</p>}
          {result.data.audit.map((entry, index) => <details key={`${entry.created_at}-${index}`} className="goal-history-entry">
            <summary><strong>{entry.action}</strong><span className={`goal-status ${entry.outcome === "success" ? "goal-state-active" : "goal-state-degraded"}`}>{entry.outcome}</span></summary>
            <p>{formatTime(entry.created_at)} · {entry.actor}</p>
            {entry.reason_code && <p>Reason: {entry.reason_code}</p>}
            <pre>{JSON.stringify(entry.details, null, 2)}</pre>
          </details>)}
        </div>
      </div>
    </>}
  </section>;
}

export function GoalDetail({ goal, etag, busy, blocked, error, mutate, onRefresh, onAccessLost }: {
  goal: Goal;
  etag: string | null;
  busy: boolean;
  blocked: boolean;
  error: string;
  mutate: Mutate;
  onRefresh: () => void;
  onAccessLost: () => void;
}) {
  const [editMode, setEditMode] = useState<"edit" | "reopen" | null>(null);
  const [confirm, setConfirm] = useState<GoalAction | null>(null);
  const state = goal.status.lifecycle;
  const health = goal.health;
  const base = goalPath(goal.metadata.id);
  // Use the exact ETag returned by GET. No locally synthesized version.
  const validEtag = etag === `"${goal.row_version}"`;
  const actionDisabled = busy || blocked || !validEtag;
  const available = actions[state] ?? [];

  async function runAction(action: GoalAction) {
    if (!validEtag || !etag || actionDisabled) return;
    const result = await mutate({ path: `${base}/${action}`, method: "POST", etag, label: actionLabels[action] });
    if (result) setConfirm(null);
  }

  if (editMode) return <GoalEditor mode={editMode} spec={goal.spec} busy={busy} blocked={blocked || !validEtag} error={error}
    onCancel={() => setEditMode(null)}
    onSave={async (spec) => {
      if (!etag || !validEtag) return;
      const result = await mutate({ path: editMode === "reopen" ? base + "/reopen" : base, method: editMode === "reopen" ? "POST" : "PATCH", etag, spec, label: editMode === "reopen" ? "Reopen goal" : "Save charter" });
      if (result) setEditMode(null);
    }} />;

  return <div className="goal-detail">
    <section className="goal-panel goal-summary">
      <div className="goal-panel-header">
        <div><div className="goal-meta-line"><GoalStatus state={state} /><span>Charter v{goal.metadata.version} · Revision {goal.row_version}</span></div><h2>{goal.spec.objective}</h2></div>
        <button type="button" className="secondary-action" disabled={busy} onClick={onRefresh}>Refresh</button>
      </div>
      <div className="goal-health-line">
        <span className={`goal-status ${health.healthy ? "goal-state-active" : "goal-state-degraded"}`}>{health.healthy ? "Evidence healthy" : "Evidence not healthy"}</span>
        <span className={`goal-status ${health.write_eligible ? "goal-state-active" : "goal-state-suspended"}`}>{health.write_eligible ? "Health gate eligible" : "Write health gate blocked"}</span>
        {health.review_due && <span className="goal-status goal-state-degraded">Review due</span>}
        {health.horizon_expired && <span className="goal-status goal-state-degraded">Horizon expired</span>}
        {!health.scope_authorized && <span className="goal-status goal-state-suspended">Scope revoked or unavailable</span>}
      </div>
      <p className="goal-muted">Snapshot evaluated {formatTime(health.evaluated_at)}. The health gate is only one prerequisite for mission permissions and spending.</p>
      <dl className="goal-facts">
        <Fact label="Owner"><code>{goal.metadata.owner_user_id}</code></Fact>
        <Fact label="Tenant"><code>{goal.metadata.tenant_id}</code></Fact>
        <Fact label="Goal ID"><code>{goal.metadata.id}</code></Fact>
        <Fact label="Horizon">{goal.spec.horizon}</Fact>
        <Fact label="Autonomy">{goal.spec.autonomy_profile.replaceAll("_", " ")}</Fact>
        <Fact label="Monthly / mission budget">{usd.format(goal.spec.spending.usd_per_month)} / {usd.format(goal.spec.spending.usd_per_mission)}</Fact>
        <Fact label="Last review">{formatTime(goal.last_reviewed_at)}</Fact>
        <Fact label="Review interval">{goal.spec.review_interval_days} days</Fact>
        <Fact label="Freshness threshold">{goal.spec.escalation.stale_measurement_hours} hours</Fact>
      </dl>
      {!validEtag && <p role="alert" className="goal-error">Missing or inconsistent ETag. Refresh before changing this goal.</p>}
      <div className="goal-action-row">
        <button type="button" className="secondary-action" disabled={actionDisabled} onClick={() => setEditMode(state === "closed" ? "reopen" : "edit")}>{state === "closed" ? "Reopen goal" : "Edit charter"}</button>
        {available.map((action) => <button key={action} type="button"
          className={action === "activate" || action === "validate" ? "primary-action" : "secondary-action"}
          disabled={actionDisabled || (action === "activate" && !health.healthy)}
          title={action === "activate" && !health.healthy ? "Fresh evidence, applicable guardrails and current owner review required" : undefined}
          onClick={() => ["suspend", "close"].includes(action) ? setConfirm(action) : void runAction(action)}>
          {actionLabels[action]}
        </button>)}
      </div>
      {available.includes("activate") && !health.healthy && <p className="goal-muted">Activation requires current source-backed measurements, satisfied applicable guardrails, authorized scope and a current charter review.</p>}
      {confirm && <div className="goal-confirm" role="group" aria-label={`Confirm ${confirm}`}>
        <div><strong>{actionLabels[confirm]}?</strong><p>{confirm === "close" ? "This archives the current goal. Reopening requires a new charter version." : "This changes the lifecycle to suspended and blocks the goal health gate."}</p></div>
        <button type="button" className="secondary-action" disabled={busy} onClick={() => setConfirm(null)}>Cancel</button>
        <button type="button" className="goal-danger-button" disabled={actionDisabled} onClick={() => void runAction(confirm)}>Confirm</button>
      </div>}
    </section>
    <MeasurementTable goal={goal} />
    {health.scope_authorized && <GoalEconomics key={goal.metadata.id + ":" + goal.row_version} goalId={goal.metadata.id} version={goal.metadata.version} onAccessLost={onAccessLost} />}
    <section className="goal-panel">
      <div className="goal-panel-header"><div><span className="section-kicker">BOUNDARIES</span><h2>Scope & safeguards</h2></div></div>
      <div className="goal-boundaries">
        <div><h3>Authorized scope</h3><ul>{goal.spec.asset_scope.map((asset) => <li key={asset}><code>{asset}</code></li>)}</ul></div>
        <div><h3>Guardrails</h3><ul>{goal.spec.guardrails.map((rail, i) => {
          const evaluation = health.guardrails?.find(item => item.index === i);
          return <li key={i}>
            {typeof rail === "string" ? rail : <><strong>{rail.id}: </strong>{"kind" in rail ? `${rail.metric_id} ${{ gte: "≥", lte: "≤", eq: "=" }[rail.comparison]} ${rail.threshold}` : rail.expression}</>}
            <p className="goal-muted"><strong>{evaluation?.status ?? "unavailable"}</strong>{evaluation?.value != null ? ` · observed ${evaluation.value}` : ""}{evaluation?.reason ? ` · ${evaluation.reason.replaceAll("_", " ")}` : ""}</p>
            {evaluation?.measured_at && <p className="goal-muted">{formatTime(evaluation.measured_at)} · {evaluation.sample_count ?? 0} samples</p>}
          </li>;
        })}</ul></div>
        <div><h3>Stop conditions</h3><ul>{goal.spec.stop_conditions.map((stop, i) => <li key={i}>{stop}</li>)}</ul><p className="goal-muted">Impact threshold: {goal.spec.escalation.impact_threshold}</p></div>
      </div>
    </section>
    <GoalHistory key={goal.row_version} goalId={goal.metadata.id} revision={goal.row_version} disabled={busy} onAccessLost={onAccessLost} />
  </div>;
}
