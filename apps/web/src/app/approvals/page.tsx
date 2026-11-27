"use client";

import { useState } from "react";
import Link from "next/link";
import { formatTime } from "../goals/goal-api";
import { LoadNotice, MutationNotice, useControlData, useControlMutation } from "../control/control-common";
import "../goals/goals.css";
import "../control/control.css";

type Approval = { decision_id: string; operation_id: string; binding_digest: string; expires_at: string; approvals: { id: string }[]; binding: { action_kind: string; asset_id: string; mission_id: string; goal_id: string; principal_id: string; artifact_digest?: string; request_digest: string; risk: string; policy_version: number; plan_version: number; warrant_version: number; authority_epoch: number; environment: string } };

export default function ApprovalsPage() {
  const [revision, setRevision] = useState(0);
  const [review, setReview] = useState<{ id: string; digest: string }>({ id: "", digest: "" });
  const result = useControlData<{ items: Approval[] }>("approvals?limit=100", revision);
  const refresh = () => setRevision(v => v + 1);
  const mutation = useControlMutation(refresh);
  const disabled = mutation.busy || mutation.uncertain;
  return <main className="data-page goal-os">
    <header className="data-page-header"><div><Link className="back-link" href="/">← AEO workspace</Link><span className="section-kicker">HUMAN DECISIONS</span><h1>Approvals</h1><p>Review current, exact action bindings. Authority, expiry and approver independence are checked again by the server.</p></div><button className="secondary-action" onClick={refresh}>Refresh queue</button></header>
    <MutationNotice mutation={mutation} /><LoadNotice result={result} />
    {result?.data?.items.length === 0 && <div className="goal-panel"><h3>No pending approvals in your scope</h3><p className="goal-muted">This queue shows current action bindings visible to your authenticated approver identity.</p></div>}
    <div className="control-grid">{result?.data?.items.map(item => <section key={item.decision_id} className="goal-panel control-card">
      <div className="goal-panel-header"><div><span className="section-kicker">RISK {item.binding.risk}</span><h2>{item.binding.action_kind}</h2></div><span className="goal-status">{item.approvals.length} approvals</span></div>
      <dl className="goal-facts">{Object.entries(item.binding).map(([key, value]) => <div key={key} className="goal-fact"><dt>{key.replaceAll("_", " ")}</dt><dd><code>{String(value ?? "Not available")}</code></dd></div>)}</dl>
      <p>Expires: {formatTime(item.expires_at)}</p><p>Binding digest: <code className="control-digest">{item.binding_digest}</code></p>
      <p className="goal-warning">Only approve after independently inspecting the exact action and its evidence. A digest alone does not describe the proposed change. If the review material is unavailable, reject or defer.</p>
      <label className="goal-field">Confirm the reviewed binding digest<input value={review.id === item.decision_id ? review.digest : ""} onChange={e => setReview({ id: item.decision_id, digest: e.target.value })} disabled={disabled} placeholder="sha256:…" spellCheck={false} /></label>
      <div className="control-toolbar">
        <button className="primary-action" disabled={disabled || review.id !== item.decision_id || review.digest !== item.binding_digest} onClick={() => { void mutation.run({ path: `approvals/${item.decision_id}/decide`, method: "POST", body: { binding_digest: item.binding_digest, approve: true } }).then(ok => { if (ok) setReview({ id: "", digest: "" }); }); }}>Approve reviewed binding</button>
        <button className="goal-danger-button" disabled={disabled} onClick={() => { if (window.confirm("Reject this exact action binding?")) void mutation.run({ path: `approvals/${item.decision_id}/decide`, method: "POST", body: { binding_digest: item.binding_digest, approve: false } }); }}>Reject</button>
      </div>
    </section>)}</div>
  </main>;
}
