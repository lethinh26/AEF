import asyncio
import json
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from aeo_contracts.providers import (
    ProbeReason,
    ProviderConfigurationError,
    ProviderProfile,
    parse_provider_profile,
)
from aeo_platform.provider_probe import (
    PROBE_FUNCTION,
    PROBE_MARKER,
    PROBE_PROMPT,
    ProviderProbe,
    build_probe_body,
    validate_native_response,
)
from aeo_platform.provider_transport import (
    PinnedEndpoint,
    ProbeHTTPResponse,
    ProviderFailure,
    SystemDNSResolver,
    pin_endpoint,
    public_ip,
    validate_endpoint,
)
from pydantic import SecretStr

# Entire suite uses synthetic configuration; resolver and transport have no network.
HOST = "provider.example"
BASE = f"https://{HOST}/v1"
KEY = "synthetic-test-only"
PUBLIC_IP = "93.184.216.34"
V6 = "2606:4700::1111"


def profile(**changes):
    return ProviderProfile(
        **{
            "tenant_id": uuid4(),
            "id": "test-provider",
            "version": 1,
            "model": "fixture-model",
            "base_url_secret_ref": "secret://models/test/base_url",
            "api_key_secret_ref": "secret://models/test/api_key",
            "outbound_hosts_allowlist": (HOST,),
            **changes,
        }
    )


def native_message(**changes):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_fixture",
                "type": "function",
                "function": {
                    "name": PROBE_FUNCTION,
                    "arguments": json.dumps({"marker": PROBE_MARKER}),
                },
            }
        ],
        **changes,
    }


def document(message=None, **choice_changes):
    return json.dumps(
        {
            "id": "fixture-response",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": native_message() if message is None else message,
                    **choice_changes,
                }
            ],
        }
    ).encode()


@dataclass(repr=False)
class FakeSecrets:
    base_url: str = BASE
    key: str = KEY
    calls: list[tuple[UUID, str]] = field(default_factory=list)

    async def resolve(self, tenant_id, reference):
        self.calls.append((tenant_id, reference))
        return SecretStr(self.base_url if reference.endswith("/base_url") else self.key)


@dataclass
class FakeDNS:
    answers: tuple[str, ...] = (PUBLIC_IP,)
    calls: list[str] = field(default_factory=list)

    async def resolve(self, hostname):
        self.calls.append(hostname)
        return self.answers


@dataclass(repr=False)
class FakeTransport:
    response: ProbeHTTPResponse = field(default_factory=lambda: ProbeHTTPResponse(200, document()))
    calls: list = field(default_factory=list)

    async def post(self, target, *, credential, body, timeout_seconds, max_response_bytes):
        self.calls.append((target, body, timeout_seconds, max_response_bytes))
        assert credential.get_secret_value() == KEY
        return self.response


@pytest.mark.asyncio
async def test_native_probe_only_sends_fixed_synthetic_function_and_marker():
    config = profile()
    secrets, dns, transport = FakeSecrets(), FakeDNS(), FakeTransport()
    result = await ProviderProbe(secrets, dns, transport).probe(config)
    assert result.passed and result.native_tool_calls is True
    assert result.http_status == 200
    assert result.tenant_id == config.tenant_id
    assert result.profile_version == config.version
    assert secrets.calls == [
        (config.tenant_id, config.base_url_secret_ref),
        (config.tenant_id, config.api_key_secret_ref),
    ]
    assert dns.calls == [HOST]
    [(target, body, timeout, cap)] = transport.calls
    assert isinstance(target, PinnedEndpoint)
    assert target.ip == PUBLIC_IP
    assert target.endpoint.hostname == HOST
    assert target.endpoint.path == "/v1/chat/completions"
    assert timeout == config.timeout_seconds and cap == config.max_response_bytes
    sent = json.loads(body)
    assert sent["messages"] == [{"role": "user", "content": PROBE_PROMPT}]
    assert sent["model"] == config.model
    assert sent["stream"] is False and sent["max_tokens"] == 128
    assert len(sent["tools"]) == 1
    function = sent["tools"][0]["function"]
    assert function["name"] == PROBE_FUNCTION
    assert function["parameters"]["additionalProperties"] is False
    assert function["parameters"]["properties"]["marker"]["enum"] == [PROBE_MARKER]
    assert sent["tool_choice"]["function"]["name"] == PROBE_FUNCTION
    assert KEY.encode() not in body and BASE.encode() not in body
    assert KEY not in repr(result) and KEY not in result.model_dump_json()
    assert config.api_key_secret_ref not in repr(config)
    assert config.base_url_secret_ref not in repr(config)


