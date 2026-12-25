"""Trusted single-task local execution admission; not a distributed DAG engine.

Claim a real resource lease, account for the preparation operation, resolve
the exact Git commit and run an isolated, benign Docker health check before
advancing the mission. No model input or repository code runs before EXECUTING.
"""

import asyncio
import math
import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from aeo_contracts.budgets import (
    BudgetSettlement,
    BudgetUnits,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.governance import (
    ActionKind,
    DecisionOutcome,
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    AcceptanceKind,
    GateCheck,
    MissionOperation,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.runtime import RuntimeBinding
from aeo_contracts.verification import RunnerProfile, TestStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import active_member_role, check_mission_authority, database_clock
from aeo_platform.budgets import claim_budget, get_budget_reservation, reserve_budget, settle_budget
from aeo_platform.docker_case_verifier import CLIAssertion, DockerCLIExecutor
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.mission_workspace_custody import _current
from aeo_platform.missions import transition_mission
from aeo_platform.models import Goal
from aeo_platform.portfolio import (
    claim_resource_lease,
    get_resource_lease,
    request_lease_reconciliation,
)
from aeo_platform.runtime_authority import LiveRuntimePolicySource, PostgresRuntimeAuthority
from aeo_platform.runtime_ledger import _audit
from aeo_platform.sandbox_custody import validate_journal_root
from aeo_platform.verification import ProtectedTestRegistry
from aeo_platform.workspace_tools import LocalRepositoryRegistry, MissionWorkspace


class StartDenied(ValueError):
    """Bounded diagnostic; no raw source, paths, secrets or external responses."""


@dataclass(frozen=True, slots=True)
class _Preparation:
    reservation_id: UUID
    operation_id: UUID
    claim_id: UUID
    action_digest: str
    seconds: int

    async def current(self, session, binding):
        row = await get_budget_reservation(
            session, tenant_id=binding.tenant_id, reservation_id=self.reservation_id
        )
        now = await database_clock(session)
        return (
            row is not None
            and row.status is ReservationStatus.STARTED
            and row.goal_id == binding.goal_id
            and row.goal_version == binding.goal_version
            and row.mission_id == binding.mission_id
            and row.operation_id == self.operation_id
            and row.claim_id == self.claim_id
            and row.action_digest == self.action_digest
            and row.expires_at > now
            and row.month_start == utc_month_start(now)
            and row.started_at is not None
            and now < row.started_at + timedelta(seconds=self.seconds)
        )


@dataclass(frozen=True, slots=True, repr=False)
class _StartGate:
    coordinator: Principal
    binding: RuntimeBinding
    preparation: _Preparation
    target: MissionState
    evidence_digest: str

    async def resolve(self, session, *, context, mission, command):
        source = (
            MissionState.RESERVING
            if self.target is MissionState.PLANNING
            else MissionState.PLANNING
        )
        if (
            context.actor != self.coordinator
            or context.mission_id != self.binding.mission_id
            or context.operation is not MissionOperation.TRANSITION
            or not isinstance(command, TransitionCommand)
            or context.target_state is not self.target
        ):
            return None
        current, lease, _ = await _current(session, self.coordinator, self.binding, {source})
        if current != mission or not await self.preparation.current(session, self.binding):
            return None
        decision = await check_mission_authority(
            session, actor=self.binding.principal, mission_id=self.binding.mission_id
        )
        now = await database_clock(session)
        if decision.outcome is not DecisionOutcome.ALLOW or decision.expires_at is None:
            return None
        checks = (
            GateCheck.ACTOR_AUTHORIZED,
            GateCheck.CURRENT_AUTHORITY,
            GateCheck.BUDGET_RESERVED,
        )
        if self.target is MissionState.EXECUTING:
            # The only caller is start(), after pinned plan validation, actual
            # Git load and successful benign Docker test/confirmed removal.
            checks += (
                GateCheck.PLAN_VALIDATED,
                GateCheck.SANDBOX_ATTESTED,
                GateCheck.SAFE_TO_START,
            )
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=min(decision.expires_at, lease.expires_at, now + timedelta(seconds=20)),
            checks=checks,
            evidence_digest=self.evidence_digest,
            warrant=mission.warrant,
            policy_decision_id=decision.decision_id,
        )


@dataclass(frozen=True, slots=True, repr=False)
class LocalMissionStarter:
    sessions: async_sessionmaker[AsyncSession]
    repositories: LocalRepositoryRegistry
    sandbox: DockerCLIExecutor
    tests: ProtectedTestRegistry
    authority: PostgresRuntimeAuthority
    preparation_seconds: int = field(default=45)
    sandbox_journal_root: Path = field(kw_only=True, repr=False)
    _journal_root_identity: tuple[int, int] = field(init=False, repr=False)

    def __post_init__(self):
        root = validate_journal_root(self.sandbox_journal_root)
        for repository in self.repositories.repositories:
            source = repository.loader.object_repository.resolve(strict=True)
            if root.is_relative_to(source) or source.is_relative_to(root):
                raise StartDenied("sandbox_journal_repository_overlap")
        info = root.stat()
        object.__setattr__(self, "sandbox_journal_root", root)
        object.__setattr__(self, "_journal_root_identity", (info.st_dev, info.st_ino))
        object.__setattr__(self, "sandbox", replace(self.sandbox, require_custody=True))
        if (
            type(self.preparation_seconds) is not int
            or not 15 <= self.preparation_seconds <= 120
            or not isinstance(self.authority.policy, LiveRuntimePolicySource)
            or not self.authority.policy.require_resource_lease
            or self.authority.sessions is not self.sessions
        ):
            raise ValueError("Strict live authority and bounded preparation required")

    def custodied_sandbox(self, template, *, binding, executor, coordinator, phase):
        root = validate_journal_root(self.sandbox_journal_root)
        info = root.stat()
        if (info.st_dev, info.st_ino) != self._journal_root_identity:
            raise StartDenied("sandbox_journal_root_replaced")
        return template.bind_custody(
            root=root,
            sessions=self.sessions,
            binding=binding,
            executor=executor,
            coordinator=coordinator,
            phase=phase,
        )

    async def _plan(self, session, mission, binding, asset, *, recovering=False):
        if (
            (mission.started_at is not None) != recovering
            or mission.checkpoint is not None
            or ActionKind.READ_CODE not in mission.warrant.scope.actions
            or ActionKind.READ_CODE not in mission.spec.permissions.requested_actions
            or ActionKind.READ_CODE not in asset.scope.actions
            or ActionKind.READ_CODE in asset.approval_actions
            or mission.warrant.scope.max_risk.rank > 1
        ):
            raise StartDenied("unsupported_local_plan")
        repository = next(
            (
                row
                for row in self.repositories.repositories
                if (row.tenant_id, row.asset_id) == (binding.tenant_id, binding.asset_id)
            ),
            None,
        )
        if repository is None:
            raise StartDenied("repository_not_provisioned")
        owner_id = await session.scalar(
            select(Goal.owner_id).where(
                Goal.id == binding.goal_id,
                Goal.tenant_id == binding.tenant_id,
                Goal.current_version == binding.goal_version,
            )
        )
        if (
            owner_id is None
            or await active_member_role(session, binding.tenant_id, owner_id) is None
        ):
            raise StartDenied("oracle_owner_not_current")
        # This slice is a single task, supported only by explicitly registered
        # tests. Do not claim arbitrary DAGs/reviews/measurement acceptance.
        required = tuple(criterion for criterion in mission.spec.acceptance if criterion.required)
        if not 1 <= len(required) <= 4 or len({c.verifier_ref for c in required}) != len(required):
            raise StartDenied("unsupported_verification_plan")
        pins = []
        for criterion in required:
            entry = next(
                (
                    item
                    for item in self.tests.entries
                    if (
                        item.registration.tenant_id,
                        item.registration.asset_id,
                        item.registration.command_ref,
                    )
                    == (binding.tenant_id, binding.asset_id, criterion.verifier_ref)
                ),
                None,
            )
            if (
                criterion.kind is not AcceptanceKind.TEST
                or entry is None
                or entry.registration.authority_epoch != binding.authority_epoch
                or entry.registration.max_risk.rank < mission.warrant.scope.max_risk.rank
                or entry.registration.runner_version != self.sandbox.version
                or entry.registration.profile is not RunnerProfile.SANDBOX_STRUCTURED_V1
                or entry.registration.owner_id != owner_id
                or entry.registration.runner_id == entry.registration.verifier_id
                or binding.principal.id
                in (entry.registration.runner_id, entry.registration.verifier_id)
            ):
                raise StartDenied("required_oracle_unavailable")
            pins.append([criterion.id, entry.pin.model_dump(mode="json")])
        return (
            repository,
            pins,
            digest_tool_arguments(
                {
                    "kind": "single_local_task_v1",
                    "binding": contract_digest(binding),
                    "mission": contract_digest(mission.spec),
                    "warrant": contract_digest(mission.warrant),
                    "runner": self.sandbox.version,
                    "required_oracles": pins,
                }
            ),
        )

    async def _provider(self, session, binding, mission, asset):
        provider = await self.authority.policy.providers.resolve(session, binding)
        now = await database_clock(session)
        if (
            provider is None
            or provider.profile.tenant_id != binding.tenant_id
            or provider.profile.id != binding.provider_id
            or provider.profile.version != binding.provider_version
            or contract_digest(provider.profile) != binding.profile_digest
            or provider.grant.tenant_id != binding.tenant_id
            or provider.grant.mission_id != binding.mission_id
            or provider.grant.asset_id != binding.asset_id
            or provider.grant.principal_id != binding.principal.id
            or provider.grant.profile_digest != binding.profile_digest
            or not provider.grant.contract_approved
            or not set(provider.grant.allowed_data_classes)
            <= set(mission.warrant.scope.data_classes)
            or provider.grant.expires_at <= now
            or provider.grant.authority_epoch != binding.authority_epoch
            or asset.data_class not in provider.grant.allowed_data_classes
            or not now - timedelta(hours=24) <= provider.probe.tested_at <= now
        ):
            raise StartDenied("provider_unavailable")
        return provider

    async def validate_recovery(self, session, mission, binding, asset):
        from aeo_platform.models import AuditEvent

        _, pins, plan = await self._plan(session, mission, binding, asset, recovering=True)
        await self._provider(session, binding, mission, asset)
        event = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.tenant_id == binding.tenant_id,
                AuditEvent.correlation_id == binding.run_id,
                AuditEvent.action == "runtime.preparation.settled",
                AuditEvent.outcome == "settled",
            )
        )
        if (
            event is None
            or event.details.get("plan_digest") != plan
            or event.details.get("required_oracles") != pins
        ):
            raise StartDenied("recovery_plan_changed")

    async def start(self, coordinator: Principal, binding: RuntimeBinding) -> MissionWorkspace:
        if (
            coordinator.type is not PrincipalType.SERVICE_WORKER
            or coordinator.id == binding.principal.id
            or coordinator.tenant_id != binding.tenant_id
            or binding.resource_lease_id is None
            or binding.resource_lease_fence is None
        ):
            raise StartDenied("coordinator_or_lease_missing")
        # The template supports image attest/readiness only; every actual
        # preparation invocation must use the allocated, private custody scope.
        preparation_sandbox = self.custodied_sandbox(
            self.sandbox,
            binding=binding,
            executor=coordinator,
            coordinator=coordinator,
            phase=MissionState.PLANNING,
        )
        operation = uuid5(binding.run_id, "prepare")
        claim_id = uuid5(operation, "claim")
        began = time.monotonic()
        committed = False
        try:
            async with self.sessions.begin() as session:
                allocated = await get_resource_lease(
                    session, actor=coordinator, lease_id=binding.resource_lease_id
                )
                if (
                    allocated.state is not LeaseState.ALLOCATED
                    or allocated.principal != binding.principal
                ):
                    raise StartDenied("allocation_not_new")
                claim = await claim_resource_lease(
                    session,
                    actor=binding.principal,
                    lease_id=allocated.id,
                    fence=binding.resource_lease_fence,
                )
                if not claim.newly_claimed:
                    raise StartDenied("allocation_not_new")
                mission, lease, asset = await _current(
                    session, coordinator, binding, {MissionState.RESERVING}
                )
                repository, pins, plan_digest = await self._plan(session, mission, binding, asset)
                provider = await self._provider(session, binding, mission, asset)
                now = await database_clock(session)
                # Require enough actual ownership time to complete bounded
                # preparation, not merely an admission-floor preflight.
                seconds = min(
                    self.preparation_seconds,
                    math.floor(
                        (
                            min(lease.expires_at, lease.hard_deadline, provider.grant.expires_at)
                            - now
                        ).total_seconds()
                    )
                    - 3,
                )
                if seconds < 15:
                    raise StartDenied("preparation_window_insufficient")
                action_digest = digest_tool_arguments({"plan": plan_digest, "seconds": seconds})
                reservation = await reserve_budget(
                    session,
                    ReservationRequest(
                        tenant_id=binding.tenant_id,
                        goal_id=binding.goal_id,
                        goal_version=binding.goal_version,
                        mission_id=binding.mission_id,
                        operation_id=operation,
                        action_digest=action_digest,
                        amount=BudgetUnits(cost_microusd=0, requests=1, steps=1, seconds=seconds),
                        lease_seconds=seconds,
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
                    raise StartDenied("preparation_already_started")
                preparation = _Preparation(
                    reservation.id, operation, claim_id, action_digest, seconds
                )
                details = {
                    "operation_id": str(operation),
                    "reservation_id": str(reservation.id),
                    "claim_id": str(claim_id),
                    "action_digest": action_digest,
                    "plan_digest": plan_digest,
                    "required_oracles": pins,
                    "runner_version": self.sandbox.version,
                }
                session.add(
                    _audit(
                        binding,
                        event_id=uuid5(operation, "started"),
                        action="runtime.preparation.started",
                        outcome="started",
                        reason=None,
                        details=details,
                    )
                )
                planning = await transition_mission(
                    session,
                    actor=coordinator,
                    mission_id=binding.mission_id,
                    resolver=_StartGate(
                        coordinator, binding, preparation, MissionState.PLANNING, action_digest
                    ),
                    command=TransitionCommand(
                        operation_id=uuid5(operation, "planning"),
                        expected_row_version=mission.row_version,
                        target=MissionState.PLANNING,
                    ),
                )
            committed = True

            async def current():
                async with self.sessions.begin() as session:
                    await _current(session, coordinator, binding, {MissionState.PLANNING})
                    return await preparation.current(session, binding)

            # No repository entrypoint executed during preparation. The fixed
            # benign probe exercises the same actual Docker profile and cleanup.
            async with asyncio.timeout(max(1, seconds - 5)):
                if not await current():
                    raise StartDenied("preparation_revoked")
                baseline = await repository.loader.load(mission.spec.target.base_commit)
                if not baseline.files or self.sandbox.entrypoint not in baseline.as_dict():
                    raise StartDenied("repository_plan_mismatch")
                health = GitSnapshot.from_files(
                    baseline.base_commit,
                    {self.sandbox.entrypoint: b"printf 'aeo-sandbox-ready\\n'\n"},
                )
                await preparation_sandbox.attest()
                status = await preparation_sandbox.run_case(
                    health.artifact,
                    CLIAssertion(
                        case_id="infrastructure_health", stdin="", stdout="aeo-sandbox-ready\n"
                    ),
                    current=current,
                )
                if status is not TestStatus.PASSED or not await current():
                    raise StartDenied("sandbox_unhealthy")
            evidence = digest_tool_arguments(
                {
                    "plan": plan_digest,
                    "baseline": baseline.digest,
                    "health_input": health.digest,
                    "profile": self.sandbox.version,
                    "status": status.value,
                }
            )
            async with self.sessions.begin() as session:
                latest, _, asset = await _current(
                    session, coordinator, binding, {MissionState.PLANNING}
                )
                _, latest_pins, latest_plan = await self._plan(session, latest, binding, asset)
                fresh = await self._provider(session, binding, latest, asset)
                if (
                    latest.row_version != planning.mission.row_version
                    or latest_plan != plan_digest
                    or latest_pins != pins
                    or fresh != provider
                    or not await preparation.current(session, binding)
                ):
                    raise StartDenied("preparation_changed")
                await transition_mission(
                    session,
                    actor=coordinator,
                    mission_id=binding.mission_id,
                    resolver=_StartGate(
                        coordinator, binding, preparation, MissionState.EXECUTING, evidence
                    ),
                    command=TransitionCommand(
                        operation_id=uuid5(operation, "executing"),
                        expected_row_version=latest.row_version,
                        target=MissionState.EXECUTING,
                    ),
                )
                access = await self.authority.check_in_transaction(session, binding)
                elapsed = max(1, math.ceil(time.monotonic() - began))
                settlement = await settle_budget(
                    session,
                    tenant_id=binding.tenant_id,
                    reservation_id=reservation.id,
                    claim_id=claim_id,
                    settlement=BudgetSettlement(
                        actual=BudgetUnits(cost_microusd=0, requests=1, steps=1, seconds=elapsed),
                        cost_measured=False,
                        evidence_digest=evidence,
                    ),
                )
                if settlement.status is not ReservationStatus.SETTLED:
                    raise StartDenied("preparation_budget_overrun")
                session.add(
                    _audit(
                        binding,
                        event_id=uuid5(operation, "settled"),
                        action="runtime.preparation.settled",
                        outcome="settled",
                        reason=None,
                        details={
                            **details,
                            "evidence_digest": evidence,
                            "baseline_digest": baseline.digest,
                        },
                    )
                )
                workspace = MissionWorkspace.open(
                    binding, access, baseline, additional_protected_paths=asset.protected_paths
                )
            return workspace
        except (Exception, asyncio.CancelledError):
            if committed:
                # Do not mark stopped, refund a started reservation, or reuse
                # the lease. Record reconciliation requirement when reachable.
                try:
                    async with asyncio.timeout(5), self.sessions.begin() as session:
                        await request_lease_reconciliation(
                            session,
                            actor=coordinator,
                            lease_id=binding.resource_lease_id,
                            fence=binding.resource_lease_fence,
                        )
                except Exception:
                    pass  # expiry sweeper is the independent fallback
            raise
