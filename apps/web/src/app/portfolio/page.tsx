"use client";

import { useState, type FormEvent } from "react";
import Link from "next/link";
import { formatTime } from "../goals/goal-api";
import { LoadNotice, MutationNotice, useControlData, useControlMutation } from "../control/control-common";
import "../goals/goals.css";
import "../control/control.css";

type BudgetUnits = { cost_microusd: number; requests: number; steps: number; seconds: number };
type Config = {
  mission_slots: number; per_goal_slots: number; emergency_slots: number;
  sandbox_slots: number; ci_slots: number; provider_slots: number; lease_seconds: number;
  starvation_seconds: number; review_seconds: number; admission_floor: BudgetUnits;
  scheduler_workers: string[];
};
type Scheduler = { version: number; config: Config | null };
type Priority = {
  emergency: boolean; priority: number; deadline: string | null; dependencies: string[];
  benefit_band: string; cost_band: string; confidence_band: string;
};
type PriorityView = { mission_id: string; state: string; editable: boolean; version: number; priority: Priority };
type Lease = {
  id: string; mission_id: string; goal_id: string; asset_id: string; decision_id: string;
  fence: number; row_version: number; state: string; access: string; expires_at: string; hard_deadline: string;
};
type DecisionSummary = {
  id: string; decided_at: string; review_after: string; selected_count: number; candidate_count: number;
  none_reason: string | null; budget_reserved: boolean;
};
type Decision = {
  id: string; decided_at: string; review_after: string; input_digest: string; supersedes: string | null;
  algorithm: string; snapshot: Record<string, unknown> | null; none_reason: string | null; budget_reserved: boolean;
  selected_mission_ids: string[];
  outcomes: { mission_id: string; action: string; reason: string; rank: number; queue_age_seconds: number; budget_capacity_checked: boolean; lease_id: string | null }[];
};
type Attention = {
  id: string; mission_id: string; decision_id: string; owner_id: string;
  reason: string; first_seen_at: string; review_by: string; occurrences: number;
};
type Overview = {
  scheduler: Scheduler; lease_counts: Record<string, number>;
  leases: Lease[]; decisions: DecisionSummary[]; missions: PriorityView[];
};
type Mutation = ReturnType<typeof useControlMutation>;

const configFields = [
  ["mission_slots", "Mission slots", 1, 100],
  ["per_goal_slots", "Maximum slots per goal", 1, 100],
  ["emergency_slots", "Emergency reserve", 0, 99],
  ["sandbox_slots", "Sandbox slots", 1, 100],
  ["ci_slots", "CI slots", 1, 100],
  ["provider_slots", "Provider slots", 1, 100],
  ["lease_seconds", "Lease duration (seconds)", 5, 300],
  ["starvation_seconds", "Starvation threshold (seconds)", 60, 604800],
  ["review_seconds", "Review deadline (seconds)", 60, 86400],
] as const;
const budgetFields = [
  ["cost_microusd", "Cost (micro-USD)", 0],
  ["requests", "Model requests", 1],
  ["steps", "Steps", 1],
  ["seconds", "Elapsed seconds", 1],
] as const;
const uuidList = (value: FormDataEntryValue | null) => String(value ?? "").split(/[\s,]+/).filter(Boolean);
const readable = (value: string) => value.replaceAll("_", " ");
const etag = (version: number) => '"' + version + '"';

