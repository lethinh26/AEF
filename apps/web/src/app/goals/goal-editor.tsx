"use client";

import { useState, type FormEvent, type ReactNode } from "react";
import type { GoalSpec, Guardrail, GuardrailComparison } from "./goal-api";

type MetricDraft = { key: number; id: string; sli: string; target: string; window: string; source: string; samples: string };
type GuardrailDraft = { key: number; kind: "metric_threshold" | "description"; id: string; expression: string; metric_id: string; comparison: GuardrailComparison; threshold: string };

function newGuardrail(key: number): GuardrailDraft {
  return { key, kind: "metric_threshold", id: "", expression: "", metric_id: "", comparison: "gte", threshold: "" };
}

function field(label: string, children: ReactNode, hint?: string) {
  return <label className="goal-field"><span>{label}</span>{children}{hint && <small>{hint}</small>}</label>;
}

function lines(value: string) {
  return value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
}

const metricPattern = "[A-Za-z0-9][A-Za-z0-9_.\\-]{0,119}";
const windowPattern = "[1-9][0-9]{0,5}[smhdw]";

function initialMetrics(spec?: GoalSpec): MetricDraft[] {
  return spec?.measures.map((m, key) => ({ key, id: m.id, sli: m.sli, target: String(m.target),
    window: m.window, source: m.source, samples: String(m.min_sample_size) })) ??
    [{ key: 0, id: "", sli: "", target: "", window: "", source: "", samples: "" }];
}

function initialGuardrails(spec?: GoalSpec): GuardrailDraft[] {
  return spec?.guardrails.map((rail, key) => {
    const draft = newGuardrail(key);
    if (typeof rail === "string") return { ...draft, kind: "description", expression: rail };
    if ("kind" in rail) return { ...draft, id: rail.id, metric_id: rail.metric_id, comparison: rail.comparison, threshold: String(rail.threshold) };
    return { ...draft, kind: "description", id: rail.id, expression: rail.expression };
  }) ?? [newGuardrail(0)];
}

