"""Private, typed safe-boundary records for bounded native execution.

These are recovery evidence, not a resume token or an action permit. The
original task text and raw provider response remain transient. Only screened
native calls/results belong in the protected artifact payload.
"""

from enum import StrEnum
from typing import Annotated, Any, Protocol

from aeo_contracts.governance import Digest, digest_tool_arguments
from aeo_contracts.runtime import (
    MAX_TOOL_ARGUMENT_BYTES,
    MAX_TURNS,
    RuntimeBinding,
    RuntimeTask,
    RuntimeToolOutput,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from aeo_platform.runtime_authority import RuntimeAccess
from aeo_platform.runtime_protocol import (
    SYSTEM,
    NativeCall,
    NativeCompletion,
    encode_document,
    scan_egress,
    sha256_bytes,
)

MAX_TRANSCRIPT_BYTES = 512 * 1024


class BoundaryPhase(StrEnum):
    PROVIDER_READY = "provider_ready"
    TOOL_READY = "tool_ready"
    CANDIDATE_READY = "candidate_ready"


class _PrivateRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class BoundaryCall(_PrivateRecord):
    call_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
    arguments: dict[str, Any] = Field(repr=False)

    @classmethod
    def from_native(cls, call: NativeCall):
        return cls(call_id=call.call_id, name=call.name, arguments=call.arguments)

    @model_validator(mode="after")
    def screened(self):
        scan_egress(self.model_dump(mode="json"))
        if len(encode_document(self.arguments)) > MAX_TOOL_ARGUMENT_BYTES:
            raise ValueError("boundary_arguments_limit")
        return self

    @property
    def proposal_digest(self):
        return digest_tool_arguments({"name": self.name, "arguments": self.arguments})

    @property
    def completion_digest(self):
        return digest_tool_arguments({"kind": "tool", "call": self.model_dump(mode="json")})


class BoundaryExchange(_PrivateRecord):
    call: BoundaryCall = Field(repr=False)
    result: RuntimeToolOutput = Field(repr=False)


class RuntimeBoundary(_PrivateRecord):
    phase: BoundaryPhase
    requests: Annotated[int, Field(strict=True, ge=0, le=MAX_TURNS)]
    steps: Annotated[int, Field(strict=True, ge=0, le=128)]
    task_digest: Digest
    schema_digest: Digest
    system_digest: Digest
    history: tuple[BoundaryExchange, ...] = Field(max_length=MAX_TURNS, repr=False)
    pending: BoundaryCall | None = Field(default=None, repr=False)
    candidate_completion_digest: Digest | None = None

    @model_validator(mode="after")
    def exact_cursor(self):
        extra = int(self.phase is not BoundaryPhase.PROVIDER_READY)
        if (
            self.requests != len(self.history) + extra
            or self.steps != 2 * len(self.history) + extra
            or (self.pending is not None) != (self.phase is BoundaryPhase.TOOL_READY)
            or (self.candidate_completion_digest is not None)
            != (self.phase is BoundaryPhase.CANDIDATE_READY)
            or self.system_digest != sha256_bytes(SYSTEM.encode("utf-8"))
        ):
            raise ValueError("boundary_cursor_mismatch")
        calls = [item.call for item in self.history]
        if self.pending is not None:
            calls.append(self.pending)
        if len({call.call_id for call in calls}) != len(calls) or len(
            {call.proposal_digest for call in calls}
        ) != len(calls):
            raise ValueError("boundary_duplicate_call")
        payload = self.model_dump(mode="json")
        scan_egress(payload)
        if len(encode_document(payload)) > MAX_TRANSCRIPT_BYTES:
            raise ValueError("boundary_transcript_limit")
        return self

    @property
    def provider_completions(self):
        values = [item.call.completion_digest for item in self.history]
        if self.pending is not None:
            values.append(self.pending.completion_digest)
        if self.candidate_completion_digest is not None:
            values.append(self.candidate_completion_digest)
        return tuple(values)


def task_digest(task: RuntimeTask):
    return sha256_bytes(
        encode_document({"data_class": task.data_class.value, "context": task.context})
    )


def completion_digest(answer: NativeCompletion):
    if answer.call is not None:
        return digest_tool_arguments(
            {
                "kind": "tool",
                "call": {
                    "call_id": answer.call.call_id,
                    "name": answer.call.name,
                    "arguments": answer.call.arguments,
                },
            }
        )
    if answer.candidate is not None:
        return digest_tool_arguments(
            {"kind": "candidate", "content_digest": sha256_bytes(answer.candidate.encode("utf-8"))}
        )
    raise ValueError("boundary_completion_missing")


class RuntimeBoundarySink(Protocol):
    async def reload_live(self, binding: RuntimeBinding) -> RuntimeBoundary: ...

    async def record(
        self, binding: RuntimeBinding, access: RuntimeAccess, boundary: RuntimeBoundary
    ): ...
