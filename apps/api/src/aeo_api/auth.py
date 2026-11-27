"""Resource-server authentication and ACL-first query scopes.

The OIDC provider and its introspection endpoint are deployment configuration,
never request parameters. No token or upstream response is logged or persisted.
"""

import json
import math
from dataclasses import dataclass
from time import time
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from aeo_platform.bootstrap import LOCAL_ORGANIZATION_ID
from aeo_platform.config import Settings, get_settings
from aeo_platform.db import get_session_factory
from aeo_platform.models import (
    Asset,
    Claim,
    ClaimEvidence,
    Observation,
    Opportunity,
    OpportunityEvidence,
)
from fastapi import Depends, HTTPException, Request
from sqlalchemy import and_, column, not_, or_, select, table, text, true
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased


@dataclass(frozen=True, slots=True)
class AccessContext:
    tenant_id: UUID
    user_id: UUID | None = None

    @property
    def local(self) -> bool:
        return self.user_id is None

    def asset_scope(self, asset_id):
        if self.local:
            return true()
        acl = table(
            "asset_acl",
            column("tenant_id"),
            column("asset_id"),
            column("principal_type"),
            column("principal_id"),
            column("permission"),
            schema="identity",
        )
        asset = aliased(Asset)
        return asset_id.in_(
            select(acl.c.asset_id)
            .join(asset, and_(asset.id == acl.c.asset_id, asset.tenant_id == acl.c.tenant_id))
            .where(
                acl.c.tenant_id == self.tenant_id,
                asset.status == "active",
                acl.c.principal_type == "human_user",
                acl.c.principal_id == self.user_id,
                acl.c.permission.in_(("read", "repo_read", "observe")),
            )
        )

    def observation_scope(self):
        if self.local:
            return true()
        return and_(
            self.asset_scope(Observation.asset_id),
            Observation.classification.in_(("public", "internal")),
        )

    def evidence_scope(self, evidence, parent, parent_column):
        """Require every evidence link to resolve to authorized evidence."""
        if self.local:
            return true()
        linked = (
            select(evidence.id)
            .select_from(evidence)
            .outerjoin(
                Observation,
                and_(
                    Observation.id == evidence.observation_id,
                    Observation.tenant_id == evidence.tenant_id,
                ),
            )
            .where(evidence.tenant_id == parent.tenant_id, parent_column == parent.id)
            .correlate(parent)
        )
        inaccessible = linked.where(
            or_(
                Observation.id.is_(None),
                Observation.asset_id.is_(None),
                not_(self.observation_scope()),
            )
        )
        return and_(linked.exists(), not_(inaccessible.exists()))

    def opportunity_scope(self):
        # Goal-linked recommendations require a separate charter visibility check.
        if self.local:
            return true()
        return and_(
            Opportunity.goal_id.is_(None),
            self.evidence_scope(
                OpportunityEvidence, Opportunity, OpportunityEvidence.opportunity_id
            ),
        )

    def claim_scope(self):
        return self.evidence_scope(ClaimEvidence, Claim, ClaimEvidence.claim_id)


LOCAL_ACCESS = AccessContext(LOCAL_ORGANIZATION_ID)


def _unauthorized() -> HTTPException:
    return HTTPException(401, "Valid access token required", headers={"WWW-Authenticate": "Bearer"})


def _configuration(settings: Settings) -> tuple[str, str, str, str, str]:
    issuer, endpoint, client_id, audience = (
        settings.oidc_issuer,
        settings.oidc_introspection_url,
        settings.oidc_client_id,
        settings.oidc_audience,
    )
    secret = settings.oidc_client_secret
    if not all((issuer, endpoint, client_id, audience, secret)):
        raise HTTPException(503, "Authentication provider is not configured")
    try:
        issuer_url, endpoint_url = urlsplit(issuer), urlsplit(endpoint)
        if any(
            u.scheme != "https"
            or not u.hostname
            or u.username is not None
            or u.password is not None
            or u.query
            or u.fragment
            for u in (issuer_url, endpoint_url)
        ) or (issuer_url.hostname, issuer_url.port or 443) != (
            endpoint_url.hostname,
            endpoint_url.port or 443,
        ):
            raise ValueError("Invalid provider endpoint")
    except ValueError:
        raise HTTPException(503, "Authentication provider configuration is invalid") from None
    return issuer, endpoint, client_id, secret.get_secret_value(), audience


