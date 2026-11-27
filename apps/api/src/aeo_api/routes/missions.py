"""Authenticated owner proposal and observation API; no execution gate is exposed."""

from datetime import timedelta
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from aeo_contracts.governance import (
    ControlMode,
    ControlScope,
    DecisionOutcome,
    GovernanceControl,
    Principal,
    PrincipalType,
    Warrant,
    WarrantStatus,
    contract_digest,
)
from aeo_contracts.missions import (
    CreateMissionCommand,
    GateCheck,
    GateContext,
    MissionOperation,
    MissionReason,
    MissionSpec,
    MissionState,
    MissionView,
    ReviseMissionCommand,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_platform.authority import AuthorityError, activate_control, activate_mission_warrant
from aeo_platform.db import get_session
from aeo_platform.idempotency import (
    IdempotencyConflict,
    claim_idempotency_key,
    complete_idempotency,
    request_hash,
)
from aeo_platform.mission_lifecycle import MissionError, MissionErrorCode
from aeo_platform.mission_models import Mission
from aeo_platform.missions import (
    create_mission,
    get_mission,
    list_mission_events,
    revise_proposed_mission,
    transition_mission,
)
from aeo_platform.models import Goal, Opportunity, OpportunityEvidence
from aeo_platform.outcome_observer import OutcomeError, OutcomeErrorCode, read_outcome_summary
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import Access, AccessContext
from aeo_api.routes.governance import authority_error

router = APIRouter(prefix="/v1/missions", tags=["missions"])
Session = Annotated[AsyncSession, Depends(get_session)]
OperationKey = Annotated[UUID, Header(alias="Idempotency-Key")]


def _actor(access: AccessContext) -> Principal:
    if access.user_id is None:
        raise HTTPException(401, "Authenticated goal owner is required")
    return Principal(id=access.user_id, type=PrincipalType.HUMAN_USER, tenant_id=access.tenant_id)


async def _authorized(
    session: AsyncSession,
    actor: Principal,
    *,
    goal_id: UUID,
    asset_id: UUID,
    opportunity_id: UUID | None,
    lock: bool = False,
) -> bool:
    if actor.type != PrincipalType.HUMAN_USER:
        return False
    # Recheck and lock the actual membership and ACL rows. A request header or
    # model-supplied gate fact cannot grant authority.
    result = await session.scalar(
        text(
            """
        SELECT g.id FROM planning.goals g
        JOIN identity.organizations o ON o.id = g.tenant_id
        JOIN identity.memberships m ON m.tenant_id = g.tenant_id AND m.user_id = g.owner_id
        JOIN identity.users u ON u.id = g.owner_id
        JOIN identity.assets a ON a.tenant_id = g.tenant_id AND a.id = :asset
        JOIN identity.asset_acl acl ON acl.tenant_id = g.tenant_id AND acl.asset_id = a.id
        WHERE g.tenant_id = :tenant AND g.id = :goal AND g.owner_id = :owner
          AND o.status = 'active' AND m.status = 'active' AND u.status = 'active'
          AND a.status = 'active' AND acl.principal_type = 'human_user'
          AND acl.principal_id = :owner AND acl.permission IN ('read', 'repo_read', 'observe')
        LIMIT 1
    """
            + (" FOR SHARE OF g, o, m, u, a, acl" if lock else "")
        ),
        {"tenant": actor.tenant_id, "owner": actor.id, "goal": goal_id, "asset": asset_id},
    )
    if result is None:
        return False
    if opportunity_id is None:
        return True
    access = AccessContext(actor.tenant_id, actor.id)
    statement = select(Opportunity.id).where(
        Opportunity.tenant_id == actor.tenant_id,
        Opportunity.id == opportunity_id,
        (Opportunity.goal_id.is_(None) | (Opportunity.goal_id == goal_id)),
        access.evidence_scope(OpportunityEvidence, Opportunity, OpportunityEvidence.opportunity_id),
    )
    if lock:
        statement = statement.with_for_update(read=True)
    return bool(await session.scalar(statement))


class OwnerProposalGate:
    """Only create/revise/replay; cannot attest any policy or runtime transition."""

    async def resolve(self, session, *, context: GateContext, mission: MissionView | None, command):
        if context.operation not in {
            MissionOperation.CREATE,
            MissionOperation.REVISE,
            MissionOperation.REPLAY,
        }:
            return None
        spec = mission.spec if context.operation == MissionOperation.REPLAY else command.spec
        if not await _authorized(
            session,
            context.actor,
            goal_id=context.goal_id,
            asset_id=context.asset_id,
            opportunity_id=spec.opportunity_id,
            lock=True,
        ):
            return None
        now = await session.scalar(select(func.clock_timestamp()))
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=now + timedelta(seconds=30),
            checks=(GateCheck.ACTOR_AUTHORIZED,),
            evidence_digest=contract_digest(context),
        )