@pytest.mark.parametrize(
    "changes",
    [
        {"api_key_secret_ref": KEY},
        {"base_url_secret_ref": BASE},
        {"base_url_secret_ref": "secret://a//b"},
        {"api_key_secret_ref": "secret://a/../b"},
        {"api_key_secret_ref": "secret://models/test/base_url"},
        {"outbound_hosts_allowlist": ()},
        {"outbound_hosts_allowlist": ("*.example",)},
        {"outbound_hosts_allowlist": ("127.0.0.1",)},
        {"outbound_hosts_allowlist": ("foo.local",)},
        {"outbound_hosts_allowlist": ("provider.example.",)},
        {"outbound_hosts_allowlist": ("Provider.example",)},
        {"outbound_hosts_allowlist": (HOST, HOST)},
        {"timeout_seconds": True},
        {"timeout_seconds": 121},
        {"max_response_bytes": 262145},
        {"request_retries": 1},
        {"api_key": KEY},
    ],
)
def test_invalid_profiles_have_redacted_errors(changes):
    value = {**profile().model_dump(), **changes}
    with pytest.raises(ProviderConfigurationError) as error:
        parse_provider_profile(value)
    assert KEY not in str(error.value)
    assert BASE not in str(error.value)
    assert error.value.__cause__ is None


@pytest.mark.parametrize(
    "url",
    [
        "http://provider.example/v1",
        "https://127.0.0.1/v1",
        "https://[::1]/v1",
        "https://2130706433/v1",
        "https://provider.example.evil.example/v1",
        "https://evil.provider.example/v1",
        "https://provider.example@evil.example/v1",
        "https://evil.example@provider.example/v1",
        "https://provider.example:444/v1",
        "https://provider.example:0443/v1",
        "https://provider.example./v1",
        "https://Provider.example/v1",
        "https://provider.example/%2e%2e/v1",
        "https://provider.example/../v1",
        "https://provider.example/v1/./x",
        "https://provider.example//v1",
        "https://provider.example/v1?key=synthetic-test-only",
        "https://provider.example/v1#fragment",
        "https://provider.example\\@evil.example/v1",
        "https://provider.example/v1\n",
        " https://provider.example/v1",
        "https://provider.example/v1\r\nX-Fake: abc",
        "https://provider.example/\u202e",
    ],
)
@pytest.mark.asyncio
async def test_denied_endpoint_never_resolves_dns_or_credential(url):
    secrets, dns, transport = FakeSecrets(base_url=url), FakeDNS(), FakeTransport()
    result = await ProviderProbe(secrets, dns, transport).probe(profile())
    assert result.reason == ProbeReason.ENDPOINT_DENIED
    assert len(secrets.calls) == 1
    assert not dns.calls and not transport.calls
    assert KEY not in result.model_dump_json()


@pytest.mark.parametrize(
    "url,path",
    [
        (f"https://{HOST}", "/chat/completions"),
        (f"https://{HOST}/", "/chat/completions"),
        (f"https://{HOST}:443/v1/", "/v1/chat/completions"),
        (f"https://{HOST}/gateway/compatible/v1", "/gateway/compatible/v1/chat/completions"),
    ],
)
def test_endpoint_accepts_only_canonical_https_paths(url, path):
    assert validate_endpoint(SecretStr(url), (HOST,)).path == path


@pytest.mark.parametrize(
    "ip",
    [
        "0.0.0.0",
        "127.1.2.3",
        "10.1.2.3",
        "172.16.1.2",
        "192.168.1.1",
        "169.254.169.254",
        "100.100.100.200",
        "168.63.129.16",
        "224.0.0.1",
        "255.255.255.255",
        "198.18.0.1",
        "192.0.2.1",
        "192.0.0.9",
        "203.0.113.8",
        "::",
        "::1",
        "::ffff:93.184.216.34",
        "fc00::1",
        "fe80::1",
        "fe80::1%3",
        "ff00::1",
        "2001:db8::1",
        "2002:5db8:d822::1",
        "64:ff9b::a00:1",
        "2001::1",
        "3fff::1",
        "localhost",
        "2130706433",
    ],
)
def test_public_address_filter_denies_special_and_transition_addresses(ip):
    with pytest.raises(ProviderFailure) as error:
        public_ip(ip)
    assert error.value.reason == ProbeReason.UNSAFE_ADDRESS


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [(PUBLIC_IP, "10.0.0.1"), ("::1", PUBLIC_IP), ("bad",)])
async def test_mixed_dns_answers_fail_closed_before_credential(answers):
    secrets, dns, transport = FakeSecrets(), FakeDNS(answers), FakeTransport()
    result = await ProviderProbe(secrets, dns, transport).probe(profile())
    assert result.reason == ProbeReason.UNSAFE_ADDRESS
    assert len(secrets.calls) == 1
    assert len(dns.calls) == 1 and not transport.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [(), (PUBLIC_IP,) * 33])
