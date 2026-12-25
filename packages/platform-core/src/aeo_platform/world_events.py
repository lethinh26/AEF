"""Authenticated signed event ingress and ACL-first temporal world queries.

Install ingress instances from trusted server configuration only. HMAC proves
the source sent an assertion; neither a signed dependency assertion nor a CI
webhook is proof of code correctness, deployment or complete CI coverage.
"""

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from aeo_contracts.governance import Principal, PrincipalType, contract_digest
from aeo_contracts.world_events import (
    DependencyAssertion,
    DependencyScope,
    EventEvidence,
    IngestReceipt,
    ReceiptDisposition,
    SourceBinding,
    StreamCursor,
    StreamKind,
    WorkflowRunEvent,
    WorldHead,
    WorldStatus,
)
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.authority import active_member_role, database_clock, require_transaction
from aeo_platform.models import Asset, AuditEvent, Organization, SourceConnection
from aeo_platform.world_event_models import (
    SignedDeliveryRow,
    SignedEventCursorRow,
    SignedEventRow,
    SignedEventSourceRow,
)

MAX_BODY_BYTES = 256 * 1024
MAX_DELIVERY_ALIASES = 32
MAX_VARIANTS = 32
MAX_DEPENDENCY_SOURCES = 32
MAX_FUTURE_SKEW = timedelta(minutes=5)


class WorldEventErrorCode(StrEnum):
    DENIED = "world_event_denied"
    INVALID_SIGNATURE = "world_event_invalid_signature"
    INVALID_INPUT = "world_event_invalid_input"
    SOURCE_UNAVAILABLE = "world_event_source_unavailable"
    SOURCE_CHANGED = "world_event_source_changed"
    DELIVERY_CONFLICT = "world_event_delivery_conflict"
    LIMIT = "world_event_limit"
    NOT_FOUND = "world_event_not_found"
    INCONSISTENT = "world_event_inconsistent"


class WorldEventError(ValueError):
    def __init__(self, code: WorldEventErrorCode):
        self.code = code
        super().__init__(code.value)


def _fail(code):
    raise WorldEventError(code)


def _validated(model, data, *, code=WorldEventErrorCode.INCONSISTENT):
    try:
        return model.model_validate(data)
    except (ValidationError, ValueError, TypeError):
        _fail(code)


def _principal(principal):
    try:
        return Principal.model_validate(principal.model_dump(mode="python"))
    except (AttributeError, ValidationError):
        _fail(WorldEventErrorCode.DENIED)


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _nonfinite(_value):
    raise ValueError("nonfinite JSON")


