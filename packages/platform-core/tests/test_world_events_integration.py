"""Real PostgreSQL signed world events, temporal conflicts and source fencing."""

import asyncio
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import test_missions_integration
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.routes.world_events import router
from aeo_contracts.governance import Principal, PrincipalType
from aeo_contracts.world_events import (
    DependencyScope,
    ReceiptDisposition,
    SourceBinding,
    StreamKind,
    WorldStatus,
)
from aeo_platform.db import get_session
from aeo_platform.models import (
    Asset,
    AuditEvent,
    Organization,
    SourceConnection,
    SourceCursor,
    User,
)
from aeo_platform.world_event_models import (
    SignedDeliveryRow,
    SignedEventCursorRow,
    SignedEventRow,
    SignedEventSourceRow,
)
from aeo_platform.world_events import (
    MAX_BODY_BYTES,
    MAX_DELIVERY_ALIASES,
    SignedWorldIngress,
    SignedWorldIngressRegistry,
    WorldEventError,
    WorldEventErrorCode,
    WorldEventReader,
)
from fastapi import FastAPI
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

ledger = test_missions_integration.ledger
pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Requires migrated disposable PostgreSQL"
)
E = WorldEventErrorCode
D = ReceiptDisposition
S = WorldStatus


@dataclass
class Source:
    binding: SourceBinding
    secret: bytes
    ingress: SignedWorldIngress

    def sign(self, body):
        return "sha256=" + hmac.new(self.secret, body, hashlib.sha256).hexdigest()

    async def send(self, ledger, document, delivery_id=None, *, signature=None, event_type=None):
        body = document if isinstance(document, bytes) else json.dumps(document).encode("utf-8")
        return await ledger.run(
            self.ingress.ingest,
            event_type=event_type
            or (
                "workflow_run"
                if self.binding.kind is StreamKind.GITHUB_WORKFLOW_RUN
                else "dependency_assertion"
            ),
            delivery_id=delivery_id or uuid4(),
            body=body,
            signature=signature or self.sign(body),
        )


@pytest.fixture
async def world(ledger):
    target, extra = uuid4(), uuid4()
    slug = f"fixture/{ledger.asset.hex}"
    now = datetime.now(UTC)
    configs = []
    for provider in ("github", "dependency_static", "dependency_runtime"):
        kind = (
            StreamKind.GITHUB_WORKFLOW_RUN
            if provider == "github"
            else StreamKind.DEPENDENCY_ASSERTION
        )
        external_id = slug if provider == "github" else "fixture-" + provider
        binding = SourceBinding(
            collector=Principal(
                id=uuid4(), tenant_id=ledger.tenant, type=PrincipalType.SERVICE_WORKER
            ),
            source_id=uuid4(),
            asset_id=ledger.asset,
            kind=kind,
            provider=provider,
            external_id=external_id,
            canonical_url=f"https://github.com/{slug}"
            if provider == "github"
            else f"internal://{provider}/{external_id}",
            repository_id=123456 if provider == "github" else None,
            allowed_targets=() if provider == "github" else (target, extra),
        )
        secret = hashlib.sha256(b"disposable-world-fixture" + binding.source_id.bytes).digest()
        configs.append(
            Source(
                binding,
                secret,
                SignedWorldIngress(
                    authenticated_principal=binding.collector,
                    binding=binding,
                    secret=secret,
                ),
            )
        )
    try:
        async with ledger.sessions.begin() as session:
            await session.execute(
                update(Asset)
                .where(Asset.id == ledger.asset)
                .values(canonical_ref=f"https://github.com/{slug}")
            )
            for asset_id in (target, extra):
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=ledger.tenant,
                        asset_type="service",
                        name="Dependency fixture",
                        canonical_ref=f"fixture/{asset_id.hex}",
                    )
                )
            await session.flush()
            for asset_id in (ledger.asset, target, extra):
                await session.execute(
                    text(
                        "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                        "VALUES (:id,:tenant,:asset,'human_user',:owner,'repo_read')"
                    ),
                    {
                        "id": uuid4(),
                        "tenant": ledger.tenant,
                        "asset": asset_id,
                        "owner": ledger.owner,
                    },
                )
            for source in configs:
                b = source.binding
                session.add(
                    SourceConnection(
                        id=b.source_id,
                        tenant_id=ledger.tenant,
                        asset_id=ledger.asset,
                        provider=b.provider,
                        external_id=b.external_id,
                        canonical_url=b.canonical_url,
                        next_sync_at=now,
                    )
                )
            session.add(
                SourceCursor(
                    id=uuid4(),
                    tenant_id=ledger.tenant,
                    source_key=f"github:{slug}",
                    cursor={"schema_version": 2, "fixture_poll_watermark": now.isoformat()},
                )
            )
        yield (
            ledger,
            WorldEventReader(authenticated_principal=ledger.actor),
            *configs,
            target,
            extra,
        )
    finally:
        async with ledger.sessions.begin() as session:
            for model in (
                SignedEventCursorRow,
                SignedDeliveryRow,
                SignedEventRow,
                SignedEventSourceRow,
                SourceCursor,
                SourceConnection,
            ):
                await session.execute(
                    model.__table__.delete().where(model.tenant_id == ledger.tenant)
                )
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
                {"tenant": ledger.tenant},
            )
            await session.execute(Asset.__table__.delete().where(Asset.id.in_((target, extra))))


