"""Admin-only provider profile management; credentials are never HTTP inputs."""

from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID

from aeo_contracts.governance import FrozenContract
from aeo_contracts.providers import ProviderName, parse_provider_profile
from aeo_contracts.runtime import InvocationGrant
from aeo_platform.authority import AuthorityError
from aeo_platform.db import get_session
from aeo_platform.idempotency import (
    IdempotencyConflict,
    claim_idempotency_key,
    complete_idempotency,
    request_hash,
)
from aeo_platform.provider_registry import (
    AuthorizedProbeRunner,
    ProviderSetupOperation,
    get_provider,
    list_providers,
    publish_invocation_grant,
    publish_provider,
    record_provider_profile_denial,
    revoke_provider,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import Access
from aeo_api.routes.governance import authority_error, human, response

router = APIRouter(prefix="/v1/providers", tags=["providers"])
Session = Annotated[AsyncSession, Depends(get_session)]
Key = Annotated[UUID, Header(alias="Idempotency-Key")]


class ProbeRequest(FrozenContract):
    provider_id: ProviderName
    version: Annotated[int, Field(strict=True, ge=1)]


def _profile(value):
    try:
        return parse_provider_profile(value)
    except ValueError:
        raise HTTPException(
            422, "Invalid provider profile; submit secret references only"
        ) from None


@asynccontextmanager
async def _audit_profile_validation(session, actor, operation):
    """Commit a metadata-only denial after validation or mutation rollback."""
    try:
        yield
    except HTTPException as error:
        if error.status_code == 422:
            try:
                async with session.begin():
                    await record_provider_profile_denial(session, actor=actor, operation=operation)
            except (AuthorityError, SQLAlchemyError):
                # Do not acknowledge a recorded denial if persistence failed,
                # or expose a DB error that could contain bound parameters.
                raise HTTPException(503, "Provider audit unavailable") from None
        raise


def _version(value):
    if value is None:
        raise HTTPException(428, "If-Match is required")
    if not (
        3 <= len(value) <= 12
        and value[0] == value[-1] == '"'
        and value[1:-1].isascii()
        and value[1:-1].isdigit()
        and int(value[1:-1]) < 2**31 - 1
    ):
        raise HTTPException(400, "If-Match must be a quoted version")
    return int(value[1:-1])


async def _mutation(session, actor, key, name, payload, apply, replay):
    try:
        async with session.begin():
            record, previous = await claim_idempotency_key(
                session,
                tenant_id=actor.tenant_id,
                key=str(key),
                request_digest=request_hash(name, {"actor": str(actor.id), **payload}),
            )
            value = await (apply() if previous is None else replay())
            if previous is None:
                complete_idempotency(record, response_status=200, response_body={"recorded": True})
        return response(value, replayed=previous is not None)
    except AuthorityError as error:
        raise authority_error(error) from None
    except IdempotencyConflict:
        raise HTTPException(409, "Idempotency key conflicts with another operation") from None


@router.get("")
async def index(access: Access, session: Session):
    try:
        async with session.begin():
            return response({"items": await list_providers(session, actor=human(access))})
    except AuthorityError as error:
        raise authority_error(error) from None


@router.post("")
async def create(body: dict[str, Any], access: Access, session: Session, key: Key):
    actor = human(access)
    async with _audit_profile_validation(session, actor, ProviderSetupOperation.CREATE):
        profile = _profile(body)
        return await _mutation(
            session,
            actor,
            key,
            "provider.create",
            profile.model_dump(mode="json"),
            lambda: publish_provider(session, actor=actor, profile=profile, expected_version=0),
            lambda: get_provider(session, actor=actor, provider_id=profile.id),
        )


@router.post("/test")
async def probe(body: ProbeRequest, request: Request, access: Access, key: Key):
    actor = human(access)
    runner = getattr(request.app.state, "provider_probe_runner", None)
    if not isinstance(runner, AuthorizedProbeRunner):
        raise HTTPException(503, "No approved provider probe runner configured")
    try:
        return response(
            await runner.run(
                actor=actor, provider_id=body.provider_id, version=body.version, operation_id=key
            )
        )
    except AuthorityError as error:
        raise authority_error(error) from None


@router.get("/{provider_id}")
async def detail(provider_id: ProviderName, access: Access, session: Session):
    try:
        async with session.begin():
            return response(
                await get_provider(session, actor=human(access), provider_id=provider_id)
            )
    except AuthorityError as error:
        raise authority_error(error) from None


@router.patch("/{provider_id}")
async def revise(
    provider_id: ProviderName,
    body: dict[str, Any],
    access: Access,
    session: Session,
    key: Key,
    if_match: Annotated[str | None, Header()] = None,
):
    actor = human(access)
    async with _audit_profile_validation(session, actor, ProviderSetupOperation.REVISE):
        profile = _profile(body)
        if profile.id != provider_id:
            raise HTTPException(422, "Provider identity cannot change")
        version = _version(if_match)
        return await _mutation(
            session,
            actor,
            key,
            "provider.revise",
            {"profile": profile.model_dump(mode="json"), "version": version},
            lambda: publish_provider(
                session, actor=actor, profile=profile, expected_version=version
            ),
            lambda: get_provider(session, actor=actor, provider_id=provider_id),
        )


@router.post("/{provider_id}/revoke")
async def revoke(
    provider_id: ProviderName,
    access: Access,
    session: Session,
    key: Key,
    if_match: Annotated[str | None, Header()] = None,
):
    version, actor = _version(if_match), human(access)
    return await _mutation(
        session,
        actor,
        key,
        "provider.revoke",
        {"provider_id": provider_id, "version": version},
        lambda: revoke_provider(
            session, actor=actor, provider_id=provider_id, expected_version=version
        ),
        lambda: get_provider(session, actor=actor, provider_id=provider_id),
    )


@router.post("/{provider_id}/grants")
async def grant(
    provider_id: ProviderName, body: InvocationGrant, access: Access, session: Session, key: Key
):
    actor = human(access)

    async def apply():
        return await publish_invocation_grant(
            session, actor=actor, provider_id=provider_id, grant=body
        )

    async def replay():
        # A replay is not a credential grant. Return only current masked status.
        return await get_provider(session, actor=actor, provider_id=provider_id)

    return await _mutation(
        session,
        actor,
        key,
        "provider.grant",
        {"provider_id": provider_id, "grant": body.model_dump(mode="json")},
        apply,
        replay,
    )