async def test_empty_or_excessive_dns_answers_are_rejected(answers):
    secrets, dns, transport = FakeSecrets(), FakeDNS(answers), FakeTransport()
    result = await ProviderProbe(secrets, dns, transport).probe(profile())
    assert result.reason == ProbeReason.DNS_UNAVAILABLE
    assert len(secrets.calls) == 1 and not transport.calls


@pytest.mark.asyncio
async def test_dns_pin_can_select_public_ipv6():
    endpoint = validate_endpoint(SecretStr(BASE), (HOST,))
    dns = FakeDNS((V6, PUBLIC_IP))
    pinned = await pin_endpoint(endpoint, dns)
    assert pinned.ip == V6
    assert dns.calls == [HOST]


@pytest.mark.asyncio
async def test_system_dns_adapter_uses_absolute_name_and_no_unpinned_dial(monkeypatch):
    loop = asyncio.get_running_loop()
    called = []

    async def getaddrinfo(host, port, **options):
        called.append((host, port, options))
        return [(2, 1, 6, "", (PUBLIC_IP, 443))]

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    assert await SystemDNSResolver().resolve(HOST) == (PUBLIC_IP,)
    assert len(called) == 1
    assert called[0][:2] == (HOST + ".", 443)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "a\nb", "a b", "abc\r\nHost:evil.example", "a" * 4097])
async def test_invalid_credential_is_never_sent(key):
    secrets, transport = FakeSecrets(key=key), FakeTransport()
    result = await ProviderProbe(secrets, FakeDNS(), transport).probe(profile())
    assert result.reason == ProbeReason.INVALID_CREDENTIAL
    assert not transport.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected",
    [
        (301, ProbeReason.REDIRECT_DENIED),
        (307, ProbeReason.REDIRECT_DENIED),
        (401, ProbeReason.AUTH_REJECTED),
        (403, ProbeReason.AUTH_REJECTED),
        (429, ProbeReason.RATE_LIMITED),
        (400, ProbeReason.HTTP_REJECTED),
        (500, ProbeReason.HTTP_REJECTED),
    ],
)
async def test_http_errors_are_never_retried_or_disclosed(status, expected):
    transport = FakeTransport(ProbeHTTPResponse(status, KEY.encode()))
    result = await ProviderProbe(FakeSecrets(), FakeDNS(), transport).probe(profile())
    assert result.reason == expected
    assert result.http_status == status and result.native_tool_calls is None
    assert len(transport.calls) == 1
    assert KEY not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,finish",
    [
        ({"role": "assistant", "content": '{"marker":"aeo-probe-v1"}'}, "stop"),
        (
            {"role": "assistant", "function_call": {"name": PROBE_FUNCTION, "arguments": "{}"}},
            "function_call",
        ),
    ],
)
async def test_text_and_legacy_function_call_are_not_native_support(message, finish):
    transport = FakeTransport(ProbeHTTPResponse(200, document(message, finish_reason=finish)))
    result = await ProviderProbe(FakeSecrets(), FakeDNS(), transport).probe(profile())
    assert not result.passed and result.native_tool_calls is False
    assert result.reason == ProbeReason.TOOL_CALL_UNSUPPORTED


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not json",
        b'{"choices":[],"choices":[]}',
        b'{"choices":[],"x":NaN}',
        b'{"choices":[],"x":1e999}',
        b"[" * 1200 + b"]" * 1200,
        document(index=True),
        document(index=1),
        document(finish_reason="stop"),
        document(native_message(role="tool")),
        document(native_message(content="unexpected")),
        document(native_message(refusal="refused")),
        document(native_message(function_call={"name": PROBE_FUNCTION})),
        document(native_message(tool_calls="shell command")),
        document(native_message(tool_calls=[native_message()["tool_calls"][0]] * 2)),
        document(
            native_message(
                tool_calls=[
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": "other", "arguments": "{}"},
                    }
                ]
            )
        ),
        document(
            native_message(
                tool_calls=[
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": PROBE_FUNCTION, "arguments": '{"marker":"bad"}'},
                    }
                ]
            )
        ),
        document(
            native_message(
                tool_calls=[
                    {
                        "id": "call",
                        "type": "function",
                        "function": {
                            "name": PROBE_FUNCTION,
                            "arguments": '{"marker":"aeo-probe-v1","marker":"aeo-probe-v1"}',
                        },
                    }
                ]
            )
        ),
        document(
            native_message(
                tool_calls=[
                    {
                        "id": "call",
                        "type": "function",
                        "function": {
                            "name": PROBE_FUNCTION,
                            "arguments": '{"marker":"aeo-probe-v1","extra":true}',
                        },
                    }
                ]
            )
        ),
        document(
            native_message(
                tool_calls=[
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": PROBE_FUNCTION, "arguments": {"marker": PROBE_MARKER}},
                    }
                ]
            )
        ),
        document(
            native_message(
                tool_calls=[
                    {
                        "id": "",
                        "type": "function",
                        "function": {
                            "name": PROBE_FUNCTION,
                            "arguments": '{"marker":"aeo-probe-v1"}',
                        },
                    }
                ]
            )
        ),
    ],
)
def test_malformed_or_injected_native_responses_are_not_accepted(payload):
    with pytest.raises(ProviderFailure) as error:
        validate_native_response(payload, cap=65536)
    assert error.value.reason == ProbeReason.INVALID_RESPONSE
    assert KEY not in str(error.value)


