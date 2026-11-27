"use client";

import { useEffect, useState } from "react";
import { formatTime, GoalApiError, goalPath, goalRequest } from "./goal-api";

type Units = Record<"cost_microusd" | "requests" | "steps" | "seconds", string>;
type Report = {
  goal_id: string; goal_version: number; month_start: string; observed_at: string;
  status: "current" | "stale_charter" | "not_provisioned";
  account: null | { goal_version: number; blocked: boolean; limits: Units; reserved: Units; spent: Units; remaining: Units };
  usage: null | {
    counts: Record<string, number>; unstarted: Units; unreconciled_started: Units;
    expired_started_count: number; measured_flagged_cost_microusd: string; conservative_cost_microusd: string;
  };
};

function exactUsd(value: string) {
  const n = BigInt(value);
  const zero = BigInt(0);
  const scale = BigInt(1000000);
  const abs = n < zero ? -n : n;
  return (n < zero ? "-" : "") + "$" + (abs / scale).toLocaleString("en-US") + "." + String(abs % scale).padStart(6, "0");
}

export function GoalEconomics({ goalId, version, onAccessLost }: {
  goalId: string; version: number; onAccessLost: () => void;
}) {
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ revision: number; report?: Report; error?: string } | null>(null);
  useEffect(() => {
    if (!revision) return;
    const controller = new AbortController();
    void goalRequest<Report>(goalPath(goalId) + "/economics", { signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return;
      if (data.goal_id !== goalId || data.goal_version !== version) {
        setResult({ revision, error: "Charter changed. Refresh the goal before loading its budget." });
        return;
      }
      setResult({ revision, report: data });
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof GoalApiError && [401, 403, 404].includes(error.status)) onAccessLost();
      setResult({ revision, error: error instanceof Error ? error.message : "Accounting unavailable." });
    });
    return () => controller.abort();
  }, [revision, goalId, version, onAccessLost]);
  const current = result?.revision === revision ? result : null;
  const report = current?.report;
  const account = report?.account;
  const usage = report?.usage;

  return <section className="goal-panel">
    <div className="goal-panel-header">
      <div><span className="section-kicker">BUDGET LEDGER</span><h2>Monthly resource accounting</h2></div>
      <button type="button" className="secondary-action" onClick={() => setRevision(r => r + 1)}>{revision ? "Refresh accounting" : "Load accounting"}</button>
    </div>
    <p className="goal-muted">Charges are accounted at the goal level once, not summed across tenant and mission accounts. This is not an external invoice or an ROI estimate.</p>
    {!!revision && !current && <p role="status">Loading current ledger…</p>}
    {current?.error && <p role="alert" className="goal-error">{current.error}</p>}
    {report && <p className="goal-muted">UTC reservation month: {report.month_start.slice(0, 7)} · Snapshot {formatTime(report.observed_at)}</p>}
    {report?.status === "not_provisioned" && <p className="goal-warning">No monthly goal account has been provisioned. Available funds and usage are unknown.</p>}
    {account && usage && <>
      {report?.status === "stale_charter" && <p role="alert" className="goal-warning">Account belongs to charter v{account.goal_version}, not the current charter v{version}. It is not a current spending grant.</p>}
      {account.blocked && <p role="alert" className="goal-error">Account blocked. Reconciliation or operator review is required.</p>}
      <div className="goal-table-scroll"><table className="goal-table">
        <thead><tr><th>Resource</th><th>Cap</th><th>Held</th><th>Accounted</th><th>Remaining</th></tr></thead>
        <tbody>{(["cost_microusd", "requests", "steps", "seconds"] as const).map(unit => {
          const format = unit === "cost_microusd" ? exactUsd : (v: string) => BigInt(v).toLocaleString("en-US");
          return <tr key={unit}><td>{unit === "cost_microusd" ? "USD" : unit === "seconds" ? "Operation seconds" : unit === "requests" ? "Charged requests" : "Charged steps"}</td>
            {[account.limits, account.reserved, account.spent, account.remaining].map((values, i) => <td key={i} className="goal-number">{format(values[unit])}</td>)}</tr>;
        })}</tbody>
      </table></div>
      <dl className="goal-facts">
        <div className="goal-fact"><dt>Measured-flagged charges</dt><dd>{exactUsd(usage.measured_flagged_cost_microusd)}</dd></div>
        <div className="goal-fact"><dt>Conservative charges (not measured)</dt><dd>{exactUsd(usage.conservative_cost_microusd)}</dd></div>
        <div className="goal-fact"><dt>Unstarted holds</dt><dd>{exactUsd(usage.unstarted.cost_microusd)} · {usage.counts.reserved} reservations</dd></div>
        <div className="goal-fact"><dt>Unreconciled started holds</dt><dd>{exactUsd(usage.unreconciled_started.cost_microusd)} · {usage.counts.started} reservations</dd></div>
        <div className="goal-fact"><dt>Expired started holds</dt><dd>{usage.expired_started_count} (not refunded)</dd></div>
        <div className="goal-fact"><dt>Settled / overrun / released</dt><dd>{usage.counts.settled} / {usage.counts.overrun} / {usage.counts.released}</dd></div>
      </dl>
      <p className="goal-muted">A measured flag records the ledger settlement basis; it does not independently verify a provider invoice. Remaining capacity is not authorization. External, human and other untracked costs are excluded.</p>
    </>}
  </section>;
}
