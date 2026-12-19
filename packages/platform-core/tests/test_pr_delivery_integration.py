"""M02 controlled HTTP state with real PostgreSQL permit/approval history.

The existing test harness supplies synthetic mission/workspace facts; authority,
one-use permit, durable intent and all remote HTTP reads/writes are exercised.
No live transport or credentials.
"""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from aeo_contracts.budgets import BudgetUnits
from aeo_contracts.governance import ActionKind, ControlMode, DecisionOutcome, contract_digest
from aeo_contracts.missions import MissionState
from aeo_contracts.pr_delivery import DeliveryState, PRDeliveryPins, PRObservation
from aeo_github.pr_delivery import GitHubPRDelivery
from aeo_platform import local_verified_delivery, missions
from aeo_platform.authority import decide_approval, get_authority_status, list_pending_approvals
from aeo_platform.local_verified_delivery import (
    LocalVerifiedDelivery,
    PublishedRepository,
    VerifiedDeliveryDenied,
)
from aeo_platform.models import Asset
from aeo_platform.pr_delivery import PRDeliveryDenied, PRDeliveryService
from aeo_platform.pr_delivery_models import PRDeliveryIntent
from mission_test_fixtures import ARTIFACT
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from test_authority_integration import authority as authority_fixture  # noqa: F401
from test_authority_integration import ledger  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"),
    reason="Set AEO_TEST_DATABASE_URL to a disposable migrated PostgreSQL DB",
)


class ControlledRemote:
    def __init__(self, pins, *, visible=True, lose_response=True):
        self.pins = pins
        self.repo = {"id": pins.repository_id, "full_name": pins.repository}
        self.base_commit = pins.target.base_commit
        self.head_commit = pins.head_commit
        self.posts = 0
        self.gets = 0
        self.items = []
        self.visible = visible
        self.lose_response = lose_response
        self.path = f"/repos/{pins.repository}"

    def __call__(self, request):
        assert request.url.host == "api.github.com"
        assert "authorization" not in request.headers
        if request.method == "GET":
            self.gets += 1
            if request.url.path == self.path:
                return httpx.Response(200, json=self.repo)
            if request.url.path == f"{self.path}/git/ref/heads/{self.pins.target.base_branch}":
                return httpx.Response(
                    200,
                    json={
                        "ref": f"refs/heads/{self.pins.target.base_branch}",
                        "object": {"sha": self.base_commit, "type": "commit"},
                    },
                )
            if request.url.path == f"{self.path}/git/ref/heads/{self.pins.target.branch}":
                return httpx.Response(
                    200,
                    json={
                        "ref": f"refs/heads/{self.pins.target.branch}",
                        "object": {"sha": self.head_commit, "type": "commit"},
                    },
                )
            assert request.url.path == self.path + "/pulls"
            assert request.url.params["state"] == "all"
            assert request.url.params["head"] == (
                self.pins.repository.split("/")[0] + ":" + self.pins.target.branch
            )
            return httpx.Response(200, json=self.items if self.visible else [])
        assert request.method == "POST" and request.url.path == self.path + "/pulls"
        self.posts += 1
        body = json.loads(request.content)
        assert body == {
            "title": f"AEO mission {self.pins.mission_id}",
            "head": self.pins.target.branch,
            "base": self.pins.target.base_branch,
            "body": self.pins.marker,
            "draft": True,
        }
        # Commit external state before the connection breaks.
        self.items.append(
            {
                "number": 291,
                "draft": True,
                "state": "open",
                "body": body["body"],
                "head": {"repo": self.repo, "ref": body["head"], "sha": self.head_commit},
                "base": {"repo": self.repo, "ref": body["base"], "sha": self.base_commit},
            }
        )
        if self.lose_response:
            raise httpx.ReadTimeout("simulated dropped response", request=request)
        return httpx.Response(201, json=self.items[-1])


