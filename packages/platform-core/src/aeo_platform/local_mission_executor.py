"""Single-allocation worker composition, with supervised live ownership.

Only installed worker code may construct this service. No model/API chooses
the identity, provider, oracle, credential resolver, or repository adapter.
A replacement supervisor may continue only under the original live lease.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from uuid import UUID, uuid5

from aeo_contracts.governance import (
    ActionKind,
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    DeliveryKind,
    GateCheck,
    MissionMutationResult,
    MissionReason,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.runtime import RuntimeBinding, RuntimeReason, RuntimeTask
from sqlalchemy import select

from aeo_platform.authority import current_policy, database_clock, lock_authority
from aeo_platform.docker_case_verifier import DockerProtectedRunner
from aeo_platform.local_mission_start import LocalMissionStarter
from aeo_platform.local_mission_verification import LocalMissionVerifier
from aeo_platform.local_verified_delivery import (
    _QUOTE,
    PublishedRepository,
    VerifiedDeliveryDenied,
    _repository,
)
from aeo_platform.mission_workspace_custody import WorkspaceCustody, _current
from aeo_platform.missions import get_mission, transition_mission
from aeo_platform.models import AuditEvent
from aeo_platform.native_runtime import NativeRuntime
from aeo_platform.outcome_observer import OutcomeObserver
from aeo_platform.portfolio import (
    _current_config,
    get_resource_lease,
    heartbeat_resource_lease,
    request_lease_reconciliation,
)
from aeo_platform.provider_probe import SecretResolver
from aeo_platform.provider_registry import PostgresProviderRegistry
from aeo_platform.provider_transport import DNSResolver, ProbeTransport
from aeo_platform.runtime_authority import TenantProviderBroker
from aeo_platform.runtime_boundaries import BoundaryPhase
from aeo_platform.runtime_boundary_custody import RuntimeBoundaryCustody
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_protocol import encode_document
from aeo_platform.runtime_tool_authority import PostgresToolAuthorizationFactory
from aeo_platform.runtime_tools import RuntimeToolGateway, RuntimeToolRegistry
from aeo_platform.supervisor_lock import supervisor_lock
from aeo_platform.verification import IndependentVerifier
from aeo_platform.workspace_tools import MissionWorkspace, PublicTest, workspace_tools


class LocalExecutionDenied(ValueError):
    """Closed diagnostics; never include model, credential or repository data."""


@dataclass(frozen=True, slots=True)
class LocalExecutionResult:
    mission_id: UUID
    run_id: UUID
    state: MissionState
    reason: RuntimeReason
    lease_state: LeaseState


@dataclass(frozen=True, slots=True)
class _BlockedGate:
    coordinator: Principal
    binding: RuntimeBinding
    observation_id: UUID
    observation_digest: str

    async def resolve(self, session, *, context, mission, command):
        row = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.tenant_id == self.binding.tenant_id,
                AuditEvent.id == self.observation_id,
            )
        )
        if (
            context.actor != self.coordinator
            or mission is None
            or mission.spec.id != self.binding.mission_id
            or mission.current_plan_version != self.binding.plan_version
            or mission.state is not MissionState.EXECUTING
            or getattr(command, "target", None) is not MissionState.BLOCKED
            or row is None
            or row.action != "runtime.execution.blocked"
            or row.correlation_id != self.binding.run_id
            or digest_tool_arguments(row.details) != self.observation_digest
        ):
            return None
        now = await database_clock(session)
        return TrustedGateFacts(
            gate_id=uuid5(self.observation_id, "gate"),
            context_digest=context.digest,
            observed_at=now,
            expires_at=now + timedelta(seconds=20),
            checks=(GateCheck.ACTOR_AUTHORIZED, GateCheck.BLOCKER_RECORDED),
            evidence_digest=self.observation_digest,
        )


@dataclass(frozen=True, slots=True, repr=False)
class LocalMissionExecutor:
    coordinator: Principal
    verifier_actor: Principal
    runner_actor: Principal
    starter: LocalMissionStarter
    custody: WorkspaceCustody
    provider_id: str
    allowed_profile_digests: frozenset[str]
    secrets: SecretResolver
    dns: DNSResolver
    transport: ProbeTransport
    public_tests: tuple[PublicTest, ...] = ()
    outcome_observer: OutcomeObserver | None = field(default=None, repr=False)
    heartbeat_seconds: int = 2
    tool_runner_actor: Principal = field(kw_only=True)
    native_driver_process: bool = field(default=False, kw_only=True)
    draft_repository: PublishedRepository | None = field(default=None, kw_only=True)
    draft_delivery: (
        Callable[["LocalMissionExecutor", RuntimeBinding], Awaitable[MissionMutationResult]] | None
    ) = field(default=None, kw_only=True, repr=False)

    def wants_draft(self, mission):
        return (
            self.draft_delivery is not None
            and mission.spec.delivery is DeliveryKind.PULL_REQUEST
            and mission.spec.outcome_measurement is None
        )

    def verification_seconds(self, binding, mission):
        seconds = 10
        for criterion in mission.spec.acceptance:
            if not criterion.required:
                continue
            for entry in self.starter.tests.entries:
                registration = entry.registration
                if (
                    registration.tenant_id == binding.tenant_id
                    and registration.asset_id == binding.asset_id
                    and registration.command_ref == criterion.verifier_ref
                    and registration.verifier_id == self.verifier_actor.id
                    and registration.runner_id == self.runner_actor.id
                ):
                    seconds += 2 * registration.timeout_seconds
                    break
            else:
                raise LocalExecutionDenied("independent_oracle_not_installed")
        return seconds

    async def check_draft(self, session, binding, mission, config, asset, seconds):
        if not (
            config is not None
            and config.lease_seconds >= _QUOTE.seconds + 10
            and seconds + 15 + _QUOTE.seconds < mission.spec.resources.max_elapsed_seconds
            and asset is not None
            and ActionKind.CREATE_PR in asset.approval_actions
            and mission.spec.target.branch == f"aeo/{mission.spec.id}"
            and len(mission.spec.target.base_commit) == 40
            and mission.warrant is not None
            and ActionKind.CREATE_PR in mission.warrant.scope.actions
            and self.draft_repository is not None
            and self.draft_repository.eligible(mission, asset)
        ):
            raise LocalExecutionDenied("draft_not_eligible")
        try:
            await _repository(session, binding, self.draft_repository)
        except VerifiedDeliveryDenied:
            raise LocalExecutionDenied("draft_not_eligible") from None

    def __post_init__(self):
        identities = (
            self.coordinator,
            self.verifier_actor,
            self.runner_actor,
            self.tool_runner_actor,
        )
        if (
            any(
                actor.type is not PrincipalType.SERVICE_WORKER
                or actor.tenant_id != self.coordinator.tenant_id
                for actor in identities
            )
            or len({actor.id for actor in identities}) != 4
            or self.starter.sessions is not self.custody.sessions
            or not isinstance(self.starter.authority.policy.providers, PostgresProviderRegistry)
            or not self.allowed_profile_digests
            or (self.draft_repository is None) != (self.draft_delivery is None)
            or type(self.heartbeat_seconds) is not int
            or not 1 <= self.heartbeat_seconds <= 3
        ):
            raise LocalExecutionDenied("invalid_worker_installation")

    async def run_allocated(self, lease_id: UUID) -> LocalExecutionResult:
        """Resolve durable grant and claim once. Duplicate calls never dispatch twice."""
        sessions = self.starter.sessions
        async with sessions.begin() as session:
            binding = await self.starter.authority.policy.providers.bind_allocated(
                session,
                coordinator=self.coordinator,
                lease_id=lease_id,
                provider_id=self.provider_id,
            )
            if binding.profile_digest not in self.allowed_profile_digests:
                raise LocalExecutionDenied("provider_not_installed")
            mission = await get_mission(
                session, tenant_id=binding.tenant_id, mission_id=binding.mission_id
            )
            if mission is None:
                raise LocalExecutionDenied("mission_unavailable")
            if binding.principal.id in {
                self.coordinator.id,
                self.verifier_actor.id,
                self.runner_actor.id,
                self.tool_runner_actor.id,
            }:
                raise LocalExecutionDenied("independent_identity_required")
            seconds = self.verification_seconds(binding, mission)
            if self.wants_draft(mission):
                _, local = await lock_authority(session, binding.tenant_id)
                policy = await current_policy(session, local)
                asset = next(
                    (item for item in policy.assets if item.asset_id == binding.asset_id), None
                )
                _, config = await _current_config(session, binding.tenant_id)
                await self.check_draft(session, binding, mission, config, asset, seconds)
            if mission.spec.outcome_measurement is not None:
                if self.outcome_observer is None:
                    raise LocalExecutionDenied("outcome_baseline_required")
                baseline = await self.outcome_observer.pin_baseline(
                    session, mission_id=binding.mission_id
                )
                if (
                    baseline.tenant_id != binding.tenant_id
                    or baseline.mission_id != binding.mission_id
                    or baseline.plan_version != binding.plan_version
                    or baseline.mission_spec_digest != contract_digest(mission.spec)
                    or baseline.pinned_at + timedelta(hours=baseline.stale_hours)
                    <= await database_clock(session)
                ):
                    raise LocalExecutionDenied("outcome_baseline_stale")

        # start() handles uncertain preparation itself. Only a successful
        # one-use start entitles this worker to record its own run outcome.
        if self.native_driver_process:
            with supervisor_lock(self.starter, lease_id, recover=False):
                return await self._supervise(binding, recover=False)
        return await self._supervise(binding, recover=False)

    async def recover_active(self, lease_id):
        if not self.native_driver_process:
            raise LocalExecutionDenied("recovery_disabled")
        with supervisor_lock(self.starter, lease_id, recover=True):
            async with self.starter.sessions.begin() as session:
                binding = await self.starter.authority.policy.providers.bind_executing(
                    session,
                    coordinator=self.coordinator,
                    lease_id=lease_id,
                    provider_id=self.provider_id,
                )
                mission, _, asset = await _current(
                    session, self.coordinator, binding, {MissionState.EXECUTING}
                )
                if (
                    binding.profile_digest not in self.allowed_profile_digests
                    or mission.spec.outcome_measurement is not None
                    or self.wants_draft(mission)
                    or binding.principal.id
                    in {self.runner_actor.id, self.verifier_actor.id, self.tool_runner_actor.id}
                ):
                    raise LocalExecutionDenied("recovery_scope_denied")
                self.verification_seconds(binding, mission)
                await self.starter.validate_recovery(session, mission, binding, asset)
            return await self._supervise(binding, recover=True, protected=asset.protected_paths)

    async def _supervise(self, binding, *, recover, protected=()):
        if recover:
            workspace = await self.starter.repositories.open_workspace(
                self.starter.authority, binding, additional_protected_paths=protected
            )
        else:
            workspace = await self.starter.start(self.coordinator, binding)
        work = asyncio.create_task(self._execute(binding, workspace, recover=recover))
        heartbeat = asyncio.create_task(self._heartbeat(binding))
        try:
            done, _ = await asyncio.wait((work, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if heartbeat in done:
                if work in done and work.result().state is MissionState.COMPLETED_WITHOUT_OUTCOME:
                    return work.result()
                if not work.done():
                    work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                return await self._stop(binding, RuntimeReason.RECONCILIATION_REQUIRED)
            return await work
        except asyncio.CancelledError:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            await self._stop(binding, RuntimeReason.CANCELLED)
            raise
        except Exception:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            await self._stop(binding, RuntimeReason.RECONCILIATION_REQUIRED)
            raise LocalExecutionDenied("execution_unconfirmed") from None
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            workspace.close()

    async def _heartbeat(self, binding: RuntimeBinding):
        while True:
            async with asyncio.timeout(10), self.starter.sessions.begin() as session:
                lease = await heartbeat_resource_lease(
                    session,
                    actor=binding.principal,
                    lease_id=binding.resource_lease_id,
                    fence=binding.resource_lease_fence,
                )
                if lease.state is not LeaseState.ACTIVE:
                    # Let the transaction commit its reconciliation marker.
                    break
            await asyncio.sleep(self.heartbeat_seconds)

    async def _execute(
        self, binding: RuntimeBinding, workspace: MissionWorkspace, *, recover=False
    ):
        authority = self.starter.authority
        access = await authority.check(binding)
        ledger = PostgresRuntimeLedger(self.starter.sessions, authority)
        public_tests = tuple(
            replace(
                test,
                executor=self.starter.custodied_sandbox(
                    test.executor,
                    binding=binding,
                    executor=self.tool_runner_actor,
                    coordinator=self.coordinator,
                    phase=MissionState.EXECUTING,
                ),
            )
            for test in self.public_tests
        )
        registry = RuntimeToolRegistry(workspace_tools(workspace, public_tests=public_tests))
        # No oracle or raw CI evidence is included in model context. The only
        # objective is the pinned owner-approved mission, not caller text.
        task = RuntimeTask(
            data_class=access.asset_data_class,
            context=encode_document(
                {
                    "objective": access.mission.spec.objective,
                    "base_commit": workspace.baseline.base_commit,
                    "workspace_digest": workspace.digest,
                    "protected_paths": list(workspace.lease.protected_paths),
                    "max_changed_files": workspace.lease.max_changed_files,
                }
            ).decode("ascii"),
        )
        runtime = NativeRuntime(
            authority=authority,
            broker=TenantProviderBroker(authority, self.secrets, self.dns),
            ledger=ledger,
            tools=RuntimeToolGateway(
                registry,
                PostgresToolAuthorizationFactory(
                    self.starter.sessions, require_resource_lease=True
                ),
                authority,
                ledger,
            ),
            transport=self.transport,
            native_driver_process=self.native_driver_process,
            boundaries=RuntimeBoundaryCustody(
                self.custody, self.coordinator, authority, workspace, registry, task
            ),
        )
        if recover:
            cursor = await runtime.boundaries.restore_workspace(binding)
            if cursor.phase is BoundaryPhase.CANDIDATE_READY:
                return await self._verify_candidate(binding, workspace, authority)
        result = await runtime.run(binding, task, recover=recover)
        if result.reason is not RuntimeReason.CANDIDATE:
            return await self._stop(binding, result.reason)

        return await self._verify_candidate(binding, workspace, authority)

    async def _verify_candidate(self, binding, workspace, authority):
        # Ignore the completion text. Only the permitted workspace bytes may
        # become a candidate, through durable ledger and artifact custody.
        await self.custody.seal(self.coordinator, workspace, authority)
        async with self.starter.sessions.begin() as session:
            mission, _, asset = await _current(
                session, self.coordinator, binding, {MissionState.VERIFYING}
            )
            snapshots = await self.custody._load_in_transaction(session, self.coordinator, binding)
        runner = DockerProtectedRunner(
            identity=self.runner_actor,
            executor=self.starter.custodied_sandbox(
                self.starter.sandbox,
                binding=binding,
                executor=self.runner_actor,
                coordinator=self.coordinator,
                phase=MissionState.VERIFYING,
            ),
            tenant_id=binding.tenant_id,
            asset_id=binding.asset_id,
            mission_id=binding.mission_id,
            authority_epoch=binding.authority_epoch,
            executor_principal=binding.principal,
            goal_version=binding.goal_version,
            plan_version=binding.plan_version,
            policy_version=binding.policy_version,
            warrant_version=binding.warrant_version,
            base_commit=snapshots.baseline.base_commit,
            input_digest=snapshots.baseline.digest,
            protected_paths=tuple(
                dict.fromkeys(
                    mission.spec.constraints.protected_paths
                    + mission.warrant.protected_paths
                    + asset.protected_paths
                )
            ),
            max_changed_files=min(256, mission.spec.constraints.max_changed_files),
        )
        verifier = LocalMissionVerifier(
            self.custody,
            IndependentVerifier(self.starter.tests, self.verifier_actor, (runner,)),
            self.verifier_actor,
        )
        verified = await verifier.verify(self.coordinator, binding)
        if verified.state is not MissionState.READY_TO_DELIVER:
            return await self._stop(binding, RuntimeReason.RECONCILIATION_REQUIRED)
        async with self.starter.sessions.begin() as session:
            current, lease, _ = await _current(
                session, self.coordinator, binding, {MissionState.READY_TO_DELIVER}
            )
        if self.wants_draft(current):
            completed = await self.draft_delivery(self, binding)
            return LocalExecutionResult(
                binding.mission_id,
                binding.run_id,
                completed.mission.state,
                RuntimeReason.CANDIDATE,
                LeaseState.RECONCILIATION_REQUIRED,
            )
        return LocalExecutionResult(
            binding.mission_id, binding.run_id, current.state, RuntimeReason.CANDIDATE, lease.state
        )

    async def _stop(self, binding: RuntimeBinding, reason: RuntimeReason):
        """Record an observed blocker, not a fabricated physical stop proof."""
        async with asyncio.timeout(15), self.starter.sessions.begin() as session:
            await lock_authority(session, binding.tenant_id)
            lease = await get_resource_lease(
                session, actor=self.coordinator, lease_id=binding.resource_lease_id
            )
            mission = await get_mission(
                session, tenant_id=binding.tenant_id, mission_id=binding.mission_id
            )
            if (
                mission is None
                or lease.fence != binding.resource_lease_fence
                or lease.principal != binding.principal
                or lease.mission_id != binding.mission_id
                or mission.current_plan_version != binding.plan_version
            ):
                raise LocalExecutionDenied("stop_binding_mismatch")
            if mission.state is MissionState.EXECUTING:
                now = await database_clock(session)
                observation_id = uuid5(binding.run_id, "execution-blocked")
                details = {
                    "binding_digest": contract_digest(binding),
                    "reason": reason.value,
                    "observed_at": now.isoformat(),
                }
                # A provider 429 is evidenced by its committed ledger trace.
                # Do not retry it or synthesize a Retry-After from the model.
                if reason is RuntimeReason.PROVIDER_FAILED:
                    trace = await session.scalar(
                        select(AuditEvent)
                        .where(
                            AuditEvent.tenant_id == binding.tenant_id,
                            AuditEvent.correlation_id == binding.run_id,
                            AuditEvent.action == "runtime.provider.settled",
                        )
                        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                        .limit(1)
                    )
                    if trace is not None and trace.details.get("http_status") == 429:
                        details.update(
                            provider_rate_limited=True,
                            provider_trace_id=str(trace.id),
                            review_not_before=(now + timedelta(minutes=10)).isoformat(),
                        )
                session.add(
                    AuditEvent(
                        id=observation_id,
                        tenant_id=binding.tenant_id,
                        actor=f"service_worker:{self.coordinator.id}",
                        action="runtime.execution.blocked",
                        resource_type="mission",
                        resource_id=str(binding.mission_id),
                        outcome="blocked",
                        reason_code=reason.value,
                        correlation_id=binding.run_id,
                        details=details,
                    )
                )
                await session.flush()
                mutation = await transition_mission(
                    session,
                    actor=self.coordinator,
                    mission_id=binding.mission_id,
                    command=TransitionCommand(
                        operation_id=uuid5(observation_id, "transition"),
                        expected_row_version=mission.row_version,
                        target=MissionState.BLOCKED,
                        reason=MissionReason.BLOCKED,
                    ),
                    resolver=_BlockedGate(
                        self.coordinator, binding, observation_id, digest_tool_arguments(details)
                    ),
                )
                mission = mutation.mission
            lease = await request_lease_reconciliation(
                session,
                actor=self.coordinator,
                lease_id=binding.resource_lease_id,
                fence=binding.resource_lease_fence,
            )
            return LocalExecutionResult(
                binding.mission_id, binding.run_id, mission.state, reason, lease.state
            )
