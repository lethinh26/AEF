import assert from "node:assert/strict";
import test from "node:test";
import { GET, POST, PUT } from "../src/app/api/control/[...segments]/route.ts";

const id = "00000000-0000-4000-8000-000000000001";
const headers = { Authorization: "Bearer fixture-only", "X-AEO-Tenant": id };
const origin = "http://localhost:3210";
const context = (...segments) => ({ params: Promise.resolve({ segments }) });

test("verified approval review is an exact authenticated read-only route", async t => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, `/v1/approvals/${id}/review`);
    assert.equal(url.search, "");
    assert.equal(options.method, "GET");
    assert.equal(options.cache, "no-store");
    return Response.json({ review_digest: "fixture" });
  });
  const path = `${origin}/api/control/approvals/${id}/review?artifact=forged`;
  const ctx = context("approvals", id, "review");
  assert.equal((await GET(new Request(path), ctx)).status, 401);
  assert.equal((await GET(new Request(path, { headers }), ctx)).status, 200);
  assert.equal((await POST(new Request(path, { method: "POST", headers, body: "{}" }), ctx)).status, 404);
  assert.equal(upstream.mock.callCount(), 1);
});

test("outcome is a read-only authenticated route", async t => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, `/v1/missions/${id}/outcome`);
    assert.equal(url.search, "");
    assert.equal(options.method, "GET");
    assert.equal(options.cache, "no-store");
    return Response.json({ status: "RECORDED", report: { status: "OUTCOME_INCONCLUSIVE" } });
  });
  const path = `${origin}/api/control/missions/${id}/outcome?actor=forged`;
  const ctx = context("missions", id, "outcome");
  assert.equal((await GET(new Request(path), ctx)).status, 401);
  assert.equal((await GET(new Request(path, { headers }), ctx)).status, 200);
  assert.equal((await POST(new Request(path, { method: "POST", headers, body: "{}" }), ctx)).status, 404);
  assert.equal(upstream.mock.callCount(), 1);
});

test("control proxy denies unauthenticated, forged or unrecognized execution endpoints", async t => {
  const upstream = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected"); });
  assert.equal((await GET(new Request(origin + "/api/control/missions"), context("missions"))).status, 401);
  for (const segments of [["missions", id, "execute"], ["governance/policy"], ["..", "governance"], ["approvals", id, "decide", "extra"]]) {
    assert.equal((await POST(new Request(origin + "/api/control", { method: "POST", headers }), context(...segments))).status, 404);
  }
  assert.equal(upstream.mock.callCount(), 0);
});

test("control proxy rejects cross-site mutations and oversized streaming bodies", async t => {
  const upstream = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected"); });
  assert.equal((await PUT(new Request(origin + "/api/control/governance/policy", {
    method: "PUT", headers: { ...headers, Origin: "https://other.invalid" },
    body: "{}",
  }), context("governance", "policy"))).status, 403);
  assert.equal((await POST(new Request(origin + "/api/control/missions", {
    method: "POST", headers, body: "a".repeat(512001),
  }), context("missions"))).status, 413);
  assert.equal(upstream.mock.callCount(), 0);
});

test("control proxy preserves CAS/replay and only forwards whitelisted headers", async t => {
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, "/v1/missions/" + id + "/cancel");
    assert.equal(options.headers.get("If-Match"), '"4"');
    assert.equal(options.headers.get("Idempotency-Key"), id);
    assert.equal(options.headers.get("Authorization"), headers.Authorization);
    assert.equal(options.headers.has("Cookie"), false);
    assert.equal(options.headers.has("X-User-Id"), false);
    assert.equal(options.redirect, "error");
    return Response.json({ state: "CANCEL_REQUESTED" }, {
      status: 200, headers: { ETag: '"5"', "Idempotency-Replayed": "true", "Set-Cookie": "ignore=1" },
    });
  });
  const response = await POST(new Request(origin + "/api/control/missions/" + id + "/cancel", {
    method: "POST", headers: { ...headers, Origin: origin, "If-Match": '"4"', "Idempotency-Key": id, "X-User-Id": "forged", Cookie: "ignore=1" },
  }), context("missions", id, "cancel"));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("ETag"), '"5"');
  assert.equal(response.headers.get("Idempotency-Replayed"), "true");
  assert.equal(response.headers.has("Set-Cookie"), false);
});

test("control proxy limits queries and does not leak upstream errors", async t => {
  t.mock.method(globalThis, "fetch", async url => {
    assert.equal(url.pathname, "/v1/missions/" + id + "/ledger");
    assert.equal(url.search, "?limit=50&after=10");
    throw new Error("fixture failure");
  });
  const response = await GET(new Request(origin + "/api/control/missions/" + id + "/ledger?after=10&limit=50&actor=forged", { headers }), context("missions", id, "ledger"));
  assert.equal(response.status, 503);
  assert.match((await response.json()).message, /unavailable/);
});

test("portfolio exposes only human control routes and preserves stop fence", async t => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url.pathname.endsWith("/request-reconciliation")) {
      assert.equal(options.headers.get("If-Match"), '"7"');
      assert.equal(options.headers.get("Idempotency-Key"), id);
      assert.deepEqual(JSON.parse(new TextDecoder().decode(options.body)), { fence: 9 });
    }
    return Response.json({ path: url.pathname, method: options.method, search: url.search });
  });
  const routes = [
    [GET, "GET", ["portfolio"]], [GET, "GET", ["portfolio", "attention"]],
    [PUT, "PUT", ["portfolio", "config"]],
    [POST, "POST", ["portfolio", "schedule"]], [POST, "POST", ["portfolio", "sweep"]],
    [GET, "GET", ["portfolio", "decisions", id]], [GET, "GET", ["portfolio", "leases", id]],
    [GET, "GET", ["portfolio", "missions", id, "priority"]],
    [PUT, "PUT", ["portfolio", "missions", id, "priority"]],
    [POST, "POST", ["portfolio", "attention", id, "acknowledge"]],
    [POST, "POST", ["portfolio", "leases", id, "request-reconciliation"]],
  ];
  for (const [handler, method, segments] of routes) {
    const path = segments.join("/");
    const response = await handler(new Request(origin + "/api/control/" + path + "?offset=0&limit=25&actor=forged", {
      method, headers: { ...headers, "If-Match": '"7"', "Idempotency-Key": id },
      ...(path.endsWith("/request-reconciliation") ? { body: JSON.stringify({ fence: 9 }) } : {}),
    }), context(...segments));
    assert.equal(response.status, 200, path);
    assert.deepEqual(await response.json(), { path: "/v1/" + path, method, search: method === "GET" ? "?limit=25&offset=0" : "" });
  }
  for (const segments of [
    ["portfolio", "leases", id, "claim"], ["portfolio", "leases", id, "heartbeat"],
    ["portfolio", "leases", id, "reconcile"], ["portfolio", "leases", id, "release"],
    ["portfolio", "leases", "not-a-uuid", "request-reconciliation"],
    ["portfolio", "decisions", id], ["portfolio", "missions", id, "execute"],
  ]) {
    assert.equal((await POST(new Request(origin + "/api/control", { method: "POST", headers }), context(...segments))).status, 404);
  }
  assert.equal(upstream.mock.callCount(), routes.length);
});
