# Identity and Goal OS

The default local observer remains a loopback-only development mode. It does
not supply an authenticated goal owner. Never expose local observer mode to a
shared network or place it behind a public reverse proxy.

For a shared deployment configure `AEO_ENVIRONMENT=shared` and
`AEO_AUTH_MODE=oidc`. Supply the following via deployment configuration and
secret storage, not source files:

- `AEO_OIDC_ISSUER`: the exact trusted issuer string.
- `AEO_OIDC_INTROSPECTION_URL`: the issuer's HTTPS RFC 7662 endpoint on the same origin.
- `AEO_OIDC_CLIENT_ID` and `AEO_OIDC_CLIENT_SECRET`: resource-server credentials.
- `AEO_OIDC_AUDIENCE`: the expected API audience.

The provider must return active access-token metadata with issuer, subject,
audience and expiry; when present, not-before and token type are also checked.
Redirects are rejected; no environment proxy is used. Provider outages fail
closed. The endpoint is trusted operator configuration, never a URL supplied by
an API caller. A real provider integration and a browser login/session adapter
must be verified before shared deployment.

After migrations 0007 and 0008, administrators must provision the existing
organization/user/membership rows, bind the user's verified issuer and subject
to the user's UUID in `identity.oidc_identities`, and grant explicit read
permissions (`read`, `repo_read`, or `observe`) in `identity.asset_acl` for
each active asset. There is no automatic account linking by email. The API
accepts a bearer access token and an explicit `X-AEO-Tenant` UUID; it checks
active user, organization and membership on each request. Tenant selection
does not confer membership.

Authenticated observer reads filter by tenant and asset ACL before pagination
and aggregation. Unclassified, confidential and restricted observations require
a future explicit data-class authorization flow. Mixed-access derived claims
and opportunities are withheld. Goal-linked opportunities remain withheld
until their charter visibility is enforced. Legacy observer sync, recompute
and triage mutations are local-only pending a tenant-scoped policy/credential
adapter. The background GitHub poller uses only its configured local tenant
and repository scope.

## Goal operations

`GET /v1/goals` lists owned goals; `POST /v1/goals` creates a charter, and
`GET /v1/goals/{id}` retrieves one. Replace the charter with PATCH; validate,
activate, suspend, review, evaluate, close and reopen using the named POST
actions. Use a distinct Idempotency-Key for each intended mutation and a strong
quoted row-version ETag in If-Match for updates. Charter version is separate
from the row revision. A stale row revision is rejected. Asset ACLs and active
membership are checked for scope, and stale or insufficient measurements do
not establish write eligibility. Evidence and audit are accessible through
`GET /v1/goals/{id}/evidence` with owner checks.

### Measurable guardrails and charter compatibility

The charter editor and API support metric guardrails with this JSON shape:

```json
{
  "kind": "metric_threshold",
  "id": "ci_floor",
  "metric_id": "ci_success",
  "comparison": "gte",
  "threshold": 0.95
}
```

Define `ci_success` in the same charter's measurements. Its trusted source,
window, freshness, sample minimum and current charter version determine the
guardrail evidence. For CI success-rate, the threshold must lie within [0, 1].
The health response explains each guardrail as pass, breached, unavailable or
unverified, without exposing a stale value as valid evidence. A fresh value
below the objective target need not be a safety breach; the owner sets a
separate guardrail threshold.

Existing strings and `{id, expression}` descriptions remain readable and
round-trip without an automatic data rewrite. They are not executable policy
and cannot satisfy a branch-only goal's activation or write health gate.
Before granting write-side authority, the owner must replace unverified
descriptions with approved measurable guardrails, publish a new charter version
and establish fresh evidence for that version. Read-only observation does not
require proof of descriptive safeguards. Existing branch-only goals with
unverified descriptions fail closed on health recheck and degrade on evaluation.
The gateway also fences active permits when a goal becomes unhealthy; this is
not proof of physical worker termination or external credential revocation.

The supported threshold operators are `gte`, `lte`, and exact numeric `eq`.
No arbitrary code, baseline expressions, statistical confidence or arbitrary
new collector is introduced. Do not encode an invented threshold solely to
make a goal eligible.

The trusted service interfaces `record_goal_measurement` and `refresh_goal`
are not public measurement submission endpoints. Goal health is a necessary
condition for future policy decisions, not authorization for an external side
effect. The CI collector and scheduled refresh are implemented for the supported
GitHub Actions source. Other telemetry, review notification, physical stop
evidence and browser SSO remain separate acceptance items.

## Regression evidence

Run the Python tests against a disposable migrated PostgreSQL database by
setting `AEO_TEST_DATABASE_URL`. In particular, `test_auth.py`,
`test_auth_integration.py`, `test_goal_routes.py`, and
`test_goals_integration.py` exercise invalid token metadata, redirects,
tenant membership, ACL revocation, aggregate visibility, goal version conflicts,
freshness, idempotency and audit/outbox. The provider is mocked in these tests;
they are not evidence of a live OIDC provider or a deployed login flow.
