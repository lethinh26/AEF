"""Authenticated human control plane. Runtime facts are never API inputs."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from aeo_contracts.authority import AuthorityPolicy
from aeo_contracts.governance import (
    ActionKind,
    Digest,
    FrozenContract,
    GovernanceControl,
    Principal,
    PrincipalType,
)
from aeo_platform.approval_review import read_approval_review
from aeo_platform.authority import (
    AuthorityError,
    AuthorityErrorCode,
    activate_control,
    clear_control,
    decide_approval,
    get_authority_status,
    get_pending_approval,
    list_pending_approvals,
    publish_policy,
)
from aeo_platform.db import get_session
from aeo_platform.idempotency import (
    IdempotencyConflict,
    claim_idempotency_key,
    complete_idempotency,
    request_hash,
)
from aeo_platform.models import AuditEvent
from aeo_platform.object_store import ArtifactStore
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import Access

router = APIRouter(prefix="/v1", tags=["governance"])
Session = Annotated[AsyncSession, Depends(get_session)]
OperationKey = Annotated[UUID, Header(alias="Idempotency-Key")]


class ApprovalRequest(FrozenContract):
    binding_digest: Digest
    approve: bool = Field(strict=True)
    review_digest: Digest | None = None


def human(access) -> Principal:
    if access.user_id is None:
        raise HTTPException(401, "Authenticated human required")
    return Principal(id=access.user_id, type=PrincipalType.HUMAN_USER, tenant_id=access.tenant_id)


def authority_error(error: AuthorityError) -> HTTPException:
    statuses = {
        AuthorityErrorCode.DENIED: 403,
        AuthorityErrorCode.NOT_FOUND: 404,
        AuthorityErrorCode.STALE: 412,
        AuthorityErrorCode.CONFLICT: 409,
        AuthorityErrorCode.INVALID: 422,
        AuthorityErrorCode.UNPROVISIONED: 409,
        AuthorityErrorCode.UNAVAILABLE: 503,
    }
    return HTTPException(statuses[error.code], detail={"code": error.code.value})


def response(body: dict[str, Any], *, replayed: bool = False) -> JSONResponse:
    return JSONResponse(
        body,
        headers={
            "Cache-Control": "no-store",
            "Idempotency-Replayed": str(replayed).lower(),
        },
    )


async def _mutate(
    session: AsyncSession,
    actor: Principal,
    key: UUID,
    operation: str,
    payload: dict[str, Any],
    run: Callable[[], Awaitable[BaseModel]],
    replay: Callable[[], Awaitable[BaseModel]],
) -> JSONResponse:
    """Persist only an operation receipt; reauthorize and read live state on replay."""
    try:
        async with session.begin():
            record, existing = await claim_idempotency_key(
                session,
                tenant_id=actor.tenant_id,
                key=str(key),
                request_digest=request_hash(
                    operation,
                    {
                        **payload,
                        "actor": str(actor.id),
                    },
                ),
            )
            value = await (replay() if existing is not None else run())
            if existing is None:
                complete_idempotency(record, response_status=200, response_body={"completed": True})
            body = value.model_dump(mode="json")
    except AuthorityError as error:
        raise authority_error(error) from None
    except IdempotencyConflict:
        raise HTTPException(409, "Idempotency key conflicts with another operation") from None
    return response(body, replayed=existing is not None)


@router.get("/governance")
async def status(access: Access, session: Session):
    try:
        async with session.begin():
            value = await get_authority_status(session, actor=human(access))
            return response(value.model_dump(mode="json"))
    except AuthorityError as error:
        raise authority_error(error) from None


@router.put("/governance/policy")
async def update_policy(
    policy: AuthorityPolicy,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: Annotated[str | None, Header()] = None,
):
    actor = human(access)
    if if_match is None:
        raise HTTPException(428, "If-Match is required")
    if not (
        3 <= len(if_match) <= 12
        and if_match[0] == if_match[-1] == '"'
        and if_match[1:-1].isascii()
        and if_match[1:-1].isdigit()
        and 0 <= int(if_match[1:-1]) < 2**31 - 1
    ):
        raise HTTPException(400, "If-Match must be a quoted policy version (0 for initial policy)")
    version = int(if_match[1:-1])
    return await _mutate(
        session,
        actor,
        key,
        "governance.publish_policy",
        {"policy": policy.model_dump(mode="json"), "expected_version": version},
        lambda: publish_policy(session, actor=actor, policy=policy, expected_version=version),
        lambda: get_authority_status(session, actor=actor),
    )


@router.post("/governance/controls")
async def stop_or_freeze(
    control: GovernanceControl,
    access: Access,
    session: Session,
    key: OperationKey,
):
    actor = human(access)
    # Global controls remain a separately provisioned platform-admin operation;
    # this tenant-facing API does not expose them.
    if control.scope.tenant_id != actor.tenant_id:
        raise HTTPException(403, "Tenant control scope required")

    async def run():
        # Serialize before the administrative check; tenant-only control cannot
        # upgrade a global shared lock to exclusive.
        await get_authority_status(session, actor=actor)
        return await activate_control(session, actor=actor, control=control)

    return await _mutate(
        session,
        actor,
        key,
        "governance.activate_control",
        control.model_dump(mode="json"),
        run,
        lambda: get_authority_status(session, actor=actor),
    )


@router.post("/governance/controls/{control_id}/clear")
async def clear(control_id: UUID, access: Access, session: Session, key: OperationKey):
    actor = human(access)
    # The underlying service checks scope, role and irreversibility of REVOKE.
    return await _mutate(
        session,
        actor,
        key,
        "governance.clear_control",
        {"control_id": str(control_id)},
        lambda: clear_control(session, actor=actor, control_id=control_id),
        lambda: clear_control(session, actor=actor, control_id=control_id),
    )


@router.get("/approvals")
async def approvals(
    access: Access,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    try:
        async with session.begin():
            values = await list_pending_approvals(session, actor=human(access), limit=limit)
            return response({"items": [item.model_dump(mode="json") for item in values]})
    except AuthorityError as error:
        raise authority_error(error) from None


@router.get("/approvals/{decision_id}/review")
async def approval_review(decision_id: UUID, access: Access, session: Session):
    try:
        async with session.begin():
            return response(
                await read_approval_review(
                    session, actor=human(access), decision_id=decision_id, store=ArtifactStore()
                )
            )
    except AuthorityError as error:
        raise authority_error(error) from None


@router.post("/approvals/{decision_id}/decide")
async def approve_or_reject(
    decision_id: UUID,
    request: ApprovalRequest,
    access: Access,
    session: Session,
    key: OperationKey,
):
    actor = human(access)

    async def decide():
        validated = None
        if request.approve:
            pending = await get_pending_approval(session, actor=actor, decision_id=decision_id)
            if pending.binding_digest != request.binding_digest:
                raise AuthorityError(AuthorityErrorCode.STALE)
            if pending.binding.action_kind is ActionKind.CREATE_PR:
                if request.review_digest is None:
                    raise AuthorityError(AuthorityErrorCode.CONFLICT)
                review = await read_approval_review(
                    session, actor=actor, decision_id=decision_id, store=ArtifactStore()
                )
                if review["review_digest"] != request.review_digest:
                    raise AuthorityError(AuthorityErrorCode.STALE)
                validated = review["review_digest"]
            elif request.review_digest is not None:
                raise AuthorityError(AuthorityErrorCode.INVALID)
        elif request.review_digest is not None:
            raise AuthorityError(AuthorityErrorCode.INVALID)
        return await decide_approval(
            session,
            actor=actor,
            decision_id=decision_id,
            expected_binding_digest=request.binding_digest,
            approve=request.approve,
            validated_review_digest=validated,
        )

    return await _mutate(
        session,
        actor,
        key,
        "governance.decide_approval",
        {"decision_id": str(decision_id), **request.model_dump(mode="json", exclude_none=True)},
        decide,
        decide,
    )


@router.get("/audit")
async def audit(
    access: Access,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
):
    actor = human(access)
    try:
        async with session.begin():
            await get_authority_status(session, actor=actor)
            rows = await session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.tenant_id == actor.tenant_id,
                )
                .order_by(AuditEvent.created_at.desc(), AuditEvent.id)
                .offset(offset)
                .limit(limit)
            )
            # Operator metadata only. Evidence bodies and tool arguments retain
            # their independent asset ACL and data-class requirements.
            return response(
                {
                    "items": [
                        {
                            "id": str(row.id),
                            "actor": row.actor,
                            "action": row.action,
                            "resource_type": row.resource_type,
                            "resource_id": row.resource_id,
                            "outcome": row.outcome,
                            "reason_code": row.reason_code,
                            "correlation_id": str(row.correlation_id),
                            "created_at": row.created_at.isoformat(),
                        }
                        for row in rows
                    ]
                }
            )
    except AuthorityError as error:
        raise authority_error(error) from None