@pytest.fixture
async def verified(authority_fixture):  # noqa: F811
    authority = authority_fixture
    repo = f"fixture/repo-{authority.tenant.hex}"
    async with authority.ledger.sessions() as session, session.begin():
        await session.execute(
            update(Asset)
            .where(Asset.tenant_id == authority.tenant, Asset.id == authority.ledger.asset)
            .values(
                canonical_ref=f"https://github.com/{repo}",
                metadata_json={"provider": "github", "external_id": repo},
            )
        )
    authority.runtime.quote = BudgetUnits(cost_microusd=10, requests=1, steps=1, seconds=15)
    view = await authority.ready()
    pins = PRDeliveryPins(
        operation_id=uuid4(),
        tenant_id=authority.tenant,
        mission_id=view.spec.id,
        plan_version=view.current_plan_version,
        target=view.spec.target,
        artifact_digest=ARTIFACT,
        repository=repo,
        repository_id=54321,
        head_commit="f" * 40,
    )
    request = authority.request(ActionKind.CREATE_PR, args_digest=contract_digest(pins))
    return authority, view, pins, request


@pytest.mark.parametrize("vote", ["approved", "rejected", "unreviewed"])
async def test_review_request_rolls_back_and_waits_for_exact_quorum(verified, monkeypatch, vote):
    authority, view, pins, request = verified
    _, store = authority.gateway(pins.operation_id)
    status = await authority.run(get_authority_status, actor=authority.owner)
    lease = SimpleNamespace(
        expires_at=view.warrant.expires_at, hard_deadline=view.warrant.expires_at
    )
    runtime = SimpleNamespace(
        remote=PublishedRepository(
            pins.tenant_id, pins.target.asset_id, pins.repository, pins.repository_id
        ),
        coordinator=authority.owner,
        custody=authority.ledger,
        binding=SimpleNamespace(
            tenant_id=pins.tenant_id,
            mission_id=pins.mission_id,
            authority_epoch=status.authority_epoch,
        ),
        pins=pins,
        request=request,
        material=SimpleNamespace(
            checkpoint_digest=view.checkpoint.digest, verification_digest=ARTIFACT
        ),
        _store=lambda: store,
        _live=AsyncMock(return_value=(view, lease)),
        _ledger_clear=AsyncMock(return_value=True),
        _reservation=AsyncMock(return_value=None),
    )

    async def submit():
        return await LocalVerifiedDelivery._advance(
            runtime, MissionState.READY_TO_DELIVER, MissionState.WAITING_APPROVAL
        )

    reviewer = authority.reviewers[0]
    with monkeypatch.context() as patch:
        patch.setattr(
            missions, "_append_event", AsyncMock(side_effect=RuntimeError("event failed"))
        )
        with pytest.raises(RuntimeError, match="event failed"):
            await submit()
    assert not await authority.run(list_pending_approvals, actor=reviewer)
    assert (await authority.ledger.current()).state is MissionState.READY_TO_DELIVER

    waiting = await submit()
    assert waiting.mission.state is MissionState.WAITING_APPROVAL
    (pending,) = await authority.run(list_pending_approvals, actor=reviewer)
    assert pending.operation_id == pins.operation_id
    events = await authority.ledger.assert_audit()
    assert events[-1].policy_decision_id == pending.decision_id
    monkeypatch.setattr(
        local_verified_delivery,
        "_current",
        AsyncMock(return_value=(waiting.mission, lease, authority.policy.assets[0])),
    )
    with pytest.raises(VerifiedDeliveryDenied, match="review_event_mismatch"):
        await LocalVerifiedDelivery.review_ready(runtime, uuid4())
    for actor in authority.reviewers[:2]:
        assert not await LocalVerifiedDelivery.review_ready(runtime, waiting.event_id)
        approved = actor == reviewer or vote != "rejected"
        await authority.run(
            decide_approval,
            actor=actor,
            decision_id=pending.decision_id,
            expected_binding_digest=pending.binding_digest,
            approve=approved,
            validated_review_digest=ARTIFACT if approved and vote != "unreviewed" else None,
        )
    if vote == "approved":
        assert await LocalVerifiedDelivery.review_ready(runtime, waiting.event_id)
    else:
        with pytest.raises(VerifiedDeliveryDenied, match="review_rejected|validated_review"):
            await LocalVerifiedDelivery.review_ready(runtime, waiting.event_id)


