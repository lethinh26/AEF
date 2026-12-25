"""Fail-closed signed world ingress and authenticated evidence queries.

The app must install an immutable SignedWorldIngressRegistry in server state.
No tenant, credential, collector identity or binding is accepted from requests.
"""

from typing import Annotated
from uuid import UUID

from aeo_contracts.world_events import DependencyScope, Environment, Revision
from aeo_platform.db import get_session
from aeo_platform.world_events import (
    MAX_BODY_BYTES,
    SignedWorldIngressRegistry,
    WorldEventError,
    WorldEventErrorCode,
    WorldEventReader,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from aeo_api.auth import Access
from aeo_api.routes.governance import human

router = APIRouter(prefix="/v1/world/events", tags=["world-events"])
Session = Annotated[AsyncSession, Depends(get_session)]
RunID = Annotated[int, Query(ge=1, le=2**63 - 1)]
HistoryLimit = Annotated[int, Query(ge=1, le=100)]


def _error(error):
    status = {
        WorldEventErrorCode.DENIED: 403,
        WorldEventErrorCode.INVALID_SIGNATURE: 401,
        WorldEventErrorCode.INVALID_INPUT: 422,
        WorldEventErrorCode.SOURCE_UNAVAILABLE: 409,
        WorldEventErrorCode.SOURCE_CHANGED: 409,
        WorldEventErrorCode.DELIVERY_CONFLICT: 409,
        WorldEventErrorCode.LIMIT: 429,
        WorldEventErrorCode.NOT_FOUND: 404,
        WorldEventErrorCode.INCONSISTENT: 503,
    }[error.code]
    return HTTPException(status, detail={"code": error.code.value})


def _response(value):
    if isinstance(value, tuple):
        body = {"evidence": [entry.model_dump(mode="json") for entry in value]}
    else:
        body = value.model_dump(mode="json")
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


def _header(request, name):
    values = request.headers.getlist(name)
    if len(values) != 1:
        raise HTTPException(400, "Invalid signed event headers")
    return values[0]


async def _bounded_body(request):
    content_type = _header(request, "Content-Type").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(415, "Signed JSON required")
    encoding = request.headers.getlist("Content-Encoding")
    if encoding and encoding != ["identity"]:
        raise HTTPException(415, "Content encoding unsupported")
    lengths = request.headers.getlist("Content-Length")
    if lengths:
        if (
            len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or len(lengths[0]) > 10
        ):
            raise HTTPException(400, "Invalid content length")
        if int(lengths[0]) > MAX_BODY_BYTES:
            raise HTTPException(413, "Signed event body too large")
    result = bytearray()
    try:
        async for chunk in request.stream():
            if len(result) + len(chunk) > MAX_BODY_BYTES:
                raise HTTPException(413, "Signed event body too large")
            result.extend(chunk)
    except ClientDisconnect:
        raise HTTPException(400, "Incomplete signed event body") from None
    if lengths and len(result) != int(lengths[0]):
        raise HTTPException(400, "Incomplete signed event body")
    return bytes(result)


@router.post("/sources/{source_id}/ingest")
async def ingest_world_event(source_id: UUID, request: Request, session: Session):
    # Source ID chooses only from the installed allowlist. It cannot create or
    # change a binding, select a tenant or request a credential from the DB.
    registry = getattr(request.app.state, "world_event_ingress_registry", None)
    if type(registry) is not SignedWorldIngressRegistry:
        raise HTTPException(503, "Signed event ingress not configured")
    try:
        ingress = registry.resolve(source_id)
    except WorldEventError:
        raise HTTPException(401, "Signed event authentication required") from None
    delivery = _header(request, "X-GitHub-Delivery")
    if len(delivery) != 36:
        raise HTTPException(400, "Invalid signed event headers")
    try:
        delivery_id = UUID(delivery)
    except ValueError:
        raise HTTPException(400, "Invalid signed event headers") from None
    signature = _header(request, "X-Hub-Signature-256")
    event_type = _header(request, "X-GitHub-Event")
    body = await _bounded_body(request)
    try:
        async with session.begin():
            receipt = await ingress.ingest(
                session,
                event_type=event_type,
                delivery_id=delivery_id,
                signature=signature,
                body=body,
            )
    except WorldEventError as error:
        raise _error(error) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Signed event storage unavailable") from None
    return _response(receipt)


async def _read(session, access, method, **kwargs):
    reader = WorldEventReader(authenticated_principal=human(access))
    try:
        async with session.begin():
            value = await getattr(reader, method)(session, **kwargs)
    except WorldEventError as error:
        raise _error(error) from None
    except SQLAlchemyError:
        raise HTTPException(503, "World evidence unavailable") from None
    return _response(value)


@router.get("/sources/{source_id}/cursor")
async def read_cursor(source_id: UUID, session: Session, access: Access):
    return await _read(session, access, "cursor", source_id=source_id)


@router.get("/sources/{source_id}/workflow")
async def read_workflow(source_id: UUID, run_id: RunID, session: Session, access: Access):
    return await _read(session, access, "workflow_head", source_id=source_id, run_id=run_id)


@router.get("/sources/{source_id}/workflow/history")
async def read_workflow_history(
    source_id: UUID,
    run_id: RunID,
    session: Session,
    access: Access,
    limit: HistoryLimit = 50,
):
    return await _read(session, access, "history", source_id=source_id, run_id=run_id, limit=limit)


@router.get("/dependencies/{subject_asset_id}")
async def read_dependency(
    subject_asset_id: UUID,
    target_asset_id: UUID,
    environment: Environment,
    revision: Revision,
    session: Session,
    access: Access,
):
    return await _read(
        session,
        access,
        "dependency_head",
        subject_asset_id=subject_asset_id,
        scope=DependencyScope(
            target_asset_id=target_asset_id, environment=environment, revision=revision
        ),
    )


@router.get("/sources/{source_id}/dependency/history")
async def read_dependency_history(
    source_id: UUID,
    target_asset_id: UUID,
    environment: Environment,
    revision: Revision,
    session: Session,
    access: Access,
    limit: HistoryLimit = 50,
):
    return await _read(
        session,
        access,
        "history",
        source_id=source_id,
        limit=limit,
        dependency_scope=DependencyScope(
            target_asset_id=target_asset_id, environment=environment, revision=revision
        ),
    )
