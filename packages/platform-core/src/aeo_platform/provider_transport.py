"""HTTPS-only provider probe boundary. No proxy, redirects, or hostname redial."""

import asyncio
import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from aeo_contracts.providers import ProbeReason, valid_provider_hostname
from pydantic import SecretStr

MAX_DNS_ANSWERS = 32
MAX_HEADER_BYTES = 32768
MAX_HEADER_LINE = 8192
MAX_CHUNKS = 4096
MAX_RESPONSE_BYTES = 262144
_MAX_PATH = 512
_PATH = re.compile(r"^/(?:[A-Za-z0-9_~.-]+/)*[A-Za-z0-9_~.-]+$")
_TOKEN = re.compile(r"^[A-Za-z0-9._~+/-]+={0,2}$")
_HEADER_NAME = re.compile(rb"^[!#$%&'*+.^_\x60|~0-9A-Za-z-]+$")
_STATUS = re.compile(rb"^HTTP/1\.[01] ([2-5][0-9]{2})(?: [\x20-\x7e]*)?\r\n$")
# Exclude special-use and transition networks across Python versions.
_V4_DENY = tuple(
    ipaddress.ip_network(value)
    for value in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "168.63.129.16/32",
    )
)
_V6_PUBLIC = ipaddress.ip_network("2000::/3")
_V6_DENY = tuple(
    ipaddress.ip_network(value)
    for value in (
        "2001::/23",
        "2001:db8::/32",
        "2002::/16",
        "3fff::/20",
    )
)


class ProviderFailure(Exception):
    """Only a closed enum escapes provider I/O; never interpolate external input."""

    def __init__(self, reason: ProbeReason):
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True, repr=False)
class ProviderEndpoint:
    hostname: str
    path: str


@dataclass(frozen=True, slots=True, repr=False)
class PinnedEndpoint:
    endpoint: ProviderEndpoint
    ip: str


@dataclass(frozen=True, slots=True, repr=False)
class ProbeHTTPResponse:
    status: int
    body: bytes = field(repr=False)


class DNSResolver(Protocol):
    async def resolve(self, hostname: str) -> tuple[str, ...]: ...


