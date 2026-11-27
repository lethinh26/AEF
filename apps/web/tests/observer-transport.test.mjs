import assert from "node:assert/strict";
import test from "node:test";
import { observerRead, observerMutation } from "../src/lib/observer-transport.ts";

const tenant = "00000000-0000-4000-8000-000000000001";
const identity = { Authorization: "Bearer fixture-only", "X-AEO-Tenant": tenant };
const base = "http://localhost:3210";
const request = (headers = {}, body) => new Request(base + "/api/observer", { method: "POST", headers, body });

test("observer reads preserve the identity pair and no other inbound headers", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, "/v1/observations");
    assert.equal(url.search, "?limit=100");
    assert.equal(options.method, "GET");
    assert.equal(options.headers.get("Authorization"), identity.Authorization);
    assert.equal(options.headers.get("X-AEO-Tenant"), tenant);
    assert.equal(options.headers.has("Cookie"), false);
    assert.equal(options.headers.has("X-User-Id"), false);
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    return Response.json({ observations: [] });
  });
  assert.deepEqual(await observerRead(new Headers({ ...identity, Cookie: "fixture=1", "X-User-Id": "forged" }), "/v1/observations?limit=100"), { observations: [] });
  assert.equal(fetch.mock.callCount(), 1);
});

test("malformed identity, duplicates and unauthorized paths do not downgrade to local mode", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected"); });
  for (const headers of [
    { Authorization: identity.Authorization },
    { "X-AEO-Tenant": tenant },
    { ...identity, Authorization: "" },
    { ...identity, Authorization: "Bearer x, Bearer y" },
    { ...identity, "X-AEO-Tenant": tenant + ", " + tenant },
    { ...identity, Authorization: "Basic abc" },
  ]) assert.equal(await observerRead(new Headers(headers), "/v1/overview"), null);
  for (const path of ["https://other.invalid/v1/overview", "/v1/missions", "/v1/overview?tenant=forged", "//other.invalid/v1/sources"]) {
    assert.equal(await observerRead(new Headers(identity), path), null);
  }
  assert.equal(fetch.mock.callCount(), 0);
});

test("explicit anonymous local read remains subject to the API and unavailable is not zero", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async (_url, options) => {
    assert.equal(options.headers.has("Authorization"), false);
    assert.equal(options.headers.has("X-AEO-Tenant"), false);
    return Response.json({ detail: "Authentication required" }, { status: 401 });
  });
  assert.equal(await observerRead(new Headers(), "/v1/sources"), null);
  assert.equal(fetch.mock.callCount(), 1);
});

test("source quality permits one exact UUID-bound read", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, `/v1/sources/${tenant}/quality`);
    assert.equal(url.search, "");
    assert.equal(options.headers.get("Authorization"), identity.Authorization);
    return Response.json({ source_id: tenant });
  });
  assert.deepEqual(await observerRead(new Headers(identity), `/v1/sources/${tenant}/quality`), { source_id: tenant });
  for (const path of ["/v1/sources/../quality", `/v1/sources/${tenant}/quality?tenant=forged`, "/v1/sources/not-a-uuid/quality"]) {
    assert.equal(await observerRead(new Headers(identity), path), null);
  }
  assert.equal(fetch.mock.callCount(), 1);
});

test("legacy local mutations reject any supplied identity and cross-origin requests", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected"); });
  for (const headers of [identity, { Authorization: "" }, { "X-AEO-Tenant": tenant },
    { Origin: "https://other.invalid" }, { "Sec-Fetch-Site": "cross-site" }]) {
    assert.equal((await observerMutation(request(headers), "sync")).status, 403);
    assert.equal((await observerMutation(request(headers), "recompute")).status, 403);
    assert.equal((await observerMutation(request(headers), "triage", tenant)).status, 403);
  }
  assert.equal(fetch.mock.callCount(), 0);
});

test("local review rejects unsafe path, key, oversized or malformed body", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected"); });
  const json = { "Content-Type": "application/json" };
  assert.equal((await observerMutation(request(json, "{}"), "triage", "../recompute")).status, 404);
  assert.equal((await observerMutation(request({ "Idempotency-Key": "a".repeat(129) }), "sync")).status, 400);
  assert.equal((await observerMutation(request(json, "a".repeat(8193)), "triage", tenant)).status, 413);
  for (const body of ["{", "{}", '{"action":"accept","reason":" ","tenant":"forged"}', '{"action":"accept","reason":4}']) {
    assert.equal((await observerMutation(request(json, body), "triage", tenant)).status, 400);
  }
  assert.equal(fetch.mock.callCount(), 0);
});

test("local review forwards only validated payload, exact route and replay key", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, "/v1/opportunities/" + tenant + "/triage");
    assert.equal(url.search, "");
    assert.equal(options.headers.get("Idempotency-Key"), "fixture-review");
    assert.equal(options.headers.has("Cookie"), false);
    assert.equal(options.headers.has("X-User-Id"), false);
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.deepEqual(JSON.parse(options.body), { action: "defer", reason: "Needs evidence" });
    return Response.json({ status: "deferred" }, { headers: { "Set-Cookie": "do-not-forward=1" } });
  });
  const response = await observerMutation(request({
    "Content-Type": "application/json", Origin: base, Cookie: "fixture=1",
    "X-User-Id": "forged", "Idempotency-Key": "fixture-review",
  }, '{"action":"defer","reason":"Needs evidence"}'), "triage", tenant);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(response.headers.has("Set-Cookie"), false);
  assert.deepEqual(await response.json(), { status: "deferred" });
  assert.equal(fetch.mock.callCount(), 1);
});
