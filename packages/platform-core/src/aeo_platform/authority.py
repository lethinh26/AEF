"""Durable PDP authority and authenticated human administration.

All caller-transaction operations require trusted, authenticated actors.
No connector, provider credential, model or network execution is present.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from aeo_contracts.authority import (
    ApprovalDecisionResult,
    AuthorityPolicy,
    AuthorityStatus,
    EligibilityAuthorization,
    PendingApproval,
)
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    DRAFT_ACTIONS,
    ActionKind,
    ApprovalRecord,
    AssetACL,
    AutonomyLevel,
    Charter,
    ControlMode,
    ControlScope,
    DecisionOutcome,
    EligibilityRequest,
    Environment,
    GovernanceControl,
    PolicyDecision,
    PolicySnapshot,
    Principal,
    PrincipalType,
    RiskClass,
    ScopeGrant,
    Warrant,
    WarrantStatus,
    contract_digest,
)
from aeo_contracts.missions import DeliveryKind, MissionState
from pydantic import ValidationError
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.authority_models import (
    AuthorityApproval,
    AuthorityControl,
    AuthorityDecision,
    AuthorityPermit,
    AuthorityPolicyVersion,
    AuthorityWarrant,
    GlobalAuthority,
    PlatformAdmin,
    TenantAuthority,
)
from aeo_platform.goal_models import GoalVersion
from aeo_platform.goals import goal_health
from aeo_platform.governance import evaluate_eligibility
from aeo_platform.mission_lifecycle import MissionError, _validate_warrant
from aeo_platform.missions import get_mission
from aeo_platform.models import Asset, AuditEvent, Goal, Organization

ADMIN_ROLES = frozenset({"admin", "security_admin"})
READ_ACL = frozenset({"read", "repo_read", "observe"})
APPROVAL_ACL = frozenset({"approve", "repo_approve"})
ACTION_ACL = {
    ActionKind.READ_CODE: READ_ACL,
    ActionKind.BRANCH_PATCH: frozenset({"branch_write"}),
    ActionKind.RUN_TESTS: frozenset({"run_tests"}),
    ActionKind.CREATE_PR: frozenset({"create_pr"}),
    ActionKind.PUBLISH_DRAFT: frozenset({"publish_branch", "create_pr"}),
}
BRANCH_ACTIONS = frozenset(ACTION_ACL)


class AuthorityErrorCode(StrEnum):
    DENIED = "authority_denied"
    NOT_FOUND = "authority_not_found"
    CONFLICT = "authority_conflict"
    STALE = "authority_stale"
    UNPROVISIONED = "authority_unprovisioned"
    INVALID = "authority_invalid"
    UNAVAILABLE = "authority_unavailable"


class AuthorityError(ValueError):
    def __init__(self, code: AuthorityErrorCode):
        self.code = code
        super().__init__(code.value)


def require_transaction(session: AsyncSession) -> None:
    if not session.in_transaction():
        raise RuntimeError("authority mutation requires a caller-owned transaction")


async def database_clock(session: AsyncSession) -> datetime:
    now = await session.scalar(select(func.clock_timestamp()))
    if now is None or now.tzinfo is None or now.utcoffset() is None:
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
    return now.astimezone(UTC)


async def lock_authority(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    global_write: bool = False,
    tenant_optional: bool = False,
) -> tuple[GlobalAuthority, TenantAuthority | None]:
    """Tenant first, then global fence, then tenant authority row.

    Global operations acquire the exclusive global row but never lock other
    tenant organization rows. All permission-changing identity writers must
    share these locks or rely on the migration's epoch invalidation triggers.
    """
    require_transaction(session)
    tenant = await session.scalar(
        select(Organization.id).where(Organization.id == tenant_id).with_for_update(key_share=True)
    )
    if tenant is None:
        raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
    global_row = await session.scalar(
        select(GlobalAuthority)
        .where(GlobalAuthority.id == 1)
        .with_for_update(read=not global_write)
        .execution_options(populate_existing=True)
    )
    if global_row is None:
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
    local = await session.scalar(
        select(TenantAuthority)
        .where(TenantAuthority.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if local is None and not tenant_optional:
        raise AuthorityError(AuthorityErrorCode.UNPROVISIONED)
    return global_row, local


def effective_epoch(global_row: GlobalAuthority, local: TenantAuthority | None) -> int:
    # Separate counters avoid invalidating other tenants' approvals on a local
    # change. Both are positive int31 and checked in the DB.
    return (global_row.epoch << 32) | (local.epoch if local is not None else 0)


async def active_member_role(session: AsyncSession, tenant_id: UUID, user_id: UUID) -> str | None:
    return await session.scalar(
        text("""
            SELECT m.role FROM identity.memberships m
            JOIN identity.users u ON u.id = m.user_id
            JOIN identity.organizations o ON o.id = m.tenant_id
            WHERE m.tenant_id = :tenant AND m.user_id = :user
              AND m.status = 'active' AND u.status = 'active' AND o.status = 'active'
            FOR SHARE OF m, u, o
        """),
        {"tenant": tenant_id, "user": user_id},
    )


async def _require_human(session: AsyncSession, actor: Principal) -> str:
    if actor.type is not PrincipalType.HUMAN_USER:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    role = await active_member_role(session, actor.tenant_id, actor.id)
    if role is None:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    return role


async def _require_admin(
    session: AsyncSession, actor: Principal, *, global_admin: bool = False
) -> None:
    role = await _require_human(session, actor)
    if global_admin:
        allowed = await session.scalar(
            select(PlatformAdmin.user_id)
            .where(PlatformAdmin.user_id == actor.id)
            .with_for_update(read=True)
        )
        if allowed is None:
            raise AuthorityError(AuthorityErrorCode.DENIED)
    elif role not in ADMIN_ROLES:
        raise AuthorityError(AuthorityErrorCode.DENIED)


async def _audit(
    session: AsyncSession,
    actor: Principal,
    action: str,
    resource_id: UUID,
    details: dict,
    *,
    outcome: str = "recorded",
) -> None:
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=actor.tenant_id,
            actor=f"{actor.type.value}:{actor.id}",
            action=action,
            resource_type="governance",
            resource_id=str(resource_id),
            outcome=outcome,
            correlation_id=resource_id,
            details=details,
        )
    )
    await session.flush()


async def _invalidate_tenant(session: AsyncSession, tenant_id: UUID) -> None:
    # Stored procedure is also invoked by direct authority-table triggers.
    await session.execute(
        text("SELECT security.bump_tenant_authority(:tenant)"), {"tenant": tenant_id}
    )


async def publish_policy(
    session: AsyncSession,
    *,
    actor: Principal,
    policy: AuthorityPolicy,
    expected_version: int,
) -> AuthorityStatus:
    """Append a human-admin version; no default policy and no agent provisioning."""
    require_transaction(session)
    policy = AuthorityPolicy.model_validate(policy.model_dump(mode="python"))
    if type(expected_version) is not int or expected_version < 0:
        raise AuthorityError(AuthorityErrorCode.INVALID)
    async with session.begin_nested():
        global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
        await _require_admin(session, actor)
        if expected_version != (local.policy_version if local else 0):
            raise AuthorityError(AuthorityErrorCode.STALE)
        # V0 follows the implemented goal/mission autonomy profiles. Do not
        # provision production or unsupported staging authority.
        if (
            not set(policy.organization_scope.actions) <= BRANCH_ACTIONS
            or (
                ActionKind.PUBLISH_DRAFT in policy.organization_scope.actions
                and ActionKind.CREATE_PR not in policy.organization_scope.actions
            )
            or any(
                ActionKind.PUBLISH_DRAFT in asset.scope.actions
                and not DRAFT_ACTIONS <= set(asset.approval_actions)
                for asset in policy.assets
            )
            or set(policy.organization_scope.environments) != {Environment.SANDBOX}
            or policy.organization_scope.max_risk.rank > RiskClass.R1.rank
            or policy.organization_scope.max_autonomy.rank > AutonomyLevel.A2.rank
        ):
            raise AuthorityError(AuthorityErrorCode.INVALID)
        assets = set(
            await session.scalars(
                select(Asset.id)
                .where(
                    Asset.tenant_id == actor.tenant_id,
                    Asset.id.in_(policy.organization_scope.asset_ids),
                    Asset.status == "active",
                )
                .with_for_update(read=True)
            )
        )
        if assets != set(policy.organization_scope.asset_ids):
            raise AuthorityError(AuthorityErrorCode.INVALID)
        now = await database_clock(session)
        version = expected_version + 1
        session.add(
            AuthorityPolicyVersion(
                tenant_id=actor.tenant_id,
                version=version,
                policy=policy.model_dump(mode="json"),
                digest=contract_digest(policy),
                actor_id=actor.id,
                created_at=now,
            )
        )
        await session.flush()
        if local is None:
            local = TenantAuthority(tenant_id=actor.tenant_id, policy_version=version, epoch=1)
            session.add(local)
            await session.flush()
        else:
            local.policy_version = version
            await session.flush()
            await _invalidate_tenant(session, actor.tenant_id)
            await session.refresh(local)
        await _audit(
            session,
            actor,
            "governance.policy.published",
            actor.tenant_id,
            {
                "policy_version": version,
                "policy_digest": contract_digest(policy),
                "authority_epoch": effective_epoch(global_row, local),
            },
        )
        return await _status(session, actor.tenant_id, global_row, local)


def _control(row: AuthorityControl) -> GovernanceControl:
    return GovernanceControl(
        id=row.id,
        mode=row.mode,
        scope=ControlScope(
            tenant_id=row.tenant_id,
            goal_id=row.goal_id,
            mission_id=row.mission_id,
            asset_id=row.asset_id,
            principal_id=row.principal_id,
        ),
    )


async def _controls(session: AsyncSession, tenant_id: UUID) -> tuple[GovernanceControl, ...]:
    rows = await session.scalars(
        select(AuthorityControl)
        .where(
            AuthorityControl.cleared_at.is_(None),
            or_(AuthorityControl.tenant_id.is_(None), AuthorityControl.tenant_id == tenant_id),
        )
        .order_by(AuthorityControl.created_at, AuthorityControl.id)
    )
    return tuple(_control(row) for row in rows)


async def _status(session, tenant_id, global_row, local):
    return AuthorityStatus(
        tenant_id=tenant_id,
        policy_version=local.policy_version if local else None,
        authority_epoch=effective_epoch(global_row, local),
        controls=await _controls(session, tenant_id),
    )


async def get_authority_status(session: AsyncSession, *, actor: Principal) -> AuthorityStatus:
    global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
    await _require_admin(session, actor)
    return await _status(session, actor.tenant_id, global_row, local)


async def _validate_control_scope(
    session: AsyncSession, actor: Principal, control: GovernanceControl
) -> None:
    scope = control.scope
    if scope.tenant_id is None:
        await _require_admin(session, actor, global_admin=True)
        return
    if scope.tenant_id != actor.tenant_id:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    role = await _require_human(session, actor)
    goal = None
    if scope.goal_id is not None:
        goal = await session.scalar(
            select(Goal)
            .where(
                Goal.tenant_id == actor.tenant_id,
                Goal.id == scope.goal_id,
            )
            .with_for_update(read=True)
        )
        if goal is None:
            raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
    if role not in ADMIN_ROLES and (goal is None or goal.owner_id != actor.id):
        raise AuthorityError(AuthorityErrorCode.DENIED)
    if scope.asset_id is not None and not await session.scalar(
        select(Asset.id)
        .where(
            Asset.tenant_id == actor.tenant_id,
            Asset.id == scope.asset_id,
        )
        .with_for_update(read=True)
    ):
        raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
    if scope.mission_id is not None:
        mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=scope.mission_id)
        if (
            mission is None
            or (goal is not None and mission.spec.goal_id != goal.id)
            or (scope.asset_id is not None and mission.spec.target.asset_id != scope.asset_id)
        ):
            raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
        if scope.principal_id is not None and (
            mission.warrant is None or mission.warrant.principal.id != scope.principal_id
        ):
            raise AuthorityError(AuthorityErrorCode.INVALID)


async def _invalidate_control(session, global_row, local, *, global_scope: bool, tenant_id: UUID):
    if global_scope:
        global_row.epoch += 1
        await session.flush()
        await session.execute(
            text("""
            UPDATE security.action_permits
            SET state = CASE WHEN state = 'issued' THEN 'revoked' ELSE 'cancel_requested' END
            WHERE state IN ('issued','claimed')
        """)
        )
    elif local is not None:
        await _invalidate_tenant(session, tenant_id)
        await session.refresh(local)


async def activate_control(
    session: AsyncSession,
    *,
    actor: Principal,
    control: GovernanceControl,
) -> AuthorityStatus:
    """Atomically block matching scope and fence all outstanding grants in that tenant.

    Global operations require explicit deployment-level platform-admin membership.
    Scope fencing is conservative: unrelated outstanding grants in an affected
    tenant are invalidated too, but new requests are evaluated by exact scope.
    """
    require_transaction(session)
    control = GovernanceControl.model_validate(control.model_dump(mode="python"))
    global_scope = control.scope.tenant_id is None
    async with session.begin_nested():
        global_row, local = await lock_authority(
            session,
            actor.tenant_id,
            global_write=global_scope,
            tenant_optional=True,
        )
        await _validate_control_scope(session, actor, control)
        existing = await session.get(AuthorityControl, control.id)
        if existing is not None:
            if _control(existing) != control or existing.cleared_at is not None:
                raise AuthorityError(AuthorityErrorCode.CONFLICT)
            return await _status(session, actor.tenant_id, global_row, local)
        now = await database_clock(session)
        session.add(
            AuthorityControl(
                id=control.id,
                tenant_id=control.scope.tenant_id,
                goal_id=control.scope.goal_id,
                mission_id=control.scope.mission_id,
                asset_id=control.scope.asset_id,
                principal_id=control.scope.principal_id,
                mode=control.mode.value,
                created_at=now,
                created_by=actor.id,
            )
        )
        await session.flush()
        await _invalidate_control(
            session, global_row, local, global_scope=global_scope, tenant_id=actor.tenant_id
        )
        await _audit(
            session,
            actor,
            "governance.control.activated",
            control.id,
            {
                "control": control.model_dump(mode="json"),
                "authority_epoch": effective_epoch(global_row, local),
            },
        )
        return await _status(session, actor.tenant_id, global_row, local)


async def clear_control(
    session: AsyncSession, *, actor: Principal, control_id: UUID
) -> AuthorityStatus:
    """Explicit admin recovery. A permanent REVOKE cannot be cleared."""
    require_transaction(session)
    async with session.begin_nested():
        # Initial lookup selects only the caller's tenant/global controls; then
        # reload under the correct global fence before the mutation.
        initial = await session.scalar(
            select(AuthorityControl).where(
                AuthorityControl.id == control_id,
                or_(
                    AuthorityControl.tenant_id.is_(None),
                    AuthorityControl.tenant_id == actor.tenant_id,
                ),
            )
        )
        if initial is None:
            raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
        global_scope = initial.tenant_id is None
        global_row, local = await lock_authority(
            session,
            actor.tenant_id,
            global_write=global_scope,
            tenant_optional=True,
        )
        await _require_admin(session, actor, global_admin=global_scope)
        row = await session.scalar(
            select(AuthorityControl)
            .where(AuthorityControl.id == control_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None or row.mode == ControlMode.REVOKE:
            raise AuthorityError(AuthorityErrorCode.DENIED)
        if row.cleared_at is not None:
            return await _status(session, actor.tenant_id, global_row, local)
        row.cleared_at = await database_clock(session)
        row.cleared_by = actor.id
        await session.flush()
        await _invalidate_control(
            session, global_row, local, global_scope=global_scope, tenant_id=actor.tenant_id
        )
        await _audit(
            session,
            actor,
            "governance.control.cleared",
            control_id,
            {
                "authority_epoch": effective_epoch(global_row, local),
            },
        )
        return await _status(session, actor.tenant_id, global_row, local)


async def current_policy(session, local: TenantAuthority) -> AuthorityPolicy:
    row = await session.get(AuthorityPolicyVersion, (local.tenant_id, local.policy_version))
    if row is None:
        raise AuthorityError(AuthorityErrorCode.UNPROVISIONED)
    try:
        policy = AuthorityPolicy.model_validate(row.policy)
        if contract_digest(policy) != row.digest:
            raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
        return policy
    except ValidationError as exc:
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE) from exc


async def _asset_acl(session, tenant_id: UUID, asset_id: UUID):
    rows = await session.execute(
        text("""
        SELECT principal_type, principal_id, permission FROM identity.asset_acl
        WHERE tenant_id = :tenant AND asset_id = :asset
        ORDER BY principal_type, principal_id, permission FOR SHARE
    """),
        {"tenant": tenant_id, "asset": asset_id},
    )
    acl = {}
    for principal_type, principal_id, permission in rows:
        acl.setdefault((principal_type, principal_id), set()).add(permission)
    return acl


def _action_acl_allowed(permissions: set[str], action: ActionKind) -> bool:
    if action is ActionKind.READ_CODE:
        return bool(permissions & READ_ACL)
    required = ACTION_ACL.get(action)
    return required is not None and required <= permissions


def _allowed_acl(acl, principal: Principal, actions) -> bool:
    permissions = acl.get((principal.type.value, principal.id), set())
    if principal.type is PrincipalType.HUMAN_USER:
        return bool(permissions & READ_ACL)
    return bool(actions) and all(_action_acl_allowed(permissions, action) for action in actions)


async def build_snapshot(
    session: AsyncSession,
    *,
    actor: Principal,
    warrant: Warrant,
    global_row: GlobalAuthority,
    local: TenantAuthority,
    now: datetime,
    active_warrant: bool,
) -> PolicySnapshot | None:
    """Read persisted policy, charter, membership and exact ACL under authority lock."""
    if (
        actor.tenant_id != local.tenant_id
        or warrant.tenant_id != local.tenant_id
        or warrant.principal.tenant_id != local.tenant_id
        or len(warrant.scope.asset_ids) != 1
    ):
        return None
    policy = await current_policy(session, local)
    asset_id = warrant.scope.asset_ids[0]
    asset_rule = next((item for item in policy.assets if item.asset_id == asset_id), None)
    if asset_rule is None:
        return None
    goal = await session.scalar(
        select(Goal)
        .where(
            Goal.tenant_id == local.tenant_id,
            Goal.id == warrant.goal_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    asset = await session.scalar(
        select(Asset)
        .where(
            Asset.tenant_id == local.tenant_id,
            Asset.id == asset_id,
            Asset.status == "active",
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if goal is None or asset is None:
        return None
    goal_version = await session.scalar(
        select(GoalVersion)
        .where(
            GoalVersion.tenant_id == local.tenant_id,
            GoalVersion.goal_id == goal.id,
            GoalVersion.version == goal.current_version,
        )
        .with_for_update(read=True)
    )
    if goal_version is None:
        return None
    spec = GoalSpec.model_validate(goal_version.spec)
    if str(asset_id) not in spec.asset_scope:
        return None
    org = await session.get(Organization, local.tenant_id, populate_existing=True)
    acl = await _asset_acl(session, local.tenant_id, asset_id)
    owner = Principal(id=goal.owner_id, type=PrincipalType.HUMAN_USER, tenant_id=local.tenant_id)
    owner_active = await active_member_role(
        session, local.tenant_id, owner.id
    ) is not None and _allowed_acl(acl, owner, (ActionKind.READ_CODE,))
    authorized = set()
    if actor.type is PrincipalType.HUMAN_USER:
        if await active_member_role(
            session, local.tenant_id, actor.id
        ) is not None and _allowed_acl(acl, actor, (ActionKind.READ_CODE,)):
            authorized.add(actor.id)
    elif actor == warrant.principal and _allowed_acl(acl, actor, warrant.scope.actions):
        authorized.add(actor.id)
    if warrant.principal.type in {
        PrincipalType.AGENT_RUN,
        PrincipalType.SERVICE_WORKER,
    } and _allowed_acl(acl, warrant.principal, warrant.scope.actions):
        authorized.add(warrant.principal.id)
    approvers = []
    for (kind, user_id), permissions in acl.items():
        if (
            kind == PrincipalType.HUMAN_USER
            and permissions & READ_ACL
            and permissions & APPROVAL_ACL
        ):
            if await active_member_role(session, local.tenant_id, user_id) is not None:
                approvers.append(user_id)
    # Charter is the source of truth for autonomy, never the warrant proposal.
    branch_only = spec.autonomy_profile == "branch_only"
    goal_scope = ScopeGrant(
        asset_ids=(asset_id,),
        actions=tuple(
            sorted(
                BRANCH_ACTIONS if branch_only else {ActionKind.READ_CODE},
                key=lambda item: item.value,
            )
        ),
        environments=(Environment.SANDBOX,),
        data_classes=asset_rule.scope.data_classes,
        base_branches=asset_rule.scope.base_branches,
        max_risk=RiskClass.R1 if branch_only else RiskClass.R0,
        max_autonomy=AutonomyLevel.A2 if branch_only else AutonomyLevel.A0,
    )
    health = await goal_health(session, goal, spec, now=now)
    return PolicySnapshot(
        policy_version=local.policy_version,
        authority_epoch=effective_epoch(global_row, local),
        valid_until=now + timedelta(seconds=30),
        authenticated_principal=actor,
        charter=Charter(
            tenant_id=local.tenant_id,
            goal_id=goal.id,
            goal_version=goal.current_version,
            owner_id=goal.owner_id,
            organization_active=org is not None and org.status == "active",
            goal_active=goal.status == "active" and not health.horizon_expired,
            owner_active=owner_active,
            source_fresh=health.write_eligible,
            organization_scope=policy.organization_scope,
            goal_scope=goal_scope,
        ),
        asset_acl=AssetACL(
            tenant_id=local.tenant_id,
            asset_id=asset_id,
            authorized_principals=tuple(sorted(authorized)),
            human_approvers=tuple(sorted(approvers)),
            scope=asset_rule.scope,
            data_class=asset_rule.data_class,
            protected_paths=asset_rule.protected_paths,
        ),
        controls=await _controls(session, local.tenant_id),
        warrant=warrant if active_warrant else None,
    )


async def persist_decision(
    session: AsyncSession,
    decision: PolicyDecision,
    *,
    operation_id: UUID | None = None,
    approval_deadline: datetime | None = None,
) -> None:
    session.add(
        AuthorityDecision(
            id=decision.decision_id,
            tenant_id=decision.tenant_id,
            operation_id=operation_id,
            mission_id=decision.mission_id,
            decision=decision.model_dump(mode="json"),
            outcome=decision.outcome.value,
            binding_digest=contract_digest(decision.binding) if decision.binding else None,
            authority_epoch=decision.authority_epoch,
            evaluated_at=decision.evaluated_at,
            approval_deadline=approval_deadline,
        )
    )
    await _audit(
        session,
        decision.principal,
        "governance.policy.decision",
        decision.decision_id,
        {
            "mission_id": str(decision.mission_id),
            "action_digest": decision.action_digest,
            "outcome": decision.outcome.value,
            "reason_code": decision.reason_code.value,
            "policy_version": decision.policy_version,
            "authority_epoch": decision.authority_epoch,
        },
        outcome=decision.outcome.value.lower(),
    )
    await session.flush()


async def active_mission_warrant(session, tenant_id: UUID, mission_id: UUID):
    mission = await get_mission(session, tenant_id=tenant_id, mission_id=mission_id)
    if mission is None or mission.warrant is None:
        return None, None
    row = await session.scalar(
        select(AuthorityWarrant).where(
            AuthorityWarrant.tenant_id == tenant_id,
            AuthorityWarrant.mission_id == mission_id,
            AuthorityWarrant.version == mission.warrant.version,
        )
    )
    if row is None:
        return mission, None
    warrant = Warrant.model_validate(row.warrant)
    if (
        warrant != mission.warrant
        or contract_digest(warrant) != row.digest
        or warrant.policy_version != row.policy_version
        or warrant.principal.id != row.principal_id
        or warrant.plan_version != mission.current_plan_version
    ):
        return mission, None
    return mission, warrant


async def evaluate_mission_eligibility(
    session: AsyncSession,
    *,
    actor: Principal,
    proposed_warrant: Warrant,
) -> PolicyDecision:
    """Owner requests eligibility of a concrete candidate; records a real PDP decision."""
    require_transaction(session)
    proposed_warrant = Warrant.model_validate(proposed_warrant.model_dump(mode="python"))
    request = EligibilityRequest(principal=actor, proposed_warrant=proposed_warrant)
    if actor.tenant_id != proposed_warrant.tenant_id:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
    now = await database_clock(session)
    mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=proposed_warrant.id)
    snapshot = None
    if (
        mission is not None
        and mission.state is MissionState.ELIGIBILITY_CHECK
        and local is not None
    ):
        goal = await session.scalar(
            select(Goal)
            .where(
                Goal.tenant_id == actor.tenant_id,
                Goal.id == mission.spec.goal_id,
            )
            .with_for_update(read=True)
        )
        if goal is not None and goal.owner_id == actor.id and await _require_human(session, actor):
            try:
                active = proposed_warrant.model_copy(update={"status": WarrantStatus.ACTIVE})
                _validate_warrant(mission.spec, mission.current_plan_version, active, now)
            except MissionError:
                pass
            else:
                snapshot = await build_snapshot(
                    session,
                    actor=actor,
                    warrant=proposed_warrant,
                    global_row=global_row,
                    local=local,
                    now=now,
                    active_warrant=False,
                )
    decision = evaluate_eligibility(request, snapshot, now=now)
    await persist_decision(session, decision)
    return decision


async def activate_mission_warrant(
    session: AsyncSession,
    *,
    actor: Principal,
    proposed_warrant: Warrant,
) -> EligibilityAuthorization:
    """Use inside the mission APPROVED gate transaction, not a separate grant API.

    A persisted warrant cannot authorize any action until the mission state
    machine commits the exact same active warrant and later enters a valid phase.
    """
    require_transaction(session)
    async with session.begin_nested():
        decision = await evaluate_mission_eligibility(
            session, actor=actor, proposed_warrant=proposed_warrant
        )
        if decision.outcome is not DecisionOutcome.ALLOW:
            return EligibilityAuthorization(decision=decision)
        active = proposed_warrant.model_copy(update={"status": WarrantStatus.ACTIVE})
        existing = await session.scalar(
            select(AuthorityWarrant)
            .where(
                AuthorityWarrant.tenant_id == actor.tenant_id,
                AuthorityWarrant.mission_id == active.id,
            )
            .limit(1)
        )
        if existing is not None:
            raise AuthorityError(AuthorityErrorCode.CONFLICT)
        session.add(
            AuthorityWarrant(
                mission_id=active.id,
                version=active.version,
                tenant_id=actor.tenant_id,
                policy_version=active.policy_version,
                principal_id=active.principal.id,
                warrant=active.model_dump(mode="json"),
                digest=contract_digest(active),
                eligibility_decision_id=decision.decision_id,
                created_at=decision.evaluated_at,
            )
        )
        await session.flush()
        return EligibilityAuthorization(decision=decision, warrant=active)


async def check_mission_authority(
    session: AsyncSession, *, actor: Principal, mission_id: UUID
) -> PolicyDecision:
    """Advisory current-warrant gate for mission state transitions, no action permit."""
    global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
    mission, warrant = await active_mission_warrant(session, actor.tenant_id, mission_id)
    if mission is None or warrant is None:
        raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
    now = await database_clock(session)
    proposed = warrant.model_copy(update={"status": WarrantStatus.PROPOSED})
    snapshot = None
    if local is not None:
        snapshot = await build_snapshot(
            session,
            actor=actor,
            warrant=warrant,
            global_row=global_row,
            local=local,
            now=now,
            active_warrant=True,
        )
    decision = evaluate_eligibility(
        EligibilityRequest(principal=actor, proposed_warrant=proposed), snapshot, now=now
    )
    await persist_decision(session, decision)
    return decision


def decision_record(row: AuthorityDecision) -> PolicyDecision:
    decision = PolicyDecision.model_validate(row.decision)
    if (
        decision.decision_id != row.id
        or decision.tenant_id != row.tenant_id
        or decision.mission_id != row.mission_id
        or decision.outcome != row.outcome
        or decision.authority_epoch != row.authority_epoch
        or (contract_digest(decision.binding) if decision.binding else None) != row.binding_digest
    ):
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE)
    return decision


def approval_record(
    row: AuthorityApproval, binding, *, claimed_permit_id: UUID | None = None
) -> ApprovalRecord:
    # Consumed approvals are restored only in the claim-time evaluation of
    # the exact persisted permit that consumed them. Never available to mint.
    return ApprovalRecord(
        id=row.id,
        binding=binding,
        approver=Principal(
            id=row.approver_id, type=PrincipalType.HUMAN_USER, tenant_id=row.tenant_id
        ),
        approved_at=row.decided_at,
        expires_at=row.expires_at,
        consumed_at=None
        if claimed_permit_id is not None and row.consumed_by == claimed_permit_id
        else row.consumed_at,
    )


async def approval_rows(session, tenant_id, operation_id, binding_digest):
    return tuple(
        await session.scalars(
            select(AuthorityApproval)
            .where(
                AuthorityApproval.tenant_id == tenant_id,
                AuthorityApproval.operation_id == operation_id,
                AuthorityApproval.binding_digest == binding_digest,
            )
            .order_by(AuthorityApproval.decided_at, AuthorityApproval.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


async def _pending(session, actor, row, global_row, local, now):
    decision = decision_record(row)
    binding = decision.binding
    if (
        row.outcome != DecisionOutcome.REQUIRE_APPROVAL
        or binding is None
        or row.operation_id is None
        or row.approval_deadline is None
        or now >= row.approval_deadline
        or row.authority_epoch != effective_epoch(global_row, local)
        or binding.policy_version != local.policy_version
    ):
        raise AuthorityError(AuthorityErrorCode.STALE)
    if await session.scalar(
        select(AuthorityPermit.id).where(
            AuthorityPermit.tenant_id == actor.tenant_id,
            AuthorityPermit.operation_id == row.operation_id,
        )
    ):
        raise AuthorityError(AuthorityErrorCode.STALE)
    mission, warrant = await active_mission_warrant(session, actor.tenant_id, binding.mission_id)
    if (
        warrant is None
        or mission is None
        or warrant.version != binding.warrant_version
        or warrant.plan_version != binding.plan_version
        or warrant.principal.id != binding.principal_id
        or warrant.goal_id != binding.goal_id
        or warrant.goal_version != binding.goal_version
        or not warrant.valid_from <= now < warrant.expires_at
        or mission.state
        not in {
            MissionState.EXECUTING,
            MissionState.READY_TO_DELIVER,
            MissionState.WAITING_APPROVAL,
            MissionState.DELIVERING,
        }
        or (
            binding.action_kind in DRAFT_ACTIONS
            and (
                mission.spec.delivery is not DeliveryKind.PULL_REQUEST
                or binding.artifact_digest != mission.verified_artifact_digest
            )
        )
    ):
        raise AuthorityError(AuthorityErrorCode.STALE)
    snapshot = await build_snapshot(
        session,
        actor=actor,
        warrant=warrant,
        global_row=global_row,
        local=local,
        now=now,
        active_warrant=True,
    )
    if snapshot is None or actor.id not in snapshot.asset_acl.human_approvers:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    # Re-evaluate actual charter/control authority for the runtime principal.
    runtime_snapshot = await build_snapshot(
        session,
        actor=warrant.principal,
        warrant=warrant,
        global_row=global_row,
        local=local,
        now=now,
        active_warrant=True,
    )
    if (
        evaluate_eligibility(
            EligibilityRequest(
                principal=warrant.principal,
                proposed_warrant=warrant.model_copy(update={"status": WarrantStatus.PROPOSED}),
            ),
            runtime_snapshot,
            now=now,
        ).outcome
        is not DecisionOutcome.ALLOW
    ):
        raise AuthorityError(AuthorityErrorCode.STALE)
    rows = await approval_rows(session, actor.tenant_id, row.operation_id, row.binding_digest)
    return PendingApproval(
        decision_id=row.id,
        operation_id=row.operation_id,
        binding=binding,
        binding_digest=row.binding_digest,
        expires_at=min(row.approval_deadline, warrant.expires_at),
        approvals=tuple(
            approval_record(item, binding) for item in rows if item.status == "approved"
        ),
        rejected=any(item.status == "rejected" for item in rows),
    )


async def list_pending_approvals(
    session: AsyncSession,
    *,
    actor: Principal,
    limit: int = 100,
) -> tuple[PendingApproval, ...]:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise AuthorityError(AuthorityErrorCode.INVALID)
    global_row, local = await lock_authority(session, actor.tenant_id)
    await _require_human(session, actor)
    now = await database_clock(session)
    rows = await session.scalars(
        select(AuthorityDecision)
        .where(
            AuthorityDecision.tenant_id == actor.tenant_id,
            AuthorityDecision.outcome == DecisionOutcome.REQUIRE_APPROVAL,
            AuthorityDecision.authority_epoch == effective_epoch(global_row, local),
            AuthorityDecision.approval_deadline > now,
        )
        .order_by(AuthorityDecision.evaluated_at.desc(), AuthorityDecision.id)
        .limit(limit)
    )
    seen = set()
    result = []
    for row in rows:
        key = (row.operation_id, row.binding_digest)
        if key in seen:
            continue
        seen.add(key)
        try:
            pending = await _pending(session, actor, row, global_row, local, now)
        except AuthorityError:
            continue
        if not pending.rejected:
            result.append(pending)
    return tuple(result)


async def get_pending_approval(
    session: AsyncSession, *, actor: Principal, decision_id: UUID
) -> PendingApproval:
    """Resolve one exact binding with the same current ACL and authority as the queue."""
    global_row, local = await lock_authority(session, actor.tenant_id)
    await _require_human(session, actor)
    row = await session.scalar(
        select(AuthorityDecision).where(
            AuthorityDecision.tenant_id == actor.tenant_id,
            AuthorityDecision.id == decision_id,
        )
    )
    if row is None:
        raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
    pending = await _pending(session, actor, row, global_row, local, await database_clock(session))
    if pending.rejected or actor.id == pending.binding.principal_id:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    return pending


async def decide_approval(
    session: AsyncSession,
    *,
    actor: Principal,
    decision_id: UUID,
    expected_binding_digest: str,
    approve: bool,
    validated_review_digest: str | None = None,
) -> ApprovalDecisionResult:
    """Human acts on the server's exact persisted binding, not caller-supplied scope."""
    require_transaction(session)
    if type(approve) is not bool:
        raise AuthorityError(AuthorityErrorCode.INVALID)
    async with session.begin_nested():
        global_row, local = await lock_authority(session, actor.tenant_id)
        await _require_human(session, actor)
        now = await database_clock(session)
        row = await session.scalar(
            select(AuthorityDecision).where(
                AuthorityDecision.tenant_id == actor.tenant_id,
                AuthorityDecision.id == decision_id,
            )
        )
        if row is None:
            raise AuthorityError(AuthorityErrorCode.NOT_FOUND)
        pending = await _pending(session, actor, row, global_row, local, now)
        if (
            pending.binding_digest != expected_binding_digest
            or actor.id == pending.binding.principal_id
        ):
            raise AuthorityError(AuthorityErrorCode.CONFLICT)
        responses = await approval_rows(
            session, actor.tenant_id, pending.operation_id, pending.binding_digest
        )
        existing = next(
            (response for response in responses if response.approver_id == actor.id), None
        )
        if existing is not None:
            if (existing.status == "approved") != approve:
                raise AuthorityError(AuthorityErrorCode.CONFLICT)
            return ApprovalDecisionResult(
                decision_id=decision_id,
                response_id=existing.id,
                approved=approve,
                approval=approval_record(existing, pending.binding) if approve else None,
            )
        if pending.rejected:
            raise AuthorityError(AuthorityErrorCode.DENIED)
        response = AuthorityApproval(
            id=uuid4(),
            tenant_id=actor.tenant_id,
            decision_id=decision_id,
            operation_id=pending.operation_id,
            binding_digest=pending.binding_digest,
            approver_id=actor.id,
            status="approved" if approve else "rejected",
            decided_at=now,
            expires_at=pending.expires_at,
        )
        session.add(response)
        await _audit(
            session,
            actor,
            "governance.approval.decided",
            response.id,
            {
                "decision_id": str(decision_id),
                "operation_id": str(pending.operation_id),
                "binding_digest": pending.binding_digest,
                "approved": approve,
                "validated_review_digest": validated_review_digest,
            },
        )
        return ApprovalDecisionResult(
            decision_id=decision_id,
            response_id=response.id,
            approved=approve,
            approval=approval_record(response, pending.binding) if approve else None,
        )