async def introspect_token(token: str, settings: Settings) -> tuple[str, str]:
    issuer, endpoint, client_id, secret, audience = _configuration(settings)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            async with client.stream(
                "POST",
                endpoint,
                auth=(client_id, secret),
                data={"token": token, "token_type_hint": "access_token"},
                headers={"Accept": "application/json"},
            ) as response:
                if response.status_code != 200:
                    raise HTTPException(503, "Authentication provider unavailable")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > 65536:
                        raise HTTPException(503, "Invalid authentication provider response")
                claims = json.loads(content)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise HTTPException(503, "Authentication provider unavailable") from None
    if not isinstance(claims, dict) or claims.get("active") is not True:
        raise _unauthorized()
    aud = claims.get("aud")
    if isinstance(aud, str):
        aud = [aud]
    subject = claims.get("sub")
    expiration, not_before = claims.get("exp"), claims.get("nbf", 0)
    now = time()
    if (
        claims.get("iss") != issuer
        or not isinstance(aud, list)
        or not all(isinstance(a, str) for a in aud)
        or audience not in aud
        or not isinstance(subject, str)
        or not subject
        or len(subject) > 255
        or type(expiration) not in (int, float)
        or not math.isfinite(expiration)
        or expiration <= now
        or type(not_before) not in (int, float)
        or not math.isfinite(not_before)
        or not_before > now
        or not isinstance(claims.get("token_type", "Bearer"), str)
        or claims.get("token_type", "Bearer").lower() != "bearer"
    ):
        raise _unauthorized()
    return issuer, subject


async def get_access_context(request: Request) -> AccessContext:
    settings = get_settings()
    authorization = request.headers.getlist("Authorization")
    tenants = request.headers.getlist("X-AEO-Tenant")
    if settings.auth_mode == "local_observer" and settings.environment == "local":
        if authorization or tenants:
            raise _unauthorized()
        return LOCAL_ACCESS
    if settings.auth_mode != "oidc":
        raise HTTPException(503, "Authenticated deployment required")
    if len(authorization) != 1 or len(authorization[0]) > 16384:
        raise _unauthorized()
    scheme, _, token = authorization[0].partition(" ")
    if scheme.lower() != "bearer" or not token or any(c.isspace() for c in token):
        raise _unauthorized()
    if len(tenants) != 1:
        raise HTTPException(400, "Select a tenant using X-AEO-Tenant")
    try:
        tenant_id = UUID(tenants[0])
    except ValueError:
        raise HTTPException(400, "Invalid tenant selector") from None
    issuer, subject = await introspect_token(token, settings)
    try:
        async with get_session_factory()() as session:
            user_id = await session.scalar(
                text("""
                    SELECT u.id FROM identity.oidc_identities AS i
                    JOIN identity.users AS u ON u.id = i.user_id
                    JOIN identity.memberships AS m ON m.user_id = u.id
                    JOIN identity.organizations AS o ON o.id = m.tenant_id
                    WHERE i.issuer = :issuer AND i.subject = :subject
                    AND o.id = :tenant_id AND u.status = 'active'
                    AND m.status = 'active' AND o.status = 'active'
                """),
                {"issuer": issuer, "subject": subject, "tenant_id": tenant_id},
            )
    except SQLAlchemyError:
        raise HTTPException(503, "Identity service unavailable") from None
    if user_id is None:
        raise HTTPException(403, "Tenant membership unavailable")
    return AccessContext(tenant_id, user_id)


Access = Annotated[AccessContext, Depends(get_access_context)]


def require_local_observer(access: AccessContext) -> None:
    """The legacy observer mutations lack tenant-scoped connector credentials."""
    if not access.local:
        raise HTTPException(403, "Operation requires a tenant-scoped connector and policy gate")