function ConfigForm({ scheduler, mutation }: { scheduler: Scheduler; mutation: Mutation }) {
  const [open, setOpen] = useState(false);
  const config = scheduler.config;
  const disabled = mutation.busy || mutation.uncertain;
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const body = {
      ...Object.fromEntries(configFields.map(([name]) => [name, Number(data.get(name))])),
      admission_floor: Object.fromEntries(budgetFields.map(([name]) => [name, Number(data.get(name))])),
      scheduler_workers: uuidList(data.get("scheduler_workers")),
    };
    if (window.confirm("Publish scheduler policy? Current allocations will require reconciliation.")) {
      void mutation.run({ path: "portfolio/config", method: "PUT", body, etag: etag(scheduler.version) });
    }
  }
  return <section className="goal-panel control-card">
    <div className="goal-panel-header"><h2>Capacity policy</h2><button className="secondary-action" disabled={disabled} onClick={() => setOpen(value => !value)}>{open ? "Close editor" : config ? "Edit policy" : "Configure"}</button></div>
    <p className="goal-muted">{config ? "Current version " + scheduler.version : "Unconfigured. The scheduler cannot allocate resources."}</p>
    {config && <dl className="goal-facts">{configFields.map(([name, label]) => <div className="goal-fact" key={name}><dt>{label}</dt><dd>{config[name]}</dd></div>)}</dl>}
    {config && <p className="goal-muted">Admission floor: {config.admission_floor.cost_microusd} micro-USD · {config.admission_floor.requests} requests · {config.admission_floor.steps} steps · {config.admission_floor.seconds}s. Capacity checks do not reserve budget.</p>}
    {open && <form className="goal-form-section" onSubmit={submit}>
      <fieldset className="goal-editor-fields" disabled={disabled}>
        <div className="goal-form-grid">{configFields.map(([name, label, min, max]) => <label className="goal-field" key={name}>{label}<input name={name} type="number" step="1" min={min} max={max} required defaultValue={config?.[name]} /></label>)}</div>
        <fieldset className="goal-nested-fields"><legend>Minimum budget capacity for admission</legend><div className="goal-form-grid">{budgetFields.map(([name, label, min]) => <label className="goal-field" key={name}>{label}<input name={name} type="number" step="1" min={min} max={10**15} required defaultValue={config?.admission_floor[name]} /></label>)}</div></fieldset>
        <label className="goal-field">Authorized scheduler worker IDs (optional)<textarea name="scheduler_workers" rows={2} defaultValue={config?.scheduler_workers.join("\n")} /><small>Separate UUIDs with commas or newlines. This does not create workers.</small></label>
        <button className="primary-action">Publish version {scheduler.version + 1}</button>
      </fieldset>
    </form>}
  </section>;
}

function PriorityForm({ item, mutation }: { item: PriorityView; mutation: Mutation }) {
  const priority = item.priority;
  const [deadline, setDeadline] = useState(priority.deadline ?? "");
  const [error, setError] = useState("");
  const disabled = mutation.busy || mutation.uncertain || !item.editable;
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const time = deadline.trim();
    if (time && (!/(Z|[+-]\d{2}:\d{2})$/i.test(time) || !Number.isFinite(Date.parse(time)))) {
      setError("Enter a timezone-aware ISO date/time or leave the deadline blank.");
      return;
    }
    setError("");
    void mutation.run({
      path: "portfolio/missions/" + item.mission_id + "/priority",
      method: "PUT",
      etag: etag(item.version),
      body: {
        priority: Number(data.get("priority")),
        emergency: data.get("emergency") === "on",
        deadline: time || null,
        dependencies: uuidList(data.get("dependencies")),
        benefit_band: data.get("benefit_band"),
        cost_band: data.get("cost_band"),
        confidence_band: data.get("confidence_band"),
      },
    });
  }
  return <form className="goal-form-section" onSubmit={submit}>
    <h3>Mission priority · version {item.version}</h3><p className="goal-muted"><code>{item.mission_id}</code> · {item.state}</p>
    <fieldset className="goal-editor-fields" disabled={disabled}>
      <div className="goal-form-grid">
        <label className="goal-field">Operator priority (0–100)<input name="priority" type="number" required min={0} max={100} step={1} defaultValue={priority.priority} /></label>
        <label className="goal-field">Deadline (ISO time with zone)<input value={deadline} onChange={event => setDeadline(event.target.value)} placeholder="2027-01-01T12:00:00Z" /></label>
        {(["benefit_band", "cost_band", "confidence_band"] as const).map(name => <label className="goal-field" key={name}>{readable(name)}<select name={name} defaultValue={priority[name]}>{["unknown", "low", "medium", "high"].map(value => <option key={value}>{value}</option>)}</select></label>)}
        <label className="goal-field"><span><input name="emergency" type="checkbox" defaultChecked={priority.emergency} />Emergency priority</span><small>Uses the configured emergency capacity policy.</small></label>
      </div>
      <label className="goal-field">Mission dependency IDs<textarea name="dependencies" rows={2} defaultValue={priority.dependencies.join("\n")} /><small>The scheduler validates dependencies and rejects cycles.</small></label>
      {error && <p role="alert" className="goal-error">{error}</p>}
      <button className="primary-action">Save priority</button>
    </fieldset>
  </form>;
}