def workflow(
    source, at, *, attempt=1, status="completed", conclusion="success", run_id=17, created=None
):
    return {
        "repository": {"id": source.binding.repository_id, "full_name": source.binding.external_id},
        "action": "completed"
        if status == "completed"
        else "in_progress"
        if status == "in_progress"
        else "requested",
        "workflow_run": {
            "id": run_id,
            "run_attempt": attempt,
            "created_at": (created or at - timedelta(minutes=20)).isoformat(),
            "updated_at": at.isoformat(),
            "status": status,
            "conclusion": conclusion,
            "name": "unretained fixture secret or text",
            "repository": {"id": source.binding.repository_id},
        },
    }


def dependency(scope, at, present):
    return {
        "kind": "dependency_assertion",
        "scope": scope.model_dump(mode="json"),
        "event_time": at.isoformat(),
        "present": present,
    }


async def count(ledger, model):
    async with ledger.sessions() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(model.tenant_id == ledger.tenant)
        )


async def test_out_of_order_workflow_attempts_and_logical_delivery_dedup(world):
    ledger, reader, github, _, _, _, _ = world
    source_id = github.binding.source_id
    now = datetime.now(UTC) - timedelta(minutes=10)
    created = now - timedelta(hours=1)
    delivery = uuid4()
    completed = workflow(github, now, created=created)
    async with asyncio.TaskGroup() as tasks:
        left = tasks.create_task(github.send(ledger, completed, delivery))
        right = tasks.create_task(github.send(ledger, completed, delivery))
    first, duplicate = sorted(
        (left.result(), right.result()), key=lambda x: x.disposition != D.NEW_EVENT
    )
    assert first.disposition is D.NEW_EVENT and duplicate.disposition is D.DUPLICATE_DELIVERY
    assert first.event_id == duplicate.event_id and first.cursor == duplicate.cursor
    assert first.cursor.event_count == first.cursor.delivery_count == 1
    late = await github.send(
        ledger,
        workflow(
            github,
            now - timedelta(minutes=2),
            created=created,
            status="in_progress",
            conclusion=None,
        ),
    )
    assert late.cursor.max_event_time == now
    assert late.cursor.event_count == 2
    head = await ledger.run(reader.workflow_head, source_id=source_id, run_id=17)
    assert head.status is S.REPORTED and head.evidence[0].event.status == "completed"
    incidental = {**completed, "sender": {"login": "not retained"}}
    same_logical = await github.send(ledger, incidental)
    assert same_logical.disposition is D.DUPLICATE_EVENT
    assert same_logical.event_id == first.event_id and same_logical.body_digest != first.body_digest
    assert same_logical.cursor.event_count == 2 and same_logical.cursor.delivery_count == 3
    with pytest.raises(WorldEventError) as collision:
        await github.send(ledger, incidental, delivery)
    assert collision.value.code is E.DELIVERY_CONFLICT

    # A rerun is a new attempt, even when a late first-attempt event has a
    # greater update timestamp than the second attempt's requested event.
    await github.send(
        ledger,
        workflow(
            github,
            now + timedelta(minutes=1),
            attempt=2,
            status="queued",
            conclusion=None,
            created=created,
        ),
    )
    await github.send(ledger, workflow(github, now + timedelta(minutes=2), created=created))
    head = await ledger.run(reader.workflow_head, source_id=source_id, run_id=17)
    assert head.evidence[0].event.attempt == 2 and head.evidence[0].event.status == "queued"

    at = now + timedelta(minutes=3)
    await github.send(
        ledger, workflow(github, at, attempt=2, conclusion="success", created=created)
    )
    await github.send(
        ledger, workflow(github, at, attempt=2, conclusion="failure", created=created)
    )
    disputed = await ledger.run(reader.workflow_head, source_id=source_id, run_id=17)
    assert disputed.status is S.DISPUTED
    assert {e.event.conclusion for e in disputed.evidence} == {"success", "failure"}
    assert len({e.payload_digest for e in disputed.evidence}) == 2
    assert disputed.coverage == "not_established"
    latest = await github.send(
        ledger,
        workflow(
            github, at + timedelta(minutes=1), attempt=2, conclusion="success", created=created
        ),
    )
    head = await ledger.run(reader.workflow_head, source_id=source_id, run_id=17)
    assert head.status is S.REPORTED and head.evidence[0].event.event_time == at + timedelta(
        minutes=1
    )
    history = await ledger.run(reader.history, source_id=source_id, run_id=17)
    assert len(history) == 7
    assert {(e.event.attempt, e.event.event_time, e.event.conclusion) for e in history}.issuperset(
        {
            (2, at, "success"),
            (2, at, "failure"),
            (1, now, "success"),
        }
    )
    cursor = await ledger.run(reader.cursor, source_id=source_id)
    assert cursor == latest.cursor and cursor.event_count == 7 and cursor.delivery_count == 8
    assert await count(ledger, SignedEventRow) == 7 and await count(ledger, SignedDeliveryRow) == 8
    async with ledger.sessions() as session:
        rows = tuple(
            await session.scalars(
                select(SignedEventRow).where(SignedEventRow.tenant_id == ledger.tenant)
            )
        )
        assert all("name" not in row.payload and "sender" not in row.payload for row in rows)
        audit = tuple(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.tenant_id == ledger.tenant,
                    AuditEvent.action == "world.signed_event.accepted",
                )
            )
        )
        assert len(audit) == 8
        assert any(e.details["late_event"] for e in audit)
        assert max(e.details["event_count"] for e in audit) == 7
        poll = await session.scalar(
            select(SourceCursor).where(SourceCursor.tenant_id == ledger.tenant)
        )
        assert set(poll.cursor) == {"schema_version", "fixture_poll_watermark"}


