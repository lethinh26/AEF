"""Minimal signed world event contracts; evidence is reported, not verified truth."""

from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aeo_contracts.governance import (
    Digest,
    FrozenContract,
    Principal,
    PrincipalType,
    contract_digest,
)

Positive = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
Revision = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Environment = Literal["development", "test", "sandbox", "staging", "production"]


class StreamKind(StrEnum):
    GITHUB_WORKFLOW_RUN = "github_workflow_run"
    DEPENDENCY_ASSERTION = "dependency_assertion"


class SourceBinding(FrozenContract):
    """Server-installed identity and scope, never derived from a request body."""

    collector: Principal
    source_id: UUID
    asset_id: UUID
    kind: StreamKind
    provider: Literal["github", "dependency_static", "dependency_runtime"]
    external_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,199}$")]
    canonical_url: Annotated[str, Field(min_length=1, max_length=300)]
    repository_id: Positive | None = None
    allowed_targets: tuple[UUID, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def scope_consistent(self):
        if self.collector.type is not PrincipalType.SERVICE_WORKER:
            raise ValueError("installed service identity required")
        if self.kind is StreamKind.GITHUB_WORKFLOW_RUN:
            if (
                self.provider != "github"
                or self.repository_id is None
                or self.allowed_targets
                or len(self.external_id.split("/")) != 2
                or any(not part or part in {".", ".."} for part in self.external_id.split("/"))
                or self.canonical_url != f"https://github.com/{self.external_id}"
            ):
                raise ValueError("exact GitHub repository identity required")
        elif (
            self.provider not in {"dependency_static", "dependency_runtime"}
            or self.repository_id is not None
            or not self.allowed_targets
            or len(set(self.allowed_targets)) != len(self.allowed_targets)
            or self.asset_id in self.allowed_targets
            or self.canonical_url != f"internal://{self.provider}/{self.external_id}"
        ):
            raise ValueError("explicit dependency collector and target scope required")
        return self


class WorkflowStatus(StrEnum):
    QUEUED = "queued"
    REQUESTED = "requested"
    WAITING = "waiting"
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class WorkflowConclusion(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    NEUTRAL = "neutral"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    TIMED_OUT = "timed_out"
    ACTION_REQUIRED = "action_required"
    STALE = "stale"
    STARTUP_FAILURE = "startup_failure"


class WorkflowRunEvent(FrozenContract):
    kind: Literal["github_workflow_run"] = "github_workflow_run"
    repository_id: Positive
    run_id: Positive
    attempt: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
    created_at: AwareDatetime
    event_time: AwareDatetime
    status: WorkflowStatus
    conclusion: WorkflowConclusion | None

    @model_validator(mode="after")
    def coherent(self):
        if self.created_at > self.event_time or (
            (self.status is WorkflowStatus.COMPLETED) != (self.conclusion is not None)
        ):
            raise ValueError("invalid workflow event")
        return self

    @property
    def entity_key(self) -> str:
        return f"run:{self.run_id}"

    @property
    def entity_version(self) -> int:
        return self.attempt


class DependencyScope(FrozenContract):
    target_asset_id: UUID
    environment: Environment
    revision: Revision

    @property
    def entity_key(self) -> str:
        return f"dependency:{contract_digest(self).removeprefix('sha256:')}"


class DependencyAssertion(FrozenContract):
    kind: Literal["dependency_assertion"] = "dependency_assertion"
    scope: DependencyScope
    event_time: AwareDatetime
    present: bool = Field(strict=True)

    @property
    def entity_key(self) -> str:
        return self.scope.entity_key

    @property
    def entity_version(self) -> int:
        return 1


class EventEvidence(FrozenContract):
    source_id: UUID
    binding_digest: Digest
    event_id: UUID
    payload_digest: Digest
    first_delivery_id: UUID
    signed_body_digest: Digest
    first_received_at: AwareDatetime
    event: Annotated[WorkflowRunEvent | DependencyAssertion, Field(discriminator="kind")]

    @model_validator(mode="after")
    def evidence_valid(self):
        if self.payload_digest != contract_digest(self.event):
            raise ValueError("event digest mismatch")
        return self


class StreamCursor(FrozenContract):
    source_id: UUID
    event_count: Positive
    delivery_count: Positive
    max_event_time: AwareDatetime
    last_received_at: AwareDatetime
    last_delivery_id: UUID

    @model_validator(mode="after")
    def counts_valid(self):
        if self.delivery_count < self.event_count:
            raise ValueError("invalid cursor counts")
        return self


class ReceiptDisposition(StrEnum):
    NEW_EVENT = "NEW_EVENT"
    DUPLICATE_EVENT = "DUPLICATE_EVENT"
    DUPLICATE_DELIVERY = "DUPLICATE_DELIVERY"


class IngestReceipt(FrozenContract):
    disposition: ReceiptDisposition
    source_id: UUID
    delivery_id: UUID
    event_id: UUID
    event_digest: Digest
    body_digest: Digest
    received_at: AwareDatetime
    cursor: StreamCursor


class WorldStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    REPORTED = "REPORTED"
    DISPUTED = "DISPUTED"


class WorldHead(FrozenContract):
    status: WorldStatus
    evidence: tuple[EventEvidence, ...] = Field(default=(), max_length=128)
    unavailable_sources: tuple[UUID, ...] = Field(default=(), max_length=32)
    coverage: Literal["not_established"] = "not_established"