function DecisionDetail({ id, revision }: { id: string; revision: number }) {
  const result = useControlData<Decision>("portfolio/decisions/" + id, revision);
  const decision = result?.data;
  return <section className="goal-panel control-card">
    <h2>Decision record</h2><LoadNotice result={result} />
    {decision && <>
      <p className="goal-muted">{decision.algorithm} · {formatTime(decision.decided_at)} · review {formatTime(decision.review_after)}</p>
      <div className="control-digest"><code>{decision.input_digest}</code></div>
      <p>{decision.none_reason ? "No allocation: " + readable(decision.none_reason) : decision.selected_mission_ids.length + " mission(s) allocated."}</p>
      <p className="goal-muted">Budget reserved: {decision.budget_reserved ? "Yes" : "No"}. Allocation only holds resource slots.</p>
      <div className="goal-table-scroll"><table className="goal-table"><thead><tr><th>Rank / mission</th><th>Decision</th><th>Reason</th><th>Wait age</th><th>Capacity checked</th></tr></thead><tbody>{decision.outcomes.map(outcome => <tr key={outcome.mission_id}><td>{outcome.rank}<small>{outcome.mission_id}</small></td><td>{outcome.action}{outcome.lease_id && <small>Lease {outcome.lease_id}</small>}</td><td>{readable(outcome.reason)}</td><td>{outcome.queue_age_seconds}s</td><td>{outcome.budget_capacity_checked ? "Yes" : "No"}</td></tr>)}</tbody></table></div>
      {decision.outcomes.length === 0 && <p className="goal-muted">No candidate outcomes in this decision.</p>}
      <details className="goal-history-entry"><summary>Recorded scheduler input snapshot</summary><pre>{JSON.stringify(decision.snapshot, null, 2)}</pre></details>
      {decision.supersedes && <p className="goal-muted">Supersedes <code>{decision.supersedes}</code></p>}
    </>}
  </section>;
}