async def test_dependency_conflicts_are_scoped_preserved_and_event_time_resolved(world):
    ledger, reader, _, static, runtime, target, extra = world
    scope = DependencyScope(target_asset_id=target, environment="staging", revision="a" * 40)
    now = datetime.now(UTC) - timedelta(minutes=10)

    async def head(scope=scope):
        return await ledger.run(reader.dependency_head, subject_asset_id=ledger.asset, scope=scope)

    assert (await head()).status is S.UNKNOWN
    await static.send(ledger, dependency(scope, now, True))
    await runtime.send(ledger, dependency(scope, now + timedelta(minutes=1), False))
    result = await head()
    assert result.status is S.DISPUTED and len(result.evidence) == 2
    assert {e.event.present for e in result.evidence} == {True, False}
    # Later arrival from the same source must not erase a newer contradiction.
    await runtime.send(ledger, dependency(scope, now - timedelta(minutes=1), True))
    assert await head() == result

    await runtime.send(ledger, dependency(scope, now + timedelta(minutes=2), True))
    assert (await head()).status is S.REPORTED
    await static.send(ledger, dependency(scope, now, False))
    same_time = await head()
    assert same_time.status is S.DISPUTED and len(same_time.evidence) == 3
    await static.send(ledger, dependency(scope, now + timedelta(minutes=3), True))
    assert (await head()).status is S.REPORTED
    runtime_history = await ledger.run(
        reader.history, source_id=runtime.binding.source_id, dependency_scope=scope
    )
    assert len(runtime_history) == 3 and any(not e.event.present for e in runtime_history)
    static_history = await ledger.run(
        reader.history, source_id=static.binding.source_id, dependency_scope=scope
    )
    assert len(static_history) == 3

    for alternative in (
        scope.model_copy(update={"environment": "production"}),
        scope.model_copy(update={"revision": "b" * 40}),
        scope.model_copy(update={"target_asset_id": extra}),
    ):
        assert (await head(alternative)).status is S.UNKNOWN
    await runtime.send(
        ledger, dependency(scope.model_copy(update={"revision": "b" * 40}), now, False)
    )
    assert (await head()).status is S.REPORTED

    async with ledger.sessions.begin() as session:
        await session.execute(
            update(SourceConnection)
            .where(SourceConnection.id == runtime.binding.source_id)
            .values(status="paused")
        )
    unavailable = await head()
    assert unavailable.status is S.UNKNOWN and unavailable.unavailable_sources == (
        runtime.binding.source_id,
    )
    with pytest.raises(WorldEventError) as paused:
        await runtime.send(ledger, dependency(scope, now, False))
    assert paused.value.code is E.SOURCE_UNAVAILABLE
    async with ledger.sessions.begin() as session:
        await session.execute(
            text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant AND asset_id=:target"),
            {"tenant": ledger.tenant, "target": target},
        )
    for fn, kwargs in (
        (reader.dependency_head, {"subject_asset_id": ledger.asset, "scope": scope}),
        (reader.history, {"source_id": static.binding.source_id, "dependency_scope": scope}),
        (reader.cursor, {"source_id": static.binding.source_id}),
    ):
        with pytest.raises(WorldEventError) as denied:
            await ledger.run(fn, **kwargs)
        assert denied.value.code is E.DENIED


