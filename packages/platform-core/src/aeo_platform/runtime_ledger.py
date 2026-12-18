"""Concrete PostgreSQL reservation/claim/settlement and metadata audit."""

import math
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID, uuid5

from aeo_contracts.budgets import (
    BudgetScope,
    BudgetSettlement,
    BudgetUnits,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import contract_digest, digest_tool_arguments
from aeo_contracts.runtime import ObservedUsage, RuntimeBinding, RuntimeReason
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.budget_models import BudgetAccount
from aeo_platform.budgets import BudgetError, claim_budget, reserve_budget, settle_budget
from aeo_platform.goal_models import GoalVersion
from aeo_platform.models import AuditEvent
from aeo_platform.runtime_authority import PostgresRuntimeAuthority, RuntimeAccess, RuntimeDenied


@dataclass(frozen=True, slots=True)
class StartedRequest:
    operation_id: UUID
    reservation_id: UUID
    claim_id: UUID
    request_digest: str
    timeout_seconds: int
    reserved_cost: int
    turn: int


def _audit(
    binding: RuntimeBinding,
    *,
    event_id: UUID,
    action: str,
    outcome: str,
    reason: str | None,
    details: dict,
) -> AuditEvent:
    return AuditEvent(
        id=event_id,
        tenant_id=binding.tenant_id,
        actor=f"{binding.principal.type.value}:{binding.principal.id}",
        action=action,
        resource_type="mission",
        resource_id=str(binding.mission_id),
        outcome=outcome,
        reason_code=reason,
        correlation_id=binding.run_id,
        details={
            "goal_id": str(binding.goal_id),
            "goal_version": binding.goal_version,
            "asset_id": str(binding.asset_id),
            "plan_version": binding.plan_version,
            "warrant_version": binding.warrant_version,
            "policy_version": binding.policy_version,
            "authority_epoch": binding.authority_epoch,
            "provider_id": binding.provider_id,
            "provider_version": binding.provider_version,
            "profile_digest": binding.profile_digest,
            "resource_lease_id": (
                str(binding.resource_lease_id) if binding.resource_lease_id is not None else None
            ),
            "resource_lease_fence": binding.resource_lease_fence,
            **details,
        },
    )


@dataclass(frozen=True, slots=True, repr=False)
class PostgresRuntimeLedger:
    """Each provider start and its audit commit atomically before any dispatch."""

    sessions: async_sessionmaker[AsyncSession]
    authority: PostgresRuntimeAuthority

    async def start(
        self,
        binding: RuntimeBinding,
        access: RuntimeAccess,
        *,
        turn: int,
        body_digest: str,
        timeout_seconds: int,
    ) -> StartedRequest:
        grant = access.provider.grant
        operation_id = uuid5(binding.run_id, f"provider:{turn}")
        claim_id = uuid5(operation_id, "claim")
        action_digest = digest_tool_arguments(
            {
                "binding": contract_digest(binding),
                "turn": turn,
                "request_body_digest": body_digest,
                "grant_digest": access.grant_digest,
                "timeout_seconds": timeout_seconds,
            }
        )
        try:
            async with self.sessions() as session, session.begin():
                current = await self.authority.check_in_transaction(session, binding)
                if current.grant_digest != access.grant_digest:
                    raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
                account = await session.scalar(
                    select(BudgetAccount)
                    .where(
                        BudgetAccount.tenant_id == binding.tenant_id,
                        BudgetAccount.scope == BudgetScope.MISSION,
                        BudgetAccount.scope_id == binding.mission_id,
                        BudgetAccount.goal_id == binding.goal_id,
                        BudgetAccount.goal_version == binding.goal_version,
                    )
                    .with_for_update()
                )
                charter_row = await session.scalar(
                    select(GoalVersion).where(
                        GoalVersion.tenant_id == binding.tenant_id,
                        GoalVersion.goal_id == binding.goal_id,
                        GoalVersion.version == binding.goal_version,
                    )
                )
                month = utc_month_start(await session.scalar(select(func.clock_timestamp())))
                monthly = await session.scalar(
                    select(BudgetAccount)
                    .where(
                        BudgetAccount.tenant_id == binding.tenant_id,
                        BudgetAccount.scope == BudgetScope.GOAL_MONTH,
                        BudgetAccount.scope_id == binding.goal_id,
                        BudgetAccount.goal_version == binding.goal_version,
                        BudgetAccount.month_start == month,
                    )
                    .with_for_update()
                )
                if charter_row is None or monthly is None:
                    raise RuntimeDenied(RuntimeReason.BUDGET_DENIED)
                spending = GoalSpec.model_validate(charter_row.spec).spending
                limits = current.mission.spec.resources
                if account is None or (
                    monthly.limit_cost_microusd > Decimal(str(spending.usd_per_month)) * 1_000_000
                    or account.limit_cost_microusd
                    > Decimal(str(spending.usd_per_mission)) * 1_000_000
                    or account.limit_cost_microusd > limits.max_cost_microusd
                    or account.limit_requests
                    > min(limits.max_model_requests, grant.max_model_requests)
                    or account.limit_steps > min(limits.max_steps, grant.max_steps)
                    or account.limit_seconds
                    > min(limits.max_elapsed_seconds, grant.max_elapsed_seconds)
                ):
                    raise RuntimeDenied(RuntimeReason.BUDGET_DENIED)
                reservation = await reserve_budget(
                    session,
                    ReservationRequest(
                        tenant_id=binding.tenant_id,
                        goal_id=binding.goal_id,
                        goal_version=binding.goal_version,
                        mission_id=binding.mission_id,
                        operation_id=operation_id,
                        action_digest=action_digest,
                        amount=BudgetUnits(
                            cost_microusd=grant.max_cost_microusd_per_request,
                            requests=1,
                            steps=1,
                            seconds=timeout_seconds,
                        ),
                        lease_seconds=min(300, timeout_seconds + 10),
                    ),
                )
                claimed = await claim_budget(
                    session,
                    tenant_id=binding.tenant_id,
                    reservation_id=reservation.id,
                    claim_id=claim_id,
                    action_digest=action_digest,
                )
                if not claimed.newly_started:
                    raise RuntimeDenied(RuntimeReason.DUPLICATE_CALL)
                session.add(
                    _audit(
                        binding,
                        event_id=uuid5(operation_id, "started"),
                        action="runtime.provider.started",
                        outcome="started",
                        reason=None,
                        details={
                            "turn": turn,
                            "operation_id": str(operation_id),
                            "reservation_id": str(reservation.id),
                            "claim_id": str(claim_id),
                            "request_digest": body_digest,
                            "action_digest": action_digest,
                            "grant_digest": access.grant_digest,
                            "price_version": grant.price_version,
                            "configured_model_digest": digest_tool_arguments(
                                {"model": access.provider.profile.model}
                            ),
                            "input_price_microusd_per_million": grant.input_price_microusd_per_million,
                            "output_price_microusd_per_million": grant.output_price_microusd_per_million,
                            "reserved_cost_microusd": grant.max_cost_microusd_per_request,
                            "timeout_seconds": timeout_seconds,
                        },
                    )
                )
            # The transaction committed. Never reuse an earlier claim on replay.
            return StartedRequest(
                operation_id,
                reservation.id,
                claim_id,
                body_digest,
                timeout_seconds,
                grant.max_cost_microusd_per_request,
                turn,
            )
        except RuntimeDenied:
            raise
        except BudgetError:
            raise RuntimeDenied(RuntimeReason.BUDGET_DENIED) from None
        except Exception:
            # An ambiguous commit may leave a started hold. Do not dispatch.
            raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED) from None

    async def settle(
        self,
        binding: RuntimeBinding,
        access: RuntimeAccess,
        started: StartedRequest,
        *,
        usage: ObservedUsage | None,
        response_digest: str | None,
        elapsed_seconds: float,
        reason: RuntimeReason | None,
        http_status: int | None,
        reported_model_digest: str | None,
        completion_digest: str | None = None,
    ) -> bool:
        """Conservative unmeasured monetary charge, including failed/unknown attempts."""
        grant = access.provider.grant
        observed_cost = 0
        if usage is not None:
            observed_cost = (
                usage.prompt_tokens * grant.input_price_microusd_per_million
                + usage.completion_tokens * grant.output_price_microusd_per_million
                + 999999
            ) // 1000000
        # Provider self-report is not measured billing. Never refund reserved cost.
        # Excess observed usage is accounted; if not representable leave hold
        # started for reconciliation rather than silently truncating a bill.
        actual_cost = max(started.reserved_cost, observed_cost)
        seconds = max(1, math.ceil(elapsed_seconds))
        details = {
            "turn": started.turn,
            "operation_id": str(started.operation_id),
            "reservation_id": str(started.reservation_id),
            "claim_id": str(started.claim_id),
            "request_digest": started.request_digest,
            "response_digest": response_digest,
            "completion_digest": completion_digest,
            "reported_model_digest": reported_model_digest,
            "usage": usage.model_dump(mode="json") if usage is not None else None,
            "cost_microusd": actual_cost,
            "cost_measured": False,
            "price_version": grant.price_version,
            "configured_model_digest": digest_tool_arguments(
                {"model": access.provider.profile.model}
            ),
            "input_price_microusd_per_million": grant.input_price_microusd_per_million,
            "output_price_microusd_per_million": grant.output_price_microusd_per_million,
            "self_reported_usage_cost_microusd": observed_cost if usage is not None else None,
            "charge_method": "maximum_of_reservation_and_self_reported_usage_cost",
            "elapsed_seconds": seconds,
            "http_status": http_status,
            "reason": reason.value if reason else None,
        }
        try:
            settlement = BudgetSettlement(
                actual=BudgetUnits(cost_microusd=actual_cost, requests=1, steps=1, seconds=seconds),
                cost_measured=False,
                evidence_digest=digest_tool_arguments(details),
            )
            async with self.sessions() as session, session.begin():
                settled = await settle_budget(
                    session,
                    tenant_id=binding.tenant_id,
                    reservation_id=started.reservation_id,
                    claim_id=started.claim_id,
                    settlement=settlement,
                )
                overrun = settled.status == ReservationStatus.OVERRUN
                session.add(
                    _audit(
                        binding,
                        event_id=uuid5(started.operation_id, "settled"),
                        action="runtime.provider.settled",
                        outcome="overrun" if overrun else ("failed" if reason else "settled"),
                        reason=RuntimeReason.BUDGET_OVERRUN.value
                        if overrun
                        else (reason.value if reason else None),
                        details=details,
                    )
                )
            return overrun
        except Exception:
            raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED) from None

    async def tool_trace(
        self,
        binding: RuntimeBinding,
        *,
        operation_id: UUID,
        phase: str,
        args_digest: str | None,
        call_digest: str,
        decision_id: UUID | None = None,
        permit_id: UUID | None = None,
        result_digest: str | None = None,
        reason: RuntimeReason | None = None,
    ):
        if phase not in ("proposed", "claimed", "completed", "denied", "uncertain"):
            raise RuntimeDenied(RuntimeReason.AUDIT_UNAVAILABLE)
        if args_digest is None and (
            phase != "denied" or decision_id is not None or permit_id is not None
        ):
            raise RuntimeDenied(RuntimeReason.AUDIT_UNAVAILABLE)
        try:
            async with self.sessions() as session, session.begin():
                session.add(
                    _audit(
                        binding,
                        event_id=uuid5(operation_id, phase),
                        action=f"runtime.tool.{phase}",
                        outcome=phase,
                        reason=reason.value if reason else None,
                        details={
                            "operation_id": str(operation_id),
                            "arguments_digest": args_digest,
                            "call_id_digest": call_digest,
                            "decision_id": str(decision_id) if decision_id else None,
                            "permit_id": str(permit_id) if permit_id else None,
                            "result_digest": result_digest,
                        },
                    )
                )
        except Exception:
            raise RuntimeDenied(RuntimeReason.AUDIT_UNAVAILABLE) from None