def _date(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("invalid timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() is None:
        raise ValueError("timestamp timezone required")
    return result.astimezone(UTC)


def _parse(binding, event_type, body):
    try:
        document = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_nonfinite,
        )
        if not isinstance(document, dict):
            raise ValueError("expected JSON object")
        if binding.kind is StreamKind.GITHUB_WORKFLOW_RUN:
            if event_type != "workflow_run":
                raise ValueError("unexpected event type")
            repository, run = document["repository"], document["workflow_run"]
            if (
                not isinstance(repository, dict)
                or not isinstance(run, dict)
                or type(repository.get("id")) is not int
                or repository["id"] != binding.repository_id
                or repository.get("full_name") != binding.external_id
            ):
                _fail(WorldEventErrorCode.DENIED)
            nested = run.get("repository")
            if nested is not None and (
                not isinstance(nested, dict)
                or type(nested.get("id")) is not int
                or nested["id"] != binding.repository_id
            ):
                _fail(WorldEventErrorCode.DENIED)
            action, status = document["action"], run["status"]
            if not (
                action == "completed"
                and status == "completed"
                or action == "in_progress"
                and status == "in_progress"
                or action == "requested"
                and status in {"queued", "requested", "waiting", "pending"}
            ):
                raise ValueError("action/status mismatch")
            return WorkflowRunEvent(
                repository_id=repository["id"],
                run_id=run["id"],
                attempt=run["run_attempt"],
                created_at=_date(run["created_at"]),
                event_time=_date(run["updated_at"]),
                status=status,
                conclusion=run["conclusion"],
            )
        if event_type != "dependency_assertion" or document.get("kind") != "dependency_assertion":
            raise ValueError("unexpected event type")
        event = DependencyAssertion.model_validate(
            {
                **document,
                "event_time": _date(document["event_time"]),
            }
        )
        if event.scope.target_asset_id not in binding.allowed_targets:
            _fail(WorldEventErrorCode.DENIED)
        return event
    except WorldEventError:
        raise
    except (KeyError, TypeError, ValueError, ValidationError, RecursionError, OverflowError):
        _fail(WorldEventErrorCode.INVALID_INPUT)


def _matches_event(binding, event):
    return (
        binding.kind is StreamKind.GITHUB_WORKFLOW_RUN
        and isinstance(event, WorkflowRunEvent)
        and event.repository_id == binding.repository_id
        or binding.kind is StreamKind.DEPENDENCY_ASSERTION
        and isinstance(event, DependencyAssertion)
        and event.scope.target_asset_id in binding.allowed_targets
    )


def _binding(row):
    binding = _validated(SourceBinding, row.binding)
    if (binding.collector.tenant_id, binding.source_id, binding.asset_id, binding.kind.value) != (
        row.tenant_id,
        row.source_id,
        row.asset_id,
        row.kind,
    ) or contract_digest(binding) != row.digest:
        _fail(WorldEventErrorCode.INCONSISTENT)
    return binding


def _source_matches(source, binding):
    return source is not None and (
        source.tenant_id == binding.collector.tenant_id
        and source.asset_id == binding.asset_id
        and source.id == binding.source_id
        and source.provider == binding.provider
        and source.external_id == binding.external_id
        and source.canonical_url == binding.canonical_url
        and source.access_mode == "read_only"
        and source.status == "active"
    )


async def _source(session, binding, *, write=False):
    query = select(SourceConnection).where(
        SourceConnection.tenant_id == binding.collector.tenant_id,
        SourceConnection.id == binding.source_id,
    )
    if binding.kind is StreamKind.GITHUB_WORKFLOW_RUN:
        query = query.where(
            select(Asset.id)
            .where(
                Asset.tenant_id == binding.collector.tenant_id,
                Asset.id == binding.asset_id,
                Asset.asset_type == "repository",
                Asset.status == "active",
                Asset.canonical_ref == binding.canonical_url,
            )
            .exists()
        )
    return await session.scalar(
        query.with_for_update(read=not write).execution_options(populate_existing=True)
    )


async def _ingress_scope(session, binding):
    tenant = binding.collector.tenant_id
    if (
        await session.scalar(
            select(Organization.id)
            .where(Organization.id == tenant, Organization.status == "active")
            .with_for_update(read=True)
        )
        is None
    ):
        _fail(WorldEventErrorCode.DENIED)
    asset_ids = {binding.asset_id, *binding.allowed_targets}
    # Asset-first, source-second matches the existing poll materialization lock
    # order. The exclusive asset lock also serializes source-binding insertion
    # against a reader holding a share lock for cross-source reconciliation.
    assets = tuple(
        await session.scalars(
            select(Asset)
            .where(Asset.tenant_id == tenant, Asset.id.in_(asset_ids), Asset.status == "active")
            .order_by(Asset.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    )
    if {asset.id for asset in assets} != asset_ids:
        _fail(WorldEventErrorCode.DENIED)
    asset = next(asset for asset in assets if asset.id == binding.asset_id)
    if binding.kind is StreamKind.GITHUB_WORKFLOW_RUN and (
        asset.asset_type != "repository" or asset.canonical_ref != binding.canonical_url
    ):
        _fail(WorldEventErrorCode.DENIED)
    source = await _source(session, binding, write=True)
    if not _source_matches(source, binding):
        _fail(WorldEventErrorCode.SOURCE_UNAVAILABLE)
    row = await session.get(SignedEventSourceRow, (tenant, binding.source_id))
    if row is not None and _binding(row) != binding:
        _fail(WorldEventErrorCode.SOURCE_CHANGED)
    return row


def _event_id(binding, event):
    return uuid5(
        NAMESPACE_URL,
        f"aeo:signed-event:{binding.collector.tenant_id}:{binding.source_id}:{contract_digest(event)}",
    )


def _event(row, binding):
    model = (
        WorkflowRunEvent if binding.kind is StreamKind.GITHUB_WORKFLOW_RUN else DependencyAssertion
    )
    event = _validated(model, row.payload)
    if (
        row.tenant_id != binding.collector.tenant_id
        or row.source_id != binding.source_id
        or row.id != _event_id(binding, event)
        or row.digest != contract_digest(event)
        or row.entity_key != event.entity_key
        or row.entity_version != event.entity_version
        or row.occurred_at != event.event_time
        or not _matches_event(binding, event)
    ):
        _fail(WorldEventErrorCode.INCONSISTENT)
    return event


async def _cursor(session, row):
    if row is None:
        _fail(WorldEventErrorCode.INCONSISTENT)
    last = await session.get(
        SignedDeliveryRow, (row.tenant_id, row.source_id, row.last_delivery_id)
    )
    if last is None or last.received_at != row.last_received_at:
        _fail(WorldEventErrorCode.INCONSISTENT)
    return _validated(
        StreamCursor,
        {
            "source_id": row.source_id,
            "event_count": row.event_count,
            "delivery_count": row.delivery_count,
            "max_event_time": row.max_event_time,
            "last_received_at": row.last_received_at,
            "last_delivery_id": row.last_delivery_id,
        },
    )


async def _evidence(session, row, binding):
    event = _event(row, binding)
    delivery = await session.scalar(
        select(SignedDeliveryRow)
        .where(
            SignedDeliveryRow.tenant_id == row.tenant_id,
            SignedDeliveryRow.source_id == row.source_id,
            SignedDeliveryRow.event_id == row.id,
        )
        .order_by(SignedDeliveryRow.received_at, SignedDeliveryRow.delivery_id)
        .limit(1)
    )
    if delivery is None or delivery.received_at != row.received_at:
        _fail(WorldEventErrorCode.INCONSISTENT)
    return EventEvidence(
        source_id=row.source_id,
        binding_digest=contract_digest(binding),
        event_id=row.id,
        payload_digest=row.digest,
        first_delivery_id=delivery.delivery_id,
        signed_body_digest=delivery.body_digest,
        first_received_at=row.received_at,
        event=event,
    )


class SignedWorldIngress:
    """One configured source and HMAC key. No caller-supplied tenant routing."""

    def __init__(
        self, *, authenticated_principal: Principal, binding: SourceBinding, secret: bytes
    ):
        actor = _principal(authenticated_principal)
        try:
            binding = SourceBinding.model_validate(binding.model_dump(mode="python"))
        except (AttributeError, ValidationError):
            _fail(WorldEventErrorCode.DENIED)
        if actor != binding.collector or type(secret) is not bytes or not 32 <= len(secret) <= 128:
            _fail(WorldEventErrorCode.DENIED)
        self._binding = binding
        self._secret = secret

    async def ingest(
        self,
        session: AsyncSession,
        *,
        event_type: str,
        delivery_id: UUID,
        signature: str,
        body: bytes,
    ) -> IngestReceipt:
        require_transaction(session)
        if (
            not isinstance(delivery_id, UUID)
            or type(body) is not bytes
            or not 0 < len(body) <= MAX_BODY_BYTES
        ):
            _fail(WorldEventErrorCode.INVALID_INPUT)
        if (
            not isinstance(signature, str)
            or re.fullmatch(r"sha256=[0-9a-f]{64}", signature) is None
            or not hmac.compare_digest(
                signature, "sha256=" + hmac.new(self._secret, body, hashlib.sha256).hexdigest()
            )
        ):
            _fail(WorldEventErrorCode.INVALID_SIGNATURE)
        binding = self._binding
        event = _parse(binding, event_type, body)
        tenant, source_id = binding.collector.tenant_id, binding.source_id
        body_digest, digest = _sha(body), contract_digest(event)
        event_id = _event_id(binding, event)
        async with session.begin_nested():
            source_pin = await _ingress_scope(session, binding)
            now = await database_clock(session)
            if event.event_time > now + MAX_FUTURE_SKEW:
                _fail(WorldEventErrorCode.INVALID_INPUT)
            key = (tenant, source_id)
            cursor = await session.get(SignedEventCursorRow, key, populate_existing=True)
            if (source_pin is None) != (cursor is None):
                _fail(WorldEventErrorCode.INCONSISTENT)
            if source_pin is None:
                session.add(
                    SignedEventSourceRow(
                        tenant_id=tenant,
                        source_id=source_id,
                        asset_id=binding.asset_id,
                        kind=binding.kind.value,
                        binding=binding.model_dump(mode="json"),
                        digest=contract_digest(binding),
                        created_at=now,
                    )
                )
                await session.flush()
            prior_delivery = await session.get(SignedDeliveryRow, (*key, delivery_id))
            prior_event = await session.get(SignedEventRow, (*key, event_id))
            if prior_delivery is not None:
                if prior_delivery.body_digest != body_digest or prior_delivery.event_id != event_id:
                    _fail(WorldEventErrorCode.DELIVERY_CONFLICT)
                if prior_event is None or _event(prior_event, binding) != event:
                    _fail(WorldEventErrorCode.INCONSISTENT)
                return IngestReceipt(
                    disposition=ReceiptDisposition.DUPLICATE_DELIVERY,
                    source_id=source_id,
                    delivery_id=delivery_id,
                    event_id=event_id,
                    event_digest=digest,
                    body_digest=body_digest,
                    received_at=prior_delivery.received_at,
                    cursor=await _cursor(session, cursor),
                )
            if cursor is not None:
                await _cursor(session, cursor)
                if now < cursor.last_received_at:
                    _fail(WorldEventErrorCode.INCONSISTENT)
            if prior_event is not None:
                if _event(prior_event, binding) != event:
                    _fail(WorldEventErrorCode.INCONSISTENT)
                count = await session.scalar(
                    select(func.count())
                    .select_from(SignedDeliveryRow)
                    .where(
                        SignedDeliveryRow.tenant_id == tenant,
                        SignedDeliveryRow.source_id == source_id,
                        SignedDeliveryRow.event_id == event_id,
                    )
                )
                if not count:
                    _fail(WorldEventErrorCode.INCONSISTENT)
                if count >= MAX_DELIVERY_ALIASES:
                    _fail(WorldEventErrorCode.LIMIT)
                disposition = ReceiptDisposition.DUPLICATE_EVENT
            else:
                # At a fixed entity version/time, never overwrite contradictory
                # signed content. Bound the number of variants before insertion.
                count = await session.scalar(
                    select(func.count())
                    .select_from(SignedEventRow)
                    .where(
                        SignedEventRow.tenant_id == tenant,
                        SignedEventRow.source_id == source_id,
                        SignedEventRow.entity_key == event.entity_key,
                        SignedEventRow.entity_version == event.entity_version,
                        SignedEventRow.occurred_at == event.event_time,
                    )
                )
                if count >= MAX_VARIANTS:
                    _fail(WorldEventErrorCode.LIMIT)
                disposition = ReceiptDisposition.NEW_EVENT
                session.add(
                    SignedEventRow(
                        tenant_id=tenant,
                        source_id=source_id,
                        id=event_id,
                        entity_key=event.entity_key,
                        entity_version=event.entity_version,
                        occurred_at=event.event_time,
                        received_at=now,
                        payload=event.model_dump(mode="json"),
                        digest=digest,
                    )
                )
                await session.flush()
            session.add(
                SignedDeliveryRow(
                    tenant_id=tenant,
                    source_id=source_id,
                    delivery_id=delivery_id,
                    event_id=event_id,
                    body_digest=body_digest,
                    received_at=now,
                )
            )
            await session.flush()
            previous_time = cursor.max_event_time if cursor is not None else None
            if cursor is None:
                cursor = SignedEventCursorRow(
                    tenant_id=tenant,
                    source_id=source_id,
                    event_count=1,
                    delivery_count=1,
                    max_event_time=event.event_time,
                    last_received_at=now,
                    last_delivery_id=delivery_id,
                )
                session.add(cursor)
            else:
                cursor.delivery_count += 1
                if disposition is ReceiptDisposition.NEW_EVENT:
                    cursor.event_count += 1
                cursor.max_event_time = max(cursor.max_event_time, event.event_time)
                cursor.last_received_at = now
                cursor.last_delivery_id = delivery_id
            session.add(
                AuditEvent(
                    id=uuid4(),
                    tenant_id=tenant,
                    actor=f"service_worker:{binding.collector.id}",
                    action="world.signed_event.accepted",
                    resource_type="source_connection",
                    resource_id=str(source_id),
                    outcome=disposition.value,
                    correlation_id=delivery_id,
                    created_at=now,
                    details={
                        "event_id": str(event_id),
                        "event_digest": digest,
                        "body_digest": body_digest,
                        "binding_digest": contract_digest(binding),
                        "event_time": event.event_time.isoformat(),
                        "received_at": now.isoformat(),
                        "late_event": previous_time is not None
                        and event.event_time < previous_time,
                        "cursor_event_time": cursor.max_event_time.isoformat(),
                        "event_count": cursor.event_count,
                        "delivery_count": cursor.delivery_count,
                    },
                )
            )
            await session.flush()
            return IngestReceipt(
                disposition=disposition,
                source_id=source_id,
                delivery_id=delivery_id,
                event_id=event_id,
                event_digest=digest,
                body_digest=body_digest,
                received_at=now,
                cursor=await _cursor(session, cursor),
            )


class SignedWorldIngressRegistry:
    """Server-installed immutable map; require a distinct HMAC key per source."""

    def __init__(self, ingresses: tuple[SignedWorldIngress, ...]):
        if type(ingresses) is not tuple or len(ingresses) > 128:
            _fail(WorldEventErrorCode.DENIED)
        by_id = {}
        keys = set()
        for ingress in ingresses:
            if type(ingress) is not SignedWorldIngress:
                _fail(WorldEventErrorCode.DENIED)
            source_id = ingress._binding.source_id
            key_digest = hashlib.sha256(ingress._secret).digest()
            if source_id in by_id or key_digest in keys:
                _fail(WorldEventErrorCode.DENIED)
            by_id[source_id] = ingress
            keys.add(key_digest)
        self._by_id = MappingProxyType(by_id)

    def resolve(self, source_id: UUID) -> SignedWorldIngress:
        ingress = self._by_id.get(source_id)
        if ingress is None:
            _fail(WorldEventErrorCode.DENIED)
        return ingress


class WorldEventReader:
    """Exact authenticated tenant member; all subject/target assets need live ACLs."""

    def __init__(self, *, authenticated_principal: Principal):
        actor = _principal(authenticated_principal)
        if actor.type is not PrincipalType.HUMAN_USER:
            _fail(WorldEventErrorCode.DENIED)
        self._actor = actor

    async def _assets(self, session, ids):
        require_transaction(session)
        actor = self._actor
        if await active_member_role(session, actor.tenant_id, actor.id) is None:
            _fail(WorldEventErrorCode.DENIED)
        authorized = set(
            await session.scalars(
                text("""
                SELECT a.id FROM identity.assets a
                JOIN identity.asset_acl acl ON acl.tenant_id=a.tenant_id AND acl.asset_id=a.id
                WHERE a.tenant_id=:tenant AND a.id=ANY(CAST(:assets AS uuid[]))
                    AND a.status='active' AND acl.principal_type='human_user'
                    AND acl.principal_id=:actor AND acl.permission IN ('read','repo_read','observe')
                ORDER BY a.id FOR SHARE OF a, acl
            """),
                {"tenant": actor.tenant_id, "assets": list(ids), "actor": actor.id},
            )
        )
        if authorized != set(ids):
            _fail(WorldEventErrorCode.DENIED)

    async def _get_binding(self, session, source_id):
        require_transaction(session)
        if not isinstance(source_id, UUID):
            _fail(WorldEventErrorCode.INVALID_INPUT)
        row = await session.get(
            SignedEventSourceRow, (self._actor.tenant_id, source_id), populate_existing=True
        )
        if row is None:
            _fail(WorldEventErrorCode.NOT_FOUND)
        return _binding(row)

    async def _head(self, session, binding, entity_key):
        # Latest attempt first, then event time. No receipt time or arbitrary
        # confidence ordering participates in resolution.
        query = select(SignedEventRow).where(
            SignedEventRow.tenant_id == binding.collector.tenant_id,
            SignedEventRow.source_id == binding.source_id,
            SignedEventRow.entity_key == entity_key,
        )
        first = await session.scalar(
            query.order_by(
                SignedEventRow.entity_version.desc(),
                SignedEventRow.occurred_at.desc(),
                SignedEventRow.id,
            ).limit(1)
        )
        if first is None:
            return ()
        rows = tuple(
            await session.scalars(
                query.where(
                    SignedEventRow.entity_version == first.entity_version,
                    SignedEventRow.occurred_at == first.occurred_at,
                )
                .order_by(SignedEventRow.digest, SignedEventRow.id)
                .limit(MAX_VARIANTS + 1)
            )
        )
        if len(rows) > MAX_VARIANTS:
            _fail(WorldEventErrorCode.LIMIT)
        return tuple([await _evidence(session, row, binding) for row in rows])

    async def cursor(self, session: AsyncSession, *, source_id: UUID) -> StreamCursor:
        binding = await self._get_binding(session, source_id)
        # Counts also reveal activity on every dependency target. Lock the
        # complete set in a single sorted query, matching ingress lock order.
        await self._assets(session, {binding.asset_id, *binding.allowed_targets})
        if not _source_matches(await _source(session, binding), binding):
            _fail(WorldEventErrorCode.SOURCE_UNAVAILABLE)
        return await _cursor(
            session, await session.get(SignedEventCursorRow, (self._actor.tenant_id, source_id))
        )

    async def workflow_head(
        self, session: AsyncSession, *, source_id: UUID, run_id: int
    ) -> WorldHead:
        if type(run_id) is not int or not 1 <= run_id <= 2**63 - 1:
            _fail(WorldEventErrorCode.INVALID_INPUT)
        binding = await self._get_binding(session, source_id)
        await self._assets(session, {binding.asset_id})
        if binding.kind is not StreamKind.GITHUB_WORKFLOW_RUN:
            _fail(WorldEventErrorCode.INVALID_INPUT)
        if not _source_matches(await _source(session, binding), binding):
            return WorldHead(status=WorldStatus.UNKNOWN, unavailable_sources=(source_id,))
        evidence = await self._head(session, binding, f"run:{run_id}")
        return WorldHead(
            status=WorldStatus.DISPUTED
            if len(evidence) > 1
            else WorldStatus.REPORTED
            if evidence
            else WorldStatus.UNKNOWN,
            evidence=evidence,
        )

    async def dependency_head(
        self,
        session: AsyncSession,
        *,
        subject_asset_id: UUID,
        scope: DependencyScope,
    ) -> WorldHead:
        if not isinstance(subject_asset_id, UUID):
            _fail(WorldEventErrorCode.INVALID_INPUT)
        try:
            scope = DependencyScope.model_validate(scope.model_dump(mode="python"))
        except (AttributeError, ValidationError):
            _fail(WorldEventErrorCode.INVALID_INPUT)
        if subject_asset_id == scope.target_asset_id:
            _fail(WorldEventErrorCode.INVALID_INPUT)
        await self._assets(session, {subject_asset_id, scope.target_asset_id})
        rows = tuple(
            await session.scalars(
                select(SignedEventSourceRow)
                .where(
                    SignedEventSourceRow.tenant_id == self._actor.tenant_id,
                    SignedEventSourceRow.asset_id == subject_asset_id,
                    SignedEventSourceRow.kind == StreamKind.DEPENDENCY_ASSERTION.value,
                )
                .order_by(SignedEventSourceRow.source_id)
                .limit(MAX_DEPENDENCY_SOURCES + 1)
            )
        )
        if len(rows) > MAX_DEPENDENCY_SOURCES:
            _fail(WorldEventErrorCode.LIMIT)
        evidence = []
        unavailable = []
        for row in rows:
            binding = _binding(row)
            if scope.target_asset_id not in binding.allowed_targets:
                continue
            if not _source_matches(await _source(session, binding), binding):
                unavailable.append(binding.source_id)
                continue
            head = await self._head(session, binding, scope.entity_key)
            if not head:
                unavailable.append(binding.source_id)
            evidence.extend(head)
        if len(evidence) > 128:
            _fail(WorldEventErrorCode.LIMIT)
        # Contradictions between latest assertions from different sources or
        # equal-time variants of one source are never resolved by arrival order.
        values = {item.event.present for item in evidence}
        if len(values) > 1:
            status = WorldStatus.DISPUTED
        elif not values or unavailable:
            status = WorldStatus.UNKNOWN
        else:
            status = WorldStatus.REPORTED
        return WorldHead(
            status=status, evidence=tuple(evidence), unavailable_sources=tuple(unavailable)
        )

    async def history(
        self,
        session: AsyncSession,
        *,
        source_id: UUID,
        run_id: int | None = None,
        dependency_scope: DependencyScope | None = None,
        limit: int = 50,
    ) -> tuple[EventEvidence, ...]:
        if type(limit) is not int or not 1 <= limit <= 100:
            _fail(WorldEventErrorCode.INVALID_INPUT)
        binding = await self._get_binding(session, source_id)
        if binding.kind is StreamKind.GITHUB_WORKFLOW_RUN:
            await self._assets(session, {binding.asset_id})
            if (
                dependency_scope is not None
                or type(run_id) is not int
                or not 1 <= run_id <= 2**63 - 1
            ):
                _fail(WorldEventErrorCode.INVALID_INPUT)
            entity_key = f"run:{run_id}"
        else:
            if run_id is not None or dependency_scope is None:
                await self._assets(session, {binding.asset_id})
                _fail(WorldEventErrorCode.INVALID_INPUT)
            try:
                dependency_scope = DependencyScope.model_validate(
                    dependency_scope.model_dump(mode="python")
                )
            except (AttributeError, ValidationError):
                _fail(WorldEventErrorCode.INVALID_INPUT)
            await self._assets(session, {binding.asset_id, dependency_scope.target_asset_id})
            if dependency_scope.target_asset_id not in binding.allowed_targets:
                _fail(WorldEventErrorCode.DENIED)
            entity_key = dependency_scope.entity_key
        if not _source_matches(await _source(session, binding), binding):
            _fail(WorldEventErrorCode.SOURCE_UNAVAILABLE)
        rows = tuple(
            await session.scalars(
                select(SignedEventRow)
                .where(
                    SignedEventRow.tenant_id == self._actor.tenant_id,
                    SignedEventRow.source_id == source_id,
                    SignedEventRow.entity_key == entity_key,
                )
                .order_by(
                    SignedEventRow.entity_version.desc(),
                    SignedEventRow.occurred_at.desc(),
                    SignedEventRow.digest,
                )
                .limit(limit)
            )
        )
        return tuple([await _evidence(session, row, binding) for row in rows])
