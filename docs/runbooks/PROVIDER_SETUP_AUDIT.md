# A01: provider setup denial audit

The provider admin HTTP API accepts secret references, not raw URLs or bearer
credentials. On `POST /v1/providers` or `PATCH /v1/providers/{provider_id}`,
an authenticated request that reaches the route and receives a profile
validation 422 records `provider.profile.denied`, `outcome=denied`,
`reason_code=invalid_profile`. The only details field is the fixed operation
name. The tenant and actor come from the authenticated context and a locked
active membership lookup, not the submitted profile. Missing membership or
local observer identity cannot create an attributed event. The audit commits
in a separate transaction after any rejected mutation rolls back; an audit
persistence error returns a redacted 503.

An approved, version-bound `POST /v1/providers/test` still creates its existing
durable probe intent and one completion. Endpoint, unsafe address and redirect
denials set the completion outcome to `denied` and the corresponding closed
reason code, atomically with the stored probe result. The audit retains the
profile version and digest, not the raw provider identifier, resolved URL, DNS
answers, secret references, credential or remote response. Retrying an existing
operation returns its receipt rather than executing a second probe or appending
a second completion. Non-SSRF probe results retain their previous `recorded`
outcome and result semantics.

## Regression commands

No-service tests use ASGI transport, synthetic transactions and controlled
secret/DNS/transport adapters; they test event contents, attribution, commit
failure and rollback ordering but do not establish PostgreSQL durability.

```sh
uv run --no-sync pytest packages/platform-core/tests/test_provider_denial_audit.py packages/platform-core/tests/test_provider_probe.py packages/platform-core/tests/test_provider_transport.py packages/platform-core/tests/test_provider_secrets.py -q
```

The existing opt-in provider registry integration suite additionally exercises
actual committed denial rows, cross-tenant profile rejection, absence of
profile/idempotency mutations, probe attempt binding and replay, with synthetic
provider I/O. It requires an already authorized disposable migrated PostgreSQL
fixture via `AEO_TEST_DATABASE_URL`; it does not provision a database or run
migrations.

```sh
uv run --no-sync pytest packages/platform-core/tests/test_provider_registry_integration.py -q
```

This slice is not complete ingress security telemetry. FastAPI failures before
the provider handler (malformed JSON/body/path/header), unauthenticated requests,
non-422 preconditions and probe preflight denials are not covered by this audit.
No fabricated tenant or human actor should be used for these cases. The change
does not establish a global guarantee about HTTP validation-error or access-log
redaction. Report actual fixture results before marking A01 complete.

Verification on 2026-11-27: the no-service provider regression passed
170 tests. The authorized disposable PostgreSQL registry integration and
focused audit selection passed all 18 tests in 10.12 seconds, with four
SQLAlchemy warnings and no skips. The remaining pre-handler and
unattributed-ingress limitations are unchanged.