async def _owns_goal(session, actor, goal_id: UUID) -> bool:
    # A live owner can stop their own mission even after losing read access
    # to its asset. This confers no right to inspect the mission contents.
    return bool(
        await session.scalar(
            text("""
        SELECT g.id FROM planning.goals g
        JOIN identity.memberships m ON m.tenant_id = g.tenant_id AND m.user_id = g.owner_id
        JOIN identity.users u ON u.id = m.user_id
        JOIN identity.organizations o ON o.id = g.tenant_id
        WHERE g.tenant_id = :tenant AND g.id = :goal AND g.owner_id = :owner
          AND m.status = 'active' AND u.status = 'active' AND o.status = 'active'
        FOR SHARE OF g, m, u, o
    """),
            {"tenant": actor.tenant_id, "goal": goal_id, "owner": actor.id},
        )
    )


class OwnerCancelGate:
    async def resolve(self, session, *, context: GateContext, mission: MissionView | None, command):
        if mission is None or not await _owns_goal(session, context.actor, context.goal_id):
            return None
        checks = (GateCheck.ACTOR_AUTHORIZED,)
        if context.operation is MissionOperation.TRANSITION:
            if context.target_state is not MissionState.CANCEL_REQUESTED:
                return None
            control = GovernanceControl(
                id=uuid5(NAMESPACE_URL, f"aeo:cancel:{context.tenant_id}:{context.mission_id}"),
                mode=ControlMode.REVOKE,
                scope=ControlScope(
                    tenant_id=context.tenant_id,
                    goal_id=context.goal_id,
                    mission_id=context.mission_id,
                ),
            )
            await activate_control(session, actor=context.actor, control=control)
            checks += (GateCheck.CANCEL_AUTHORIZED,)
            evidence = contract_digest(control)
        elif context.operation is MissionOperation.REPLAY:
            evidence = contract_digest(context)
        else:
            return None
        now = await session.scalar(select(func.clock_timestamp()))
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=now + timedelta(seconds=30),
            checks=checks,
            evidence_digest=evidence,
        )


class OwnerEligibilityGate:
    def __init__(self, authorization=None, proposed=None):
        self.authorization = authorization
        self.proposed = proposed

    async def resolve(self, session, *, context: GateContext, mission: MissionView | None, command):
        if mission is None or context.operation is not MissionOperation.TRANSITION:
            return None
        if not await _authorized(
            session,
            context.actor,
            goal_id=context.goal_id,
            asset_id=context.asset_id,
            opportunity_id=mission.spec.opportunity_id,
            lock=True,
        ):
            return None
        checks = (GateCheck.ACTOR_AUTHORIZED,)
        extras = {}
        if context.target_state is MissionState.ELIGIBILITY_CHECK:
            checks += (GateCheck.ELIGIBILITY_INPUTS,)
        elif self.authorization is not None:
            decision = self.authorization.decision
            expected = {
                DecisionOutcome.ALLOW: MissionState.APPROVED,
                DecisionOutcome.DENY: MissionState.REJECTED,
                DecisionOutcome.REQUIRE_EVIDENCE: MissionState.NEEDS_EVIDENCE,
            }.get(decision.outcome)
            if context.target_state is not expected:
                return None
            checks += {
                MissionState.APPROVED: (GateCheck.ELIGIBILITY_INPUTS, GateCheck.CURRENT_AUTHORITY),
                MissionState.REJECTED: (GateCheck.POLICY_REJECTED,),
                MissionState.NEEDS_EVIDENCE: (GateCheck.EVIDENCE_MISSING,),
            }[expected]
            extras = {
                "eligibility_decision": decision,
                "policy_decision_id": decision.decision_id,
                "warrant": self.authorization.warrant or self.proposed,
            }
        else:
            return None
        now = await session.scalar(select(func.clock_timestamp()))
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=now + timedelta(seconds=30),
            checks=checks,
            evidence_digest=contract_digest(self.authorization.decision)
            if extras
            else context.digest,
            **extras,
        )