class ProbeTransport(Protocol):
    async def post(
        self,
        target: PinnedEndpoint,
        *,
        credential: SecretStr,
        body: bytes,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> ProbeHTTPResponse: ...


def _valid_path(path: str) -> bool:
    return (
        len(path) <= _MAX_PATH
        and _PATH.fullmatch(path) is not None
        and all(part not in (".", "..") for part in path.split("/")[1:])
    )


def validate_endpoint(base_url: SecretStr, allowed_hosts: tuple[str, ...]) -> ProviderEndpoint:
    """URL is resolved from a trusted admin secret ref, never a tool proposal."""
    value = base_url.get_secret_value()
    if (
        not value
        or len(value) > 1024
        or not value.isascii()
        or any(ord(char) < 33 or ord(char) > 126 for char in value)
        or any(char in value for char in ("\\", "%", "?", "#", "@"))
        or not value.startswith("https://")
    ):
        raise ProviderFailure(ProbeReason.ENDPOINT_DENIED)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
        # Exact raw netloc prevents aliases/case/trailing-dot/literal/port tricks.
        valid = (
            parts.scheme == "https"
            and host is not None
            and valid_provider_hostname(host)
            and host in allowed_hosts
            and parts.netloc in (host, f"{host}:443")
            and port in (None, 443)
            and not parts.username
            and not parts.password
        )
    except ValueError:
        valid = False
    if not valid:
        raise ProviderFailure(ProbeReason.ENDPOINT_DENIED)
    base_path = parts.path
    if base_path not in ("", "/"):
        base_path = base_path.removesuffix("/")
        if not _valid_path(base_path):
            raise ProviderFailure(ProbeReason.ENDPOINT_DENIED)
    else:
        base_path = ""
    path = base_path + "/chat/completions"
    if not _valid_path(path):
        raise ProviderFailure(ProbeReason.ENDPOINT_DENIED)
    return ProviderEndpoint(host, path)


def public_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Reject nonpublic, scoped, mapped, transition, and known metadata IPs."""
    if not isinstance(value, str) or "%" in value:
        raise ProviderFailure(ProbeReason.UNSAFE_ADDRESS)
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ProviderFailure(ProbeReason.UNSAFE_ADDRESS) from None
    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        raise ProviderFailure(ProbeReason.UNSAFE_ADDRESS)
    if isinstance(address, ipaddress.IPv4Address):
        if any(address in network for network in _V4_DENY):
            raise ProviderFailure(ProbeReason.UNSAFE_ADDRESS)
    elif (
        address.ipv4_mapped is not None
        or address not in _V6_PUBLIC
        or any(address in network for network in _V6_DENY)
    ):
        raise ProviderFailure(ProbeReason.UNSAFE_ADDRESS)
    return address


async def pin_endpoint(endpoint: ProviderEndpoint, resolver: DNSResolver) -> PinnedEndpoint:
    try:
        answers = await resolver.resolve(endpoint.hostname)
    except TimeoutError:
        raise
    except Exception:
        raise ProviderFailure(ProbeReason.DNS_UNAVAILABLE) from None
    if not isinstance(answers, tuple) or not answers or len(answers) > MAX_DNS_ANSWERS:
        raise ProviderFailure(ProbeReason.DNS_UNAVAILABLE)
    # Validate every answer; no fresh DNS lookup or fallback during connection.
    validated = tuple(public_ip(answer) for answer in answers)
    return PinnedEndpoint(endpoint, str(validated[0]))


class SystemDNSResolver:
    async def resolve(self, hostname: str) -> tuple[str, ...]:
        if not valid_provider_hostname(hostname):
            raise ProviderFailure(ProbeReason.ENDPOINT_DENIED)
        loop = asyncio.get_running_loop()
        results = await loop.getaddrinfo(
            hostname + ".",
            443,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
        if len(results) > MAX_DNS_ANSWERS:
            raise ProviderFailure(ProbeReason.DNS_UNAVAILABLE)
        return tuple(dict.fromkeys(row[4][0] for row in results))


def valid_credential(credential: SecretStr) -> bool:
    value = credential.get_secret_value()
    return 1 <= len(value) <= 4096 and _TOKEN.fullmatch(value) is not None


def _tls_context() -> ssl.SSLContext:
    # Explicit context: do not enable SSLKEYLOGFILE from ambient environment.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.set_alpn_protocols(["http/1.1"])
    return context


async def _line(reader: asyncio.StreamReader) -> bytes:
    try:
        line = await reader.readuntil(b"\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE) from None
    if len(line) > MAX_HEADER_LINE or b"\r" in line[:-2] or b"\n" in line[:-2]:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    return line


async def _headers(reader: asyncio.StreamReader) -> dict[bytes, bytes]:
    result: dict[bytes, bytes] = {}
    size = 0
    for _ in range(128):
        line = await _line(reader)
        size += len(line)
        if size > MAX_HEADER_BYTES:
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        if line == b"\r\n":
            return result
        name, sep, value = line[:-2].partition(b":")
        if not sep or _HEADER_NAME.fullmatch(name) is None:
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        if any(byte < 32 and byte != 9 or byte == 127 for byte in value):
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        name = name.lower()
        # Only framing/media headers retained; never expose server diagnostics.
        if name in (b"content-length", b"transfer-encoding", b"content-encoding", b"content-type"):
            if name in result:
                raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
            result[name] = value.strip()
    raise ProviderFailure(ProbeReason.INVALID_RESPONSE)


async def _exact(reader: asyncio.StreamReader, length: int) -> bytes:
    try:
        return await reader.readexactly(length)
    except asyncio.IncompleteReadError:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE) from None


async def _read_response(reader: asyncio.StreamReader, cap: int) -> ProbeHTTPResponse:
    status_line = await _line(reader)
    match = _STATUS.fullmatch(status_line)
    if match is None:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    status = int(match.group(1))
    headers = await _headers(reader)
    # Non-200 body may echo credentials; discard without parsing.
    if status != 200:
        return ProbeHTTPResponse(status, b"")
    if headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower() != b"application/json":
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    if headers.get(b"content-encoding", b"identity").lower() != b"identity":
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    length = headers.get(b"content-length")
    transfer = headers.get(b"transfer-encoding")
    if length is not None and transfer is not None:
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    if length is not None:
        if re.fullmatch(rb"[0-9]{1,10}", length) is None:
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        count = int(length)
        if count > cap:
            raise ProviderFailure(ProbeReason.RESPONSE_TOO_LARGE)
        return ProbeHTTPResponse(status, await _exact(reader, count))
    data = bytearray()
    if transfer is not None:
        if transfer.lower() != b"chunked":
            raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        for _ in range(MAX_CHUNKS):
            line = await _line(reader)
            if re.fullmatch(rb"[0-9a-fA-F]{1,8}\r\n", line) is None:
                raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
            count = int(line[:-2], 16)
            if count == 0:
                if await _line(reader) != b"\r\n":
                    raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
                return ProbeHTTPResponse(status, bytes(data))
            if count > cap - len(data):
                raise ProviderFailure(ProbeReason.RESPONSE_TOO_LARGE)
            data.extend(await _exact(reader, count))
            if await _exact(reader, 2) != b"\r\n":
                raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
        raise ProviderFailure(ProbeReason.INVALID_RESPONSE)
    while True:
        chunk = await reader.read(min(8192, cap - len(data) + 1))
        if not chunk:
            return ProbeHTTPResponse(status, bytes(data))
        data.extend(chunk)
        if len(data) > cap:
            raise ProviderFailure(ProbeReason.RESPONSE_TOO_LARGE)


class PinnedHTTPSTransport:
    """Direct numeric-IP HTTP/1.1 over hostname-verified TLS.

    No proxy, redirects, pooling, retry, compression, or alternate host.
    The trusted caller must use validate_endpoint and pin_endpoint first.
    """

    def __init__(self, *, max_request_bytes: int = 4096) -> None:
        if type(max_request_bytes) is not int or not 1 <= max_request_bytes <= 131072:
            raise ProviderFailure(ProbeReason.TRANSPORT_FAILURE)
        self._max_request_bytes = max_request_bytes

    async def post(
        self,
        target: PinnedEndpoint,
        *,
        credential: SecretStr,
        body: bytes,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> ProbeHTTPResponse:
        endpoint = target.endpoint
        if (
            not valid_provider_hostname(endpoint.hostname)
            or not _valid_path(endpoint.path)
            or not endpoint.path.endswith("/chat/completions")
        ):
            raise ProviderFailure(ProbeReason.ENDPOINT_DENIED)
        address = public_ip(target.ip)
        if not valid_credential(credential):
            raise ProviderFailure(ProbeReason.INVALID_CREDENTIAL)
        if (
            type(body) is not bytes
            or not body
            or len(body) > self._max_request_bytes
            or not 0 < timeout_seconds <= 120
            or type(max_response_bytes) is not int
            or not 1 <= max_response_bytes <= MAX_RESPONSE_BYTES
        ):
            raise ProviderFailure(ProbeReason.TRANSPORT_FAILURE)
        writer = None
        try:
            async with asyncio.timeout(timeout_seconds):
                context = _tls_context()
                # AI_NUMERICHOST forbids DNS in the connect path. The original
                # hostname is used for SNI and certificate checks.
                reader, writer = await asyncio.open_connection(
                    host=str(address),
                    port=443,
                    family=socket.AF_INET if address.version == 4 else socket.AF_INET6,
                    flags=socket.AI_NUMERICHOST,
                    ssl=context,
                    server_hostname=endpoint.hostname,
                    limit=MAX_HEADER_LINE,
                    ssl_handshake_timeout=timeout_seconds,
                )
                peer = writer.get_extra_info("peername")
                if (
                    not peer
                    or public_ip(peer[0]) != address
                    or peer[1] != 443
                    or writer.get_extra_info("ssl_object") is None
                ):
                    raise ProviderFailure(ProbeReason.UNSAFE_ADDRESS)
                request = (
                    f"POST {endpoint.path} HTTP/1.1\r\n"
                    f"Host: {endpoint.hostname}\r\n"
                    f"Authorization: Bearer {credential.get_secret_value()}\r\n"
                    "Content-Type: application/json\r\n"
                    "Accept: application/json\r\n"
                    "Accept-Encoding: identity\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + body
                writer.write(request)
                await writer.drain()
                return await _read_response(reader, max_response_bytes)
        except ProviderFailure:
            raise
        except TimeoutError:
            raise ProviderFailure(ProbeReason.TIMEOUT) from None
        except ssl.SSLError:
            raise ProviderFailure(ProbeReason.TLS_FAILURE) from None
        except (OSError, ValueError, RuntimeError):
            raise ProviderFailure(ProbeReason.TRANSPORT_FAILURE) from None
        finally:
            # No TLS shutdown wait that can outlive the probe deadline.
            if writer is not None:
                writer.transport.abort()
