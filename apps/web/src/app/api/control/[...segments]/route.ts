// Explicit same-origin control-plane routes. The authenticated ingress supplies
// the verified session's Authorization and X-AEO-Tenant headers.
export const dynamic = "force-dynamic";
export const runtime = "nodejs";

type Context = { params: Promise<{ segments: string[] }> };
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const methods = [
  ["GET", /^missions$/], ["POST", /^missions$/],
  ["GET", /^approvals$/], ["GET", /^audit$/],
  ["GET", /^governance$/], ["PUT", /^governance\/policy$/],
  ["POST", /^governance\/controls$/],
  ["GET", /^providers$/], ["POST", /^providers$/], ["POST", /^providers\/test$/],
  ["GET", /^portfolio$/], ["GET", /^portfolio\/attention$/],
  ["PUT", /^portfolio\/config$/], ["POST", /^portfolio\/schedule$/], ["POST", /^portfolio\/sweep$/],
] as const;

function allowed(method: string, segments: string[]) {
  if (segments.length > 4 || !segments.every(segment => /^[a-z0-9][a-z0-9_.-]*$/i.test(segment))) return false;
  const [root, id, action, extra] = segments;
  if (methods.some(([verb, path]) => verb === method && path.test(segments.join("/")))) return true;
  if (root === "missions" && uuid.test(id ?? "") && segments.length === 2) return method === "GET" || method === "PATCH";
  if (root === "missions" && uuid.test(id ?? "") && segments.length === 3) {
    return (method === "GET" && ["ledger", "outcome"].includes(action)) || (method === "POST" && ["authorize", "cancel"].includes(action));
  }
  if (root === "approvals" && uuid.test(id ?? "") && segments.length === 3) return (method === "POST" && action === "decide") || (method === "GET" && action === "review");
  if (root === "providers" && /^[a-z0-9][a-z0-9_.-]{0,79}$/i.test(id ?? "")) {
    if (segments.length === 2) return method === "GET" || method === "PATCH";
    if (segments.length === 3) return method === "POST" && ["grants", "revoke"].includes(action);
  }
  if (root === "portfolio" && uuid.test(action ?? "")) {
    if (segments.length === 3) return method === "GET" && ["decisions", "leases"].includes(id);
    if (segments.length === 4) {
      return (id === "missions" && extra === "priority" && ["GET", "PUT"].includes(method))
        || (method === "POST" && ((id === "attention" && extra === "acknowledge")
          || (id === "leases" && extra === "request-reconciliation")));
    }
  }
  return root === "governance" && id === "controls" && uuid.test(action ?? "") && extra === "clear"
    && segments.length === 4 && method === "POST";
}

const fail = (status: number, message: string) => Response.json({ message }, { status, headers: { "Cache-Control": "no-store" } });

async function forward(request: Request, { params }: Context) {
  const { segments } = await params;
  if (!allowed(request.method, segments)) return fail(404, "Control endpoint not found.");
  const authorization = request.headers.get("Authorization");
  const tenant = request.headers.get("X-AEO-Tenant");
  if (!authorization || !/^Bearer [^\s]+$/i.test(authorization) || !tenant) return fail(401, "Authenticated session and tenant selection required.");
  const incoming = new URL(request.url);
  if (request.method !== "GET" && (request.headers.get("Sec-Fetch-Site") === "cross-site"
    || (request.headers.has("Origin") && request.headers.get("Origin") !== incoming.origin))) {
    return fail(403, "Cross-origin control mutations are not allowed.");
  }
  const headers = new Headers({ Authorization: authorization, "X-AEO-Tenant": tenant });
  for (const name of ["Content-Type", "If-Match", "Idempotency-Key"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const url = new URL("/v1/" + segments.map(encodeURIComponent).join("/"), process.env.AEO_API_INTERNAL_URL ?? "http://127.0.0.1:8100");
  if (request.method === "GET") {
    for (const name of ["limit", "offset", "after"]) {
      const value = incoming.searchParams.get(name);
      if (value !== null) url.searchParams.set(name, value);
    }
  }
  try {
    let body: Uint8Array | undefined;
    if (request.method !== "GET" && request.body) {
      const reader = request.body.getReader();
      const chunks: Uint8Array[] = [];
      let total = 0;
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          total += value.byteLength;
          if (total > 512_000) { await reader.cancel(); return fail(413, "Control request too large."); }
          chunks.push(value);
        }
      } finally {
        reader.releaseLock();
      }
      body = new Uint8Array(total);
      let offset = 0;
      for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
    }
    const upstream = await fetch(url, {
      method: request.method, headers, body: body ? body.buffer as ArrayBuffer : undefined,
      redirect: "error", cache: "no-store", signal: AbortSignal.timeout(12_000),
    });
    const responseHeaders = new Headers({ "Cache-Control": "no-store" });
    for (const name of ["Content-Type", "ETag", "Idempotency-Replayed", "WWW-Authenticate"]) {
      const value = upstream.headers.get(name);
      if (value) responseHeaders.set(name, value);
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
  } catch {
    return fail(503, "Control API unavailable. Retry the same request if its outcome is unknown.");
  }
}

export const GET = forward;
export const POST = forward;
export const PUT = forward;
export const PATCH = forward;
