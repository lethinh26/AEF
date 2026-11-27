# Provider profile and capability probe integration

Bounded M-02 and provider SSRF regression foundation for S-04. The probe is an
admin-controlled capability check, not a runtime agent, permission grant,
provider onboarding approval, or model connection test against a live account.

## Interfaces

- `aeo_contracts.providers.ProviderProfile`: immutable tenant-scoped profile
  with ID/version, OpenAI-compatible chat-completions transport, model selector,
  exact hostname allowlist, distinct base URL/API key secret references, total
  timeout (1–120 seconds), response cap (1–256 KiB), and zero retries.
- `parse_provider_profile(value)`: validates the profile and exposes only a
  generic ProviderConfigurationError for malformed input. Do not serialize
  raw Pydantic validation errors or secret references to untrusted clients.
- `aeo_platform.provider_probe.SecretResolver.resolve(tenant_id, reference)`:
  async trusted vault boundary returning a Pydantic SecretStr. There is no
  environment-variable/file fallback and no implemented vault client.
- `ProviderProbe(secrets, dns, transport).probe(profile)`: returns the immutable
  ProviderProbeResult with tenant/profile/version, tested time, closed reason
  code, HTTP status if available and native-tool-call capability (true, false
  or unknown). Does not return the URL, credential, external exception text,
  provider output, tool arguments, or raw response.
- `aeo_platform.provider_transport.validate_endpoint(base_url, allowed_hosts)`
  and `pin_endpoint(endpoint, resolver)`: resolve approved canonical HTTPS
  endpoint, validate every DNS answer, and return a single pinned numeric IP.
- `SystemDNSResolver` and `PinnedHTTPSTransport`: explicit trusted service
  adapters, not auto-instantiated by the probe. The transport supports bounded
  HTTP/1.1 POST only; callers must first validate and pin the endpoint. Do not
  expose low-level transport or resolver methods directly to agent arguments.

## Security and protocol boundary

The base URL and API key are distinct secret references. The URL is resolved
and validated before DNS; every returned IP must be public before the bearer
credential is resolved. HTTPS port 443 only; exact lowercase ASCII hostname
membership (no wildcard, suffix matching, IP literals, userinfo, query,
fragment, encoded path, path traversal, or local host aliases). DNS is resolved
as an absolute name, without a search suffix. Mixed public/private answers
are rejected; no automatic retry, fallback IP, or hostname redial.

The implemented transport passes the validated numeric IP to
`asyncio.open_connection` with AI_NUMERICHOST and explicit address family.
The approved hostname remains TLS server_hostname (SNI and certificate
identity) and HTTP Host. The SSLContext requires certificate and hostname
verification, TLS >=1.2, and advertises HTTP/1.1 only. It does not enable
SSLKEYLOGFILE. After the TLS connection, the peer address and port must match
the validated pin before the Authorization header is sent. The process's
trusted OS/default CA configuration remains an operator-controlled dependency.
There is no HTTP client proxy integration, redirects, retry, or connection
pooling.

The fixed probe sends only the configured model name and a synthetic prompt
requesting one benign aeo_probe_echo function with a fixed marker. The tool
schema disallows additional properties. No tool is executed. One completion
with assistant role, native tool_calls, finish_reason=tool_calls, exactly one
expected function and strictly matching JSON arguments is required. Text,
legacy function_call, duplicate or unknown calls, wrong marker, extra
arguments, malformed JSON and unsupported finish reasons cannot pass. A
successful ordinary text/legacy response is classified as unsupported native
tool calling; HTTP rejection does not by itself establish which feature is
unsupported. Probe success does not attest streaming, parallel calls, strict
schema support across other prompts, model quality, or usage accuracy.

Network work has a total async deadline plus an explicit transport timeout;
HTTP parsing enforces header, line, body and chunk limits before reading
declared lengths. The parser supports content-length, basic chunked and
connection-close framing; ambiguous framing, non-JSON success, compression,
informational responses, chunk extensions and trailers are rejected.
Non-success HTTP bodies are discarded. JSON parsing bounds depth, node
count, numeric lengths and tool-argument bytes, rejects duplicate keys and
nonfinite numbers. No raw provider bodies or credentials appear in probe
results, reprs or emitted failure messages. Do not configure exception
reporters to capture local variable values or enable TLS/network debug dumps
with production credentials.

## Validation and limits

From the repository root:

```powershell
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_provider_probe.py packages/platform-core/tests/test_provider_transport.py -q
```

156 targeted tests passed. Tests exercise the real endpoint/IP validator,
probe request and response parser, HTTP serialization and bounded stream
parser, with synthetic secret values, injected DNS/transport, and mocked
asyncio connection/peer/TLS failure. The numeric dial, SNI, certificate
verification configuration and peer verification are asserted at the
connection boundary. No live DNS, external socket, TLS handshake, real
credential, or provider request was used. The actual pinned transport is
implemented, but a live controlled TLS integration test has not been run.
Incompatible provider response formats fail closed; this is intentionally
a narrow OpenAI-compatible subset.

A production adapter must supply authenticated, tenant-authorized profile
administration, durable immutable profile versions, vault authorization and
rotation, current profile/probe freshness, audit custody, egress firewall and
network isolation, and budget/rate limiting before any provider call. Public
IP validation cannot substitute for an egress firewall or trusted network
routing; organizations may route public ranges internally. OS resolver work
can remain outstanding after async cancellation, but a canceled probe does
not proceed to credential resolution or network dispatch. The injected
adapters must respect cancellation and bounded I/O. Do not use this probe to
authorize a runtime tool call, execute arbitrary requests, or approve
sensitive data egress. No profile store, vault, admin API, runtime wiring or
live acceptance is included. S-04 path traversal/prompt injection enforcement
elsewhere remains separate from this provider-specific regression suite.
