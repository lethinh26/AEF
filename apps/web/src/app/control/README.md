# Control plane UI

The Missions, Approvals and Governance pages use the authenticated control proxy and real API routes. No synthetic mission or approval data are substituted for denied or unavailable responses. The API enforces live tenant membership, owner scope, asset ACL, exact action binding and policy checks. The proxy forwards only permitted routes and headers, bounds request bodies, rejects cross-origin writes and does not follow redirects. Mutations retain the same idempotency key while a request has an uncertain outcome.

The proposal and warrant editors accept the complete JSON contracts. APPROVED does not imply execution authority, and CANCEL_REQUESTED does not prove a process stopped. The approval screen exposes binding metadata, not a protected diff or full evidence review; an operator must independently review the exact material before approving. Browser login through a deployed trusted ingress and end-to-end browser acceptance remain open.

Verification: `node --test tests/goal-proxy.test.mjs tests/control-proxy.test.mjs` from apps/web (8 tests), root web typecheck/lint/build, and `apps/api/tests/test_mission_routes_integration.py` against a disposable PostgreSQL database.
