"""Human portfolio control surface. Runtime claims and reconciliation proof stay internal."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from aeo_contracts.governance import FrozenContract, Principal, contract_digest
from aeo_contracts.missions import MissionState
from aeo_contracts.portfolio import LeaseState, PrioritySpec, SchedulerConfig
from aeo_platform.authority import ADMIN_ROLES, AuthorityError, active_member_role, lock_authority
from aeo_platform.db import get_session
from aeo_platform.idempotency import (
    IdempotencyConflict,
    claim_idempotency_key,
    complete_idempotency,
    request_hash,
)
from aeo_platform.mission_models import Mission
from aeo_platform.portfolio import (
    PortfolioError,
    PortfolioErrorCode,
    acknowledge_attention,
    get_portfolio_decision,
    get_resource_lease,
    list_attention_queue,
    publish_mission_priority,
    publish_scheduler_config,
    request_lease_reconciliation,
    schedule_portfolio,
    sweep_resource_leases,
)
from aeo_platform.portfolio_models import (
    DecisionRecord,
    MissionPriorityVersion,
    ResourceLeaseRow,
    SchedulerConfigVersion,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import Access
from aeo_api.routes.governance import authority_error, human, response

router = APIRouter(prefix="/v1/portfolio", tags=["portfolio"])
Session = Annotated[AsyncSession, Depends(get_session)]
OperationKey = Annotated[UUID, Header(alias="Idempotency-Key")]
VersionHeader = Annotated[str | None, Header(alias="If-Match")]
EDITABLE = (MissionState.PROPOSED, MissionState.ELIGIBILITY_CHECK, MissionState.APPROVED)


class StopRequest(FrozenContract):
    fence: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


def _error(error: PortfolioError) -> HTTPException:
    status = {
        PortfolioErrorCode.DENIED: 403,
        PortfolioErrorCode.NOT_FOUND: 404,
        PortfolioErrorCode.STALE: 412,
        PortfolioErrorCode.CONFLICT: 409,
        PortfolioErrorCode.INVALID: 422,
        PortfolioErrorCode.UNAVAILABLE: 503,
        PortfolioErrorCode.RECONCILIATION_REQUIRED: 409,
    }
    return HTTPException(status[error.code], detail={"code": error.code.value})


def _version(header: str | None, *, initial: bool = True) -> int:
    if header is None:
        raise HTTPException(428, "If-Match is required")
    if not (
        3 <= len(header) <= 12
        and header[0] == header[-1] == '"'
        and header[1:-1].isascii()
        and header[1:-1].isdigit()
        and (0 if initial else 1) <= int(header[1:-1]) < 2**31 - 1
    ):
        raise HTTPException(400, "If-Match must be a quoted version")
    return int(header[1:-1])


def _dump(value):
    return value.model_dump(mode="json")


async def _authorize(session, actor, *, admin=True):
    await lock_authority(session, actor.tenant_id, tenant_optional=True)
    role = await active_member_role(session, actor.tenant_id, actor.id)
    if role is None or (admin and role not in ADMIN_ROLES):
        raise PortfolioError(PortfolioErrorCode.DENIED)


async def _read(session, actor, read, *, admin=True):
    try:
        async with session.begin():
            await _authorize(session, actor, admin=admin)
            return response(await read())
    except AuthorityError as error:
        raise authority_error(error) from None
    except PortfolioError as error:
        raise _error(error) from None
    except ValidationError:
        raise _error(PortfolioError(PortfolioErrorCode.UNAVAILABLE)) from None


async def _mutate(
    session: AsyncSession,
    actor: Principal,
    key: UUID,
    operation: str,
    payload: dict[str, Any],
    run: Callable[[dict[str, Any] | None], Awaitable[tuple[dict[str, Any], dict[str, Any]]]],
    *,
    admin: bool = True,
) -> JSONResponse:
    """One transaction for receipt, current authority and the actual service mutation.

    A replay never repeats a side effect. Resource views are loaded under current
    authorization; the receipt only holds the original operation identity/count.
    """
    try:
        async with session.begin():
            record, existing = await claim_idempotency_key(
                session,
                tenant_id=actor.tenant_id,
                key=str(key),
                request_digest=request_hash(operation, {**payload, "actor": str(actor.id)}),
            )
            await _authorize(session, actor, admin=admin)
            body, receipt = await run(existing)
            if existing is None:
                complete_idempotency(record, response_status=200, response_body=receipt)
    except AuthorityError as error:
        raise authority_error(error) from None
    except PortfolioError as error:
        raise _error(error) from None
    except IdempotencyConflict:
        raise HTTPException(409, "Idempotency key conflicts with another operation") from None
    except ValidationError:
        raise _error(PortfolioError(PortfolioErrorCode.UNAVAILABLE)) from None
    return response(body, replayed=existing is not None)


def _validated(row, contract, field):
    value = contract.model_validate(getattr(row, field))
    if contract_digest(value) != row.digest:
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    return value


async def _config(session, actor):
    row = await session.scalar(
        select(SchedulerConfigVersion)
        .where(SchedulerConfigVersion.tenant_id == actor.tenant_id)
        .order_by(SchedulerConfigVersion.version.desc())
        .limit(1)
    )
    return {
        "version": row.version if row else 0,
        "config": _dump(_validated(row, SchedulerConfig, "config")) if row else None,
    }


async def _priority(session, actor, mission_id):
    mission = await session.scalar(
        select(Mission).where(Mission.tenant_id == actor.tenant_id, Mission.id == mission_id)
    )
    if mission is None:
        raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
    row = await session.scalar(
        select(MissionPriorityVersion)
        .where(
            MissionPriorityVersion.tenant_id == actor.tenant_id,
            MissionPriorityVersion.mission_id == mission_id,
        )
        .order_by(MissionPriorityVersion.version.desc())
        .limit(1)
    )
    return {
        "mission_id": str(mission_id),
        "state": mission.state,
        "editable": mission.state in EDITABLE,
        "version": row.version if row else 0,
        "priority": _dump(_validated(row, PrioritySpec, "priority") if row else PrioritySpec()),
    }


@router.get("")
async def overview(
    access: Access,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
):
    actor = human(access)

    async def read():
        config = await _config(session, actor)
        rows = await session.execute(
            select(ResourceLeaseRow.state, func.count())
            .where(ResourceLeaseRow.tenant_id == actor.tenant_id)
            .group_by(ResourceLeaseRow.state)
        )
        lease_counts = dict(rows.all())
        leases = await session.scalars(
            select(ResourceLeaseRow.id)
            .where(
                ResourceLeaseRow.tenant_id == actor.tenant_id,
                ResourceLeaseRow.state != LeaseState.RELEASED,
            )
            .order_by(ResourceLeaseRow.fence)
            .offset(offset)
            .limit(limit)
        )
        lease_views = [
            _dump(await get_resource_lease(session, actor=actor, lease_id=lease))
            for lease in leases
        ]
        records = await session.scalars(
            select(DecisionRecord.id)
            .where(DecisionRecord.tenant_id == actor.tenant_id)
            .order_by(DecisionRecord.decided_at.desc(), DecisionRecord.id)
            .offset(offset)
            .limit(limit)
        )
        decisions = []
        for record in records:
            decision = await get_portfolio_decision(session, actor=actor, decision_id=record)
            decisions.append(
                {
                    "id": str(decision.id),
                    "decided_at": decision.decided_at.isoformat(),
                    "review_after": decision.review_after.isoformat(),
                    "selected_count": len(decision.selected_mission_ids),
                    "candidate_count": len(decision.outcomes),
                    "none_reason": decision.none_reason,
                    "budget_reserved": decision.budget_reserved,
                }
            )
        missions = await session.scalars(
            select(Mission.id)
            .where(Mission.tenant_id == actor.tenant_id, Mission.state.in_(EDITABLE))
            .order_by(Mission.updated_at, Mission.id)
            .offset(offset)
            .limit(limit)
        )
        return {
            "scheduler": config,
            "lease_counts": lease_counts,
            "leases": lease_views,
            "decisions": decisions,
            "missions": [await _priority(session, actor, mission_id) for mission_id in missions],
        }

    return await _read(session, actor, read)


@router.put("/config")
async def put_config(
    config: SchedulerConfig,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: VersionHeader = None,
):
    actor = human(access)
    version = _version(if_match)

    async def run(existing):
        if existing is None:
            await publish_scheduler_config(
                session, actor=actor, config=config, expected_version=version
            )
        return await _config(session, actor), {"completed": True}

    return await _mutate(
        session, actor, key, "portfolio.config", {"version": version, "config": _dump(config)}, run
    )


@router.get("/missions/{mission_id}/priority")
async def get_priority(mission_id: UUID, access: Access, session: Session):
    actor = human(access)
    return await _read(session, actor, lambda: _priority(session, actor, mission_id))


@router.put("/missions/{mission_id}/priority")
async def put_priority(
    mission_id: UUID,
    priority: PrioritySpec,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: VersionHeader = None,
):
    actor = human(access)
    version = _version(if_match)

    async def run(existing):
        if existing is None:
            await publish_mission_priority(
                session,
                actor=actor,
                mission_id=mission_id,
                priority=priority,
                expected_version=version,
            )
        return await _priority(session, actor, mission_id), {"completed": True}

    return await _mutate(
        session,
        actor,
        key,
        "portfolio.priority",
        {"mission_id": str(mission_id), "version": version, "priority": _dump(priority)},
        run,
    )


@router.post("/schedule")
async def schedule(access: Access, session: Session, key: OperationKey):
    actor = human(access)

    async def run(existing):
        if existing is None:
            result = await schedule_portfolio(session, actor=actor, operation_id=key)
            decision = result.decision
        else:
            decision = await get_portfolio_decision(
                session, actor=actor, decision_id=UUID(existing["decision_id"])
            )
        return {"decision": _dump(decision)}, {"decision_id": str(decision.id)}

    return await _mutate(session, actor, key, "portfolio.schedule", {}, run)


@router.get("/decisions/{decision_id}")
async def decision_detail(decision_id: UUID, access: Access, session: Session):
    actor = human(access)

    async def read():
        return _dump(await get_portfolio_decision(session, actor=actor, decision_id=decision_id))

    return await _read(session, actor, read)


@router.get("/leases/{lease_id}")
async def lease_detail(lease_id: UUID, access: Access, session: Session):
    actor = human(access)

    async def read():
        return _dump(await get_resource_lease(session, actor=actor, lease_id=lease_id))

    return await _read(session, actor, read)


@router.post("/leases/{lease_id}/request-reconciliation")
async def request_stop(
    lease_id: UUID,
    request: StopRequest,
    access: Access,
    session: Session,
    key: OperationKey,
    if_match: VersionHeader = None,
):
    actor = human(access)
    version = _version(if_match, initial=False)

    async def run(existing):
        lease = await get_resource_lease(session, actor=actor, lease_id=lease_id)
        if lease.fence != request.fence:
            raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
        if existing is None:
            if lease.row_version != version:
                raise PortfolioError(PortfolioErrorCode.STALE)
            lease = await request_lease_reconciliation(
                session, actor=actor, lease_id=lease_id, fence=request.fence
            )
        return _dump(lease), {"completed": True}

    return await _mutate(
        session,
        actor,
        key,
        "portfolio.request_reconciliation",
        {"lease_id": str(lease_id), "version": version, "fence": request.fence},
        run,
    )


@router.post("/sweep")
async def sweep(access: Access, session: Session, key: OperationKey):
    actor = human(access)

    async def run(existing):
        count = (
            existing["marked"]
            if existing is not None
            else await sweep_resource_leases(session, actor=actor)
        )
        return {"marked": count}, {"marked": count}

    return await _mutate(session, actor, key, "portfolio.sweep", {}, run)


@router.get("/attention")
async def attention(
    access: Access,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    actor = human(access)

    async def read():
        items = await list_attention_queue(session, actor=actor, limit=limit)
        return {"items": [_dump(item) for item in items]}

    return await _read(session, actor, read, admin=False)


@router.post("/attention/{item_id}/acknowledge")
async def acknowledge(item_id: UUID, access: Access, session: Session, key: OperationKey):
    actor = human(access)

    async def run(existing):
        # Service is idempotent and rechecks current ownership before returning a
        # previously resolved item. Acknowledgement never frees a resource.
        item = await acknowledge_attention(session, actor=actor, item_id=item_id)
        return _dump(item), {"completed": True}

    return await _mutate(
        session, actor, key, "portfolio.acknowledge", {"item_id": str(item_id)}, run, admin=False
    )
