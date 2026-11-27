"""Exercise real HTTP serialization/parser with fake async streams, no sockets."""

import asyncio
import socket
import ssl

import pytest
from aeo_contracts.providers import ProbeReason
from aeo_platform.provider_transport import (
    PinnedEndpoint,
    PinnedHTTPSTransport,
    ProviderEndpoint,
    ProviderFailure,
)
from pydantic import SecretStr

HOST = "provider.example"
IP = "93.184.216.34"
V6 = "2606:4700::1111"
BODY = b'{"synthetic":"probe"}'
KEY = SecretStr("synthetic-test-only")
BASE_HEADERS = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"


class FakeWriter:
    def __init__(self, peer, tls=True):
        self.peer = peer
        self.tls = tls
        self.buffer = b""
        self.drained = False
        self.aborted = False
        self.transport = self

    def get_extra_info(self, name):
        if name == "peername":
            return self.peer
        if name == "ssl_object":
            return object() if self.tls else None
        return None

    def write(self, value):
        self.buffer += value

    async def drain(self):
        self.drained = True

    def abort(self):
        self.aborted = True


def fake_connection(monkeypatch, wire, *, ip=IP, peer=None, tls=True, eof=True):
    calls = []
    writer = FakeWriter(peer if peer is not None else (ip, 443), tls=tls)

    async def connect(**options):
        calls.append(options)
        reader = asyncio.StreamReader(limit=options["limit"])
        reader.feed_data(wire)
        if eof:
            reader.feed_eof()
        return reader, writer

    monkeypatch.setattr(asyncio, "open_connection", connect)
    return calls, writer


async def post(ip=IP, *, cap=1024, timeout=1):
    return await PinnedHTTPSTransport().post(
        PinnedEndpoint(ProviderEndpoint(HOST, "/v1/chat/completions"), ip),
        credential=KEY,
        body=BODY,
        timeout_seconds=timeout,
        max_response_bytes=cap,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("ip,family", [(IP, socket.AF_INET), (V6, socket.AF_INET6)])
async def test_numeric_ip_connect_and_tls_hostname_preserved(monkeypatch, ip, family):
    calls, writer = fake_connection(
        monkeypatch, BASE_HEADERS + b"Content-Length: 2\r\n\r\n{}", ip=ip
    )
    response = await post(ip)
    assert response.status == 200 and response.body == b"{}"
    assert len(calls) == 1
    options = calls[0]
    assert options["host"] == ip and options["port"] == 443
    assert options["family"] == family
    assert options["flags"] == socket.AI_NUMERICHOST
    assert options["server_hostname"] == HOST
    context = options["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert context.keylog_filename is None
    assert writer.buffer.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert b"\r\nHost: provider.example\r\n" in writer.buffer
    assert b"\r\nAuthorization: Bearer synthetic-test-only\r\n" in writer.buffer
    assert b"\r\nAccept-Encoding: identity\r\n" in writer.buffer
    assert writer.buffer.endswith(b"\r\n\r\n" + BODY)
    assert writer.drained and writer.aborted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer,tls",
    [
        (("1.1.1.1", 443), True),
        (("127.0.0.1", 443), True),
        ((IP, 444), True),
        ((IP, 443), False),
    ],
)
async def test_peer_mismatch_or_absent_tls_blocks_before_sending_bearer(monkeypatch, peer, tls):
    calls, writer = fake_connection(monkeypatch, b"", peer=peer, tls=tls)
    with pytest.raises(ProviderFailure) as error:
        await post()
    assert error.value.reason == ProbeReason.UNSAFE_ADDRESS
    assert len(calls) == 1 and writer.buffer == b"" and writer.aborted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wire,expected",
    [
        (BASE_HEADERS + b"Content-Length: 2\r\n\r\n{}", b"{}"),
        (BASE_HEADERS + b"Transfer-Encoding: chunked\r\n\r\n1\r\n{\r\n1\r\n}\r\n0\r\n\r\n", b"{}"),
        (BASE_HEADERS + b"\r\n{}", b"{}"),
    ],
)
async def test_bounded_http_response_framing(monkeypatch, wire, expected):
    _, writer = fake_connection(monkeypatch, wire)
    result = await post()
    assert result.body == expected
    assert writer.aborted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wire,reason",
    [
        (b"HTTP/1.1 100 Continue\r\n\r\n", ProbeReason.INVALID_RESPONSE),
        (b"HTTP/2 200 OK\r\n\r\n", ProbeReason.INVALID_RESPONSE),
        (b"HTTP/1.1 200 OK\n\n", ProbeReason.INVALID_RESPONSE),
        (b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n{}", ProbeReason.INVALID_RESPONSE),
        (BASE_HEADERS + b"Content-Encoding: gzip\r\n\r\n{}", ProbeReason.INVALID_RESPONSE),
        (
            BASE_HEADERS + b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
            ProbeReason.INVALID_RESPONSE,
        ),
        (
            BASE_HEADERS + b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n{}",
            ProbeReason.INVALID_RESPONSE,
        ),
        (BASE_HEADERS + b"Content-Length: -1\r\n\r\n{}", ProbeReason.INVALID_RESPONSE),
        (BASE_HEADERS + b"Content-Length: 3\r\n\r\n{}", ProbeReason.INVALID_RESPONSE),
        (BASE_HEADERS + b"Content-Length: 1025\r\n\r\n", ProbeReason.RESPONSE_TOO_LARGE),
        (BASE_HEADERS + b"Transfer-Encoding: gzip, chunked\r\n\r\n", ProbeReason.INVALID_RESPONSE),
        (
            BASE_HEADERS + b"Transfer-Encoding: chunked\r\n\r\n401\r\n",
            ProbeReason.RESPONSE_TOO_LARGE,
        ),
        (
            BASE_HEADERS + b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}XX0\r\n\r\n",
            ProbeReason.INVALID_RESPONSE,
        ),
        (
            BASE_HEADERS + b"Transfer-Encoding: chunked\r\n\r\n2;extension=yes\r\n{}\r\n0\r\n\r\n",
            ProbeReason.INVALID_RESPONSE,
        ),
        (
            BASE_HEADERS + b"Transfer-Encoding: chunked\r\n\r\n0\r\nX-Trailer: a\r\n\r\n",
            ProbeReason.INVALID_RESPONSE,
        ),
        (BASE_HEADERS + b"\r\n" + b"x" * 1025, ProbeReason.RESPONSE_TOO_LARGE),
        (BASE_HEADERS + b"X-Oversized: " + b"x" * 9000 + b"\r\n\r\n", ProbeReason.INVALID_RESPONSE),
        (
            BASE_HEADERS + (b"X-Large: " + b"x" * 5000 + b"\r\n") * 7 + b"\r\n",
            ProbeReason.INVALID_RESPONSE,
        ),
        (BASE_HEADERS + b" folded header\r\n\r\n", ProbeReason.INVALID_RESPONSE),
        (BASE_HEADERS + b"X-Test: a\x00b\r\n\r\n", ProbeReason.INVALID_RESPONSE),
    ],
)
async def test_malformed_or_oversized_http_wire_is_rejected(monkeypatch, wire, reason):
    _, writer = fake_connection(monkeypatch, wire)
    with pytest.raises(ProviderFailure) as error:
        await post()
    assert error.value.reason == reason
    assert writer.aborted