def _revision(if_match: str | None) -> int:
    if if_match is None:
        raise HTTPException(428, "If-Match is required")
    if not (
        3 <= len(if_match) <= 12
        and if_match[0] == if_match[-1] == '"'
        and if_match[1:-1].isascii()
        and if_match[1:-1].isdigit()
        and 1 <= int(if_match[1:-1]) <= 2**31 - 1
    ):
        raise HTTPException(400, "If-Match must be a positive quoted revision")
    return int(if_match[1:-1])


def _error(error: MissionError):
    statuses = {
        MissionErrorCode.NOT_FOUND: 404,
        MissionErrorCode.GATE_DENIED: 403,
        MissionErrorCode.GATE_UNAVAILABLE: 403,
        MissionErrorCode.STALE_VERSION: 412,
        MissionErrorCode.INVALID_SPEC: 422,
        MissionErrorCode.LEDGER_INCONSISTENT: 503,
    }
    return HTTPException(
        statuses.get(error.code, 409),
        detail={
            "code": error.code.value,
            "message": error.code.value.replace("_", " "),
            "retryable": error.code == MissionErrorCode.LEDGER_INCONSISTENT,
            "correlation_id": str(uuid4()),
        },
    )


def _view(mission: MissionView) -> dict:
    # Do not expose warrant, tool traces, checkpoint contents or raw artifacts
    # before their independent data-class authorization exists.
    return {
        "spec": mission.spec.model_dump(mode="json"),
        "state": mission.state.value,
        "row_version": mission.row_version,
        "plan_version": mission.current_plan_version,
        "created_at": mission.created_at.isoformat(),
        "updated_at": mission.updated_at.isoformat(),
    }


async def _owned(session: AsyncSession, actor: Principal, mission_id: UUID):
    row = await session.scalar(
        select(Mission).where(
            Mission.id == mission_id,
            Mission.tenant_id == actor.tenant_id,
        )
    )
    if row is None or not await _authorized(
        session,
        actor,
        goal_id=row.goal_id,
        asset_id=row.asset_id,
        opportunity_id=row.opportunity_id,
    ):
        raise HTTPException(404, "Mission not found")
    mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=mission_id)
    if mission is None:
        raise HTTPException(404, "Mission not found")
    return mission


@router.post("", status_code=201)
async def submit_mission(spec: MissionSpec, access: Access, session: Session, key: OperationKey):
    actor = _actor(access)
    if spec.tenant_id != actor.tenant_id:
        raise HTTPException(403, "Mission tenant mismatch")
    try:
        async with session.begin():
            if not await _authorized(
                session,
                actor,
                goal_id=spec.goal_id,
                asset_id=spec.target.asset_id,
                opportunity_id=spec.opportunity_id,
            ):
                raise HTTPException(403, "Mission scope not authorized")
            result = await create_mission(
                session,
                actor=actor,
                command=CreateMissionCommand(operation_id=key, spec=spec),
                resolver=OwnerProposalGate(),
            )
    except MissionError as error:
        raise _error(error) from None
    return JSONResponse(
        _view(result.mission),
        status_code=201,
        headers={
            "ETag": f'"{result.mission.row_version}"',
            "Idempotency-Replayed": str(result.replayed).lower(),
        },
    )


