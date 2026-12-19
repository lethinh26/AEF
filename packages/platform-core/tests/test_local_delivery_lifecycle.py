"""Focused denial tests independent of the opt-in real delivery fixture."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from aeo_contracts.budgets import (
    UNIT_FIELDS,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.governance import ActionKind
from aeo_contracts.missions import MissionState
from aeo_contracts.pr_delivery import DeliveryState, PRDeliveryPins
from aeo_platform import local_verified_delivery as delivery
from aeo_platform.authority_gateway import PostgresAuthorizationStore
from aeo_platform.budgets import _request_digest
from runtime_test_fixtures import configuration


@pytest.mark.parametrize("failure", [None, "existing", "lost", "moved", "revoked"])
async def test_publication_is_one_shot_and_requires_remote_readback(monkeypatch, failure):
    binding, _, mission = configuration()
    installed = delivery.PublishedRepository(
        binding.tenant_id, binding.asset_id, "org/repo", 42, True
    )
    pins = PRDeliveryPins(
        operation_id=uuid4(),
        tenant_id=binding.tenant_id,
        mission_id=binding.mission_id,
        plan_version=binding.plan_version,
        target=mission.spec.target,
        artifact_digest="sha256:" + "a" * 64,
        repository=installed.repository,
        repository_id=installed.repository_id,
        head_commit="d" * 40,
    )
    request = delivery.draft_request(
        binding, binding.principal, pins, ("main.sh",), ActionKind.PUBLISH_DRAFT
    )
    head = SimpleNamespace(
        oid=pins.head_commit, base=pins.target.base_commit, provenance_digest=pins.artifact_digest
    )
    records = {}

    @asynccontextmanager
    async def transaction():
        changes = {}
        yield SimpleNamespace(
            get=AsyncMock(side_effect=lambda model, key: records.get(key)),
            add=lambda row: changes.update({row.id: row}),
        )
        records.update(changes)

    runtime = delivery.LocalVerifiedDelivery(
        SimpleNamespace(sessions=SimpleNamespace(begin=transaction)),
        None,
        binding,
        None,
        None,
        None,
        SimpleNamespace(head=head),
        installed,
        pins,
        request,
    )
    permit = SimpleNamespace(id=uuid4(), budget_reservation_id=uuid4())
    now = datetime.now(UTC)
    denied = delivery.VerifiedDeliveryDenied("fenced")
    grant = (permit, now + timedelta(seconds=10))
    claim = AsyncMock(return_value=grant)
    if failure == "revoked":
        claim.side_effect = [grant, denied, grant]
    monkeypatch.setattr(delivery.LocalVerifiedDelivery, "_claimed", claim)
    monkeypatch.setattr(delivery.LocalVerifiedDelivery, "_fresh", AsyncMock())
    monkeypatch.setattr(delivery, "database_clock", AsyncMock(return_value=now))
    remote = MagicMock(pins=pins, preflight_publication=AsyncMock(), preflight=AsyncMock())
    if failure == "existing":
        remote.preflight_publication.side_effect = denied
    if failure == "moved":
        remote.preflight.side_effect = denied

    async def write():
        assert records[runtime._intent_id].action == "delivery.github_branch.started"
        if failure == "lost":
            raise TimeoutError

    push = AsyncMock(side_effect=write)
    if failure:
        with pytest.raises((delivery.VerifiedDeliveryDenied, TimeoutError)):
            await runtime.publish_github_branch(remote, push)
        assert runtime._observed_id not in records
    else:
        await runtime.publish_github_branch(remote, push)
        remote.preflight.assert_awaited_once()
        observed = records[runtime._observed_id]
        assert observed.action == "delivery.github_branch.observed"
        assert runtime._matches_audit(observed, permit, observed=True)
    with pytest.raises(delivery.VerifiedDeliveryDenied):
        await runtime.publish_github_branch(remote, push)
    assert push.await_count == (0 if failure in {"existing", "revoked"} else 1)


async def test_published_repository_requires_exact_installed_identity():
    binding = SimpleNamespace(tenant_id=uuid4(), asset_id=uuid4())
    source = delivery.PublishedRepository(binding.tenant_id, binding.asset_id, "org/repo", 42)
    metadata = {"provider": "github", "external_id": "org/repo", "github_repository_id": 42}
    row = SimpleNamespace(canonical_ref="https://github.com/org/repo", metadata_json=metadata)
    session = SimpleNamespace(scalar=AsyncMock(return_value=row))
    assert await delivery._repository(session, binding, source) == "org/repo"
    for change in (
        {"github_repository_id": 43},
        {"github_repository_id": "42"},
        {"local_pr_fixture": True},
        {"external_id": "org/other"},
    ):
        row.metadata_json = metadata | change
        with pytest.raises(delivery.VerifiedDeliveryDenied):
            await delivery._repository(session, binding, source)
    row.metadata_json = metadata
    binding.tenant_id = uuid4()
    with pytest.raises(delivery.VerifiedDeliveryDenied):
        await delivery._repository(session, binding, source)
    with pytest.raises(delivery.VerifiedDeliveryDenied):
        await delivery.LocalVerifiedDelivery.publish_for_claimed_intent(
            SimpleNamespace(remote=source)
        )


@pytest.mark.parametrize("shortest", ["mission", "warrant", "lease"])
def test_delivery_hard_deadline_respects_each_limit(shortest):
    start = datetime(2026, 5, 4, tzinfo=UTC)
    early, late = start + timedelta(minutes=1), start + timedelta(minutes=10)
    mission = SimpleNamespace(
        started_at=start,
        warrant=SimpleNamespace(expires_at=early if shortest == "warrant" else late),
        spec=SimpleNamespace(
            resources=SimpleNamespace(max_elapsed_seconds=60 if shortest == "mission" else 600)
        ),
    )
    lease = SimpleNamespace(hard_deadline=early if shortest == "lease" else late)
    assert delivery._hard_deadline(mission, lease) == early


@pytest.fixture
def admission(monkeypatch):
    now = datetime(2026, 5, 4, tzinfo=UTC)
    request = ReservationRequest(
        tenant_id=uuid4(),
        goal_id=uuid4(),
        goal_version=1,
        mission_id=uuid4(),
        operation_id=uuid4(),
        action_digest="sha256:" + "a" * 64,
        amount=delivery._QUOTE,
        lease_seconds=30,
    )
    hold = SimpleNamespace(
        id=uuid4(),
        request_digest=_request_digest(request),
        status=ReservationStatus.RESERVED,
        claim_id=None,
        month_start=utc_month_start(now),
        expires_at=now + timedelta(seconds=30),
        **{f"hold_{unit}": getattr(request.amount, unit) for unit in UNIT_FIELDS},
    )
    runtime = SimpleNamespace(
        pins=SimpleNamespace(operation_id=request.operation_id),
        _reservation=AsyncMock(return_value=hold),
    )
    parent = AsyncMock(return_value=True)
    locked = AsyncMock()
    monkeypatch.setattr(PostgresAuthorizationStore, "_budget_available", parent)
    monkeypatch.setattr(delivery, "_locked_accounts", locked)
    store = delivery._LocalDeliveryAuthorizationStore(
        None,
        authenticated_principal=None,
        operation_id=request.operation_id,
        runtime_facts_resolver=runtime,
    )
    return SimpleNamespace(
        store=store,
        request=request,
        hold=hold,
        runtime=runtime,
        parent=parent,
        locked=locked,
        now=now,
        mission=SimpleNamespace(state=MissionState.DELIVERING),
        session=object(),
    )


@pytest.mark.parametrize(
    "mismatch", ["missing", "digest", "status", "expired", "month", "claim", "amount"]
)
async def test_delivery_cannot_reuse_wrong_or_stale_hold(admission, mismatch):
    a = admission
    if mismatch == "missing":
        a.runtime._reservation.return_value = None
    elif mismatch == "digest":
        a.hold.request_digest = "sha256:" + "b" * 64
    elif mismatch == "status":
        a.hold.status = ReservationStatus.STARTED
    elif mismatch == "expired":
        a.hold.expires_at = a.now
    elif mismatch == "month":
        a.hold.month_start = a.now.date().replace(month=4, day=1)
    elif mismatch == "claim":
        a.hold.claim_id = uuid4()
    else:
        a.hold.hold_requests += 1
    assert not await a.store._budget_available(
        a.session, a.mission, a.request, a.now, permit_row=None
    )
    a.locked.assert_not_awaited()
    a.parent.assert_not_awaited()


async def test_delivery_reuses_only_preheld_budget_and_preserves_parent_checks(admission):
    a = admission
    a.parent.return_value = False
    assert not await a.store._budget_available(
        a.session, a.mission, a.request, a.now, permit_row=None
    )
    a.locked.assert_awaited_once_with(a.session, a.hold)
    assert a.parent.await_args.kwargs["permit_row"].budget_reservation_id == a.hold.id

    a.parent.reset_mock()
    a.runtime._reservation.reset_mock()
    actual_permit = object()
    assert not await a.store._budget_available(
        a.session, a.mission, a.request, a.now, permit_row=actual_permit
    )
    assert a.parent.await_args.kwargs["permit_row"] is actual_permit
    a.runtime._reservation.assert_not_awaited()

    a.mission.state = MissionState.WAITING_APPROVAL
    assert not await a.store._budget_available(
        a.session, a.mission, a.request, a.now, permit_row=None
    )
    assert a.parent.await_args.kwargs["permit_row"] is None
    a.runtime._reservation.assert_not_awaited()


@pytest.mark.parametrize(
    "state",
    [
        DeliveryState.PREPARED,
        DeliveryState.DISPATCHING,
        DeliveryState.UNCERTAIN,
        DeliveryState.BLOCKED,
    ],
)
async def test_unobserved_delivery_does_not_reach_settlement(state):
    runtime = SimpleNamespace(
        _intent=AsyncMock(return_value=SimpleNamespace(state=state)),
        _permit=AsyncMock(),
        _observe=AsyncMock(),
    )
    with pytest.raises(delivery.VerifiedDeliveryDenied, match="observed_pr_intent_required"):
        await delivery.LocalVerifiedDelivery._observed_settlement(runtime, object())
    runtime._permit.assert_not_awaited()
    runtime._observe.assert_not_awaited()