@pytest.mark.asyncio
async def test_oversized_provider_response_is_denied_even_with_injected_transport():
    transport = FakeTransport(ProbeHTTPResponse(200, b"x" * 1025))
    result = await ProviderProbe(FakeSecrets(), FakeDNS(), transport).probe(
        profile(max_response_bytes=1024)
    )
    assert result.reason == ProbeReason.RESPONSE_TOO_LARGE


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["secret", "dns", "transport"])
async def test_external_error_strings_cannot_escape_probe(phase):
    class BrokenSecret(FakeSecrets):
        async def resolve(self, tenant_id, reference):
            raise RuntimeError(KEY)

    class BrokenDNS(FakeDNS):
        async def resolve(self, hostname):
            raise RuntimeError(KEY)

    class BrokenTransport(FakeTransport):
        async def post(self, target, **options):
            raise RuntimeError(KEY)

    result = await ProviderProbe(
        BrokenSecret() if phase == "secret" else FakeSecrets(),
        BrokenDNS() if phase == "dns" else FakeDNS(),
        BrokenTransport() if phase == "transport" else FakeTransport(),
    ).probe(profile())
    assert (
        result.reason
        == {
            "secret": ProbeReason.SECRET_UNAVAILABLE,
            "dns": ProbeReason.DNS_UNAVAILABLE,
            "transport": ProbeReason.TRANSPORT_FAILURE,
        }[phase]
    )
    assert KEY not in repr(result) and KEY not in result.model_dump_json()


@pytest.mark.asyncio
async def test_total_probe_deadline_cancels_slow_adapter():
    class SlowDNS(FakeDNS):
        async def resolve(self, hostname):
            await asyncio.sleep(5)
            return (PUBLIC_IP,)

    loop = asyncio.get_running_loop()
    start = loop.time()
    transport = FakeTransport()
    result = await ProviderProbe(FakeSecrets(), SlowDNS(), transport).probe(
        profile(timeout_seconds=1)
    )
    assert result.reason == ProbeReason.TIMEOUT
    assert not transport.calls
    assert loop.time() - start < 3


@pytest.mark.asyncio
async def test_cancellation_is_not_swallowed():
    class SlowTransport(FakeTransport):
        async def post(self, target, **options):
            await asyncio.sleep(10)

    task = asyncio.create_task(
        ProviderProbe(FakeSecrets(), FakeDNS(), SlowTransport()).probe(profile())
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_probe_request_cannot_include_raw_provider_references():
    config = profile()
    body = build_probe_body(config)
    assert config.base_url_secret_ref.encode() not in body
    assert config.api_key_secret_ref.encode() not in body
