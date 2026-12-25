"""Durable provider administration and runtime grant lookup.

Probe execution is an explicit operator-installed boundary, not a URL/secret
resolution API. The probe request is recorded before dispatch and is never
automatically replayed after an uncertain result.
"""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from uuid import UUID, uuid4, uuid5

from aeo_contracts.governance import Principal, PrincipalType, WarrantStatus, contract_digest
from aeo_contracts.missions import MissionState
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.providers import (
    ProbeReason,
    ProviderProbeResult,
    ProviderProfile,
    parse_provider_profile,
)
from aeo_contracts.runtime import ApprovedProvider, InvocationGrant, RuntimeBinding
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import (
    ADMIN_ROLES,
    AuthorityError,
    AuthorityErrorCode,
    _audit,
    _invalidate_tenant,
    active_member_role,
    active_mission_warrant,
    database_clock,
    effective_epoch,
    lock_authority,
    require_transaction,
)
from aeo_platform.models import AuditEvent
from aeo_platform.portfolio import _current_config, _scheduler_actor, get_resource_lease
from aeo_platform.provider_models import (
    ProviderCurrent,
    ProviderGrantRecord,
    ProviderProbeAttempt,
    ProviderProfileVersion,
)
from aeo_platform.provider_probe import ProviderProbe


class ProviderSetupOperation(StrEnum):
    CREATE = "provider.create"
    REVISE = "provider.revise"


async def record_provider_profile_denial(
    session: AsyncSession, *, actor: Principal, operation: ProviderSetupOperation
) -> bool:
    """Record only attributable validation failures, never submitted profile data.

    The caller owns a fresh transaction after any rejected mutation has rolled
    back. The membership lookup locks the active user, organization and
    membership rows; this is attribution, not permission to configure providers.
    """
    require_transaction(session)
    if not isinstance(operation, ProviderSetupOperation):
        raise ValueError("Invalid provider setup operation")
    if actor.type is not PrincipalType.HUMAN_USER or (
        await active_member_role(session, actor.tenant_id, actor.id) is None
    ):
        return False
    attempt_id = uuid4()
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=actor.tenant_id,
            actor=f"{actor.type.value}:{actor.id}",
            action="provider.profile.denied",
            resource_type="governance",
            resource_id=str(attempt_id),
            correlation_id=attempt_id,
            outcome="denied",
            reason_code=ProbeReason.INVALID_PROFILE.value,
            details={"operation": operation.value},
        )
    )
    await session.flush()
    return True


_SSRF_DENIALS = frozenset(
    {ProbeReason.ENDPOINT_DENIED, ProbeReason.UNSAFE_ADDRESS, ProbeReason.REDIRECT_DENIED}
)


async def _record_probe_completion(session, actor, attempt_id, profile, result):
    # Retain the existing completion event/receipt semantics, but distinguish
    # SSRF policy denials from an ordinary completed probe. Never include the
    # URL, DNS answers, credential, secret refs or even the submitted name.
    denied = result.reason in _SSRF_DENIALS
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=actor.tenant_id,
            actor=f"{actor.type.value}:{actor.id}",
            action="provider.probe.completed",
            resource_type="governance",
            resource_id=str(attempt_id),
            correlation_id=attempt_id,
            outcome="denied" if denied else "recorded",
            reason_code=result.reason.value if denied else None,
            details={
                "version": profile.version,
                "profile_digest": contract_digest(profile),
                "reason": result.reason.value,
            },
        )
    )
    await session.flush()


async def _admin(session: AsyncSession, actor: Principal):
    global_row, local = await lock_authority(session, actor.tenant_id)
    if actor.type is not PrincipalType.HUMAN_USER or (
        await active_member_role(session, actor.tenant_id, actor.id) not in ADMIN_ROLES
    ):
        raise AuthorityError(AuthorityErrorCode.DENIED)
    return global_row, local


async def _current(session, tenant_id, provider_id):
    row = await session.get(ProviderCurrent, (tenant_id, provider_id))
    if row is None:
        raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
    version = await session.get(ProviderProfileVersion, (tenant_id, provider_id, row.version))
    if version is None:
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
    try:
        profile = parse_provider_profile(version.profile)
    except ValueError:
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE) from None
    if (
        profile.tenant_id != tenant_id
        or profile.id != provider_id
        or profile.version != row.version
        or contract_digest(profile) != version.digest
    ):
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
    return row, profile