@pytest.fixture
async def delivery(verified):
    authority, view, pins, request = verified
    gateway, _ = authority.gateway(pins.operation_id)
    pending = await gateway.authorize(request)
    assert pending.decision.outcome == DecisionOutcome.REQUIRE_APPROVAL
    await authority.approval(pending.decision)
    await authority.approval(pending.decision, actor=authority.reviewers[1])
    view = (await authority.ledger.transition(view, MissionState.WAITING_APPROVAL)).mission
    await authority.ledger.transition(view, MissionState.DELIVERING)
    result = await gateway.authorize(request)
    assert result.permit is not None, result.decision.reason_code
    try:
        yield authority, pins, request, result.permit
    finally:
        async with authority.ledger.sessions() as session, session.begin():
            await session.execute(
                PRDeliveryIntent.__table__.delete().where(
                    PRDeliveryIntent.tenant_id == authority.tenant
                )
            )


def service(authority, remote, *, actor=None):
    return PRDeliveryService(
        authority.ledger.sessions,
        actor=actor or authority.principal,
        runtime_resolver=authority.runtime,
        remote=remote,
    )


async def test_m02_response_loss_restart_and_concurrent_replay(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins, visible=False)
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        first = service(authority, remote)
        result = await first.dispatch(pins, request, permit)
        assert result.state == DeliveryState.UNCERTAIN
        assert result.remote_number is None
        assert len(remote_state.items) == remote_state.posts == 1
    # New service and HTTP client, same DB and actual remote state. Absence on
    # initial reads never authorizes another write.
    remote_state.visible = True
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        recovered = service(authority, remote)
        results = await asyncio.gather(
            recovered.dispatch(pins, request, permit),
            recovered.reconcile(pins.operation_id),
            recovered.dispatch(pins, request, permit),
        )
        assert all(result.state == DeliveryState.OBSERVED for result in results)
        assert all(result.remote_number == 291 for result in results)
        expected = PRObservation(
            repository_id=pins.repository_id,
            number=291,
            head_commit=pins.head_commit,
            base_commit=pins.target.base_commit,
            head_branch=pins.target.branch,
            base_branch=pins.target.base_branch,
            marker=pins.marker,
        )
        assert all(result.evidence_digest == contract_digest(expected) for result in results)
        assert remote_state.posts == len(remote_state.items) == 1
        with pytest.raises(PRDeliveryDenied):
            await service(authority, remote, actor=authority.reviewers[0]).reconcile(
                pins.operation_id
            )
        stranger = authority.principal.model_copy(update={"tenant_id": uuid4()})
        with pytest.raises((PRDeliveryDenied, ValueError, RuntimeError)):
            await service(authority, remote, actor=stranger).dispatch(pins, request, permit)
    async with authority.ledger.sessions() as session:
        row = await session.scalar(
            select(PRDeliveryIntent).where(PRDeliveryIntent.operation_id == pins.operation_id)
        )
        assert row.state == "observed" and row.pin_digest == contract_digest(pins)


