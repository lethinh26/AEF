"""Goal OS control routes. Authentication must be established by the host."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from aeo_contracts.goals import GoalSpec
from aeo_platform.db import get_session, get_session_factory
from aeo_platform.goal_economics import goal_economics
from aeo_platform.goals import (
    GoalError,
    GoalPrincipal,
    authorize_goal_replay,
    create_goal,
    get_goal,
    goal_evidence,
    list_goals,
    replace_goal_spec,
    require_active_member,
    transition_goal,
)
from aeo_platform.idempotency import (
    IdempotencyConflict,
    claim_idempotency_key,
    complete_idempotency,
    request_hash,
)
from aeo_platform.models import AuditEvent, Organization
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import LOCAL_ACCESS, Access

router = APIRouter(prefix="/v1/goals", tags=["goals"])


def _mutation_operation(request: Request) -> str | None:
    """Allowlisted route identities only; never audit raw URL/body fields."""
    route = getattr(request.scope.get("route"), "name", None)
    if request.method == "PATCH" and route == "goals_replace_charter":
        return "goal.replace_charter"
    if request.method != "POST":
        return None
    if route == "goals_create":
        return "goal.create"
    if route == "goals_reopen":
        return "goal.reopen"
    if route == "goals_action":
        action = request.path_params.get("action")
        if action in {"validate", "activate", "suspend", "close", "review", "evaluate"}:
            return f"goal.{action}"
    return None


async def get_goal_principal(access: Access, request: Request) -> GoalPrincipal:
    """Trust only the resource server's verified identity."""
    if access.user_id is None:
        # Only the actual server-selected local observer context is attributable
        # to a tenant without a human. Never use a client tenant selector here.
        operation = _mutation_operation(request)
        correlation_id = None
        if access is LOCAL_ACCESS and operation is not None:
            try:
                async with get_session_factory().begin() as session:
                    correlation_id = await _record_rejection(
                        session,
                        tenant_id=access.tenant_id,
                        actor="anonymous:local_observer",
                        operation=operation,
                        resource_id="uncreated" if operation == "goal.create" else "unattributed",
                        reason_code="goal_owner_missing",
                        active_tenant_only=True,
                    )
            except SQLAlchemyError:
                # A failed audit cannot authorize an anonymous mutation, and
                # no correlation header may imply a committed audit.
                correlation_id = None
                logging.getLogger(__name__).warning("Local goal owner denial audit unavailable")
        raise HTTPException(
            status_code=401,
            detail="Authenticated goal owner is required",
            headers={"X-Correlation-ID": str(correlation_id)} if correlation_id else None,
        )
    return GoalPrincipal(access.tenant_id, access.user_id)


class GoalCharterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: GoalSpec


Principal = Annotated[GoalPrincipal, Depends(get_goal_principal)]
Session = Annotated[AsyncSession, Depends(get_session)]
Idempotency = Annotated[str | None, Header(alias="Idempotency-Key")]
Match = Annotated[str | None, Header(alias="If-Match")]
Operation = Callable[[], Awaitable[dict[str, Any]]]


def _expected_version(value: str | None) -> int:
    if value is None:
        raise HTTPException(status_code=428, detail="If-Match is required")
    # Require a single strong numeric ETag, no wildcard or weak validator.
    if (
        len(value) < 3
        or len(value) > 12
        or value[0] != '"'
        or value[-1] != '"'
        or not value[1:-1].isascii()
        or not value[1:-1].isdigit()
        or not 1 <= int(value[1:-1]) <= 2147483647
    ):
        raise HTTPException(status_code=400, detail="If-Match must be a quoted row version")
    return int(value[1:-1])


def _error(error: GoalError, correlation_id: UUID | None = None) -> dict[str, Any]:
    return {
        "code": error.code,
        "message": "Goal request rejected",
        "retryable": error.status == 412,
        "correlation_id": str(correlation_id or uuid4()),
        "policy_reason": None,
    }


def _goal_response(body: dict[str, Any], status: int = 200) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if "row_version" in body:
        headers["ETag"] = f'"{body["row_version"]}"'
    return JSONResponse(status_code=status, content=body, headers=headers)


async def _record_rejection(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    actor: str,
    operation: str,
    resource_id: str,
    reason_code: str,
    active_tenant_only: bool = False,
) -> UUID | None:
    """Append in the caller's transaction, only for a trusted existing tenant."""
    statement = select(Organization.id).where(Organization.id == tenant_id)
    if active_tenant_only:
        statement = statement.where(Organization.status == "active")
    # Protect the FK until the audit transaction commits; never bootstrap an
    # organization for a denial or try another tenant when it is unavailable.
    if await session.scalar(statement.with_for_update(read=True, key_share=True)) != tenant_id:
        return None
    correlation_id = uuid4()
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=tenant_id,
            actor=actor,
            action=operation,
            resource_type="goal",
            resource_id=resource_id,
            outcome="rejected",
            reason_code=reason_code,
            correlation_id=correlation_id,
            details={},
        )
    )
    return correlation_id


async def _mutation_error(
    session: AsyncSession,
    principal: GoalPrincipal,
    operation: str,
    goal_id: UUID | None,
    error: GoalError,
) -> dict[str, Any]:
    correlation_id = await _record_rejection(
        session,
        tenant_id=principal.tenant_id,
        actor=f"human_user:{principal.user_id}",
        operation=operation,
        resource_id=str(goal_id) if goal_id else "uncreated",
        reason_code=error.code,
    )
    return _error(error, correlation_id)


