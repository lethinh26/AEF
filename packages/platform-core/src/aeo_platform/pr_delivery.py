"""Durable trusted PR delivery PEP. No public API, model-facing write or retry."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Protocol
from uuid import UUID

from aeo_contracts.budgets import ReservationStatus
from aeo_contracts.governance import (
    ActionKind,
    ActionPermit,
    ActionRequest,
    PolicyDecision,
    Principal,
    PrincipalType,
    contract_digest,
)
from aeo_contracts.missions import DeliveryKind, MissionState
from aeo_contracts.pr_delivery import (
    DeliveryState,
    PRDeliveryPins,
    PRDeliveryView,
    PRObservation,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import (
    _allowed_acl,
    _asset_acl,
    _audit,
    active_member_role,
    active_mission_warrant,
    database_clock,
    effective_epoch,
    lock_authority,
)
from aeo_platform.authority_gateway import (
    ExecutionFence,
    PostgresAuthorizationStore,
    RuntimeFactsResolver,
)
from aeo_platform.authority_models import AuthorityDecision, AuthorityPermit
from aeo_platform.budgets import get_budget_reservation
from aeo_platform.governance import GatewayAuthorizer
from aeo_platform.models import Asset, Organization
from aeo_platform.pr_delivery_models import PRDeliveryIntent


class PRDeliveryDenied(ValueError):
    pass


class PRRemote(Protocol):
    pins: PRDeliveryPins

    async def preflight(self) -> None: ...
    async def create_once(self) -> None: ...
    async def find(self) -> PRObservation | None: ...


class PRDeliveryService:
    """Construct only inside a trusted runtime, with authenticated actor and PEP.

    The runtime resolver must attest the sealed artifact to head commit mapping,
    canonical changed paths, active lease, budget and credential isolation. The
    service independently checks durable mission/permit pins and actual remote
    observations. No grant is accepted from the remote adapter.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        actor: Principal,
        runtime_resolver: RuntimeFactsResolver,
        remote: PRRemote,
        execution_fence: ExecutionFence | None = None,
        publish_branch: Callable[[], Awaitable[None]] | None = None,
    ):
        self._sessions = sessions
        self._actor = actor
        self._remote = remote
        self._resolver = runtime_resolver
        self._fence = execution_fence
        self._publish_branch = publish_branch

    def _store(self, operation_id):
        return PostgresAuthorizationStore(
            self._sessions,
            authenticated_principal=self._actor,
            operation_id=operation_id,
            runtime_facts_resolver=self._resolver,
            execution_fence=self._fence,
        )

    def _check_binding(self, pins, request, permit):
        target = request.target
        if self._publish_branch is not None and (
            self._fence is None or pins.target.branch != f"aeo/{pins.mission_id}"
        ):
            raise PRDeliveryDenied("publication_fence_required")
        if not (
            pins == self._remote.pins
            and pins.tenant_id == self._actor.tenant_id
            and request.principal == self._actor
            and pins.mission_id == request.mission_id
            and pins.plan_version == request.plan_version
            and target.kind
            == (
                ActionKind.PUBLISH_DRAFT
                if self._publish_branch is not None
                else ActionKind.CREATE_PR
            )
            and target.asset_id == pins.target.asset_id
            and target.base_commit == pins.target.base_commit
            and target.branch == pins.target.branch
            and target.target_branch == pins.target.base_branch
            and target.environment == pins.target.environment
            and target.artifact_digest == pins.artifact_digest
            and target.args_digest == contract_digest(pins)
            and GatewayAuthorizer._matches_request(request, permit)
        ):
            raise PRDeliveryDenied("delivery_binding_mismatch")

    async def _intent(self, session, operation_id):
        return await session.scalar(
            select(PRDeliveryIntent)
            .where(
                PRDeliveryIntent.tenant_id == self._actor.tenant_id,
                PRDeliveryIntent.operation_id == operation_id,
                PRDeliveryIntent.principal_id == self._actor.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _view(row):
        pins = PRDeliveryPins.model_validate(row.pins)
        if (
            contract_digest(pins) != row.pin_digest
            or pins.operation_id != row.operation_id
            or pins.tenant_id != row.tenant_id
            or pins.mission_id != row.mission_id
            or pins.plan_version != row.plan_version
        ):
            raise PRDeliveryDenied("delivery_integrity_failure")
        return PRDeliveryView(
            pins=pins,
            state=DeliveryState(row.state),
            remote_number=row.remote_number,
            evidence_digest=row.evidence_digest,
        )

    async def _permit_row(self, session, pins, permit):
        row = await session.scalar(
            select(AuthorityPermit)
            .where(
                AuthorityPermit.tenant_id == pins.tenant_id,
                AuthorityPermit.mission_id == pins.mission_id,
                AuthorityPermit.operation_id == pins.operation_id,
                AuthorityPermit.id == permit.permit_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not (
            row is not None
            and row.digest == contract_digest(permit)
            and ActionPermit.model_validate(row.permit) == permit
        ):
            raise PRDeliveryDenied("delivery_permit_unavailable")
        return row

    async def _check_mission(self, session, pins, request):
        mission, warrant = await active_mission_warrant(session, pins.tenant_id, pins.mission_id)
        asset = await session.scalar(
            select(Asset)
            .where(Asset.tenant_id == pins.tenant_id, Asset.id == pins.target.asset_id)
            .with_for_update(read=True)
        )
        if not (
            mission is not None
            and warrant is not None
            and warrant.principal == self._actor
            and mission.state == MissionState.DELIVERING
            and mission.spec.delivery == DeliveryKind.PULL_REQUEST
            and mission.current_plan_version == pins.plan_version
            and mission.spec.target == pins.target
            and mission.verified_artifact_digest == pins.artifact_digest
            and mission.candidate_artifact_digest == pins.artifact_digest
            and mission.spec.goal_id == request.goal_id
            and warrant.version == request.warrant_version
            and warrant.policy_version == request.policy_version
            and asset is not None
            and asset.status == "active"
            and asset.asset_type == "repository"
            and asset.canonical_ref == f"https://github.com/{pins.repository}"
            and asset.metadata_json.get("provider") == "github"
            and asset.metadata_json.get("external_id") == pins.repository
        ):
            raise PRDeliveryDenied("delivery_mission_mismatch")
        return mission, warrant

    async def _check_recovery_scope(self, session, row, pins):
        # Reconciliation can survive write revocation, but not lost read access.
        permit = await session.get(AuthorityPermit, row.permit_id)
        decision = await session.get(AuthorityDecision, permit.decision_id) if permit else None
        asset = await session.scalar(
            select(Asset)
            .where(Asset.tenant_id == pins.tenant_id, Asset.id == pins.target.asset_id)
            .with_for_update(read=True)
        )
        org = await session.get(Organization, pins.tenant_id)
        if not (
            permit is not None
            and permit.tenant_id == pins.tenant_id
            and permit.mission_id == pins.mission_id
            and permit.operation_id == pins.operation_id
            and decision is not None
            and decision.tenant_id == pins.tenant_id
            and decision.operation_id == pins.operation_id
            and PolicyDecision.model_validate(decision.decision).principal == self._actor
            and decision.decision["action_digest"] == row.request_digest
            and org is not None
            and org.status == "active"
            and asset is not None
            and asset.status == "active"
            and asset.canonical_ref == f"https://github.com/{pins.repository}"
            and asset.metadata_json.get("provider") == "github"
            and asset.metadata_json.get("external_id") == pins.repository
        ):
            raise PRDeliveryDenied("delivery_recovery_scope_denied")
        if self._actor.type == PrincipalType.HUMAN_USER and not await active_member_role(
            session, pins.tenant_id, self._actor.id
        ):
            raise PRDeliveryDenied("delivery_recovery_scope_denied")
        acl = await _asset_acl(session, pins.tenant_id, pins.target.asset_id)
        if not _allowed_acl(acl, self._actor, (ActionKind.READ_CODE,)):
            raise PRDeliveryDenied("delivery_recovery_scope_denied")

    async def _record(self, session, row, state, observation=None):
        # Obtain DB time before changing the ORM row: database_clock executes
        # SQL and may autoflush, but the transition must be one atomic UPDATE.
        now = await database_clock(session)
        row.state = state.value
        row.updated_at = now
        if observation is not None:
            row.remote_number = observation.number
            row.evidence_digest = contract_digest(observation)
        await _audit(
            session,
            self._actor,
            f"delivery.pr.{state.value}",
            row.operation_id,
            {
                "mission_id": str(row.mission_id),
                "permit_id": str(row.permit_id),
                "pin_digest": row.pin_digest,
                "request_digest": row.request_digest,
                "remote_number": row.remote_number,
                "evidence_digest": row.evidence_digest,
                "source": "github_rest_pull_list" if observation is not None else None,
            },
        )
        return self._view(row)

    async def _prepare(self, pins, request, permit):
        async with self._sessions() as session, session.begin():
            global_row, local = await lock_authority(session, pins.tenant_id)
            row = await self._intent(session, pins.operation_id)
            if row is not None:
                if (
                    self._view(row).pins != pins
                    or row.permit_id != permit.permit_id
                    or row.request_digest != contract_digest(request)
                ):
                    raise PRDeliveryDenied("delivery_operation_reused")
                await self._check_recovery_scope(session, row, pins)
                return self._view(row)
            # One mission, even across plan changes: an ambiguous write cannot
            # be bypassed by allocating a new operation UUID or replanning.
            existing = await session.scalar(
                select(PRDeliveryIntent.operation_id).where(
                    PRDeliveryIntent.tenant_id == pins.tenant_id,
                    PRDeliveryIntent.mission_id == pins.mission_id,
                )
            )
            if existing is not None:
                raise PRDeliveryDenied("delivery_mission_already_has_intent")
            permit_row = await self._permit_row(session, pins, permit)
            now = await database_clock(session)
            if not (
                permit_row.state == "issued"
                and permit.issued_at <= now < permit.expires_at
                and permit_row.authority_epoch == effective_epoch(global_row, local)
            ):
                raise PRDeliveryDenied("delivery_permit_not_current")
            await self._check_mission(session, pins, request)
            row = PRDeliveryIntent(
                operation_id=pins.operation_id,
                tenant_id=pins.tenant_id,
                mission_id=pins.mission_id,
                plan_version=pins.plan_version,
                principal_id=self._actor.id,
                permit_id=permit.permit_id,
                request_digest=contract_digest(request),
                pin_digest=contract_digest(pins),
                pins=pins.model_dump(mode="json"),
                state=DeliveryState.PREPARED.value,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.flush()
            await _audit(
                session,
                self._actor,
                "delivery.pr.prepared",
                row.operation_id,
                {
                    "mission_id": str(row.mission_id),
                    "pin_digest": row.pin_digest,
                    "permit_id": str(row.permit_id),
                    "request_digest": row.request_digest,
                },
            )
            return self._view(row)

    async def _dispatch_boundary(self, pins, request, permit):
        async with self._sessions() as session, session.begin():
            global_row, local = await lock_authority(session, pins.tenant_id)
            row = await self._intent(session, pins.operation_id)
            permit_row = await self._permit_row(session, pins, permit)
            mission, warrant = await self._check_mission(session, pins, request)
            now = await database_clock(session)
            hold = await get_budget_reservation(
                session, tenant_id=pins.tenant_id, reservation_id=permit_row.budget_reservation_id
            )
            if not (
                row is not None
                and row.state == DeliveryState.PREPARED
                and self._view(row).pins == pins
                and row.permit_id == permit.permit_id
                and row.request_digest == contract_digest(request)
                and permit_row.state == "claimed"
                and permit_row.authority_epoch == effective_epoch(global_row, local)
                and warrant.valid_from <= now < warrant.expires_at
                and hold is not None
                and hold.status == ReservationStatus.STARTED
                and hold.claim_id == permit_row.id
                and hold.started_at is not None
                and now < hold.started_at + timedelta(seconds=hold.amount.seconds)
                and (
                    mission.started_at is None
                    or now
                    < mission.started_at
                    + timedelta(seconds=mission.spec.resources.max_elapsed_seconds)
                )
                and (self._fence is None or await self._fence.current(session))
            ):
                raise PRDeliveryDenied("delivery_dispatch_fenced")
            await self._record(session, row, DeliveryState.DISPATCHING)
            deadline = min(
                warrant.expires_at,
                hold.started_at + timedelta(seconds=hold.amount.seconds),
                mission.started_at + timedelta(seconds=mission.spec.resources.max_elapsed_seconds)
                if mission.started_at is not None
                else warrant.expires_at,
            )
            return max(0.0, (deadline - await database_clock(session)).total_seconds())

    async def _block_prepared(self, operation_id):
        async with self._sessions() as session, session.begin():
            await lock_authority(session, self._actor.tenant_id)
            row = await self._intent(session, operation_id)
            if row is None:
                raise PRDeliveryDenied("delivery_intent_unavailable")
            if row.state == DeliveryState.PREPARED:
                return await self._record(session, row, DeliveryState.BLOCKED)
            return self._view(row)

    async def dispatch(self, pins: PRDeliveryPins, request: ActionRequest, permit: ActionPermit):
        """One POST maximum. A process loss after boundary commit is ambiguous."""
        pins = PRDeliveryPins.model_validate(pins.model_dump(mode="python"))
        request = ActionRequest.model_validate(request.model_dump(mode="python"))
        permit = ActionPermit.model_validate(permit.model_dump(mode="python"))
        self._check_binding(pins, request, permit)
        view = await self._prepare(pins, request, permit)
        if view.state != DeliveryState.PREPARED:
            return await self.reconcile(pins.operation_id)
        store = self._store(pins.operation_id)
        # Exactly one caller can claim. Never dispatch based on a previously
        # claimed permit, including after a crash before the dispatch boundary.
        if not await GatewayAuthorizer(store).claim_for_execution(request, permit):
            raise PRDeliveryDenied("delivery_claim_denied")
        try:
            if self._publish_branch is not None:
                async with asyncio.timeout(20):
                    await self._publish_branch()
            else:
                async with asyncio.timeout(10):
                    await self._remote.preflight()
            if not await store.execution_current(permit):
                raise PRDeliveryDenied("delivery_execution_fenced")
            remaining = await self._dispatch_boundary(pins, request, permit)
        except Exception:
            # Commit may have succeeded before acknowledgement failed. The
            # block operation never rewinds a dispatching/uncertain intent.
            return await self._block_prepared(pins.operation_id)
        try:
            if remaining > 0:
                async with asyncio.timeout(min(3.0, remaining)):
                    await self._remote.create_once()
        except Exception:
            # HTTP error, dropped response, malformed response: unknown effect.
            # No POST retry, regardless of what reconciliation can currently see.
            pass
        return await self.reconcile(pins.operation_id)

    async def reconcile(self, operation_id: UUID):
        """Only the original authenticated principal can reconcile its intent.

        Read-only recovery does not need a fresh write permit and remains useful
        following revocation. The remote adapter is bound to the same pins.
        """
        async with self._sessions() as session, session.begin():
            await lock_authority(session, self._actor.tenant_id)
            row = await self._intent(session, operation_id)
            if row is None:
                raise PRDeliveryDenied("delivery_intent_unavailable")
            view = self._view(row)
            if view.pins != self._remote.pins:
                raise PRDeliveryDenied("delivery_remote_scope_mismatch")
            await self._check_recovery_scope(session, row, view.pins)
            if view.state not in {DeliveryState.DISPATCHING, DeliveryState.UNCERTAIN}:
                return view
        try:
            async with asyncio.timeout(10):
                observation = await self._remote.find()
            if observation is not None:
                observation = PRObservation.model_validate(observation.model_dump(mode="python"))
                pins = view.pins
                if not (
                    observation.repository_id == pins.repository_id
                    and observation.head_commit == pins.head_commit
                    and observation.base_commit == pins.target.base_commit
                    and observation.head_branch == pins.target.branch
                    and observation.base_branch == pins.target.base_branch
                    and observation.marker == pins.marker
                ):
                    observation = None
        except Exception:
            observation = None
        async with self._sessions() as session, session.begin():
            await lock_authority(session, self._actor.tenant_id)
            row = await self._intent(session, operation_id)
            if row is None or self._view(row).pins != view.pins:
                raise PRDeliveryDenied("delivery_intent_unavailable")
            await self._check_recovery_scope(session, row, view.pins)
            if row.state not in {DeliveryState.DISPATCHING, DeliveryState.UNCERTAIN}:
                return self._view(row)
            if observation is not None:
                return await self._record(session, row, DeliveryState.OBSERVED, observation)
            if row.state == DeliveryState.DISPATCHING:
                return await self._record(session, row, DeliveryState.UNCERTAIN)
            return self._view(row)