async def _latest_probe(session, profile):
    return await session.scalar(
        select(ProviderProbeAttempt)
        .where(
            ProviderProbeAttempt.tenant_id == profile.tenant_id,
            ProviderProbeAttempt.provider_id == profile.id,
            ProviderProbeAttempt.profile_version == profile.version,
        )
        .order_by(ProviderProbeAttempt.started_at.desc(), ProviderProbeAttempt.id.desc())
        .limit(1)
    )


def _receipt(row):
    if row is None:
        return None
    return {
        "operation_id": str(row.operation_id),
        "started_at": row.started_at.isoformat(),
        "state": "completed" if row.completed_at else "dispatch_uncertain",
        "result": row.result,
    }


async def _view(session, row, profile):
    # Do not reveal vault references or provider host configuration in responses.
    return {
        "id": profile.id,
        "version": profile.version,
        "model": profile.model,
        "transport": profile.transport,
        "timeout_seconds": profile.timeout_seconds,
        "profile_digest": contract_digest(profile),
        "secret_refs_configured": True,
        "revoked": row.revoked,
        "last_probe": _receipt(await _latest_probe(session, profile)),
    }


async def get_provider(session, *, actor, provider_id):
    await _admin(session, actor)
    return await _view(session, *await _current(session, actor.tenant_id, provider_id))


async def list_providers(session, *, actor):
    await _admin(session, actor)
    names = await session.scalars(
        select(ProviderCurrent.provider_id)
        .where(ProviderCurrent.tenant_id == actor.tenant_id)
        .order_by(ProviderCurrent.provider_id)
        .limit(100)
    )
    return [await _view(session, *await _current(session, actor.tenant_id, name)) for name in names]


async def publish_provider(session, *, actor, profile: ProviderProfile, expected_version: int):
    await _admin(session, actor)
    profile = parse_provider_profile(profile)
    if profile.tenant_id != actor.tenant_id or profile.version != expected_version + 1:
        raise AuthorityError(AuthorityErrorCode.INVALID)
    row = await session.get(ProviderCurrent, (actor.tenant_id, profile.id))
    if (row.version if row else 0) != expected_version:
        raise AuthorityError(AuthorityErrorCode.STALE)
    if row is None:
        count = await session.scalar(
            select(func.count())
            .select_from(ProviderCurrent)
            .where(ProviderCurrent.tenant_id == actor.tenant_id)
        )
        if count >= 100:
            raise AuthorityError(AuthorityErrorCode.CONFLICT)
    now = await database_clock(session)
    session.add(
        ProviderProfileVersion(
            tenant_id=actor.tenant_id,
            provider_id=profile.id,
            version=profile.version,
            profile=profile.model_dump(mode="json"),
            digest=contract_digest(profile),
            actor_id=actor.id,
            created_at=now,
        )
    )
    await session.flush()
    if row is None:
        row = ProviderCurrent(
            tenant_id=actor.tenant_id,
            provider_id=profile.id,
            version=profile.version,
            revoked=False,
        )
        session.add(row)
    else:
        row.version = profile.version
        row.revoked = False
        await session.flush()
        await _invalidate_tenant(session, actor.tenant_id)
    await session.flush()
    await _audit(
        session,
        actor,
        "provider.profile.published",
        uuid4(),
        {
            "provider_id": profile.id,
            "version": profile.version,
            "profile_digest": contract_digest(profile),
        },
    )
    return await _view(session, row, profile)


async def revoke_provider(session, *, actor, provider_id, expected_version):
    await _admin(session, actor)
    row, profile = await _current(session, actor.tenant_id, provider_id)
    if row.version != expected_version:
        raise AuthorityError(AuthorityErrorCode.STALE)
    if not row.revoked:
        row.revoked = True
        await session.flush()
        await _invalidate_tenant(session, actor.tenant_id)
        await _audit(
            session,
            actor,
            "provider.profile.revoked",
            uuid4(),
            {
                "provider_id": provider_id,
                "version": profile.version,
            },
        )
    return await _view(session, row, profile)