export default function PortfolioPage() {
  const [revision, setRevision] = useState(0);
  const [offset, setOffset] = useState(0);
  const [selectedDecision, setSelectedDecision] = useState("");
  const [selectedMission, setSelectedMission] = useState("");
  const refresh = () => setRevision(value => value + 1);
  const result = useControlData<Overview>("portfolio?limit=25&offset=" + offset, revision);
  const attention = useControlData<{ items: Attention[] }>("portfolio/attention", revision);
  const mutation = useControlMutation(refresh);
  const disabled = mutation.busy || mutation.uncertain;
  const overview = result?.data;
  const priority = overview?.missions.find(item => item.mission_id === selectedMission);
  function stop(lease: Lease) {
    if (!Number.isSafeInteger(lease.fence)) return;
    if (window.confirm("Request safe stop? Capacity stays occupied until independent reconciliation.")) {
      void mutation.run({
        path: "portfolio/leases/" + lease.id + "/request-reconciliation", method: "POST",
        body: { fence: lease.fence }, etag: etag(lease.row_version),
      });
    }
  }

  return <main className="data-page goal-os">
    <header className="data-page-header"><div><Link className="back-link" href="/">← AEO workspace</Link><span className="section-kicker">RESOURCE CONTROL</span><h1>Portfolio</h1><p>Mission admission, occupied resources, decision history and human review.</p></div><button className="secondary-action" onClick={refresh}>Refresh</button></header>
    <MutationNotice mutation={mutation} />
    <div className="control-grid">
      <section className="goal-panel control-card">
        <div className="goal-panel-header"><h2>Attention queue</h2></div>
        <p className="goal-muted">Open items assigned to your goals (administrators see all). Acknowledgement records review only; it does not resolve a lease or approve execution.</p>
        <LoadNotice result={attention} />
        {attention?.data && (attention.data.items.length ? <div className="goal-table-scroll"><table className="goal-table"><thead><tr><th>Mission</th><th>Reason / occurrences</th><th>Review by</th><th>Review</th></tr></thead><tbody>{attention.data.items.map(item => <tr key={item.id}><td><code>{item.mission_id}</code><small>Decision {item.decision_id}</small></td><td>{readable(item.reason)}<small>{item.occurrences} occurrence(s)</small></td><td>{formatTime(item.review_by)}</td><td><button className="secondary-action" disabled={disabled} onClick={() => { if (window.confirm("Acknowledge this review item?")) void mutation.run({ path: "portfolio/attention/" + item.id + "/acknowledge", method: "POST" }); }}>Acknowledge</button></td></tr>)}</tbody></table></div> : <p className="goal-muted">No open attention items.</p>)}
      </section>
      {result?.error?.startsWith("403:") ? <p className="goal-muted">Tenant-wide scheduling and resource records require administrator access.</p> : <LoadNotice result={result} />}
      {overview && <>
        <section className="goal-panel control-card">
          <div className="goal-panel-header"><h2>Resource occupancy</h2><div className="control-toolbar"><button className="secondary-action" disabled={disabled} onClick={() => { if (window.confirm("Inspect leases and mark invalid ownership for reconciliation?")) void mutation.run({ path: "portfolio/sweep", method: "POST" }); }}>Sweep leases</button><button className="primary-action" disabled={disabled} onClick={() => { if (window.confirm("Run scheduling now? Eligible missions may move to RESERVING.")) void mutation.run({ path: "portfolio/schedule", method: "POST" }); }}>Run scheduler</button></div></div>
          <dl className="goal-facts">{["allocated", "active", "reconciliation_required", "released"].map(state => <div className="goal-fact" key={state}><dt>{readable(state)}</dt><dd>{overview.lease_counts[state] ?? 0}</dd></div>)}</dl>
          <p className="goal-muted">Allocated, active and reconciliation-required leases occupy capacity. A scheduler run records allocation decisions; it does not start execution or reserve funds.</p>
          <div className="goal-table-scroll"><table className="goal-table"><thead><tr><th>Mission / lease</th><th>Access / state</th><th>Expiry / deadline</th><th>Action</th></tr></thead><tbody>{overview.leases.map(lease => <tr key={lease.id}><td><code>{lease.mission_id}</code><small>{lease.id}</small><small>Fence {lease.fence} · version {lease.row_version}</small></td><td>{lease.access}<small>{readable(lease.state)}</small></td><td>{formatTime(lease.expires_at)}<small>Hard deadline {formatTime(lease.hard_deadline)}</small></td><td>{["allocated", "active"].includes(lease.state) ? <button className="secondary-action" disabled={disabled || !Number.isSafeInteger(lease.fence)} onClick={() => stop(lease)}>Request safe stop</button> : <small>Await independent reconciliation</small>}</td></tr>)}</tbody></table></div>
          {!overview.leases.length && <p className="goal-muted">No occupied leases on this page.</p>}
        </section>
        <ConfigForm key={overview.scheduler.version} scheduler={overview.scheduler} mutation={mutation} />
        <section className="goal-panel control-card"><div className="goal-panel-header"><h2>Mission ordering</h2></div>
          <p className="goal-muted">Operator estimates and dependencies influence scheduling within current policy. They do not grant authority.</p>
          <div className="goal-table-scroll"><table className="goal-table"><thead><tr><th>Mission</th><th>State</th><th>Priority</th><th>Dependency count</th><th>Action</th></tr></thead><tbody>{overview.missions.map(item => <tr key={item.mission_id}><td><code>{item.mission_id}</code></td><td>{item.state}</td><td>{item.priority.priority}{item.priority.emergency && " · emergency"}</td><td>{item.priority.dependencies.length}</td><td><button className="secondary-action" disabled={disabled} onClick={() => setSelectedMission(item.mission_id)}>Edit priority</button></td></tr>)}</tbody></table></div>
          {!overview.missions.length && <p className="goal-muted">No editable mission priorities on this page.</p>}
          {priority && <PriorityForm key={priority.mission_id + ":" + priority.version} item={priority} mutation={mutation} />}
        </section>
        <section className="goal-panel control-card"><div className="goal-panel-header"><h2>Decision history</h2></div>
          <div className="goal-table-scroll"><table className="goal-table"><thead><tr><th>Decision time</th><th>Allocated / candidates</th><th>Reason</th><th>Review by</th><th>Details</th></tr></thead><tbody>{overview.decisions.map(decision => <tr key={decision.id}><td>{formatTime(decision.decided_at)}<small>{decision.id}</small></td><td>{decision.selected_count} / {decision.candidate_count}</td><td>{decision.none_reason ? readable(decision.none_reason) : "Allocated"}</td><td>{formatTime(decision.review_after)}</td><td><button className="secondary-action" onClick={() => setSelectedDecision(decision.id)}>Inspect</button></td></tr>)}</tbody></table></div>
          {!overview.decisions.length && <p className="goal-muted">No decision records on this page.</p>}
          <div className="control-toolbar"><button className="secondary-action" disabled={offset === 0} onClick={() => setOffset(value => Math.max(0, value - 25))}>Previous page</button><button className="secondary-action" disabled={offset >= 10000 || Math.max(overview.decisions.length, overview.leases.length, overview.missions.length) < 25} onClick={() => setOffset(value => value + 25)}>Next page</button><span className="goal-muted">Page {offset / 25 + 1}</span></div>
        </section>
        {selectedDecision && <DecisionDetail id={selectedDecision} revision={revision} />}
      </>}
    </div>
  </main>;
}