@router.get("")
async def mission_index(
    access: Access,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
):
    actor = _actor(access)
    async with session.begin():
        # Apply owner/asset ACL before pagination, then recheck the full
        # opportunity evidence scope on each row.
        rows = await session.scalars(
            select(Mission)
            .join(
                Goal,
                (Goal.id == Mission.goal_id) & (Goal.tenant_id == Mission.tenant_id),
            )
            .where(
                Mission.tenant_id == actor.tenant_id,
                Goal.owner_id == actor.id,
                access.asset_scope(Mission.asset_id),
            )
            .order_by(Mission.created_at.desc(), Mission.id)
            .offset(offset)
            .limit(limit)
        )
        items = []
        for row in rows:
            if await _authorized(
                session,
                actor,
                goal_id=row.goal_id,
                asset_id=row.asset_id,
                opportunity_id=row.opportunity_id,
            ):
                mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=row.id)
                if mission is not None:
                    items.append(_view(mission))
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@router.get("/{mission_id}")
async def mission_detail(mission_id: UUID, access: Access, session: Session):
    actor = _actor(access)
    try:
        async with session.begin():
            mission = await _owned(session, actor, mission_id)
            return JSONResponse(_view(mission), headers={"ETag": f'"{mission.row_version}"'})
    except MissionError as error:
        raise _error(error) from None


@router.post("/{mission_id}/authorize")
async def authorize_mission(
    mission_id: UUID,
    warrant: Warrant,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: Annotated[str | None, Header()] = None,
):
    """Evaluate an explicit owner-requested warrant; never start execution."""
    actor = _actor(access)
    expected = _revision(if_match)
    if warrant.id != mission_id or warrant.tenant_id != actor.tenant_id:
        raise HTTPException(403, "Mission scope mismatch")
    if warrant.status is not WarrantStatus.PROPOSED:
        raise HTTPException(422, "Only proposed warrants may be evaluated")
    try:
        async with session.begin():
            record, previous = await claim_idempotency_key(
                session,
                tenant_id=actor.tenant_id,
                key=str(key),
                request_digest=request_hash(
                    "mission.authorize",
                    {
                        "actor": str(actor.id),
                        "revision": expected,
                        "warrant": warrant.model_dump(mode="json"),
                    },
                ),
            )
            mission = await _owned(session, actor, mission_id)
            if previous is None:
                # Bind the proposal to the existing immutable charter. Runtime
                # identity and action scope are independently checked by PDP.
                if (
                    mission.spec.goal_id != warrant.goal_id
                    or mission.spec.goal_version != warrant.goal_version
                    or mission.current_plan_version != warrant.plan_version
                    or warrant.scope.asset_ids != (mission.spec.target.asset_id,)
                ):
                    raise HTTPException(422, "Warrant does not match the mission proposal")
                if mission.row_version != expected:
                    raise HTTPException(412, "Mission revision changed")
                first = await transition_mission(
                    session,
                    actor=actor,
                    mission_id=mission_id,
                    command=TransitionCommand(
                        operation_id=uuid5(key, "eligibility"),
                        expected_row_version=expected,
                        target=MissionState.ELIGIBILITY_CHECK,
                    ),
                    resolver=OwnerEligibilityGate(),
                )
                authorization = await activate_mission_warrant(
                    session,
                    actor=actor,
                    proposed_warrant=warrant,
                )
                target, reason = {
                    DecisionOutcome.ALLOW: (MissionState.APPROVED, MissionReason.NORMAL),
                    DecisionOutcome.DENY: (MissionState.REJECTED, MissionReason.POLICY_REJECTED),
                    DecisionOutcome.REQUIRE_EVIDENCE: (
                        MissionState.NEEDS_EVIDENCE,
                        MissionReason.EVIDENCE_MISSING,
                    ),
                }[authorization.decision.outcome]
                result = await transition_mission(
                    session,
                    actor=actor,
                    mission_id=mission_id,
                    command=TransitionCommand(
                        operation_id=uuid5(key, "decision"),
                        expected_row_version=first.mission.row_version,
                        target=target,
                        reason=reason,
                    ),
                    resolver=OwnerEligibilityGate(authorization, warrant),
                )
                mission = result.mission
                complete_idempotency(
                    record,
                    response_status=200,
                    response_body={
                        "decision_id": str(authorization.decision.decision_id),
                        "outcome": authorization.decision.outcome.value,
                        "reason_code": authorization.decision.reason_code.value,
                    },
                )
                previous = record.response_body
                replayed = False
            else:
                replayed = True
            body = {**_view(mission), "eligibility": previous}
        return JSONResponse(
            body,
            headers={
                "Cache-Control": "no-store",
                "ETag": f'"{mission.row_version}"',
                "Idempotency-Replayed": str(replayed).lower(),
            },
        )
    except MissionError as error:
        raise _error(error) from None
    except AuthorityError as error:
        raise authority_error(error) from None
    except IdempotencyConflict:
        raise HTTPException(409, "Idempotency key conflicts with another operation") from None


