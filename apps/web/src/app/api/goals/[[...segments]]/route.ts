// Same-origin BFF for the Goal OS. The authenticated ingress supplies
// Authorization and X-AEO-Tenant; never derive identity from client payloads.
export const dynamic = "force-dynamic";
export const runtime = "nodejs";

type Context = { params: Promise<{ segments?: string[] }> };
const idPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const actions = new Set(["validate", "activate", "suspend", "close", "review", "evaluate", "reopen"]);

function errorResponse(status: number, message: string) {
  return Response.json({ message }, { status, headers: { "Cache-Control": "no-store" } });
}

async function forward(request: Request, { params }: Context) {
  const { segments = [] } = await params;
  const [id, action] = segments;
  const method = request.method;
  const validPath = segments.length <= 2 && (!id || idPattern.test(id));
  const validMethod = segments.length === 0 ? ["GET", "POST"].includes(method)
    : segments.length === 1 ? ["GET", "PATCH"].includes(method)
    : ["evidence", "economics"].includes(action) ? method === "GET" : actions.has(action) && method === "POST";
  if (!validPath || !validMethod) return errorResponse(404, "Goal endpoint not found.");

  const authorization = request.headers.get("Authorization");
  const tenant = request.headers.get("X-AEO-Tenant");
  if (!authorization || !/^Bearer [^\s]+$/i.test(authorization) || !tenant) {
    return errorResponse(401, "An authenticated OIDC session and tenant selection are required.");
  }

  // Protect browser mutations when authentication is injected by an ingress.
  // Explicit bearer API callers without browser Origin are also supported.
  if (method !== "GET") {
    const origin = request.headers.get("Origin");
    const site = request.headers.get("Sec-Fetch-Site");
    if (site === "cross-site" || (origin && origin !== new URL(request.url).origin)) {
      return errorResponse(403, "Cross-origin goal mutations are not allowed.");
    }
  }

  const headers = new Headers({ Authorization: authorization, "X-AEO-Tenant": tenant });
  for (const name of ["Content-Type", "If-Match", "Idempotency-Key"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const url = new URL(
    "/v1/goals" + (segments.length ? "/" + segments.map(encodeURIComponent).join("/") : ""),
    process.env.AEO_API_INTERNAL_URL ?? "http://127.0.0.1:8100",
  );
  const incoming = new URL(request.url);
  if (method === "GET") {
    for (const name of ["limit", "offset"]) {
      const value = incoming.searchParams.get(name);
      if (value !== null) url.searchParams.set(name, value);
    }
  }

  try {
    let body: string | undefined;
    if (method !== "GET") {
      const payload = await request.text();
      if (payload.length > 512_000) return errorResponse(413, "Goal charter is too large.");
      if (payload) body = payload;
    }
    const upstream = await fetch(url, {
      method, headers, body,
      redirect: "error",
      cache: "no-store",
      signal: AbortSignal.timeout(12_000),
    });
    const responseHeaders = new Headers({ "Cache-Control": "no-store" });
    for (const name of ["Content-Type", "ETag", "Idempotency-Replayed", "WWW-Authenticate"]) {
      const value = upstream.headers.get(name);
      if (value) responseHeaders.set(name, value);
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
  } catch {
    return errorResponse(503, "Goal API is unavailable. Retry with the same request if its outcome is unknown.");
  }
}

export const GET = forward;
export const POST = forward;
export const PATCH = forward;