def _verified_result(attempt, profile, now):
    if attempt is None or attempt.completed_at is None or not attempt.result:
        return None
    try:
        result = ProviderProbeResult.model_validate(attempt.result)
    except ValidationError:
        return None
    if (
        not result.passed
        or result.tenant_id != profile.tenant_id
        or result.profile_id != profile.id
        or result.profile_version != profile.version
        or not now - timedelta(hours=24) <= result.tested_at <= now
    ):
        return None
    return result


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizedProbeRunner:
    """Deployment-installed synthetic probe budget, keyed by exact profile digest.

    The deployer must provision a separately capped provider account. This
    application caps requests but cannot attest the provider invoice.
    """

    sessions: async_sessionmaker[AsyncSession]
    probe: ProviderProbe
    approved_profiles: frozenset[str]
    max_daily_requests: int = 1

    def __post_init__(self):
        if type(self.max_daily_requests) is not int or not 1 <= self.max_daily_requests <= 10:
            raise ValueError("Invalid probe request cap")

    async def run(self, *, actor: Principal, provider_id: str, version: int, operation_id: UUID):
        async with self.sessions() as session, session.begin():
            await _admin(session, actor)
            row, profile = await _current(session, actor.tenant_id, provider_id)
            existing = await session.scalar(
                select(ProviderProbeAttempt).where(
                    ProviderProbeAttempt.tenant_id == actor.tenant_id,
                    ProviderProbeAttempt.operation_id == operation_id,
                )
            )
            if existing is not None:
                if (
                    existing.actor_id != actor.id
                    or existing.provider_id != provider_id
                    or existing.profile_version != version
                ):
                    raise AuthorityError(AuthorityErrorCode.CONFLICT)
                return _receipt(existing)
            if row.revoked or row.version != version:
                raise AuthorityError(AuthorityErrorCode.STALE)
            if contract_digest(profile) not in self.approved_profiles:
                raise AuthorityError(AuthorityErrorCode.DENIED)
            now = await database_clock(session)
            count = await session.scalar(
                select(func.count())
                .select_from(ProviderProbeAttempt)
                .where(
                    ProviderProbeAttempt.tenant_id == actor.tenant_id,
                    ProviderProbeAttempt.started_at >= now - timedelta(hours=24),
                )
            )
            prior = await _latest_probe(session, profile)
            # No automatic retry after crash/unknown external completion.
            if count >= self.max_daily_requests or (
                prior is not None and prior.completed_at is None
            ):
                raise AuthorityError(AuthorityErrorCode.CONFLICT)
            attempt_id = uuid4()
            session.add(
                ProviderProbeAttempt(
                    id=attempt_id,
                    tenant_id=actor.tenant_id,
                    provider_id=provider_id,
                    profile_version=version,
                    operation_id=operation_id,
                    actor_id=actor.id,
                    started_at=now,
                )
            )
            await _audit(
                session,
                actor,
                "provider.probe.intent",
                attempt_id,
                {
                    "version": version,
                    "profile_digest": contract_digest(profile),
                },
            )
        # Re-check current version and membership immediately before dispatch.
        # Already dispatched remote work cannot be unsent by revocation.
        async with self.sessions() as session, session.begin():
            await _admin(session, actor)
            row, fresh = await _current(session, actor.tenant_id, provider_id)
            if row.revoked or fresh != profile:
                raise AuthorityError(AuthorityErrorCode.STALE)
        result = await self.probe.probe(profile)
        if (
            result.tenant_id != actor.tenant_id
            or result.profile_id != provider_id
            or result.profile_version != version
        ):
            raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
        async with self.sessions() as session, session.begin():
            await lock_authority(session, actor.tenant_id)
            attempt = await session.get(ProviderProbeAttempt, attempt_id)
            if attempt is None or attempt.completed_at is not None:
                raise AuthorityError(AuthorityErrorCode.CONFLICT)
            attempt.completed_at = await database_clock(session)
            attempt.result = result.model_dump(mode="json")
            await _record_probe_completion(session, actor, attempt_id, profile, result)
            return _receipt(attempt)