@router.post("/{mission_id}/cancel")
async def cancel_mission(
    mission_id: UUID,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: Annotated[str | None, Header()] = None,
):
    actor = _actor(access)
    expected = _revision(if_match)
    try:
        async with session.begin():
            result = await transition_mission(
                session,
                actor=actor,
                mission_id=mission_id,
                command=TransitionCommand(
                    operation_id=key,
                    expected_row_version=expected,
                    target=MissionState.CANCEL_REQUESTED,
                    reason=MissionReason.OWNER_CANCEL,
                ),
                resolver=OwnerCancelGate(),
            )
        # This is a durable cancellation request and authority revocation.
        # Running effects require later reconciliation before CANCELLED.
        return JSONResponse(
            {
                "id": str(result.mission.spec.id),
                "state": result.mission.state.value,
                "row_version": result.mission.row_version,
            },
            headers={
                "Cache-Control": "no-store",
                "ETag": f'"{result.mission.row_version}"',
                "Idempotency-Replayed": str(result.replayed).lower(),
            },
        )
    except MissionError as error:
        raise _error(error) from None
    except AuthorityError as error:
        raise authority_error(error) from None


@router.patch("/{mission_id}")
async def revise_mission(
    mission_id: UUID,
    spec: MissionSpec,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: Annotated[str | None, Header()] = None,
):
    actor = _actor(access)
    if spec.id != mission_id or spec.tenant_id != actor.tenant_id:
        raise HTTPException(403, "Mission scope mismatch")
    if if_match is None:
        raise HTTPException(428, "If-Match is required")
    if not (
        if_match.startswith('"')
        and if_match.endswith('"')
        and if_match[1:-1].isdigit()
        and 1 <= len(if_match[1:-1]) <= 10
        and int(if_match[1:-1]) > 0
    ):
        raise HTTPException(400, "If-Match must be a positive quoted revision")
    try:
        async with session.begin():
            await _owned(session, actor, mission_id)
            result = await revise_proposed_mission(
                session,
                actor=actor,
                command=ReviseMissionCommand(
                    operation_id=key, spec=spec, expected_row_version=int(if_match[1:-1])
                ),
                resolver=OwnerProposalGate(),
            )
    except MissionError as error:
        raise _error(error) from None
    return JSONResponse(
        _view(result.mission),
        headers={
            "ETag": f'"{result.mission.row_version}"',
            "Idempotency-Replayed": str(result.replayed).lower(),
        },
    )


@router.get("/{mission_id}/outcome")
async def mission_outcome(mission_id: UUID, access: Access, session: Session):
    actor = _actor(access)
    try:
        async with session.begin():
            await _owned(session, actor, mission_id)
            summary = await read_outcome_summary(session, actor=actor, mission_id=mission_id)
        return JSONResponse(summary, headers={"Cache-Control": "no-store"})
    except MissionError as error:
        raise _error(error) from None
    except OutcomeError as error:
        if error.code in {OutcomeErrorCode.DENIED, OutcomeErrorCode.NOT_FOUND}:
            raise HTTPException(404, "Mission outcome not found") from None
        raise HTTPException(409, "Outcome evidence is inconsistent or unavailable") from None


@router.get("/{mission_id}/ledger")
async def mission_ledger(
    mission_id: UUID,
    access: Access,
    session: Session,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    actor = _actor(access)
    try:
        async with session.begin():
            await _owned(session, actor, mission_id)
            events = await list_mission_events(
                session,
                tenant_id=actor.tenant_id,
                mission_id=mission_id,
                after_sequence=after,
                limit=limit,
            )
            # Audit metadata only: no raw tool output or evidence body.
            return {
                "events": [
                    event.model_dump(
                        mode="json",
                        exclude={
                            "checkpoint",
                            "spec",
                            "warrant",
                            "verification",
                        },
                    )
                    for event in events
                ]
            }
    except MissionError as error:
        raise _error(error) from None
