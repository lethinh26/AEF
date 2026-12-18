"use client";

import { useState } from "react";
import Link from "next/link";
import { formatTime } from "../goals/goal-api";
import { LoadNotice, MutationNotice, useControlData, useControlMutation } from "../control/control-common";
import "../goals/goals.css";
import "../control/control.css";

type Status = { tenant_id: string; policy_version: number | null; authority_epoch: number; controls: { id: string; mode: string; scope: Record<string, string | null> }[] };
type Audit = { id: string; actor: string; action: string; outcome: string; reason_code?: string; resource_id: string; created_at: string };

export default function GovernancePage() {
  const [revision, setRevision] = useState(0);
  const [policy, setPolicy] = useState("");
  const [scope, setScope] = useState("tenant");
  const [scopeId, setScopeId] = useState("");
  const [mode, setMode] = useState("FREEZE_WRITE");
  const [error, setError] = useState("");
  const [offset, setOffset] = useState(0);
  const result = useControlData<Status>("governance", revision);
  const audit = useControlData<{ items: Audit[] }>(`audit?limit=50&offset=${offset}`, revision);
  const refresh = () => setRevision(v => v + 1);
  const mutation = useControlMutation(refresh);
  const disabled = mutation.busy || mutation.uncertain;
  const status = result?.data;
  return <main className="data-page goal-os">
    <header className="data-page-header"><div><Link className="back-link" href="/">← AEO workspace</Link><span className="section-kicker">POLICY AND SAFETY</span><h1>Governance</h1><p>Tenant administration, scoped stop controls and recorded audit metadata.</p></div><button className="secondary-action" onClick={refresh}>Refresh</button></header>
    <MutationNotice mutation={mutation} /><LoadNotice result={result} />
    {status && <div className="control-grid">
      <section className="goal-panel control-card"><div className="goal-panel-header"><h2>Authority</h2></div><dl className="goal-facts"><div className="goal-fact"><dt>Tenant</dt><dd><code>{status.tenant_id}</code></dd></div><div className="goal-fact"><dt>Policy version</dt><dd>{status.policy_version ?? "Unprovisioned"}</dd></div><div className="goal-fact"><dt>Authority epoch</dt><dd>{status.authority_epoch}</dd></div><div className="goal-fact"><dt>Active controls</dt><dd>{status.controls.length}</dd></div></dl><p className="goal-muted">Unprovisioned policy grants no execution authority.</p></section>
      <form className="goal-panel control-card" onSubmit={event => { event.preventDefault(); try {
        const body: unknown = JSON.parse(policy); if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Policy must be a JSON object.");
        setError(""); if (window.confirm("Publish a new policy version? Existing authority will be fenced.")) void mutation.run({ path: "governance/policy", method: "PUT", etag: `"${status.policy_version ?? 0}"`, body }).then(ok => { if (ok) setPolicy(""); });
      } catch (error) { setError(error instanceof Error ? error.message : "Invalid policy"); } }}>
        <h3>Publish policy version</h3><p className="goal-muted">Provide an explicit AuthorityPolicy contract with organization scope and exact asset rules. The server rejects widening or unsupported production authority.</p><label className="goal-field">Policy JSON<textarea className="control-json" required value={policy} maxLength={500000} onChange={e => setPolicy(e.target.value)} disabled={disabled} /></label>{error && <p className="goal-error" role="alert">{error}</p>}<div><button className="primary-action" disabled={disabled}>Publish version</button></div>
      </form>
      <section className="goal-panel control-card"><div className="goal-panel-header"><h2>Stop controls</h2></div>
        {status.controls.map(control => <div className="goal-history-entry" key={control.id}><strong>{control.mode}</strong><pre>{JSON.stringify(control.scope, null, 2)}</pre>{control.mode !== "REVOKE" && control.scope.tenant_id === status.tenant_id && <button className="secondary-action" disabled={disabled} onClick={() => { if (window.confirm("Clear this control? All new actions still need current authority.")) void mutation.run({ path: `governance/controls/${control.id}/clear`, method: "POST" }); }}>Clear control</button>}</div>)}
        <form className="goal-form-section" onSubmit={event => { event.preventDefault();
          if (!window.confirm(`Activate ${mode} for the selected scope?`)) return;
          void mutation.run({ path: "governance/controls", method: "POST", body: { id: crypto.randomUUID(), mode, scope: { tenant_id: status.tenant_id, ...(scope === "tenant" ? {} : { [scope + "_id"]: scopeId }) } } });
        }}>
          <div className="goal-form-grid"><label className="goal-field">Mode<select value={mode} disabled={disabled} onChange={e => setMode(e.target.value)}>{["FREEZE_WRITE", "STOP", "QUARANTINE", "REVOKE"].map(value => <option key={value}>{value}</option>)}</select></label>
          <label className="goal-field">Scope<select value={scope} disabled={disabled} onChange={e => setScope(e.target.value)}>{["tenant", "goal", "mission", "asset"].map(value => <option key={value}>{value}</option>)}</select></label></div>
          {scope !== "tenant" && <label className="goal-field">Scope UUID<input required value={scopeId} disabled={disabled} onChange={e => setScopeId(e.target.value)} /></label>}
          <p className="goal-muted">REVOKE is permanent. A recorded control fences new permits; physical process stop still requires reconciliation.</p><button className="goal-danger-button" disabled={disabled}>Activate control</button>
        </form>
      </section>
      <section className="goal-panel control-card"><div className="goal-panel-header"><h2>Tenant audit</h2></div><LoadNotice result={audit} />
        <div className="goal-table-scroll"><table className="goal-table"><thead><tr><th>Time</th><th>Actor</th><th>Action / resource</th><th>Outcome</th></tr></thead><tbody>{audit?.data?.items.map(row => <tr key={row.id}><td>{formatTime(row.created_at)}</td><td><code>{row.actor}</code></td><td>{row.action}<small>{row.resource_id}</small></td><td>{row.outcome}<small>{row.reason_code}</small></td></tr>)}</tbody></table></div>
        <div className="control-toolbar"><button className="secondary-action" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset-50))}>Previous</button><button className="secondary-action" disabled={(audit?.data?.items.length ?? 0) < 50} onClick={() => setOffset(offset+50)}>Next</button></div>
      </section>
    </div>}
  </main>;
}
