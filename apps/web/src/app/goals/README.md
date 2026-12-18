# Goal OS web integration

The dashboard at `/goals` reads and mutates the actual Goal OS API through
same-origin `/api/goals` routes. No demonstration records or browser-stored
credentials are used.

The deployment must provide an authenticated OIDC ingress or session adapter
that supplies the following headers to the server-side BFF on each authorized
request to `/api/goals` and its subpaths:

- `Authorization: Bearer <OIDC access token>`
- `X-AEO-Tenant: <selected tenant ID>`

An ingress must strip untrusted identity headers before injecting the verified
session's headers, preserve the public request origin/host for same-origin
mutation checks, and enforce HTTPS in production. The API independently
validates the token, tenant membership, ownership and scope. The BFF does not
perform login, acquire tokens, impersonate a principal or establish authority.
Without the required headers it returns 401 and the dashboard shows an
authentication-required state.

`AEO_API_INTERNAL_URL` is the server-only upstream API URL. The BFF forwards
only the two authentication headers plus Content-Type, If-Match and
Idempotency-Key. It preserves response status, ETag and Idempotency-Replayed.
All Goal API requests and responses are uncached. The dashboard obtains the
current ETag from a detail GET before mutations and never retries a version
conflict automatically; unknown outcomes are retried with the original key
and payload while the page remains open.

## Validation

From `apps/web`:

```sh
pnpm typecheck
pnpm lint
pnpm build
node --test tests/goal-proxy.test.mjs
```

The proxy tests use isolated, synthetic requests with a mocked upstream; they
do not exercise a real OIDC session. Authenticated browser verification requires
the configured ingress/session adapter and an authorized disposable tenant.
