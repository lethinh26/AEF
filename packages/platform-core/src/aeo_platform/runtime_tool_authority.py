"""Per-tool durable authority store composition and accounting."""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from aeo_contracts.authority import RuntimeFacts
from aeo_contracts.budgets import BudgetSettlement, BudgetUnits, ReservationStatus
from aeo_contracts.governance import (
    ActionPermit,
    ActionRequest,
    ExecutionOutcome,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.runtime import RuntimeBinding, RuntimeReason, RuntimeToolOutput
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority_gateway import PostgresAuthorizationStore
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budgets import get_budget_reservation
from aeo_platform.governance import GatewayAuthorizer
from aeo_platform.runtime_authority import ResourceLeaseFence, RuntimeDenied


class ToolExecutionResult(BaseModel):
    """Trusted execution adapter measurement, never model-generated."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    output: RuntimeToolOutput = Field(repr=False)
    actual: BudgetUnits
    cost_measured: bool = Field(strict=True)


class ToolFactsAdapter(Protocol):
    async def resolve_facts(
        self,
        session: AsyncSession,
        *,
        request: ActionRequest,
        phase: str,
        arguments: BaseModel,
    ) -> RuntimeFacts | None: ...


@dataclass(frozen=True, slots=True, repr=False)
class _BoundFacts:
    request: ActionRequest
    arguments: BaseModel
    adapter: ToolFactsAdapter

    async def resolve(self, session: AsyncSession, *, request: ActionRequest, phase: str):
        if (
            request != self.request
            or digest_tool_arguments(self.arguments.model_dump(mode="json"))
            != request.target.args_digest
        ):
            return None
        return await self.adapter.resolve_facts(
            session, request=request, phase=phase, arguments=self.arguments
        )


class ToolAuthorization(Protocol):
    authorizer: GatewayAuthorizer

    async def current(self, permit: ActionPermit) -> bool: ...

    async def execution_timeout(self, permit: ActionPermit) -> float: ...

    async def complete(
        self,
        permit: ActionPermit,
        result: ToolExecutionResult,
        *,
        elapsed: float,
        result_digest: str,
    ) -> bool: ...

    async def uncertain(self, permit: ActionPermit) -> None: ...


class ToolAuthorizationFactory(Protocol):
    def open(
        self,
        binding: RuntimeBinding,
        operation_id: UUID,
        request: ActionRequest,
        arguments: BaseModel,
        adapter: ToolFactsAdapter,
    ) -> ToolAuthorization: ...


@dataclass(frozen=True, slots=True, repr=False)
class PostgresToolAuthorization:
    sessions: async_sessionmaker[AsyncSession]
    store: PostgresAuthorizationStore
    authorizer: GatewayAuthorizer

    async def current(self, permit: ActionPermit) -> bool:
        return await self.store.execution_current(permit)

    async def _hold(self, permit: ActionPermit):
        async with self.sessions() as session:
            row = await session.get(AuthorityPermit, permit.permit_id)
            if (
                row is None
                or row.tenant_id != permit.binding.tenant_id
                or row.digest != contract_digest(permit)
            ):
                raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
            hold = await get_budget_reservation(
                session,
                tenant_id=row.tenant_id,
                reservation_id=row.budget_reservation_id,
            )
            if hold is None:
                raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
            return hold

    async def execution_timeout(self, permit: ActionPermit) -> float:
        hold = await self._hold(permit)
        if hold.status != ReservationStatus.STARTED or hold.started_at is None:
            raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
        remaining = (
            hold.started_at + timedelta(seconds=hold.amount.seconds) - datetime.now(UTC)
        ).total_seconds()
        if remaining <= 0:
            raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
        return remaining

    async def complete(
        self,
        permit: ActionPermit,
        result: ToolExecutionResult,
        *,
        elapsed: float,
        result_digest: str,
    ) -> bool:
        try:
            hold = await self._hold(permit)
            if hold.status != ReservationStatus.STARTED:
                raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
            actual = result.actual
            settlement = BudgetSettlement(
                actual=BudgetUnits(
                    cost_microusd=actual.cost_microusd
                    if result.cost_measured
                    else max(
                        actual.cost_microusd,
                        hold.amount.cost_microusd,
                    ),
                    requests=max(1, actual.requests),
                    steps=max(1, actual.steps),
                    seconds=max(actual.seconds, math.ceil(elapsed), 1),
                ),
                cost_measured=result.cost_measured,
                evidence_digest=result_digest,
            )
            if not await self.store.record_outcome(
                permit,
                outcome=ExecutionOutcome.SUCCEEDED,
                settlement=settlement,
                result_digest=result_digest,
            ):
                raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
            settled = await self._hold(permit)
            if settled.status not in (ReservationStatus.SETTLED, ReservationStatus.OVERRUN):
                raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
            return settled.status == ReservationStatus.OVERRUN
        except RuntimeDenied:
            raise
        except Exception:
            raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED) from None

    async def uncertain(self, permit: ActionPermit):
        try:
            if not await self.store.record_outcome(
                permit, outcome=ExecutionOutcome.RECONCILIATION_REQUIRED
            ):
                raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
        except Exception:
            raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED) from None


@dataclass(frozen=True, slots=True, repr=False)
class PostgresToolAuthorizationFactory:
    sessions: async_sessionmaker[AsyncSession]
    require_resource_lease: bool = False

    def open(
        self,
        binding: RuntimeBinding,
        operation_id: UUID,
        request: ActionRequest,
        arguments: BaseModel,
        adapter: ToolFactsAdapter,
    ) -> PostgresToolAuthorization:
        if request.principal != binding.principal or request.mission_id != binding.mission_id:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
        store = PostgresAuthorizationStore(
            self.sessions,
            authenticated_principal=binding.principal,
            operation_id=operation_id,
            runtime_facts_resolver=_BoundFacts(request, arguments, adapter),
            execution_fence=(
                ResourceLeaseFence(binding)
                if self.require_resource_lease or binding.resource_lease_id is not None
                else None
            ),
        )
        return PostgresToolAuthorization(self.sessions, store, GatewayAuthorizer(store))