async def test_signature_and_exact_source_binding_fail_closed(world):
    ledger, reader, github, static, _, target, _ = world
    now = datetime.now(UTC) - timedelta(minutes=1)
    good = workflow(github, now)
    body = json.dumps(good).encode()
    with pytest.raises(WorldEventError) as bad_sig:
        await github.send(ledger, body, signature="sha256=" + "0" * 64)
    assert bad_sig.value.code is E.INVALID_SIGNATURE
    wrong = {**good, "repository": {"id": 123457, "full_name": github.binding.external_id}}
    with pytest.raises(WorldEventError) as denied:
        await github.send(ledger, wrong)
    assert denied.value.code is E.DENIED
    for invalid in (
        b'{"action":"completed","action":"requested"}',
        b"x" * (MAX_BODY_BYTES + 1),
        workflow(github, now + timedelta(hours=1)),
        workflow(github, now, status="queued", conclusion="success"),
        workflow(github, now, attempt=0),
        {**good, "action": "requested"},
    ):
        with pytest.raises(WorldEventError) as rejected:
            await github.send(ledger, invalid)
        assert rejected.value.code is E.INVALID_INPUT
    scope = DependencyScope(target_asset_id=uuid4(), environment="staging", revision="a" * 40)
    with pytest.raises(WorldEventError) as target_denied:
        await static.send(ledger, dependency(scope, now, True))
    assert target_denied.value.code is E.DENIED
    with pytest.raises(WorldEventError) as no_tenant:
        await static.send(
            ledger,
            {
                **dependency(scope.model_copy(update={"target_asset_id": target}), now, True),
                "tenant_id": str(ledger.tenant),
            },
        )
    assert no_tenant.value.code is E.INVALID_INPUT
    assert await count(ledger, SignedEventRow) == await count(ledger, SignedEventSourceRow) == 0

    with pytest.raises(WorldEventError):
        SignedWorldIngress(
            authenticated_principal=ledger.actor, binding=github.binding, secret=github.secret
        )
    with pytest.raises(RuntimeError, match="test rollback"):
        async with ledger.sessions.begin() as session:
            await github.ingress.ingest(
                session,
                event_type="workflow_run",
                delivery_id=uuid4(),
                signature=github.sign(body),
                body=body,
            )
            raise RuntimeError("test rollback")
    assert await count(ledger, SignedEventRow) == await count(ledger, SignedEventSourceRow) == 0

    first = await github.send(ledger, body)
    changed = github.binding.model_copy(
        update={
            "collector": Principal(
                id=uuid4(),
                tenant_id=ledger.tenant,
                type=PrincipalType.SERVICE_WORKER,
            )
        }
    )
    changed_source = Source(
        changed,
        github.secret,
        SignedWorldIngress(
            authenticated_principal=changed.collector,
            binding=changed,
            secret=github.secret,
        ),
    )
    with pytest.raises(WorldEventError) as drift:
        await changed_source.send(ledger, body)
    assert drift.value.code is E.SOURCE_CHANGED
    # A server-side misbinding of the source ID to another tenant cannot write.
    foreign = github.binding.model_copy(
        update={
            "collector": Principal(
                id=uuid4(),
                tenant_id=uuid4(),
                type=PrincipalType.SERVICE_WORKER,
            )
        }
    )
    foreign_source = Source(
        foreign,
        github.secret,
        SignedWorldIngress(
            authenticated_principal=foreign.collector,
            binding=foreign,
            secret=github.secret,
        ),
    )
    with pytest.raises(WorldEventError) as denied:
        await foreign_source.send(ledger, body)
    assert denied.value.code is E.DENIED
    assert await count(ledger, SignedEventRow) == 1
    for model, field, value in (
        (SignedEventSourceRow, "digest", "sha256:" + "0" * 64),
        (SignedEventRow, "digest", "sha256:" + "0" * 64),
        (SignedDeliveryRow, "body_digest", "sha256:" + "0" * 64),
    ):
        with pytest.raises(DBAPIError):
            async with ledger.sessions.begin() as session:
                await session.execute(
                    update(model).where(model.tenant_id == ledger.tenant).values({field: value})
                )
    assert (await ledger.run(reader.cursor, source_id=github.binding.source_id)) == first.cursor