@pytest.mark.asyncio
async def test_redirect_is_not_followed_and_body_not_retained(monkeypatch):
    calls, writer = fake_connection(
        monkeypatch,
        b"HTTP/1.1 302 Found\r\nLocation: https://evil.example/\r\n"
        b"Content-Length: 99999999\r\n\r\nsynthetic-test-only",
        eof=False,
    )
    response = await post()
    assert response.status == 302 and response.body == b""
    assert len(calls) == 1 and writer.aborted
    assert "synthetic-test-only" not in repr(response)


@pytest.mark.asyncio
async def test_proxy_environment_does_not_change_numeric_dial(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1234")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:4321")
    calls, writer = fake_connection(monkeypatch, BASE_HEADERS + b"Content-Length: 2\r\n\r\n{}")
    assert (await post()).status == 200
    assert calls[0]["host"] == IP
    assert writer.buffer.startswith(b"POST /v1/chat/completions ")


@pytest.mark.asyncio
async def test_tls_certificate_failure_redacted_and_not_retried(monkeypatch):
    calls = []

    async def fail(**options):
        calls.append(options)
        raise ssl.SSLCertVerificationError("synthetic-test-only")

    monkeypatch.setattr(asyncio, "open_connection", fail)
    with pytest.raises(ProviderFailure) as error:
        await post()
    assert error.value.reason == ProbeReason.TLS_FAILURE
    assert "synthetic-test-only" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_response_deadline_closes_partial_stream(monkeypatch):
    _, writer = fake_connection(
        monkeypatch, BASE_HEADERS + b"Content-Length: 2\r\n\r\n{", eof=False
    )
    with pytest.raises(ProviderFailure) as error:
        await post(timeout=0.03)
    assert error.value.reason == ProbeReason.TIMEOUT
    assert writer.aborted


@pytest.mark.asyncio
async def test_direct_transport_revalidates_pin_before_connect(monkeypatch):
    calls, _ = fake_connection(monkeypatch, b"")
    with pytest.raises(ProviderFailure) as error:
        await post("127.0.0.1")
    assert error.value.reason == ProbeReason.UNSAFE_ADDRESS
    assert not calls