async def publish_invocation_grant(session, *, actor, provider_id, grant: InvocationGrant):
    global_row, local = await _admin(session, actor)
    row, profile = await _current(session, actor.tenant_id, provider_id)
    grant = InvocationGrant.model_validate(grant.model_dump(mode="python"))
    now = await database_clock(session)
    probe = _verified_result(await _latest_probe(session, profile), profile, now)
    mission, warrant = await active_mission_warrant(session, actor.tenant_id, grant.mission_id)
    if (
        row.revoked
        or probe is None
        or mission is None
        or warrant is None
        or mission.state
        not in {MissionState.APPROVED, MissionState.RESERVING, MissionState.PLANNING}
        or warrant.status is not WarrantStatus.ACTIVE
        or warrant.policy_version != local.policy_version
        or not warrant.valid_from <= now < warrant.expires_at
        or grant.tenant_id != actor.tenant_id
        or grant.asset_id != mission.spec.target.asset_id
        or grant.principal_id != warrant.principal.id
        or grant.authority_epoch != effective_epoch(global_row, local)
        or grant.profile_digest != contract_digest(profile)
        or not now < grant.expires_at <= warrant.expires_at
        or not set(grant.allowed_data_classes) <= set(warrant.scope.data_classes)
        or not grant.contract_approved
        or grant.max_cost_microusd_per_request > mission.spec.resources.max_cost_microusd
        or grant.max_model_requests > mission.spec.resources.max_model_requests
        or grant.max_steps > mission.spec.resources.max_steps
        or grant.max_elapsed_seconds > mission.spec.resources.max_elapsed_seconds
    ):
        raise AuthorityError(AuthorityErrorCode.DENIED)
    approved = ApprovedProvider(profile=profile, probe=probe, grant=grant)
    existing = await session.scalar(
        select(ProviderGrantRecord).where(
            ProviderGrantRecord.tenant_id == actor.tenant_id,
            ProviderGrantRecord.mission_id == grant.mission_id,
            ProviderGrantRecord.provider_id == provider_id,
            ProviderGrantRecord.profile_version == profile.version,
            ProviderGrantRecord.authority_epoch == grant.authority_epoch,
        )
    )
    digest = contract_digest(grant)
    if existing is not None:
        if existing.digest != digest:
            raise AuthorityError(AuthorityErrorCode.CONFLICT)
        return {"id": str(existing.id), "grant_digest": digest}
    identity = uuid4()
    session.add(
        ProviderGrantRecord(
            id=identity,
            tenant_id=actor.tenant_id,
            mission_id=grant.mission_id,
            provider_id=provider_id,
            profile_version=profile.version,
            authority_epoch=grant.authority_epoch,
            grant=grant.model_dump(mode="json"),
            digest=digest,
            actor_id=actor.id,
            created_at=now,
        )
    )
    await _audit(
        session,
        actor,
        "provider.grant.published",
        identity,
        {
            "provider_id": provider_id,
            "mission_id": str(grant.mission_id),
            "grant_digest": digest,
            "approval_digest": contract_digest(approved),
        },
    )
    return {"id": str(identity), "grant_digest": digest}