async def test_reader_requires_both_assets_and_exact_tenant(world):
    ledger, _, github, static, _, target, _ = world
    now = datetime.now(UTC) - timedelta(minutes=1)
    scope = DependencyScope(target_asset_id=target, environment="test", revision="a" * 40)
    await github.send(ledger, workflow(github, now))
    await static.send(ledger, dependency(scope, now, True))
    outsider, tenant = uuid4(), uuid4()
    async with ledger.sessions.begin() as session:
        session.add(
            User(
                id=outsider,
                email=f"{outsider.hex}@example.invalid",
                display_name="Fixture outsider",
            )
        )
        session.add(Organization(id=tenant, slug=tenant.hex, name="Other fixture tenant"))
        await session.flush()
        for tid in (tenant, ledger.tenant):
            await session.execute(
                text(
                    "INSERT INTO identity.memberships (id,tenant_id,user_id,role) "
                    "VALUES (:id,:tenant,:user,'admin')"
                ),
                {"id": uuid4(), "tenant": tid, "user": outsider},
            )
        await session.execute(
            text(
                "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                "VALUES (:id,:tenant,:asset,'human_user',:user,'repo_read')"
            ),
            {"id": uuid4(), "tenant": ledger.tenant, "asset": ledger.asset, "user": outsider},
        )
    try:
        member = WorldEventReader(
            authenticated_principal=Principal(
                id=outsider, tenant_id=ledger.tenant, type=PrincipalType.HUMAN_USER
            )
        )
        assert (
            await ledger.run(member.workflow_head, source_id=github.binding.source_id, run_id=17)
        ).status is S.REPORTED
        with pytest.raises(WorldEventError) as denied:
            await ledger.run(member.dependency_head, subject_asset_id=ledger.asset, scope=scope)
        assert denied.value.code is E.DENIED
        foreign = WorldEventReader(
            authenticated_principal=Principal(
                id=outsider, tenant_id=tenant, type=PrincipalType.HUMAN_USER
            )
        )
        with pytest.raises(WorldEventError) as hidden:
            await ledger.run(foreign.workflow_head, source_id=github.binding.source_id, run_id=17)
        assert hidden.value.code is E.NOT_FOUND
    finally:
        async with ledger.sessions.begin() as session:
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE principal_id=:user"), {"user": outsider}
            )
            await session.execute(
                text("DELETE FROM identity.memberships WHERE user_id=:user"), {"user": outsider}
            )
            await session.execute(User.__table__.delete().where(User.id == outsider))
            await session.execute(Organization.__table__.delete().where(Organization.id == tenant))


async def test_replayed_logical_event_has_bounded_delivery_aliases(world):
    ledger, reader, github, _, _, _, _ = world
    body = workflow(github, datetime.now(UTC) - timedelta(minutes=1))
    first = await github.send(ledger, body)
    for _ in range(MAX_DELIVERY_ALIASES - 1):
        await github.send(ledger, body)
    with pytest.raises(WorldEventError) as limit:
        await github.send(ledger, body)
    assert limit.value.code is E.LIMIT
    cursor = await ledger.run(reader.cursor, source_id=github.binding.source_id)
    assert cursor.event_count == 1 and cursor.delivery_count == MAX_DELIVERY_ALIASES
    assert (await github.send(ledger, body, first.delivery_id)).disposition is D.DUPLICATE_DELIVERY


