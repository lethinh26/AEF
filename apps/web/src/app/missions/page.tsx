"use client";

import { useState } from "react";
import Link from "next/link";
import { formatTime } from "../goals/goal-api";
import { LoadNotice, MutationNotice, useControlData, useControlMutation } from "../control/control-common";
import "../goals/goals.css";
import "../control/control.css";

type Mission = {
  spec: { id: string; goal_id: string; type: string; objective: string; target: { asset_id: string; base_commit: string; base_branch: string; branch?: string }; resources: Record<string, number>; acceptance: unknown[] };
  state: string; plan_version: number; row_version: number; created_at: string; updated_at: string;
};
type Event = { id: string; sequence: number; event_type: string; state: string; reason: string; recorded_at: string; evidence_digest: string; policy_decision_id?: string };
const terminal = new Set(["REJECTED", "TIMED_OUT", "FAILED", "EXPIRED", "COMPLETED_WITHOUT_OUTCOME", "FAILED_DELIVERY", "OUTCOME_VERIFIED", "OUTCOME_INCONCLUSIVE", "OUTCOME_NEGATIVE", "CANCELLED", "CANCEL_REQUESTED", "COMPENSATING"]);

function JsonEditor({ label, help, disabled, action, onSubmit }: { label: string; help: string; disabled: boolean; action: string; onSubmit: (body: unknown) => Promise<boolean> }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState("");
  return <form className="goal-panel control-card" onSubmit={event => {
    event.preventDefault();
    try {
      const body: unknown = JSON.parse(value);
      if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Provide a JSON object.");
      setError("");
      void onSubmit(body).then(ok => { if (ok) setValue(""); });
    } catch (error) { setError(error instanceof Error ? error.message : "Invalid JSON."); }
  }}>
    <h3>{label}</h3><p className="goal-muted">{help}</p>
    <label className="goal-field">JSON contract<textarea className="control-json" required maxLength={500000} value={value} onChange={event => setValue(event.target.value)} disabled={disabled} spellCheck={false} /></label>
    {error && <p role="alert" className="goal-error">{error}</p>}
    <div className="control-toolbar"><button className="primary-action" disabled={disabled}>{action}</button></div>
  </form>;
}

