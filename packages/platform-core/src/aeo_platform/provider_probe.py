"""Fixed native function probe. No tools are executed and no model text is returned."""

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from aeo_contracts.providers import (
    ProbeReason,
    ProviderProbeResult,
    ProviderProfile,
    parse_provider_profile,
)
from pydantic import SecretStr

from aeo_platform.provider_transport import (
    DNSResolver,
    ProbeTransport,
    ProviderFailure,
    pin_endpoint,
    valid_credential,
    validate_endpoint,
)

PROBE_FUNCTION = "aeo_probe_echo"
PROBE_MARKER = "aeo-probe-v1"
PROBE_PROMPT = (
    "Call aeo_probe_echo exactly once with marker equal to aeo-probe-v1. Do not provide text."
)
MAX_ARGUMENT_BYTES = 256


class SecretResolver(Protocol):
    """Trusted vault adapter. No environment or file resolution fallback."""

    async def resolve(self, tenant_id: UUID, reference: str) -> SecretStr: ...


def build_probe_body(profile: ProviderProfile) -> bytes:
    """Only the validated model selector is configurable; all probe content is fixed."""
    return json.dumps(
        {
            "model": profile.model,
            "messages": [{"role": "user", "content": PROBE_PROMPT}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": PROBE_FUNCTION,
                        "description": "Return a synthetic marker. This function has no side effects.",
                        "parameters": {
                            "type": "object",
                            "properties": {"marker": {"type": "string", "enum": [PROBE_MARKER]}},
                            "required": ["marker"],
                            "additionalProperties": False,
                        },
                    },
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": PROBE_FUNCTION}},
            "stream": False,
            "max_tokens": 128,
        },
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("ascii")


def _parse_json(payload: bytes, *, cap: int) -> Any:
    if type(payload) is not bytes or not payload or len(payload) > cap:
        raise ProviderFailure(
            ProbeReason.RESPONSE_TOO_LARGE
            if isinstance(payload, bytes) and len(payload) > cap
            else ProbeReason.INVALID_RESPONSE
        )

    def pairs_to_dict(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise ValueError("Nonfinite JSON")

    def bounded_int(value):
        if len(value) > 32:
            raise ValueError("Numeric value exceeds parser bounds")
        return int(value)

    try:
        value = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=pairs_to_dict,
            parse_constant=reject_constant,
            parse_int=bounded_int,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE) from None
    pending = [(value, 0)]
    nodes = 0
    while pending:
        node, depth = pending.pop()
        nodes += 1
        if depth > 24 or nodes > 20000:
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        if isinstance(node, dict):
            pending.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)
        elif isinstance(node, float) and not (-float("inf") < node < float("inf")):
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    return value


def validate_native_response(payload: bytes, *, cap: int) -> ProbeReason:
    """Verify exact native single function semantics; never execute the function.

    Common top-level OpenAI-compatible metadata is allowed, but the choice and
    function response must be structurally valid and carry only our fixed marker.
    """
    document = _parse_json(payload, cap=cap)
    if not isinstance(document, dict) or "error" in document:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    if document.get("object", "chat.completion") != "chat.completion":
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    choices = document.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    choice = choices[0]
    if (
        not isinstance(choice, dict)
        or type(choice.get("index")) is not int
        or choice["index"] != 0
        or not isinstance(choice.get("finish_reason"), str)
    ):
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    calls = message.get("tool_calls")
    if calls is None or calls == []:
        # Ordinary text or legacy function_call cannot satisfy native protocol.
        if choice["finish_reason"] in ("stop", "function_call") and (
            isinstance(message.get("content"), str)
            or isinstance(message.get("function_call"), dict)
        ):
            return ProbeReason.TOOL_CALL_UNSUPPORTED
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    if (
        choice["finish_reason"] != "tool_calls"
        or message.get("content") not in (None, "")
        or message.get("function_call") is not None
        or message.get("refusal") not in (None, "")
        or not isinstance(calls, list)
        or len(calls) != 1
    ):
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    call = calls[0]
    if not isinstance(call, dict) or set(call) != {"id", "type", "function"}:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    identifier = call.get("id")
    if (
        call.get("type") != "function"
        or not isinstance(identifier, str)
        or not 1 <= len(identifier) <= 128
        or not identifier.isascii()
        or any(ord(char) < 33 or ord(char) > 126 for char in identifier)
    ):
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    function = call.get("function")
    if (
        not isinstance(function, dict)
        or set(function) != {"name", "arguments"}
        or function["name"] != PROBE_FUNCTION
    ):
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    arguments = function["arguments"]
    if not isinstance(arguments, str) or len(arguments) > MAX_ARGUMENT_BYTES:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    try:
        encoded = arguments.encode("utf-8")
    except UnicodeError:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE) from None
    parsed = _parse_json(encoded, cap=MAX_ARGUMENT_BYTES)
    if not isinstance(parsed, dict) or parsed != {"marker": PROBE_MARKER}:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    return ProbeReason.VERIFIED