async def test_unapproved_or_mutated_binding_never_reaches_remote(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins)
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        delivery_service = service(authority, remote)
        publisher = AsyncMock()
        publishing = PRDeliveryService(
            authority.ledger.sessions,
            actor=authority.principal,
            runtime_resolver=authority.runtime,
            remote=remote,
            execution_fence=AsyncMock(),
            publish_branch=publisher,
        )
        with pytest.raises(PRDeliveryDenied):
            await publishing.dispatch(pins, request, permit)
        publisher.assert_not_awaited()
        fake_permit = permit.model_copy(update={"permit_id": uuid4()})
        with pytest.raises(PRDeliveryDenied):
            await delivery_service.dispatch(pins, request, fake_permit)
        changed = pins.model_copy(update={"head_commit": "d" * 40})
        with pytest.raises(PRDeliveryDenied):
            await delivery_service.dispatch(changed, request, permit)
        assert remote_state.posts == remote_state.gets == 0
        assert (
            await delivery_service.dispatch(pins, request, permit)
        ).state == DeliveryState.OBSERVED
        assert remote_state.posts == 1


async def test_remote_pin_mismatch_never_posts(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins)
    remote_state.head_commit = "e" * 40
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        delivery_service = service(authority, remote)
        result = await delivery_service.dispatch(pins, request, permit)
        assert result.state == DeliveryState.BLOCKED
        remote_state.head_commit = pins.head_commit
        assert (
            await delivery_service.dispatch(pins, request, permit)
        ).state == DeliveryState.BLOCKED
        assert remote_state.posts == 0


async def test_mismatched_or_duplicate_remote_pr_remains_uncertain(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins, visible=False)
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        delivery_service = service(authority, remote)
        assert (
            await delivery_service.dispatch(pins, request, permit)
        ).state == DeliveryState.UNCERTAIN
        remote_state.visible = True
        remote_state.items[0]["head"]["sha"] = "e" * 40
        assert (
            await delivery_service.reconcile(pins.operation_id)
        ).state == DeliveryState.UNCERTAIN
        remote_state.items[0]["head"]["sha"] = pins.head_commit
        remote_state.items.append(dict(remote_state.items[0], number=292))
        assert (
            await delivery_service.dispatch(pins, request, permit)
        ).state == DeliveryState.UNCERTAIN
        remote_state.items.pop()
        assert (await delivery_service.reconcile(pins.operation_id)).state == DeliveryState.OBSERVED
        assert remote_state.posts == 1


async def test_two_initial_dispatches_share_one_external_write(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins)
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        delivery_service = service(authority, remote)
        results = await asyncio.gather(
            delivery_service.dispatch(pins, request, permit),
            delivery_service.dispatch(pins, request, permit),
            return_exceptions=True,
        )
        assert any(getattr(result, "state", None) == DeliveryState.OBSERVED for result in results)
        assert all(
            getattr(result, "state", None) == DeliveryState.OBSERVED
            or isinstance(result, PRDeliveryDenied)
            for result in results
        )
        assert remote_state.posts == len(remote_state.items) == 1


async def test_revocation_during_preflight_fences_post(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins)
    revoked = False

    async def handler(req):
        nonlocal revoked
        response = remote_state(req)
        if req.method == "GET" and req.url.path.endswith("/pulls") and not revoked:
            await authority.control(ControlMode.FREEZE_WRITE)
            revoked = True
        return response

    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(handler)) as remote:
        result = await service(authority, remote).dispatch(pins, request, permit)
        assert revoked and result.state == DeliveryState.BLOCKED
        assert remote_state.posts == 0


async def test_database_prevents_rewind_and_pin_mutation(delivery):
    authority, pins, request, permit = delivery
    remote_state = ControlledRemote(pins, visible=False)
    async with GitHubPRDelivery(pins, transport=httpx.MockTransport(remote_state)) as remote:
        result = await service(authority, remote).dispatch(pins, request, permit)
        assert result.state == DeliveryState.UNCERTAIN
    for values in ({"state": "dispatching"}, {"pin_digest": "sha256:" + "e" * 64}):
        async with authority.ledger.sessions() as session:
            with pytest.raises(DBAPIError):
                async with session.begin():
                    await session.execute(
                        update(PRDeliveryIntent)
                        .where(PRDeliveryIntent.operation_id == pins.operation_id)
                        .values(**values)
                    )
    assert remote_state.posts == 1
