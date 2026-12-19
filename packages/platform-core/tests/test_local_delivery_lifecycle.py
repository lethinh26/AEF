"""Focused denial tests independent of the opt-in real delivery fixture."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aeo_contracts.budgets import (
    UNIT_FIELDS,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.missions import MissionState
from aeo_contracts.pr_delivery import DeliveryState
from aeo_platform import local_verified_delivery as delivery
from aeo_platform.authority_gateway import PostgresAuthorizationStore
from aeo_platform.budgets import _request_digest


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