@dataclass(frozen=True, slots=True, repr=False)
class ProviderProbe:
    # Explicitly injected trusted services; never a model-controlled resolver.
    secrets: SecretResolver = field(repr=False)
    dns: DNSResolver = field(repr=False)
    transport: ProbeTransport = field(repr=False)

    async def _secret(self, profile: ProviderProfile, reference: str) -> SecretStr:
        try:
            value = await self.secrets.resolve(profile.tenant_id, reference)
        except TimeoutError:
            raise
        except Exception:
            raise ProviderFailure(ProbeReason.SECRET_UNAVAILABLE) from None
        if not isinstance(value, SecretStr):
            raise ProviderFailure(ProbeReason.SECRET_UNAVAILABLE)
        return value

    async def probe(self, profile: ProviderProfile) -> ProviderProbeResult:
        # Invalid profile errors have no raw input. Revalidate copied models too.
        profile = parse_provider_profile(profile)
        status = None
        reason = ProbeReason.TRANSPORT_FAILURE
        try:
            async with asyncio.timeout(profile.timeout_seconds):
                base_url = await self._secret(profile, profile.base_url_secret_ref)
                endpoint = validate_endpoint(base_url, profile.outbound_hosts_allowlist)
                target = await pin_endpoint(endpoint, self.dns)
                # Do not resolve a bearer credential for an invalid/unsafe target.
                credential = await self._secret(profile, profile.api_key_secret_ref)
                if not valid_credential(credential):
                    raise ProviderFailure(ProbeReason.INVALID_CREDENTIAL)
                response = await self.transport.post(
                    target,
                    credential=credential,
                    body=build_probe_body(profile),
                    timeout_seconds=profile.timeout_seconds,
                    max_response_bytes=profile.max_response_bytes,
                )
                if type(response.status) is not int or not 200 <= response.status <= 599:
                    raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
                status = response.status
                if 300 <= status < 400:
                    reason = ProbeReason.REDIRECT_DENIED
                elif status in (401, 403):
                    reason = ProbeReason.AUTH_REJECTED
                elif status == 429:
                    reason = ProbeReason.RATE_LIMITED
                elif status != 200:
                    reason = ProbeReason.HTTP_REJECTED
                else:
                    reason = validate_native_response(response.body, cap=profile.max_response_bytes)
        except TimeoutError:
            reason = ProbeReason.TIMEOUT
        except ProviderFailure as error:
            reason = error.reason
        except Exception:
            # No external exception strings, response body, URL or credential.
            reason = ProbeReason.TRANSPORT_FAILURE
        return ProviderProbeResult(
            tenant_id=profile.tenant_id,
            profile_id=profile.id,
            profile_version=profile.version,
            tested_at=datetime.now(UTC),
            reason=reason,
            http_status=status,
            native_tool_calls=(
                True
                if reason == ProbeReason.VERIFIED
                else False
                if reason == ProbeReason.TOOL_CALL_UNSUPPORTED
                else None
            ),
        )