export function GoalEditor({ mode, spec, busy, onSave, onCancel, error, blocked }: {
  mode: "create" | "edit" | "reopen";
  spec?: GoalSpec;
  busy: boolean;
  onSave: (spec: GoalSpec) => Promise<void>;
  onCancel: () => void;
  error: string;
  blocked?: boolean;
}) {
  const [objective, setObjective] = useState(spec?.objective ?? "");
  const [scope, setScope] = useState(spec?.asset_scope.join("\n") ?? "");
  const [horizon, setHorizon] = useState(spec?.horizon ?? "");
  const [profile, setProfile] = useState<GoalSpec["autonomy_profile"]>(spec?.autonomy_profile ?? "read_only");
  const [monthly, setMonthly] = useState(spec ? String(spec.spending.usd_per_month) : "0");
  const [mission, setMission] = useState(spec ? String(spec.spending.usd_per_mission) : "0");
  const [stale, setStale] = useState(String(spec?.escalation.stale_measurement_hours ?? 24));
  const [impact, setImpact] = useState<GoalSpec["escalation"]["impact_threshold"]>(spec?.escalation.impact_threshold ?? "high");
  const [review, setReview] = useState(String(spec?.review_interval_days ?? 30));
  const [metrics, setMetrics] = useState(() => initialMetrics(spec));
  const [guards, setGuards] = useState(() => initialGuardrails(spec));
  const [nextKey, setNextKey] = useState(() => Math.max(metrics.length, guards.length));
  const [stops, setStops] = useState(spec?.stop_conditions.join("\n") ?? "");
  const [validation, setValidation] = useState("");

  function patchMetric(key: number, property: keyof Omit<MetricDraft, "key">, value: string) {
    setMetrics((previous) => previous.map((metric) => metric.key === key ? { ...metric, [property]: value } : metric));
  }
  function patchGuard(key: number, update: Partial<Omit<GuardrailDraft, "key">>) {
    setGuards((previous) => previous.map((guard) => guard.key === key ? { ...guard, ...update } : guard));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || blocked) return;
    setValidation("");
    const assetScope = lines(scope);
    const stopConditions = lines(stops);
    const measureIds = metrics.map((metric) => metric.id.trim());
    const numberValues = [monthly, mission, stale, review, ...metrics.flatMap((metric) => [metric.target, metric.samples])];
    if (!objective.trim() || !assetScope.length || !stopConditions.length ||
        metrics.some((m) => !m.id.trim() || !m.sli.trim() || !m.source.trim() || !m.window.trim()) ||
        guards.some((g) => g.kind === "description" ? !g.expression.trim() : !g.id.trim() || !g.threshold.trim() || !Number.isFinite(Number(g.threshold)) || !measureIds.includes(g.metric_id.trim())) ||
        numberValues.some((value) => !value.trim() || !Number.isFinite(Number(value)))) {
      setValidation("Complete all required charter fields and enter finite numeric values.");
      return;
    }
    if (assetScope.length > 100 || stopConditions.length > 100 ||
        new Set(assetScope).size !== assetScope.length || new Set(measureIds).size !== measureIds.length) {
      setValidation("Scope and metric IDs must be unique. Limit scope and stop conditions to 100 entries.");
      return;
    }
    if (Number(monthly) < 0 || Number(mission) < 0 || Number(mission) > Number(monthly) ||
        (profile === "branch_only" && Number(mission) <= 0)) {
      setValidation("Mission budget must fit within the monthly budget. Branch-only goals require a positive mission budget.");
      return;
    }
    if (metrics.some((m) => m.source.trim() === "github://actions/run-success-rate" &&
        (!["1d", "7d", "14d", "30d"].includes(m.window.trim()) ||
         Number(m.target) < 0 || Number(m.target) > 1))) {
      setValidation("GitHub Actions success rate uses a 1d, 7d, 14d or 30d window and a target from 0 to 1.");
      return;
    }
    const guardIds = guards.map(g => g.id.trim()).filter(Boolean);
    if (guards.some(g => g.kind === "metric_threshold" && (guardIds.filter(id => id === g.id.trim()).length !== 1 ||
        (metrics.some(m => m.id.trim() === g.metric_id.trim() && m.source.trim() === "github://actions/run-success-rate") &&
          (Number(g.threshold) < 0 || Number(g.threshold) > 1))))) {
      setValidation("Metric guardrails need unique IDs and CI thresholds between 0 and 1.");
      return;
    }
    const guardrails: Guardrail[] = guards.map((g) => g.kind === "metric_threshold"
      ? { kind: g.kind, id: g.id.trim(), metric_id: g.metric_id.trim(), comparison: g.comparison, threshold: Number(g.threshold) }
      : g.id.trim() ? { id: g.id.trim(), expression: g.expression.trim() } : g.expression.trim());
    await onSave({
      objective: objective.trim(), asset_scope: assetScope, horizon,
      measures: metrics.map((m) => ({ id: m.id.trim(), sli: m.sli.trim(), target: Number(m.target),
        window: m.window.trim(), source: m.source.trim(), min_sample_size: Number(m.samples) })),
      guardrails, autonomy_profile: profile,
      spending: { usd_per_month: Number(monthly), usd_per_mission: Number(mission) },
      escalation: { stale_measurement_hours: Number(stale), impact_threshold: impact },
      stop_conditions: stopConditions, review_interval_days: Number(review),
    });
  }

  return (
    <section className="goal-panel goal-editor" aria-labelledby="goal-editor-heading">
      <div className="goal-panel-header">
        <div><span className="section-kicker">GOAL CHARTER</span><h2 id="goal-editor-heading">{mode === "create" ? "Create a goal" : mode === "reopen" ? "Reopen with a new charter" : "Edit charter"}</h2></div>
        <button type="button" className="secondary-action" onClick={onCancel} disabled={busy}>Cancel</button>
      </div>
      <p className="goal-muted">{mode === "create" ? "The authenticated user becomes the owner. New goals begin in draft." : "Saving creates a new immutable charter version. Previous measurements cannot authorize the new version."}</p>
      <form onSubmit={submit}>
        <fieldset disabled={busy || blocked} className="goal-editor-fields">
          <legend className="goal-visually-hidden">Goal charter fields</legend>
          <div className="goal-form-section">
            <h3>Objective & scope</h3>
            {field("Objective", <textarea required maxLength={1024} rows={3} value={objective} onChange={(e) => setObjective(e.target.value)} />)}
            {field("Authorized assets", <textarea required rows={4} value={scope} onChange={(e) => setScope(e.target.value)} placeholder="Asset UUID or canonical reference, one per line" />, "Only assets explicitly authorized for your tenant and user can be saved.")}
            <div className="goal-form-grid">
              {field("Horizon", <input type="date" required value={horizon} onChange={(e) => setHorizon(e.target.value)} />)}
              {field("Autonomy ceiling", <select value={profile} onChange={(e) => setProfile(e.target.value as GoalSpec["autonomy_profile"])}><option value="read_only">Read only</option><option value="branch_only">Branch only</option></select>)}
            </div>
          </div>
          <div className="goal-form-section">
            <div className="goal-subheading"><h3>Measurements</h3><button type="button" className="secondary-action" disabled={metrics.length >= 100} onClick={() => {
              setMetrics([...metrics, { key: nextKey, id: "", sli: "", target: "", window: "", source: "", samples: "" }]);
              setNextKey(nextKey + 1);
            }}>+ Add metric</button></div>
            <p className="goal-muted">Define the SLI and minimum evidence required. Values are collected by a trusted measurement source.</p>
            {metrics.map((metric, index) => <fieldset className="goal-nested-fields" key={metric.key}>
              <legend>Metric {index + 1}</legend>
              <div className="goal-form-grid">
                {field("Metric ID", <input required pattern={metricPattern} value={metric.id} onChange={(e) => patchMetric(metric.key, "id", e.target.value)} />)}
                {field("Target (numeric)", <input type="number" step="any" required value={metric.target} onChange={(e) => patchMetric(metric.key, "target", e.target.value)} />)}
                {field("Window", <input required pattern={windowPattern} placeholder="30d" value={metric.window} onChange={(e) => patchMetric(metric.key, "window", e.target.value)} />)}
                {field("Minimum samples", <input required type="number" min="1" step="1" value={metric.samples} onChange={(e) => patchMetric(metric.key, "samples", e.target.value)} />)}
              </div>
              {field("SLI definition", <input required maxLength={1024} value={metric.sli} onChange={(e) => patchMetric(metric.key, "sli", e.target.value)} />)}
              {field("Measurement source", <input required maxLength={1024} placeholder="github://actions/run-success-rate" value={metric.source} onChange={(e) => patchMetric(metric.key, "source", e.target.value)} />,
                "The worker supports github://actions/run-success-rate: successful latest completed attempts divided by completed runs created in the window (1d, 7d, 14d or 30d). Other sources require a configured collector.")}
              {metrics.length > 1 && <button type="button" className="goal-text-button" onClick={() => setMetrics(metrics.filter((m) => m.key !== metric.key))}>Remove metric {index + 1}</button>}
            </fieldset>)}
          </div>
          <div className="goal-form-section">
            <div className="goal-subheading"><h3>Guardrails & stop conditions</h3><button type="button" className="secondary-action" disabled={guards.length >= 100} onClick={() => {
              setGuards([...guards, newGuardrail(nextKey)]); setNextKey(nextKey + 1);
            }}>+ Add guardrail</button></div>
            <p className="goal-muted">Metric thresholds use the declared measurement&apos;s source, window and minimum sample count. Descriptions are retained but never evaluated as policy.</p>
            {profile === "branch_only" && guards.some(g => g.kind === "description") && <p className="goal-warning" role="status">Unverified descriptive safeguards block activation and write eligibility. Replace them with owner-approved measurable thresholds before enabling writes.</p>}
            {guards.map((guard, index) => <fieldset className="goal-nested-fields" key={guard.key}>
              <legend>Guardrail {index + 1}</legend>
              {field("Evaluation", <select value={guard.kind} onChange={e => patchGuard(guard.key, { kind: e.target.value as GuardrailDraft["kind"] })}><option value="metric_threshold">Metric threshold</option><option value="description">Description (unverified)</option></select>)}
              {field(guard.kind === "metric_threshold" ? "Guardrail ID" : "Guardrail ID (optional)", <input required={guard.kind === "metric_threshold"} pattern={metricPattern} value={guard.id} onChange={e => patchGuard(guard.key, { id: e.target.value })} />)}
              {guard.kind === "metric_threshold" ? <div className="goal-form-grid">
                {field("Metric", <select required value={guard.metric_id} onChange={e => patchGuard(guard.key, { metric_id: e.target.value })}><option value="">Select a metric</option>{guard.metric_id && !metrics.some(m => m.id.trim() === guard.metric_id) && <option value={guard.metric_id}>{guard.metric_id} (missing)</option>}{metrics.filter(m => m.id.trim()).map(m => <option key={m.key} value={m.id.trim()}>{m.id.trim()}</option>)}</select>)}
                {field("Comparison", <select value={guard.comparison} onChange={e => patchGuard(guard.key, { comparison: e.target.value as GuardrailComparison })}><option value="gte">At least (≥)</option><option value="lte">At most (≤)</option><option value="eq">Equal to</option></select>)}
                {field("Threshold", <input required type="number" step="any" value={guard.threshold} onChange={e => patchGuard(guard.key, { threshold: e.target.value })} />)}
              </div> : field("Description", <input required maxLength={1024} value={guard.expression} onChange={e => patchGuard(guard.key, { expression: e.target.value })} />)}
              {guards.length > 1 && <button type="button" className="goal-text-button" onClick={() => setGuards(guards.filter((g) => g.key !== guard.key))}>Remove guardrail {index + 1}</button>}
            </fieldset>)}
            {field("Stop conditions", <textarea required rows={3} placeholder="One condition per line" value={stops} onChange={(e) => setStops(e.target.value)} />)}
          </div>
          <div className="goal-form-section">
            <h3>Budget & review</h3>
            <div className="goal-form-grid">
              {field("Monthly budget (USD)", <input required type="number" step="any" min="0" value={monthly} onChange={(e) => setMonthly(e.target.value)} />)}
              {field("Mission budget (USD)", <input required type="number" step="any" min="0" value={mission} onChange={(e) => setMission(e.target.value)} />)}
              {field("Measurement expires after (hours)", <input required type="number" min="1" max="8760" step="1" value={stale} onChange={(e) => setStale(e.target.value)} />)}
              {field("Review interval (days)", <input required type="number" min="1" max="365" step="1" value={review} onChange={(e) => setReview(e.target.value)} />)}
              {field("Escalation threshold", <select value={impact} onChange={(e) => setImpact(e.target.value as GoalSpec["escalation"]["impact_threshold"])}>{["low", "medium", "high", "critical"].map((option) => <option key={option} value={option}>{option}</option>)}</select>)}
            </div>
          </div>
        </fieldset>
        {(validation || error) && <p role="alert" className="goal-error">{validation || error}</p>}
        {blocked && <p className="goal-warning">Reload the charter before continuing. Your draft has been retained.</p>}
        <div className="goal-form-actions">
          <button type="button" className="secondary-action" onClick={onCancel} disabled={busy}>Cancel</button>
          <button type="submit" className="primary-action" disabled={busy || blocked}>{busy ? "Saving…" : mode === "create" ? "Create draft" : mode === "reopen" ? "Reopen goal" : "Save new version"}</button>
        </div>
      </form>
    </section>
  );
}