async def _mutate(
    session: AsyncSession,
    principal: GoalPrincipal,
    *,
    operation: str,
    payload: dict[str, Any],
    idempotency_key: str | None,
    callback: Operation,
    response_status: int = 200,
    goal_id: UUID | None = None,
) -> JSONResponse:
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required")
    async with session.begin():
        # Never replay a formerly authorized mutation to a revoked principal.
        try:
            await require_active_member(session, principal)
        except GoalError as error:
            result = await _mutation_error(session, principal, operation, goal_id, error)
            return _goal_response(result, error.status)
        try:
            record, previous = await claim_idempotency_key(
                session,
                tenant_id=principal.tenant_id,
                key=idempotency_key,
                request_digest=request_hash(
                    operation,
                    {**payload, "actor_user_id": str(principal.user_id)},
                ),
            )
        except (ValueError, IdempotencyConflict) as error:
            raise HTTPException(status_code=409, detail="Idempotency conflict") from error
        if previous is not None:
            if "metadata" in previous:
                try:
                    await authorize_goal_replay(session, principal, previous)
                except GoalError as error:
                    result = await _mutation_error(session, principal, operation, goal_id, error)
                    return _goal_response(result, error.status)
            response = _goal_response(previous, record.response_status or response_status)
            response.headers["Idempotency-Replayed"] = "true"
            return response
        try:
            async with session.begin_nested():
                result = await callback()
        except GoalError as error:
            # The failed operation's state/outbox is rolled back. Only the
            # rejected decision is retained, together with its replay response.
            result = await _mutation_error(session, principal, operation, goal_id, error)
            response_status = error.status
        complete_idempotency(record, response_status=response_status, response_body=result)
    return _goal_response(result, response_status)


@router.get("")
async def goals_index(
    principal: Principal,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JSONResponse:
    try:
        items = await list_goals(
            session, principal, now=datetime.now(UTC), limit=limit, offset=offset
        )
    except GoalError as error:
        return _goal_response(_error(error), error.status)
    return _goal_response({"goals": items, "count": len(items)})


@router.post("", status_code=201)
async def goals_create(
    request: GoalCharterRequest,
    principal: Principal,
    session: Session,
    idempotency_key: Idempotency = None,
) -> JSONResponse:
    return await _mutate(
        session,
        principal,
        operation="goal.create",
        payload=request.model_dump(mode="json"),
        idempotency_key=idempotency_key,
        callback=lambda: create_goal(session, principal, request.spec, now=datetime.now(UTC)),
        response_status=201,
    )


@router.get("/{goal_id}")
async def goals_get(goal_id: UUID, principal: Principal, session: Session) -> JSONResponse:
    try:
        result = await get_goal(session, principal, goal_id, now=datetime.now(UTC))
    except GoalError as error:
        return _goal_response(_error(error), error.status)
    return _goal_response(result)


@router.get("/{goal_id}/economics")
async def goals_economics(goal_id: UUID, principal: Principal, session: Session) -> JSONResponse:
    try:
        async with session.begin():
            result = await goal_economics(session, principal, goal_id)
    except GoalError as error:
        return _goal_response(_error(error), error.status)
    return _goal_response(result)


@router.patch("/{goal_id}")
async def goals_replace_charter(
    goal_id: UUID,
    request: GoalCharterRequest,
    principal: Principal,
    session: Session,
    if_match: Match = None,
    idempotency_key: Idempotency = None,
) -> JSONResponse:
    expected = _expected_version(if_match)
    return await _mutate(
        session,
        principal,
        operation="goal.replace_charter",
        payload={
            "goal_id": str(goal_id),
            "row_version": expected,
            **request.model_dump(mode="json"),
        },
        idempotency_key=idempotency_key,
        callback=lambda: replace_goal_spec(
            session,
            principal,
            goal_id,
            request.spec,
            expected_row_version=expected,
            now=datetime.now(UTC),
        ),
        goal_id=goal_id,
    )


@router.post("/{goal_id}/reopen")
async def goals_reopen(
    goal_id: UUID,
    request: GoalCharterRequest,
    principal: Principal,
    session: Session,
    if_match: Match = None,
    idempotency_key: Idempotency = None,
) -> JSONResponse:
    expected = _expected_version(if_match)
    return await _mutate(
        session,
        principal,
        operation="goal.reopen",
        payload={
            "goal_id": str(goal_id),
            "row_version": expected,
            **request.model_dump(mode="json"),
        },
        idempotency_key=idempotency_key,
        callback=lambda: replace_goal_spec(
            session,
            principal,
            goal_id,
            request.spec,
            expected_row_version=expected,
            now=datetime.now(UTC),
            reopen=True,
        ),
        goal_id=goal_id,
    )


@router.post("/{goal_id}/{action}")
async def goals_action(
    goal_id: UUID,
    action: Literal["validate", "activate", "suspend", "close", "review", "evaluate"],
    principal: Principal,
    session: Session,
    if_match: Match = None,
    idempotency_key: Idempotency = None,
) -> JSONResponse:
    expected = _expected_version(if_match)
    return await _mutate(
        session,
        principal,
        operation=f"goal.{action}",
        payload={"goal_id": str(goal_id), "row_version": expected},
        idempotency_key=idempotency_key,
        callback=lambda: transition_goal(
            session,
            principal,
            goal_id,
            action,
            expected_row_version=expected,
            now=datetime.now(UTC),
        ),
        goal_id=goal_id,
    )


@router.get("/{goal_id}/evidence")
async def goals_evidence(
    goal_id: UUID,
    principal: Principal,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> JSONResponse:
    try:
        result = await goal_evidence(
            session, principal, goal_id, now=datetime.now(UTC), limit=limit
        )
    except GoalError as error:
        return _goal_response(_error(error), error.status)
    return _goal_response(result)
