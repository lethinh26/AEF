"""Live mission/provider authorization and tenant-bound credential broker."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from aeo_contracts.governance import (
    ControlMode,
    DataClass,
    DecisionOutcome,
    EligibilityRequest,
    PolicySnapshot,
    PrincipalType,
    WarrantStatus,
    contract_digest,
    is_current,
)
from aeo_contracts.missions import MissionState, MissionView
from aeo_contracts.runtime import ApprovedProvider, RuntimeBinding, RuntimeReason
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.governance import evaluate_eligibility
from aeo_platform.missions import get_mission
from aeo_platform.models import Goal, Organization
from aeo_platform.portfolio import resource_lease_current
from aeo_platform.provider_probe import SecretResolver
from aeo_platform.provider_transport import (
    DNSResolver,
    PinnedEndpoint,
    pin_endpoint,
    valid_credential,
    validate_endpoint,
)


class RuntimeDenied(Exception):
    def __init__(self, reason: RuntimeReason):
        self.reason = reason
        super().__init__(reason.value)


class RuntimePolicySource(Protocol):
    """Protected policy/provider store adapter; no model-provided facts.

    Read current policy, actor, ACL, controls, provider registration, probe
    and data-contract grant under the same tenant-first transaction.
    """

    async def load(
        self,
        session: AsyncSession,
        binding: RuntimeBinding,
    ) -> tuple[PolicySnapshot, ApprovedProvider] | None: ...


class SnapshotLoader(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        *,
        actor,
        mission_id,
    ) -> tuple[MissionView, PolicySnapshot] | None: ...


class ProviderGrantSource(Protocol):
    async def resolve(
        self,
        session: AsyncSession,
        binding: RuntimeBinding,
    ) -> ApprovedProvider | None: ...


@dataclass(frozen=True, slots=True, repr=False)
class ProtectedProviderRegistry:
    """Explicit operator-installed grants; no implicit/default provider access.

    A live durable provider management adapter can implement ProviderGrantSource
    instead. Authority epoch changes invalidate old grants even with this snapshot.
    """

    grants: tuple[ApprovedProvider, ...]

    def __post_init__(self):
        if type(self.grants) is not tuple or len(self.grants) > 10000:
            raise ValueError("Invalid provider grant registry")
        rows = tuple(
            ApprovedProvider.model_validate(row.model_dump(mode="python")) for row in self.grants
        )
        keys = {(row.grant.tenant_id, row.grant.mission_id, row.profile.id) for row in rows}
        if len(keys) != len(rows):
            raise ValueError("Duplicate current provider grant")
        object.__setattr__(self, "grants", rows)

    async def resolve(
        self, session: AsyncSession, binding: RuntimeBinding
    ) -> ApprovedProvider | None:
        return next(
            (
                row
                for row in self.grants
                if row.grant.tenant_id == binding.tenant_id
                and row.grant.mission_id == binding.mission_id
                and row.profile.id == binding.provider_id
                and row.profile.version == binding.provider_version
                and row.grant.profile_digest == binding.profile_digest
            ),
            None,
        )


@dataclass(frozen=True, slots=True, repr=False)
class LiveRuntimePolicySource:
    """Compose the durable governance snapshot loader and protected grants."""

    load_runtime_snapshot: SnapshotLoader
    providers: ProviderGrantSource
    require_resource_lease: bool = False

    async def load(self, session: AsyncSession, binding: RuntimeBinding):
        if self.require_resource_lease or binding.resource_lease_id is not None:
            if not await ResourceLeaseFence(binding).current(session):
                return None
        state = await self.load_runtime_snapshot(
            session,
            actor=binding.principal,
            mission_id=binding.mission_id,
        )
        if state is None:
            return None
        mission, snapshot = state
        if mission.spec.id != binding.mission_id or mission.spec.tenant_id != binding.tenant_id:
            return None
        provider = await self.providers.resolve(session, binding)
        return (snapshot, provider) if provider is not None else None


@dataclass(frozen=True, slots=True, repr=False)
class ResourceLeaseFence:
    """Check persisted scheduler ownership in the same admission transaction."""

    binding: RuntimeBinding

    async def current(self, session: AsyncSession) -> bool:
        binding = self.binding
        if binding.resource_lease_id is None or binding.resource_lease_fence is None:
            return False
        return await resource_lease_current(
            session,
            actor=binding.principal,
            mission_id=binding.mission_id,
            lease_id=binding.resource_lease_id,
            fence=binding.resource_lease_fence,
        )


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeAccess:
    mission: MissionView
    provider: ApprovedProvider
    deadline: datetime
    asset_data_class: DataClass

    @property
    def grant_digest(self) -> str:
        return contract_digest(self.provider)


def validate_access(
    binding: RuntimeBinding,
    mission: MissionView,
    snapshot: PolicySnapshot,
    provider: ApprovedProvider,
    *,
    now: datetime,
) -> RuntimeAccess:
    """Shared deterministic gate for actual DB-backed mission and policy records."""
    try:
        # Revalidate copies constructed by the adapter without validation.
        mission = MissionView.model_validate(mission.model_dump(mode="python"))
        snapshot = PolicySnapshot.model_validate(snapshot.model_dump(mode="python"))
        provider = ApprovedProvider.model_validate(provider.model_dump(mode="python"))
    except Exception:
        raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED) from None
    spec, warrant, profile, grant = mission.spec, mission.warrant, provider.profile, provider.grant
    if (
        binding.principal.type not in (PrincipalType.AGENT_RUN, PrincipalType.SERVICE_WORKER)
        or mission.state != MissionState.EXECUTING
        or mission.started_at is None
        or warrant is None
        or warrant.status != WarrantStatus.ACTIVE
        or warrant != snapshot.warrant
        or spec.tenant_id != binding.tenant_id
        or spec.id != binding.mission_id
        or spec.goal_id != binding.goal_id
        or spec.goal_version != binding.goal_version
        or spec.target.asset_id != binding.asset_id
        or warrant.id != binding.mission_id
        or warrant.tenant_id != binding.tenant_id
        or warrant.goal_id != binding.goal_id
        or warrant.goal_version != binding.goal_version
        or warrant.principal != binding.principal
        or snapshot.authenticated_principal != binding.principal
        or warrant.version != binding.warrant_version
        or warrant.plan_version != binding.plan_version
        or mission.current_plan_version != binding.plan_version
        or warrant.policy_version != binding.policy_version
        or snapshot.policy_version != binding.policy_version
        or snapshot.authority_epoch != binding.authority_epoch
        or snapshot.asset_acl.asset_id != binding.asset_id
        or warrant.scope.asset_ids != (binding.asset_id,)
        or warrant.base_commit != spec.target.base_commit
        or warrant.branch != spec.target.branch
        or warrant.base_branch != spec.target.base_branch
        or not is_current(warrant.valid_from, warrant.expires_at, now)
        or profile.tenant_id != binding.tenant_id
        or profile.id != binding.provider_id
        or profile.version != binding.provider_version
        or contract_digest(profile) != binding.profile_digest
        or grant.tenant_id != binding.tenant_id
        or grant.mission_id != binding.mission_id
        or grant.asset_id != binding.asset_id
        or grant.principal_id != binding.principal.id
        or grant.authority_epoch != binding.authority_epoch
        or grant.profile_digest != binding.profile_digest
        or not grant.contract_approved
        or now >= grant.expires_at
        or not set(grant.allowed_data_classes) <= set(warrant.scope.data_classes)
        or snapshot.asset_acl.data_class not in grant.allowed_data_classes
        or not snapshot.charter.source_fresh
        or not now - timedelta(hours=24) <= provider.probe.tested_at <= now
        or mission.started_at > now
    ):
        raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
    # Reuse the governance evaluator for live scope narrowing, membership,
    # charter/ACL/risk constraints. Provider egress additionally treats every
    # matching control (including FREEZE_WRITE) as a hard stop.
    decision = evaluate_eligibility(
        EligibilityRequest(
            principal=binding.principal,
            proposed_warrant=warrant.model_copy(update={"status": WarrantStatus.PROPOSED}),
        ),
        snapshot,
        now=now,
    )
    if decision.outcome != DecisionOutcome.ALLOW:
        raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
    for control in snapshot.controls:
        scope = control.scope
        if (
            control.mode in set(ControlMode)
            and (scope.tenant_id is None or scope.tenant_id == binding.tenant_id)
            and (scope.goal_id is None or scope.goal_id == binding.goal_id)
            and (scope.mission_id is None or scope.mission_id == binding.mission_id)
            and (scope.asset_id is None or scope.asset_id == binding.asset_id)
            and (scope.principal_id is None or scope.principal_id == binding.principal.id)
        ):
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
    deadline = min(
        warrant.expires_at,
        grant.expires_at,
        mission.started_at
        + timedelta(
            seconds=min(
                spec.resources.max_elapsed_seconds,
                grant.max_elapsed_seconds,
            )
        ),
    )
    if deadline <= now:
        raise RuntimeDenied(RuntimeReason.TIMEOUT)
    return RuntimeAccess(mission, provider, deadline, snapshot.asset_acl.data_class)


@dataclass(frozen=True, slots=True, repr=False)
class PostgresRuntimeAuthority:
    sessions: async_sessionmaker[AsyncSession]
    policy: RuntimePolicySource

    async def check_in_transaction(
        self,
        session: AsyncSession,
        binding: RuntimeBinding,
    ) -> RuntimeAccess:
        # The durable policy loader takes global/tenant authority locks first.
        # Keep those locks through the caller's budget claim and intent audit.
        state = await self.policy.load(session, binding)
        if state is None:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
        tenant = await session.scalar(
            select(Organization.id)
            .where(
                Organization.id == binding.tenant_id,
                Organization.status == "active",
            )
            .with_for_update(key_share=True)
        )
        if tenant is None:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
        goal = await session.scalar(
            select(Goal.id)
            .where(
                Goal.id == binding.goal_id,
                Goal.tenant_id == binding.tenant_id,
                Goal.current_version == binding.goal_version,
                Goal.status == "active",
            )
            .with_for_update(read=True)
        )
        if goal is None:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
        mission = await get_mission(
            session, tenant_id=binding.tenant_id, mission_id=binding.mission_id
        )
        if mission is None:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
        snapshot, provider = state
        return validate_access(binding, mission, snapshot, provider, now=datetime.now(UTC))

    async def check(self, binding: RuntimeBinding) -> RuntimeAccess:
        try:
            async with self.sessions() as session, session.begin():
                return await self.check_in_transaction(session, binding)
        except RuntimeDenied:
            raise
        except Exception:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED) from None


@dataclass(frozen=True, slots=True, repr=False)
class ProviderCredentialLease:
    binding_digest: str
    grant_digest: str
    target: PinnedEndpoint = field(repr=False)
    credential: SecretStr = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class TenantProviderBroker:
    """Short-lived in-process leases; no secret cache, token return to agent or env fallback."""

    authority: PostgresRuntimeAuthority
    secrets: SecretResolver
    dns: DNSResolver

    async def _resolve(self, binding, reference):
        value = await self.secrets.resolve(binding.tenant_id, reference)
        if not isinstance(value, SecretStr):
            raise RuntimeDenied(RuntimeReason.CREDENTIAL_DENIED)
        return value

    async def acquire(
        self, binding: RuntimeBinding, access: RuntimeAccess
    ) -> ProviderCredentialLease:
        try:
            fresh = await self.authority.check(binding)
            if fresh.grant_digest != access.grant_digest:
                raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
            profile = fresh.provider.profile
            base = await self._resolve(binding, profile.base_url_secret_ref)
            target = await pin_endpoint(
                validate_endpoint(base, profile.outbound_hosts_allowlist), self.dns
            )
            # Re-check revocation and profile identity before obtaining bearer.
            current = await self.authority.check(binding)
            if current.grant_digest != fresh.grant_digest:
                raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
            credential = await self._resolve(binding, profile.api_key_secret_ref)
            if not valid_credential(credential):
                raise RuntimeDenied(RuntimeReason.CREDENTIAL_DENIED)
            return ProviderCredentialLease(
                binding_digest=contract_digest(binding),
                grant_digest=fresh.grant_digest,
                target=target,
                credential=credential,
                expires_at=min(current.deadline, datetime.now(UTC) + timedelta(seconds=30)),
            )
        except RuntimeDenied:
            raise
        except TimeoutError:
            raise
        except Exception:
            raise RuntimeDenied(RuntimeReason.CREDENTIAL_DENIED) from None

    @staticmethod
    def validate_lease(
        lease: ProviderCredentialLease, binding: RuntimeBinding, access: RuntimeAccess
    ):
        if (
            lease.binding_digest != contract_digest(binding)
            or lease.grant_digest != access.grant_digest
            or datetime.now(UTC) >= lease.expires_at
        ):
            raise RuntimeDenied(RuntimeReason.CREDENTIAL_DENIED)
