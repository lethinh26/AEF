export type Lifecycle = "draft" | "validating" | "active" | "degraded" | "suspended" | "closed";
export type GoalAction = "validate" | "activate" | "suspend" | "close" | "review" | "evaluate";
export type Measure = { id: string; sli: string; target: number; window: string; source: string; min_sample_size: number };
export type GuardrailComparison = "gte" | "lte" | "eq";
export type MetricGuardrail = { kind: "metric_threshold"; id: string; metric_id: string; comparison: GuardrailComparison; threshold: number };
export type Guardrail = string | { id: string; expression: string } | MetricGuardrail;
export type GuardrailHealth = {
  index: number; id: string | null; metric_id: string | null;
  comparison: GuardrailComparison | null; threshold: number | null;
  value: number | null; measured_at: string | null; sample_count: number | null;
  status: "pass" | "breached" | "unavailable" | "unverified"; reason: string;
};
export type GoalSpec = {
  objective: string;
  asset_scope: string[];
  horizon: string;
  measures: Measure[];
  guardrails: Guardrail[];
  autonomy_profile: "read_only" | "branch_only";
  spending: { usd_per_month: number; usd_per_mission: number };
  escalation: { stale_measurement_hours: number; impact_threshold: "low" | "medium" | "high" | "critical" };
  stop_conditions: string[];
  review_interval_days: number;
};
export type Measurement = {
  metric_id: string;
  target: number;
  window: string;
  source: string;
  minimum_samples: number;
  measured_at: string | null;
  sample_count: number | null;
  value: number | null;
  reason: "fresh" | "missing" | "stale" | "insufficient_samples" | "source_mismatch" | "window_mismatch" | "future_timestamp";
};
export type Goal = {
  metadata: { id: string; tenant_id: string; owner_user_id: string; version: number };
  spec: GoalSpec;
  status: { lifecycle: Lifecycle };
  row_version: number;
  last_reviewed_at: string | null;
  health: {
    healthy: boolean;
    evaluated_at: string;
    scope_authorized: boolean;
    write_eligible: boolean;
    review_due: boolean;
    horizon_expired: boolean;
    measurements: Measurement[];
    guardrails: GuardrailHealth[];
  };
};
export type GoalEvidence = {
  goal: Goal;
  measurement_evidence?: {
    metric_id: string; goal_version: number; measured_at: string; window: string;
    value: number; sample_count: number;
    ci_evidence: { method: string; sources: {
      source_id: string; asset_id: string; collected_at: string; successful: number;
      total: number; population_digest: string; observation_ids: string[];
    }[] };
  }[];
  versions: { version: number; created_at: string; created_by: string; spec: GoalSpec }[];
  audit: { action: string; outcome: string; reason_code: string | null; actor: string; created_at: string; details: Record<string, unknown> }[];
};

export class GoalApiError extends Error {
  constructor(public status: number, message: string, public code?: string, public correlationId?: string) {
    super(message);
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function errorMessage(value: unknown, status: number): GoalApiError {
  const body = isRecord(value) ? value : {};
  const detail = isRecord(body.detail) ? body.detail : body;
  let message = typeof detail.message === "string" ? detail.message
    : typeof body.detail === "string" ? body.detail : `Goal API request failed (${status}).`;
  if (Array.isArray(body.detail)) {
    message = body.detail.map((entry: unknown) => {
      if (!isRecord(entry)) return "Invalid charter field.";
      const location = Array.isArray(entry.loc) ? entry.loc.filter((part) => part !== "body").join(".") : "field";
      return `${location}: ${typeof entry.msg === "string" ? entry.msg : "Invalid value"}`;
    }).join("; ");
  }
  if (status === 412) message += " Reload the current charter before editing or applying another action.";
  return new GoalApiError(status, message,
    typeof detail.code === "string" ? detail.code : undefined,
    typeof detail.correlation_id === "string" ? detail.correlation_id : undefined);
}

export async function goalRequest<T>(path = "", init: RequestInit = {}): Promise<{ data: T; etag: string | null; replayed: boolean }> {
  // Authentication is supplied by the authenticated web ingress/session.
  // No browser storage, public environment variable or fabricated token.
  let response: Response;
  try {
    response = await fetch("/api/goals" + path, { ...init, cache: "no-store", credentials: "same-origin" });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new GoalApiError(0, "Connection lost. The request outcome is unknown; retry the same operation.");
  }
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) throw errorMessage(body, response.status);
  if (!isRecord(body)) throw new GoalApiError(502, "Goal API returned an invalid response.");
  return { data: body as T, etag: response.headers.get("ETag"), replayed: response.headers.get("Idempotency-Replayed") === "true" };
}

export function formatTime(value: string | null | undefined) {
  if (!value) return "Not recorded";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Unknown" : date.toLocaleString();
}

export function goalPath(id: string) {
  return "/" + encodeURIComponent(id);
}