async def test_amended_migration_rejects_source_repoint_and_cursor_tampering(world):
    ledger, _, github, _, _, target, _ = world
    now = datetime.now(UTC) - timedelta(minutes=1)
    # A real source id with the wrong asset cannot establish a source binding,
    # even before the service has pinned any legitimate evidence.
    with pytest.raises(DBAPIError, match="fk_signed_source_connection"):
        async with ledger.sessions.begin() as session:
            session.add(
                SignedEventSourceRow(
                    tenant_id=ledger.tenant,
                    source_id=github.binding.source_id,
                    asset_id=target,
                    kind=StreamKind.GITHUB_WORKFLOW_RUN.value,
                    binding={},
                    digest="sha256:" + "0" * 64,
                    created_at=now,
                )
            )
    first = await github.send(ledger, workflow(github, now))
    with pytest.raises(DBAPIError, match="fk_signed_source_connection"):
        async with ledger.sessions.begin() as session:
            await session.execute(
                update(SourceConnection)
                .where(SourceConnection.id == github.binding.source_id)
                .values(asset_id=target)
            )
    for values in (
        {"max_event_time": now - timedelta(seconds=1)},
        {"event_count": 2, "delivery_count": 2},
        {"max_event_time": now + timedelta(days=1), "delivery_count": 2},
    ):
        with pytest.raises(DBAPIError, match="nonmonotonic signed cursor"):
            async with ledger.sessions.begin() as session:
                await session.execute(
                    update(SignedEventCursorRow)
                    .where(SignedEventCursorRow.tenant_id == ledger.tenant)
                    .values(**values)
                )
    async with ledger.sessions() as session:
        cursor = await session.get(SignedEventCursorRow, (ledger.tenant, github.binding.source_id))
        assert cursor.max_event_time == first.cursor.max_event_time
        assert cursor.event_count == cursor.delivery_count == 1


async def test_actual_world_event_http_ingestion_and_acl(world):
    ledger, _, github, static, runtime, target, _ = world
    app = FastAPI()
    app.include_router(router)
    app.state.world_event_ingress_registry = SignedWorldIngressRegistry(
        (github.ingress, static.ingress, runtime.ingress)
    )

    async def session_dependency():
        async with ledger.sessions() as session:
            yield session

    async def identity_dependency():
        return AccessContext(tenant_id=ledger.tenant, user_id=ledger.owner)

    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[get_access_context] = identity_dependency
    now = datetime.now(UTC) - timedelta(minutes=1)

    async def post(client, source, doc, delivery_id=None):
        body = json.dumps(doc).encode()
        return await client.post(
            f"/v1/world/events/sources/{source.binding.source_id}/ingest",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "workflow_run" if source is github else "dependency_assertion",
                "X-GitHub-Delivery": str(delivery_id or uuid4()),
                "X-Hub-Signature-256": source.sign(body),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        delivery = uuid4()
        doc = workflow(github, now)
        first = await post(client, github, doc, delivery)
        assert first.status_code == 200 and first.json()["disposition"] == "NEW_EVENT"
        replay = await post(client, github, doc, delivery)
        assert replay.status_code == 200 and replay.json()["disposition"] == "DUPLICATE_DELIVERY"
        head = await client.get(
            f"/v1/world/events/sources/{github.binding.source_id}/workflow", params={"run_id": 17}
        )
        assert head.status_code == 200 and head.json()["status"] == "REPORTED"
        assert head.headers["Cache-Control"] == "no-store"
        scope = DependencyScope(target_asset_id=target, environment="test", revision="a" * 40)
        assert (await post(client, static, dependency(scope, now, True))).status_code == 200
        assert (await post(client, runtime, dependency(scope, now, False))).status_code == 200
        path = f"/v1/world/events/dependencies/{ledger.asset}"
        disputed = await client.get(path, params=scope.model_dump(mode="json"))
        assert disputed.status_code == 200 and disputed.json()["status"] == "DISPUTED"
        assert len(disputed.json()["evidence"]) == 2
        async with ledger.sessions.begin() as session:
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant AND asset_id=:target"),
                {"tenant": ledger.tenant, "target": target},
            )
        denied = await client.get(path, params=scope.model_dump(mode="json"))
        assert denied.status_code == 403
