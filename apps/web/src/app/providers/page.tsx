"use client";

import { useState } from "react";
import Link from "next/link";
import { formatTime } from "../goals/goal-api";
import { LoadNotice, MutationNotice, useControlData, useControlMutation } from "../control/control-common";
import "../goals/goals.css";
import "../control/control.css";

type Profile = {
  id: string; version: number; model: string; transport: string; timeout_seconds: number;
  profile_digest: string; secret_refs_configured: boolean; revoked: boolean;
  last_probe: null | { operation_id: string; state: string; started_at: string; result: null | {
    reason: string; tested_at: string; native_tool_calls: boolean | null;
  } };
};

export default function ProvidersPage() {
  const [revision, setRevision] = useState(0);
  const [editor, setEditor] = useState<{ mode: "create" | "revise" | "grant"; id?: string; version?: number } | null>(null);
  const [body, setBody] = useState("");
  const [error, setError] = useState("");
  const result = useControlData<{ items: Profile[] }>("providers", revision);
  const refresh = () => setRevision(value => value + 1);
  const mutation = useControlMutation(refresh);
  const disabled = mutation.busy || mutation.uncertain;
  function open(mode: "create" | "revise" | "grant", item?: Profile) {
    setBody(""); setError(""); setEditor({ mode, id: item?.id, version: item?.version });
  }
  return <main className="data-page goal-os">
    <header className="data-page-header"><div><Link className="back-link" href="/">← AEO workspace</Link><span className="section-kicker">MODEL CONTROL PLANE</span><h1>Providers</h1><p>Versioned model profiles, capability probes and explicit mission invocation grants.</p></div><button className="secondary-action" onClick={refresh}>Refresh</button></header>
    <MutationNotice mutation={mutation} /><LoadNotice result={result} />
    {result?.data && <div className="control-grid">
      <section className="goal-panel control-card">
        <div className="goal-panel-header"><h2>Configured providers</h2><button className="primary-action" disabled={disabled} onClick={() => open("create")}>Add provider</button></div>
        <p className="goal-muted">Profiles store references only. The deployment must explicitly approve the profile digest and mount its credentials. No probe can run without that approval.</p>
        {result.data.items.length === 0 && <p>No provider profiles configured.</p>}
        {result.data.items.map(item => <div key={item.id} className="goal-history-entry">
          <div className="goal-panel-header"><h3>{item.id} / v{item.version}</h3><strong>{item.revoked ? "Revoked" : item.last_probe?.result?.reason ?? "Not verified"}</strong></div>
          <dl className="goal-facts"><div className="goal-fact"><dt>Model</dt><dd>{item.model}</dd></div><div className="goal-fact"><dt>Timeout</dt><dd>{item.timeout_seconds}s</dd></div><div className="goal-fact"><dt>Last probe</dt><dd>{item.last_probe ? formatTime(item.last_probe.started_at) : "None"}</dd></div><div className="goal-fact"><dt>Native tools</dt><dd>{item.last_probe?.result?.native_tool_calls === true ? "Verified" : "Not verified"}</dd></div></dl>
          <p><code>{item.profile_digest}</code></p>
          {item.last_probe?.state === "dispatch_uncertain" && <p className="goal-warning">Probe intent is recorded, but completion is unknown. Do not dispatch again.</p>}
          <div className="control-toolbar">
            <button className="secondary-action" disabled={disabled} onClick={() => open("revise", item)}>New version</button>
            <button className="secondary-action" disabled={disabled || item.revoked || item.last_probe?.state === "dispatch_uncertain"} onClick={() => { if (window.confirm("Run one approved synthetic capability probe? This may incur a provider charge.")) void mutation.run({ path: "providers/test", method: "POST", body: { provider_id: item.id, version: item.version } }); }}>Test capability</button>
            <button className="secondary-action" disabled={disabled || item.revoked || item.last_probe?.result?.reason !== "verified"} onClick={() => open("grant", item)}>Approve mission grant</button>
            <button className="goal-danger-button" disabled={disabled || item.revoked} onClick={() => { if (window.confirm("Revoke this provider version and fence current authority?")) void mutation.run({ path: `providers/${item.id}/revoke`, method: "POST", etag: `"${item.version}"` }); }}>Revoke</button>
          </div>
        </div>)}
      </section>
      {editor && <form className="goal-panel control-card" onSubmit={event => { event.preventDefault(); try {
        const payload: unknown = JSON.parse(body);
        if (!payload || typeof payload !== "object" || Array.isArray(payload)) throw new Error("Expected a JSON object.");
        setError("");
        const path = editor.mode === "create" ? "providers" : `providers/${editor.id}${editor.mode === "grant" ? "/grants" : ""}`;
        if (editor.mode === "grant" && !window.confirm("Confirm independently reviewed retention, region, price and scope limits?")) return;
        void mutation.run({ path, method: editor.mode === "revise" ? "PATCH" : "POST", etag: editor.mode === "revise" ? `"${editor.version}"` : undefined, body: payload }).then(ok => { if (ok) { setEditor(null); setBody(""); } });
      } catch (caught) { setError(caught instanceof Error ? caught.message : "Invalid JSON"); } }}>
        <h2>{editor.mode === "grant" ? "Mission invocation grant" : "Provider profile contract"}</h2>
        <p className="goal-muted">{editor.mode === "grant" ? "Supply the complete InvocationGrant contract, bound to current authority epoch, mission, principal, profile digest, data class, price and expiration." : "Supply the complete ProviderProfile contract. Use secret:// references, never credentials or raw URLs. Version changes invalidate previous provider bindings."}</p>
        <label className="goal-field">Contract JSON<textarea className="control-json" value={body} required maxLength={100000} disabled={disabled} onChange={event => setBody(event.target.value)} /></label>
        {error && <p role="alert" className="goal-error">{error}</p>}
        <div className="control-toolbar"><button className="primary-action" disabled={disabled}>Record</button><button type="button" className="secondary-action" disabled={disabled} onClick={() => setEditor(null)}>Close</button></div>
      </form>}
    </div>}
  </main>;
}
