// Only the observer surface is reachable here. The API authenticates the
// forwarded token and membership; this helper does not grant access itself.
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const reads = new Set([
  "/v1/overview", "/v1/sources", "/v1/observations?limit=100",
  "/v1/world/assets?limit=100", "/v1/world/claims?limit=100",
  "/v1/opportunities?limit=50",
]);

function upstream(path: string): URL {
  return new URL(path, process.env.AEO_API_INTERNAL_URL ?? "http://127.0.0.1:8100");
}

export async function observerRead<T>(incoming: Pick<Headers, "get" | "has">, path: string): Promise<T | null> {
  const qualityId = path.startsWith("/v1/sources/") && path.endsWith("/quality")
    ? path.slice("/v1/sources/".length, -"/quality".length) : "";
  if (!reads.has(path) && !uuid.test(qualityId)) return null;
  const headers = new Headers();
  if (incoming.has("Authorization") || incoming.has("X-AEO-Tenant")) {
    const authorization = incoming.get("Authorization");
    const tenant = incoming.get("X-AEO-Tenant");
    // Do not silently downgrade incomplete or malformed identity to local mode.
    if (!authorization || authorization.length > 16_384 || !/^Bearer [^\s,]+$/i.test(authorization)
      || !tenant || !uuid.test(tenant)) return null;
    headers.set("Authorization", authorization);
    headers.set("X-AEO-Tenant", tenant);
  }
  try {
    const response = await fetch(upstream(path), {
      method: "GET", headers, redirect: "error", cache: "no-store",
      signal: AbortSignal.timeout(4_000),
    });
    return response.ok ? await response.json() as T : null;
  } catch {
    return null;
  }
}

const failure = (status: number, detail: string) =>
  Response.json({ detail }, { status, headers: { "Cache-Control": "no-store" } });

// These three older mutations use local operator credentials. Never strip a
// shared caller's identity and run them as the local operator instead.
export async function observerMutation(request: Request, action: "sync" | "recompute" | "triage", id?: string) {
  if (request.method !== "POST") return failure(405, "Method not allowed.");
  if (action === "triage" && (!id || !uuid.test(id))) return failure(404, "Unknown opportunity.");
  if (request.headers.has("Authorization") || request.headers.has("X-AEO-Tenant")) {
    return failure(403, "Local observer operations are not available to shared sessions.");
  }
  const origin = request.headers.get("Origin");
  if (request.headers.get("Sec-Fetch-Site") === "cross-site"
    || (origin !== null && origin !== new URL(request.url).origin)) {
    return failure(403, "Cross-origin mutations are not allowed.");
  }
  const key = request.headers.get("Idempotency-Key") ?? crypto.randomUUID();
  if (!/^[A-Za-z0-9_.:-]{1,128}$/.test(key)) return failure(400, "Invalid idempotency key.");
  const headers = new Headers({ "Idempotency-Key": key });
  let body: string | undefined;
  if (action === "triage") {
    if (request.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() !== "application/json"
      || !request.body) return failure(400, "Expected a JSON review.");
    try {
      const reader = request.body.getReader();
      const chunks: Uint8Array[] = [];
      let size = 0;
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          size += value.byteLength;
          if (size > 8192) {
            await reader.cancel();
            return failure(413, "Review is too large.");
          }
          chunks.push(value);
        }
      } finally {
        reader.releaseLock();
      }
      const bytes = new Uint8Array(size);
      let offset = 0;
      for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
      const parsed: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)
        || Object.keys(parsed).length !== 2 || !("action" in parsed) || !("reason" in parsed)
        || !["accept", "defer", "reject"].includes(String(parsed.action))
        || typeof parsed.action !== "string" || typeof parsed.reason !== "string"
        || !parsed.reason.trim() || parsed.reason.length > 1000) {
        return failure(400, "Invalid review.");
      }
      body = JSON.stringify({ action: parsed.action, reason: parsed.reason });
      headers.set("Content-Type", "application/json");
    } catch {
      return failure(400, "Invalid review.");
    }
  } else if (request.body) {
    return failure(400, "Unexpected request body.");
  }
  const path = action === "sync" ? "/v1/sources/github/sync"
    : action === "recompute" ? "/v1/opportunities/recompute"
      : "/v1/opportunities/" + id + "/triage";
  try {
    const response = await fetch(upstream(path), {
      method: "POST", headers, body, redirect: "error", cache: "no-store",
      signal: AbortSignal.timeout(10_000),
    });
    return Response.json(await response.json(), { status: response.status, headers: { "Cache-Control": "no-store" } });
  } catch {
    return failure(503, "Observer API unavailable. Retry with the same key if the outcome is unknown.");
  }
}