class PostgresProviderRegistry:
    """ProviderGrantSource for NativeRuntime. Recheck profile and current epoch."""

    async def preview_approved(
        self, session: AsyncSession, *, coordinator: Principal, mission_id: UUID, provider_id: str
    ) -> RuntimeBinding:
        """Read durable provider readiness for scheduling only; no executable lease."""
        if coordinator.type is not PrincipalType.SERVICE_WORKER:
            raise AuthorityError(AuthorityErrorCode.DENIED)
        global_row, local = await lock_authority(session, coordinator.tenant_id)
        _, config = await _current_config(session, coordinator.tenant_id)
        await _scheduler_actor(session, coordinator, config)
        mission, warrant = await active_mission_warrant(session, coordinator.tenant_id, mission_id)
        row, profile = await _current(session, coordinator.tenant_id, provider_id)
        now = await database_clock(session)
        epoch = effective_epoch(global_row, local)
        if (
            mission is None
            or warrant is None
            or mission.state is not MissionState.APPROVED
            or warrant.status is not WarrantStatus.ACTIVE
            or warrant.principal.id == coordinator.id
            or warrant.policy_version != local.policy_version
            or not warrant.valid_from <= now < warrant.expires_at
            or row.revoked
        ):
            raise AuthorityError(AuthorityErrorCode.DENIED)
        binding = RuntimeBinding(
            run_id=uuid5(mission_id, f"admission:{mission.current_plan_version}:{epoch}"),
            mission_id=mission_id,
            goal_id=mission.spec.goal_id,
            goal_version=mission.spec.goal_version,
            asset_id=mission.spec.target.asset_id,
            principal=warrant.principal,
            plan_version=mission.current_plan_version,
            warrant_version=warrant.version,
            policy_version=warrant.policy_version,
            authority_epoch=epoch,
            provider_id=profile.id,
            provider_version=profile.version,
            profile_digest=contract_digest(profile),
        )
        if await self.resolve(session, binding) is None:
            raise AuthorityError(AuthorityErrorCode.DENIED)
        return binding

    async def bind_allocated(
        self, session: AsyncSession, *, coordinator: Principal, lease_id: UUID, provider_id: str
    ) -> RuntimeBinding:
        """Resolve exact durable pins for a configured provider, never an implicit fallback.

        This does not claim the allocation, reserve money or issue credentials.
        The starter must atomically claim and recheck all pins before dispatch.
        """
        return await self._bind_lease(session, coordinator, lease_id, provider_id, active=False)

    async def bind_executing(
        self, session, *, coordinator, lease_id, provider_id
    ) -> RuntimeBinding:
        return await self._bind_lease(session, coordinator, lease_id, provider_id, active=True)

    async def _bind_lease(self, session, coordinator, lease_id, provider_id, *, active):
        if coordinator.type is not PrincipalType.SERVICE_WORKER:
            raise AuthorityError(AuthorityErrorCode.DENIED)
        global_row, local = await lock_authority(session, coordinator.tenant_id)
        lease = await get_resource_lease(session, actor=coordinator, lease_id=lease_id)
        mission, warrant = await active_mission_warrant(
            session, coordinator.tenant_id, lease.mission_id
        )
        row, profile = await _current(session, coordinator.tenant_id, provider_id)
        now = await database_clock(session)
        if (
            lease.state is not (LeaseState.ACTIVE if active else LeaseState.ALLOCATED)
            or coordinator.id == lease.principal.id
            or now >= min(lease.expires_at, lease.hard_deadline)
            or effective_epoch(global_row, local) != lease.authority_epoch
            or mission is None
            or warrant is None
            or mission.state is not (MissionState.EXECUTING if active else MissionState.RESERVING)
            or mission.current_plan_version != lease.plan_version
            or contract_digest(warrant) != lease.warrant_digest
            or warrant.principal != lease.principal
            or warrant.policy_version != local.policy_version
            or warrant.status is not WarrantStatus.ACTIVE
            or not warrant.valid_from <= now < warrant.expires_at
            or mission.spec.goal_id != lease.goal_id
            or mission.spec.target.asset_id != lease.asset_id
            or row.revoked
        ):
            raise AuthorityError(AuthorityErrorCode.DENIED)
        binding = RuntimeBinding(
            run_id=uuid5(lease.id, f"runtime:{lease.fence}"),
            mission_id=mission.spec.id,
            goal_id=mission.spec.goal_id,
            goal_version=mission.spec.goal_version,
            asset_id=lease.asset_id,
            principal=lease.principal,
            plan_version=lease.plan_version,
            warrant_version=warrant.version,
            policy_version=warrant.policy_version,
            authority_epoch=lease.authority_epoch,
            provider_id=profile.id,
            provider_version=profile.version,
            profile_digest=contract_digest(profile),
            resource_lease_id=lease.id,
            resource_lease_fence=lease.fence,
        )
        if await self.resolve(session, binding) is None:
            raise AuthorityError(AuthorityErrorCode.DENIED)
        return binding

    async def resolve(
        self, session: AsyncSession, binding: RuntimeBinding
    ) -> ApprovedProvider | None:
        try:
            global_row, local = await lock_authority(session, binding.tenant_id)
            row, profile = await _current(session, binding.tenant_id, binding.provider_id)
            if (
                row.revoked
                or profile.version != binding.provider_version
                or contract_digest(profile) != binding.profile_digest
                or effective_epoch(global_row, local) != binding.authority_epoch
            ):
                return None
            now = await database_clock(session)
            probe = _verified_result(await _latest_probe(session, profile), profile, now)
            record = await session.scalar(
                select(ProviderGrantRecord).where(
                    ProviderGrantRecord.tenant_id == binding.tenant_id,
                    ProviderGrantRecord.mission_id == binding.mission_id,
                    ProviderGrantRecord.provider_id == binding.provider_id,
                    ProviderGrantRecord.profile_version == binding.provider_version,
                    ProviderGrantRecord.authority_epoch == binding.authority_epoch,
                )
            )
            if probe is None or record is None:
                return None
            grant = InvocationGrant.model_validate(record.grant)
            if (
                contract_digest(grant) != record.digest
                or grant.expires_at <= now
                or grant.tenant_id != binding.tenant_id
                or grant.mission_id != binding.mission_id
                or grant.asset_id != binding.asset_id
                or grant.principal_id != binding.principal.id
                or grant.authority_epoch != binding.authority_epoch
            ):
                return None
            return ApprovedProvider(profile=profile, probe=probe, grant=grant)
        except (AuthorityError, ValidationError):
            return None
