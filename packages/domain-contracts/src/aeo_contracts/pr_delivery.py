"""Internal PR delivery pins. Never accept these as grants from an agent/API."""

from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import Field, model_validator

from aeo_contracts.governance import CommitSHA, Digest, FrozenContract, contract_digest
from aeo_contracts.missions import MissionTarget


class DeliveryState(StrEnum):
    PREPARED = "prepared"
    DISPATCHING = "dispatching"
    UNCERTAIN = "uncertain"
    BLOCKED = "blocked"
    OBSERVED = "observed"


class PRDeliveryPins(FrozenContract):
    operation_id: UUID
    tenant_id: UUID
    mission_id: UUID
    plan_version: Annotated[int, Field(strict=True, ge=1)]
    target: MissionTarget
    artifact_digest: Digest
    repository: Annotated[
        str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$")
    ]
    repository_id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    head_commit: CommitSHA

    @model_validator(mode="after")
    def validate_target(self):
        if (
            not self.target.branch
            or not self.target.branch.startswith("aeo/")
            or self.repository.split("/")[1] in {".", ".."}
            or self.head_commit == self.target.base_commit
        ):
            raise ValueError("invalid PR delivery target")
        return self

    @property
    def marker(self) -> str:
        return f"<!-- aeo-pr:{self.operation_id}:{contract_digest(self)} -->"


class PRObservation(FrozenContract):
    repository_id: Annotated[int, Field(strict=True, gt=0)]
    number: Annotated[int, Field(strict=True, gt=0)]
    head_commit: CommitSHA
    base_commit: CommitSHA
    head_branch: str
    base_branch: str
    marker: str


class PRDeliveryView(FrozenContract):
    pins: PRDeliveryPins
    state: DeliveryState
    remote_number: int | None = None
    evidence_digest: Digest | None = None
