"""Trusted, single-slot mission dispatcher.

Only configured service workers consume persisted allocations. Startup
readiness is a narrowing predicate, not authority or an execution permit.
Only committed checkpoints under an unchanged live lease may be resumed.
"""

from dataclasses import dataclass
from uuid import uuid4

from aeo_contracts.governance import PrincipalType
from aeo_contracts.portfolio import LeaseState, ScheduleCandidate
from sqlalchemy import select

from aeo_platform.authority import AuthorityError, current_policy, database_clock, lock_authority
from aeo_platform.local_mission_executor import (
    LocalExecutionDenied,
    LocalExecutionResult,
    LocalMissionExecutor,
)
from aeo_platform.local_mission_start import StartDenied
from aeo_platform.missions import get_mission
from aeo_platform.portfolio import (
    PortfolioError,
    _current_config,
    _scheduler_actor,
    get_resource_lease,
    request_lease_reconciliation,
    schedule_portfolio,
    sweep_resource_leases,
)
from aeo_platform.portfolio_models import ResourceLeaseRow


@dataclass(frozen=True, slots=True, repr=False)
class MissionDispatcher:
    executor: LocalMissionExecutor

    @property
    def actor(self):
        return self.executor.coordinator

    @property
    def assets(self):
        return frozenset(
            row.asset_id
            for row in self.executor.starter.repositories.repositories
            if row.tenant_id == self.actor.tenant_id
        )

    async def allows(self, session, candidate: ScheduleCandidate) -> bool:
        """Check operator-installed repository, oracle and provider readiness."""
        if candidate.asset_id not in self.assets:
            return False
        worker = self.executor
        try:
            _, local = await lock_authority(session, self.actor.tenant_id)
            mission = await get_mission(
                session, tenant_id=self.actor.tenant_id, mission_id=candidate.mission_id
            )
            if mission is None:
                return False
            binding = await worker.starter.authority.policy.providers.preview_approved(
                session,
                coordinator=self.actor,
                mission_id=candidate.mission_id,
                provider_id=worker.provider_id,
            )
            if (
                binding.asset_id != candidate.asset_id
                or binding.authority_epoch != candidate.authority_epoch
                or binding.plan_version != candidate.plan_version
                or binding.profile_digest not in worker.allowed_profile_digests
                or binding.principal.id
                in {
                    self.actor.id,
                    worker.verifier_actor.id,
                    worker.runner_actor.id,
                    worker.tool_runner_actor.id,
                }
                or (
                    mission.spec.outcome_measurement is not None and worker.outcome_observer is None
                )
            ):
                return False
            policy = await current_policy(session, local)
            asset = next(
                (item for item in policy.assets if item.asset_id == candidate.asset_id), None
            )
            if asset is None:
                return False
            await worker.starter._plan(session, mission, binding, asset)
            await worker.starter._provider(session, binding, mission, asset)
            _, config = await _current_config(session, self.actor.tenant_id)
            seconds = worker.verification_seconds(binding, mission)
            if worker.wants_draft(mission):
                await worker.check_draft(session, binding, mission, config, asset, seconds)
            return (
                config is not None
                and 18 <= config.lease_seconds
                and seconds < config.lease_seconds
                and seconds + 15 < mission.spec.resources.max_elapsed_seconds
            )
        except (AuthorityError, LocalExecutionDenied, PortfolioError, StartDenied):
            return False

    async def schedule(self):
        """Opt-in single-slot scheduling. No uninstalled asset can be allocated."""
        async with self.executor.starter.sessions.begin() as session:
            await lock_authority(session, self.actor.tenant_id)
            _, config = await _current_config(session, self.actor.tenant_id)
            await _scheduler_actor(session, self.actor, config)
            if (
                self.actor.type is not PrincipalType.SERVICE_WORKER
                or config is None
                or config.mission_slots != 1
                or not self.assets
            ):
                raise LocalExecutionDenied("single_slot_installation_required")
            return await schedule_portfolio(
                session, actor=self.actor, operation_id=uuid4(), readiness=self
            )

    async def sweep(self) -> int:
        async with self.executor.starter.sessions.begin() as session:
            return await sweep_resource_leases(session, actor=self.actor)

    async def recover_one(self) -> LocalExecutionResult | None:
        """Startup only. Never steal an expired lease or re-enter delivery."""
        if not self.executor.native_driver_process:
            return None
        async with self.executor.starter.sessions.begin() as session:
            await lock_authority(session, self.actor.tenant_id)
            _, config = await _current_config(session, self.actor.tenant_id)
            await _scheduler_actor(session, self.actor, config)
            now = await database_clock(session)
            if config is None or config.mission_slots != 1 or not self.assets:
                raise LocalExecutionDenied("single_slot_installation_required")
            ids = tuple(
                await session.scalars(
                    select(ResourceLeaseRow.id)
                    .where(
                        ResourceLeaseRow.tenant_id == self.actor.tenant_id,
                        ResourceLeaseRow.asset_id.in_(self.assets),
                        ResourceLeaseRow.state == LeaseState.ACTIVE,
                        ResourceLeaseRow.expires_at > now,
                    )
                    .limit(2)
                )
            )
        if len(ids) != 1:
            return None
        return await self.executor.recover_active(ids[0])

    async def dispatch_one(self) -> LocalExecutionResult | None:
        sessions = self.executor.starter.sessions
        async with sessions.begin() as session:
            await lock_authority(session, self.actor.tenant_id)
            _, config = await _current_config(session, self.actor.tenant_id)
            await _scheduler_actor(session, self.actor, config)
            now = await database_clock(session)
            lease_id = await session.scalar(
                select(ResourceLeaseRow.id)
                .where(
                    ResourceLeaseRow.tenant_id == self.actor.tenant_id,
                    ResourceLeaseRow.asset_id.in_(self.assets),
                    ResourceLeaseRow.state == LeaseState.ALLOCATED,
                    ResourceLeaseRow.expires_at > now,
                )
                .order_by(ResourceLeaseRow.created_at, ResourceLeaseRow.fence)
                .limit(1)
            )
            if lease_id is None:
                return None
            lease = await get_resource_lease(session, actor=self.actor, lease_id=lease_id)
        try:
            return await self.executor.run_allocated(lease_id)
        except Exception:
            # Do not fence an allocation won by another dispatcher. The
            # executor itself owns failures after its successful lease claim.
            async with sessions.begin() as session:
                current = await get_resource_lease(session, actor=self.actor, lease_id=lease_id)
                if current.state is LeaseState.ALLOCATED and current.fence == lease.fence:
                    await request_lease_reconciliation(
                        session,
                        actor=self.actor,
                        lease_id=lease_id,
                        fence=lease.fence,
                    )
            raise
