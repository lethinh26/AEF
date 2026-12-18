import assert from "node:assert/strict";
import test from "node:test";
import { GET, POST, PATCH } from "../src/app/api/goals/[[...segments]]/route.ts";

// Synthetic test-only bearer; the fixture never contacts a server.
const headers = { Authorization: "Bearer synthetic-test-only", "X-AEO-Tenant": "fixture-tenant" };
const origin = "http://localhost:3210";
const id = "00000000-0000-4000-8000-000000000001";
const context = (...segments) => ({ params: Promise.resolve({ segments }) });

test("Goal proxy denies missing authentication and unrecognized endpoints before forwarding", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async () => {
    throw new Error("An unauthenticated or unsupported request must not reach upstream");
  });
  const unauthenticated = await GET(new Request(origin + "/api/goals"), context());
  assert.equal(unauthenticated.status, 401);
  assert.equal(unauthenticated.headers.get("Cache-Control"), "no-store");
  const invalid = await POST(new Request(origin + "/api/goals/" + id + "/measurements", {
    method: "POST", headers,
  }), context(id, "measurements"));
  assert.equal(invalid.status, 404);
  assert.equal(upstream.mock.callCount(), 0);
});

test("Goal proxy prevents cross-origin browser mutations", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async () => {
    throw new Error("Cross-origin request must not reach upstream");
  });
  const response = await POST(new Request(origin + "/api/goals", {
    method: "POST", headers: { ...headers, Origin: "https://other.invalid", "Sec-Fetch-Site": "cross-site" },
  }), context());
  assert.equal(response.status, 403);
  assert.equal(upstream.mock.callCount(), 0);
});

test("Goal economics forwards only authenticated GET and rejects mutation", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, "/v1/goals/" + id + "/economics");
    assert.equal(options.method, "GET");
    assert.equal(options.cache, "no-store");
    return Response.json({ status: "not_provisioned", account: null, usage: null });
  });
  const url = origin + "/api/goals/" + id + "/economics";
  assert.equal((await GET(new Request(url), context(id, "economics"))).status, 401);
  assert.equal((await POST(new Request(url, { method: "POST", headers }), context(id, "economics"))).status, 404);
  const response = await GET(new Request(url, { headers }), context(id, "economics"));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(upstream.mock.callCount(), 1);
});

test("Goal proxy forwards only approved headers and preserves backend status and ETag", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, "/v1/goals/" + id);
    assert.equal(options.method, "PATCH");
    assert.equal(options.headers.get("Authorization"), headers.Authorization);
    assert.equal(options.headers.get("X-AEO-Tenant"), headers["X-AEO-Tenant"]);
    assert.equal(options.headers.get("If-Match"), '"7"');
    assert.equal(options.headers.get("Idempotency-Key"), "fixture-request");
    assert.equal(options.headers.has("X-User-Id"), false);
    assert.equal(options.headers.has("Cookie"), false);
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.body, '{"spec":{}}');
    return Response.json({ code: "goal_version_conflict", message: "Reload" }, {
      status: 412, headers: { ETag: '"8"', "Idempotency-Replayed": "true", "Set-Cookie": "irrelevant=1" },
    });
  });
  const response = await PATCH(new Request(origin + "/api/goals/" + id, {
    method: "PATCH",
    headers: { ...headers, Origin: origin, "If-Match": '"7"', "Idempotency-Key": "fixture-request",
      "Content-Type": "application/json", "X-User-Id": "forged", Cookie: "irrelevant=1" },
    body: '{"spec":{}}',
  }), context(id));
  assert.equal(upstream.mock.callCount(), 1);
  assert.equal(response.status, 412);
  assert.equal(response.headers.get("ETag"), '"8"');
  assert.equal(response.headers.get("Idempotency-Replayed"), "true");
  assert.equal(response.headers.has("Set-Cookie"), false);
  assert.deepEqual(await response.json(), { code: "goal_version_conflict", message: "Reload" });
});

test("Goal proxy limits forwarded query and reports unavailable upstream without leaking errors", async (t) => {
  t.mock.method(globalThis, "fetch", async (url) => {
    assert.equal(url.pathname, "/v1/goals");
    assert.equal(url.search, "?limit=50&offset=50");
    throw new Error("simulated upstream failure");
  });
  const response = await GET(new Request(origin + "/api/goals?limit=50&offset=50&actor=forged", { headers }), context());
  assert.equal(response.status, 503);
  assert.match((await response.json()).message, /Goal API is unavailable/);
});
