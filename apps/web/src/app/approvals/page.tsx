"use client";

import { useState } from "react";
import Link from "next/link";
import { formatTime } from "../goals/goal-api";
import { LoadNotice, MutationNotice, useControlData, useControlMutation } from "../control/control-common";
import "../goals/goals.css";
import "../control/control.css";

type Approval = { decision_id: string; operation_id: string; binding_digest: string; expires_at: string; approvals: { id: string }[]; binding: { action_kind: string; asset_id: string; mission_id: string; goal_id: string; principal_id: string; artifact_digest?: string; request_digest: string; risk: string; policy_version: number; plan_version: number; warrant_version: number; authority_epoch: number; environment: string } };
type Counts = { total: number; passed: number; failed: number };
type ArtifactReview = {
  repository?: string; repository_id?: string;
  decision_id: string; binding_digest: string; artifact_digest: string; baseline_digest: string;
  checkpoint_digest: string; verification_digest: string; review_digest: string;
  base_commit: string; base_branch: string; branch: string; candidate_head: string;
  changed_paths: string[]; diff: string;
  results: { criterion_id: string; baseline: Counts; candidate: Counts }[];
};
type Mutation = ReturnType<typeof useControlMutation>;
const publishDraft = "git.publish_branch_and_create_pr";
const needsReview = (item: Approval) => ["git.create_pr", publishDraft].includes(item.binding.action_kind);

function ConfirmApproval({ item, mutation, material }: { item: Approval; mutation: Mutation; material?: ArtifactReview }) {
  const [digest, setDigest] = useState("");
  const disabled = mutation.busy || mutation.uncertain;
  return <>
    <label className="goal-field">Confirm the reviewed binding digest<input value={digest} onChange={e => setDigest(e.target.value)} disabled={disabled} placeholder="sha256:…" spellCheck={false} /></label>
    <button className="primary-action" disabled={disabled || digest !== item.binding_digest || (needsReview(item) && !material)} onClick={() => {
      void mutation.run({ path: `approvals/${item.decision_id}/decide`, method: "POST", body: { binding_digest: item.binding_digest, approve: true, ...(material ? { review_digest: material.review_digest } : {}) } }).then(ok => { if (ok) setDigest(""); });
    }}>Approve reviewed binding</button>
  </>;
}

function VerifiedReview({ item, revision, mutation }: { item: Approval; revision: number; mutation: Mutation }) {
  const result = useControlData<ArtifactReview>(`approvals/${item.decision_id}/review`, revision);
  const material = result?.data;
  if (!material) return <LoadNotice result={result} />;
  const publishes = item.binding.action_kind === publishDraft;
  if (material.decision_id !== item.decision_id || material.binding_digest !== item.binding_digest || material.artifact_digest !== item.binding.artifact_digest || (publishes && (!material.repository || !material.repository_id))) {
    return <p role="alert" className="goal-error">Review no longer matches this binding. Refresh the queue.</p>;
  }
  return <>
    <h3>Verified candidate review</h3>
    {publishes ? <p className="goal-warning">Approval creates <code>{material.branch}</code> at the candidate commit in <strong>{material.repository}</strong> (GitHub ID {material.repository_id}), then opens a draft PR against <code>{material.base_branch}</code>. The push can trigger workflows. An existing branch will not be overwritten. If the PR fails, the branch may remain.</p>
      : <p className="goal-muted">Review the stored diff and independent test results. This approval does not authorize a branch push.</p>}
    <dl className="goal-facts">
      {Object.entries({ base_branch: material.base_branch, branch: material.branch, base_commit: material.base_commit, candidate_head: material.candidate_head, verification_digest: material.verification_digest, checkpoint_digest: material.checkpoint_digest }).map(([key, value]) => <div key={key} className="goal-fact"><dt>{key.replaceAll("_", " ")}</dt><dd><code>{value}</code></dd></div>)}
    </dl>
    <p>Changed files ({material.changed_paths.length}): {material.changed_paths.join(", ")}</p>
    <pre className="control-review-diff">{material.diff}</pre>
    <h4>Independent test results</h4>
    {material.results.map(row => <p key={row.criterion_id}><strong>{row.criterion_id}</strong>: baseline {row.baseline.passed}/{row.baseline.total} passed; candidate {row.candidate.passed}/{row.candidate.total} passed.</p>)}
    <p>Review digest: <code className="control-digest">{material.review_digest}</code></p>
    <ConfirmApproval item={item} mutation={mutation} material={material} />
  </>;
}

export default function ApprovalsPage() {
  const [revision, setRevision] = useState(0);
  const [selected, setSelected] = useState("");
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
      {needsReview(item) ? <>
        <button className="secondary-action" disabled={disabled} onClick={() => setSelected(selected === item.decision_id ? "" : item.decision_id)}>{selected === item.decision_id ? "Close review" : "Load verified review"}</button>
        {selected === item.decision_id && <VerifiedReview key={`${item.binding_digest}:${revision}`} item={item} revision={revision} mutation={mutation} />}
      </> : <ConfirmApproval key={`${item.binding_digest}:${revision}`} item={item} mutation={mutation} />}
      <div className="control-toolbar">
        <button className="goal-danger-button" disabled={disabled} onClick={() => { if (window.confirm("Reject this exact action binding?")) void mutation.run({ path: `approvals/${item.decision_id}/decide`, method: "POST", body: { binding_digest: item.binding_digest, approve: false } }); }}>Reject</button>
      </div>
    </section>)}</div>
  </main>;
}
