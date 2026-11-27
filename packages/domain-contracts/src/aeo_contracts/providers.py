"""Provider configuration and redacted probe results, with no credentials."""

import re
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from aeo_contracts.governance import Version

SecretReference = Annotated[
    str, StringConstraints(pattern=r"^secret://[A-Za-z0-9][A-Za-z0-9_/-]{0,239}$")
]
ProviderName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
ModelName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,199}$")]
_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def valid_provider_hostname(host: str) -> bool:
    """Exact canonical ASCII DNS name; never a literal, wildcard or local alias."""
    if not isinstance(host, str) or len(host) > 253 or "." not in host:
        return False
    labels = host.split(".")
    return (
        all(_LABEL.fullmatch(label) for label in labels)
        and any("a" <= char <= "z" for char in labels[-1])
        and not host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".onion", ".lan"))
    )


class ProviderProfile(BaseModel):
    """Admin-managed references only; never deserialize from agent arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    tenant_id: UUID
    id: ProviderName
    version: Version
    transport: Literal["openai_chat_completions"] = "openai_chat_completions"
    base_url_secret_ref: SecretReference = Field(repr=False)
    api_key_secret_ref: SecretReference = Field(repr=False)
    model: ModelName
    outbound_hosts_allowlist: tuple[str, ...] = Field(min_length=1, max_length=32, repr=False)
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=120)] = 15
    max_response_bytes: Annotated[int, Field(strict=True, ge=1024, le=262144)] = 65536
    # A capability probe may incur cost even if its response is lost.
    request_retries: Annotated[int, Field(strict=True, ge=0, le=0)] = 0

    @field_validator("base_url_secret_ref", "api_key_secret_ref")
    @classmethod
    def reference_segments(cls, value: str) -> str:
        if any(not part for part in value.removeprefix("secret://").split("/")):
            raise ValueError("Invalid secret reference segments")
        return value

    @field_validator("outbound_hosts_allowlist")
    @classmethod
    def validate_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not valid_provider_hostname(host) for host in value) or len(set(value)) != len(
            value
        ):
            raise ValueError("Expected unique exact canonical public DNS hostnames")
        return value

    @model_validator(mode="after")
    def distinct_secret_references(self):
        if self.base_url_secret_ref == self.api_key_secret_ref:
            raise ValueError("Provider URL and credential references must be distinct")
        return self


class ProviderConfigurationError(ValueError):
    """Safe validation error without input values or nested validation errors."""


def parse_provider_profile(value: object) -> ProviderProfile:
    """Boundary helper; never return raw Pydantic validation errors to clients."""
    try:
        if isinstance(value, ProviderProfile):
            value = value.model_dump(mode="python")
        return ProviderProfile.model_validate(value)
    except ValidationError:
        pass
    raise ProviderConfigurationError("Invalid provider profile")


class ProbeReason(StrEnum):
    VERIFIED = "verified"
    INVALID_PROFILE = "invalid_profile"
    SECRET_UNAVAILABLE = "secret_unavailable"
    INVALID_CREDENTIAL = "invalid_credential"
    ENDPOINT_DENIED = "endpoint_denied"
    DNS_UNAVAILABLE = "dns_unavailable"
    UNSAFE_ADDRESS = "unsafe_address"
    TIMEOUT = "timeout"
    TRANSPORT_FAILURE = "transport_failure"
    TLS_FAILURE = "tls_failure"
    REDIRECT_DENIED = "redirect_denied"
    AUTH_REJECTED = "auth_rejected"
    RATE_LIMITED = "rate_limited"
    HTTP_REJECTED = "http_rejected"
    RESPONSE_TOO_LARGE = "response_too_large"
    INVALID_RESPONSE = "invalid_response"
    TOOL_CALL_UNSUPPORTED = "tool_call_unsupported"


class ProviderProbeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    tenant_id: UUID
    profile_id: ProviderName
    profile_version: Version
    tested_at: AwareDatetime
    reason: ProbeReason
    http_status: Annotated[int, Field(strict=True, ge=200, le=599)] | None = None
    native_tool_calls: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def coherent_result(self):
        if self.reason == ProbeReason.VERIFIED:
            if self.native_tool_calls is not True or self.http_status != 200:
                raise ValueError("Successful probe requires verified native function response")
        elif self.native_tool_calls is True:
            raise ValueError("Unsuccessful probe cannot attest tool calling")
        return self

    @property
    def passed(self) -> bool:
        return self.reason == ProbeReason.VERIFIED