function MissionDetail({ mission, revision, refresh, mutation }: { mission: Mission; revision: number; refresh: () => void; mutation: ReturnType<typeof useControlMutation> }) {
  const [after, setAfter] = useState(0);
  const [confirm, setConfirm] = useState(false);
  const [editing, setEditing] = useState(false);
  const [authorize, setAuthorize] = useState(false);
  const ledger = useControlData<{ events: Event[] }>(`missions/${mission.spec.id}/ledger?after=${after}&limit=50`, revision);
  const disabled = mutation.busy || mutation.uncertain;
  const id = encodeURIComponent(mission.spec.id);
  const etag = `"${mission.row_version}"`;
  return <div className="control-grid">
    <section className="goal-panel control-card">
      <div className="goal-panel-header"><div><span className="section-kicker">{mission.spec.type}</span><h2>{mission.spec.objective}</h2></div><span className="goal-status">{mission.state}</span></div>
      <dl className="goal-facts">
        <div className="goal-fact"><dt>Mission ID</dt><dd><code>{mission.spec.id}</code></dd></div>
        <div className="goal-fact"><dt>Goal ID</dt><dd><code>{mission.spec.goal_id}</code></dd></div>
        <div className="goal-fact"><dt>Asset ID</dt><dd><code>{mission.spec.target.asset_id}</code></dd></div>
        <div className="goal-fact"><dt>Plan / revision</dt><dd>{mission.plan_version} / {mission.row_version}</dd></div>
        <div className="goal-fact"><dt>Base commit</dt><dd><code>{mission.spec.target.base_commit}</code></dd></div>
        <div className="goal-fact"><dt>Working branch</dt><dd>{mission.spec.target.branch ?? "Read only"}</dd></div>
      </dl>
      <p className="goal-muted">Updated {formatTime(mission.updated_at)}. APPROVED does not authorize a tool call; runtime gates still apply.</p>
      <details className="goal-history-entry"><summary>Mission specification and acceptance criteria</summary><pre>{JSON.stringify(mission.spec, null, 2)}</pre></details>
      <div className="control-toolbar">
        {mission.state === "PROPOSED" && <><button className="secondary-action" disabled={disabled} onClick={() => { setEditing(!editing); setAuthorize(false); }}>Revise proposal</button>
          <button className="primary-action" disabled={disabled} onClick={() => { setAuthorize(!authorize); setEditing(false); }}>Evaluate warrant</button></>}
        {!terminal.has(mission.state) && <button className="goal-danger-button" disabled={disabled} onClick={() => setConfirm(!confirm)}>Request cancellation</button>}
      </div>
      {confirm && !terminal.has(mission.state) && <div className="goal-confirm"><div><strong>Revoke authority for this mission?</strong><p>This records a permanent mission-scoped revocation and requests cancellation. Running effects must still be reconciled.</p></div>
        <button className="goal-danger-button" disabled={disabled} onClick={() => void mutation.run({ path: `missions/${id}/cancel`, method: "POST", etag }).then(ok => { if (ok) setConfirm(false); })}>Revoke and request stop</button>
        <button className="secondary-action" disabled={disabled} onClick={() => setConfirm(false)}>Keep mission</button>
      </div>}
    </section>
    {editing && mission.state === "PROPOSED" && <JsonEditor label="Revise proposal" help="Submit the complete revised specification with the same identity, goal, asset and opportunity. The server enforces version and scope." disabled={disabled} action="Save revision" onSubmit={body => mutation.run({ path: `missions/${id}`, method: "PATCH", body, etag })} />}
    {authorize && mission.state === "PROPOSED" && <JsonEditor label="Evaluate proposed warrant" help="Submit the exact proposed warrant with a pre-provisioned runtime principal, approved policy version and bounded scope. A server-side PDP evaluates it; this is not a start button." disabled={disabled} action="Evaluate eligibility" onSubmit={body => mutation.run({ path: `missions/${id}/authorize`, method: "POST", body, etag })} />}
    <section className="goal-panel control-card">
      <div className="goal-panel-header"><h2>Mission ledger</h2><button className="secondary-action" onClick={refresh}>Refresh</button></div>
      <LoadNotice result={ledger} />
      {ledger?.data?.events.length === 0 && <p className="goal-muted">No more events.</p>}
      {ledger?.data?.events.map(event => <details key={event.id} className="goal-history-entry"><summary><strong>#{event.sequence} · {event.state}</strong><span>{formatTime(event.recorded_at)} · {event.reason}</span></summary><pre>{JSON.stringify(event, null, 2)}</pre></details>)}
      <div className="control-toolbar"><button className="secondary-action" disabled={after === 0} onClick={() => setAfter(0)}>First events</button><button className="secondary-action" disabled={(ledger?.data?.events.length ?? 0) < 50} onClick={() => setAfter(ledger?.data?.events.at(-1)?.sequence ?? after)}>Next events</button></div>
    </section>
  </div>;
}

export default function MissionsPage() {
  const [revision, setRevision] = useState(0);
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string>();
  const [create, setCreate] = useState(false);
  const list = useControlData<{ items: Mission[] }>(`missions?limit=50&offset=${offset}`, revision);
  const refresh = () => setRevision(v => v + 1);
  const mutation = useControlMutation(refresh);
  const missions = list?.data?.items ?? [];
  const active = missions.find(item => item.spec.id === selected) ?? missions[0];
  return <main className="data-page goal-os">
    <header className="data-page-header"><div><Link className="back-link" href="/">← AEO workspace</Link><span className="section-kicker">MISSION CONTROL</span><h1>Missions</h1><p>Propose bounded work, inspect actual state transitions and request safe cancellation.</p></div>
      <div className="control-toolbar"><Link href="/approvals">Approvals →</Link><button className="secondary-action" onClick={refresh}>Refresh</button><button className="primary-action" disabled={!list?.data || mutation.busy || mutation.uncertain} onClick={() => setCreate(!create)}>New proposal</button></div></header>
    <MutationNotice mutation={mutation} />
    <LoadNotice result={list} />
    {list?.data && <div className="goal-workspace">
      <section className="goal-panel goal-index"><div className="goal-panel-header"><h2>Your missions</h2></div>
        <div className="goal-list">{missions.map(item => <button key={item.spec.id} className={`goal-list-row ${active?.spec.id === item.spec.id && !create ? "goal-list-selected" : ""}`} onClick={() => { setSelected(item.spec.id); setCreate(false); }}><strong>{item.spec.objective}</strong><span className="goal-list-meta"><span className="goal-status">{item.state}</span><small>v{item.plan_version}</small></span></button>)}
        {!missions.length && <p className="goal-list-empty goal-muted">No authorized missions on this page.</p>}</div>
        <div className="goal-pagination"><button className="secondary-action" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>Previous</button><button className="secondary-action" disabled={missions.length < 50} onClick={() => setOffset(offset + 50)}>Next</button></div>
      </section>
      {create ? <JsonEditor label="New mission proposal" help="Provide a MissionSpec JSON contract referencing a goal you own, a permitted asset, a pinned base commit, acceptance criteria and explicit resource limits. See the API schema for required fields." disabled={mutation.busy || mutation.uncertain} action="Submit proposal" onSubmit={async body => { const ok = await mutation.run({ path: "missions", method: "POST", body }); if (ok) { setCreate(false); setOffset(0); } return ok; }} /> :
        active ? <MissionDetail key={active.spec.id} mission={active} revision={revision} refresh={refresh} mutation={mutation} /> : <div className="goal-panel"><h3>No mission selected</h3><p className="goal-muted">Create a proposal to start the eligibility process.</p></div>}
    </div>}
  </main>;
}
