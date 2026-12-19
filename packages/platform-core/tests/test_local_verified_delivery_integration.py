"""Opt-in real executor, Docker/S3/PG evidence, Git CAS and controlled HTTP PR.

Delivery lifecycle gates consume actual persisted approval, reservation and
observation evidence. Provider HTTP and GitHub HTTP are controlled fixtures.
No live remote, credentials, or production data. Requires explicit opt-in.
"""

import asyncio
import json
import os
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.routes import governance
from aeo_contracts.budgets import BudgetScope, ReservationStatus
from aeo_contracts.governance import DecisionOutcome, Principal, PrincipalType, contract_digest
from aeo_contracts.missions import AcceptanceCriterion, AcceptanceKind, MissionState
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.pr_delivery import DeliveryState
from aeo_github.pr_delivery import GitHubPRDelivery
from aeo_platform.authority import database_clock, effective_epoch, lock_authority
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.authority_models import AuthorityDecision, AuthorityPermit
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.budgets import get_budget_reservation
from aeo_platform.db import get_session
from aeo_platform.local_mission_executor import LocalMissionExecutor
from aeo_platform.local_mission_start import LocalMissionStarter
from aeo_platform.local_verified_delivery import LocalVerifiedDelivery
from aeo_platform.mission_models import MissionEvent
from aeo_platform.mission_workspace_custody import WorkspaceCustody
from aeo_platform.models import ArtifactMetadata, Asset, AuditEvent, IdempotencyKey
from aeo_platform.portfolio import get_resource_lease
from aeo_platform.pr_delivery import PRDeliveryService
from aeo_platform.pr_delivery_models import PRDeliveryIntent
from aeo_platform.provider_models import (
    ProviderCurrent,
    ProviderGrantRecord,
    ProviderProbeAttempt,
    ProviderProfileVersion,
)
from aeo_platform.provider_probe import ProviderProbe
from aeo_platform.provider_registry import (
    AuthorizedProbeRunner,
    PostgresProviderRegistry,
    publish_invocation_grant,
    publish_provider,
)
from aeo_platform.runtime_authority import LiveRuntimePolicySource, PostgresRuntimeAuthority
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.workspace_tools import LocalRepository, LocalRepositoryRegistry
from fastapi import FastAPI
from runtime_test_fixtures import FakeDNS, FakeTransport, FakeVault, configuration, response
from sqlalchemy import select, update
from test_docker_case_verifier import cli_executor, make_verifier  # noqa: F401
from test_git_workspace import BASE_SCRIPT, FIXED_SCRIPT, local_repository  # noqa: F401
from test_portfolio_integration import authority, config, ledger, portfolio  # noqa: F401
from test_provider_registry_integration import probe_response
from test_workspace_integration import durable_store  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("AEO_TEST_LOCAL_PR_DELIVERY") != "1"
    or not os.getenv("AEO_TEST_DATABASE_URL")
    or not os.getenv("AEO_TEST_S3_ENDPOINT"),
    reason="Explicit opt-in to disposable PG/S3, Docker and local Git PR delivery fixture",
)


@pytest.fixture
def durable():
    return True


@pytest.fixture
async def cleanup_delivery(portfolio):  # noqa: F811
    yield
    async with portfolio.ledger.sessions.begin() as session:
        for model in (
            IdempotencyKey,
            PRDeliveryIntent,
            ProviderGrantRecord,
            ProviderProbeAttempt,
            ProviderCurrent,
            ProviderProfileVersion,
        ):
            await session.execute(
                model.__table__.delete().where(model.tenant_id == portfolio.tenant)
            )


class ControlledGitHub:
    """Actual native Git ref reads behind the controlled HTTP response fixture."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.pins = runtime.pins
        self.posts = 0
        self.items = []
        self.hide_observation = True

    async def __call__(self, req):
        pins = self.pins
        remote = self.runtime.remote
        assert req.url.host == "api.github.com" and "authorization" not in req.headers
        path = f"/repos/{pins.repository}"
        repo = {"id": pins.repository_id, "full_name": pins.repository}
        if req.method == "GET":
            if req.url.path == path:
                return httpx.Response(200, json=repo)
            if req.url.path.startswith(path + "/git/ref/heads/"):
                branch = req.url.path.removeprefix(path + "/git/ref/heads/")
                assert branch in {pins.target.base_branch, pins.target.branch}
                oid = await remote._ref(branch)
                return httpx.Response(
                    200 if oid else 404,
                    json={"ref": f"refs/heads/{branch}", "object": {"sha": oid, "type": "commit"}},
                )
            assert req.url.path == path + "/pulls"
            return httpx.Response(200, json=[] if self.hide_observation else self.items)
        assert req.method == "POST" and req.url.path == path + "/pulls"
        body = json.loads(req.content)
        assert body["head"] == pins.target.branch and body["base"] == pins.target.base_branch
        assert body["body"] == pins.marker and body["draft"] is True
        head, base = await remote._ref(body["head"]), await remote._ref(body["base"])
        assert head == pins.head_commit and base == pins.target.base_commit
        self.posts += 1
        self.items.append(
            {
                "number": 17,
                "draft": True,
                "state": "open",
                "body": body["body"],
                "head": {"ref": body["head"], "sha": head, "repo": repo},
                "base": {"ref": body["base"], "sha": base, "repo": repo},
            }
        )
        raise httpx.ReadTimeout("controlled response loss", request=req)


class FixtureOnlyPRBridge:
    """Test composition only: no production Git publish grant is implied."""

    def __init__(self, runtime, http):
        self.runtime, self.http = runtime, http
        self.pins = runtime.pins

    async def preflight(self):
        await self.runtime.publish_for_claimed_intent()
        await self.http.preflight()

    async def create_once(self):
        await self.http.create_once()

    async def find(self):
        return await self.http.find()


async def test_verified_executor_to_native_git_and_pr_intent(
    portfolio,  # noqa: F811
    local_repository,  # noqa: F811
    cli_executor,  # noqa: F811
    durable_store,  # noqa: F811
    cleanup_delivery,
    tmp_path,
    monkeypatch,
):
    root, git, commit, source = local_repository
    auth = portfolio.authority
    spec = auth.ledger.spec
    sessions = auth.ledger.sessions
    slug = f"fixture/repo-{auth.tenant.hex}"
    async with sessions.begin() as session:
        await session.execute(
            update(Asset)
            .where(
                Asset.tenant_id == auth.tenant,
                Asset.id == auth.ledger.asset,
            )
            .values(
                canonical_ref=f"https://github.com/{slug}",
                metadata_json={"provider": "github", "external_id": slug, "local_pr_fixture": True},
            )
        )
    auth.ledger.spec = spec.model_copy(
        update={
            "target": spec.target.model_copy(update={"base_commit": commit}),
            "acceptance": (
                AcceptanceCriterion(
                    id="regression",
                    kind=AcceptanceKind.TEST,
                    verifier_ref="test:held-out",
                    required=True,
                ),
            ),
            "outcome_measurement": None,
        }
    )
    auth.proposed = auth.proposed.model_copy(update={"base_commit": commit})
    portfolio.candidates[auth.proposed.id] = (auth.ledger, auth.proposed)
    await portfolio.approve_all()
    mission = await auth.ledger.current()
    coordinator = Principal(id=uuid4(), tenant_id=auth.tenant, type=PrincipalType.SERVICE_WORKER)
    await portfolio.configure(config(scheduler_workers=(coordinator.id,), lease_seconds=120))
    async with sessions.begin() as session:
        global_row, local = await lock_authority(session, auth.tenant)
        now = await database_clock(session)
        _, provider, _ = configuration(
            mission,
            authority_epoch=effective_epoch(global_row, local),
            expires_at=min(now + timedelta(minutes=3), mission.warrant.expires_at),
            max_cost_microusd_per_request=20,
            input_price_microusd_per_million=100,
            output_price_microusd_per_million=100,
            max_model_requests=10,
            max_steps=10,
            max_elapsed_seconds=100,
        )
    await auth.run(publish_provider, actor=auth.owner, profile=provider.profile, expected_version=0)
    vault = FakeVault(auth.tenant)
    probe = AuthorizedProbeRunner(
        sessions,
        ProviderProbe(vault, FakeDNS(), FakeTransport([probe_response()])),
        frozenset({contract_digest(provider.profile)}),
    )
    await probe.run(
        actor=auth.owner, provider_id=provider.profile.id, version=1, operation_id=uuid4()
    )
    await auth.run(
        publish_invocation_grant,
        actor=auth.owner,
        provider_id=provider.profile.id,
        grant=provider.grant,
    )
    lease_id = (await portfolio.tick()).decision.outcomes[0].lease_id
    registry = PostgresProviderRegistry()
    async with sessions.begin() as session:
        binding = await registry.bind_allocated(
            session,
            coordinator=coordinator,
            lease_id=lease_id,
            provider_id=provider.profile.id,
        )
    baseline = await source.load(commit)
    verifier, _, _ = make_verifier(
        baseline,
        cli_executor,
        runtime_binding=binding,
        owner=auth.owner,
        timeout_seconds=25,
    )
    journal = tmp_path / "sandbox-journal"
    journal.mkdir(mode=0o700)
    starter = LocalMissionStarter(
        sessions,
        LocalRepositoryRegistry((LocalRepository(binding.tenant_id, binding.asset_id, source),)),
        cli_executor,
        verifier.registry,
        PostgresRuntimeAuthority(
            sessions,
            LiveRuntimePolicySource(load_runtime_snapshot, registry, require_resource_lease=True),
        ),
        sandbox_journal_root=journal,
    )
    patch = response(
        name="apply_patch",
        arguments=json.dumps(
            {
                "base_commit": commit,
                "workspace_digest": baseline.digest,
                "path": "main.sh",
                "preimage_digest": sha256_bytes(BASE_SCRIPT),
                "replacement": FIXED_SCRIPT.decode(),
            }
        ),
        call_id="repair",
    )
    store, s3 = durable_store
    executor = LocalMissionExecutor(
        coordinator,
        verifier.identity,
        verifier.runners[0].identity,
        starter,
        WorkspaceCustody(sessions, store),
        provider.profile.id,
        frozenset({contract_digest(provider.profile)}),
        vault,
        FakeDNS(),
        FakeTransport([patch, response(candidate="Candidate prepared")]),
        heartbeat_seconds=1,
        tool_runner_actor=Principal(
            id=uuid4(),
            tenant_id=auth.tenant,
            type=PrincipalType.SERVICE_WORKER,
        ),
    )
    result = await executor.run_allocated(lease_id)
    assert result.state is MissionState.READY_TO_DELIVER
    heartbeat = asyncio.create_task(executor._heartbeat(binding))
    runtime = None
    try:
        runtime = await LocalVerifiedDelivery.prepare(
            custody=executor.custody,
            coordinator=coordinator,
            binding=binding,
            registry=verifier.registry,
            verifier=verifier.identity,
            runner=verifier.runners[0].identity,
            source=source,
        )
        assert runtime.request.target.paths == ("main.sh",)
        assert runtime.material.candidate.as_dict()["main.sh"] == FIXED_SCRIPT
        assert await runtime.remote.absent(runtime.pins, runtime.material.head)
        with pytest.raises(ValueError):
            await runtime.publish_for_claimed_intent()

        # Swapping bytes under the same immutable reference cannot grant facts.
        current = await auth.ledger.current()
        ref = current.checkpoint.checkpoint.artifacts[1]
        async with sessions() as session:
            metadata = await session.get(ArtifactMetadata, ref.id)
        try:
            s3.put_object(Bucket=store.bucket, Key=metadata.storage_key, Body=b"swapped")
            async with sessions.begin() as session:
                assert (
                    await runtime.resolve(session, request=runtime.request, phase="evaluate")
                    is None
                )
        finally:
            s3.put_object(
                Bucket=store.bucket,
                Key=metadata.storage_key,
                Body=runtime.material.candidate.artifact,
            )

        async def pending_decisions():
            async with sessions() as session:
                return tuple(
                    await session.scalars(
                        select(AuthorityDecision).where(
                            AuthorityDecision.tenant_id == binding.tenant_id,
                            AuthorityDecision.operation_id == runtime.pins.operation_id,
                            AuthorityDecision.outcome == DecisionOutcome.REQUIRE_APPROVAL,
                        )
                    )
                )

        gateway = runtime.authorizer()
        assert (await gateway.authorize(runtime.request)).decision.outcome is DecisionOutcome.DENY
        assert not await pending_decisions()

        waiting = await runtime.wait_for_approval()
        assert waiting.mission.state is MissionState.WAITING_APPROVAL and not waiting.replayed
        (pending,) = await pending_decisions()
        assert pending.binding_digest is not None and pending.approval_deadline is not None
        async with sessions() as session:
            waiting_event = await session.get(MissionEvent, waiting.event_id)
        assert waiting_event is not None and waiting_event.policy_decision_id == pending.id
        with pytest.raises(ValueError):
            await runtime.wait_for_approval()
        assert [row.id for row in await pending_decisions()] == [pending.id]
        with pytest.raises(ValueError):
            await runtime.enter_delivering()
        # Exercise the real authenticated HTTP boundary, not just direct
        # governance service calls. No reviewer-supplied artifact keys.
        app = FastAPI()
        app.include_router(governance.router)
        access = AccessContext(auth.tenant, auth.reviewers[0].id)

        async def session_dependency():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_session] = session_dependency
        app.dependency_overrides[get_access_context] = lambda: access
        monkeypatch.setattr(governance, "ArtifactStore", lambda: store)
        url = f"/v1/approvals/{pending.id}"
        payload = {"binding_digest": pending.binding_digest, "approve": True}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            access = AccessContext(auth.tenant, None)
            assert (await client.get(url + "/review")).status_code == 401
            access = AccessContext(uuid4(), auth.reviewers[0].id)
            assert (await client.get(url + "/review")).status_code in {403, 404, 409}
            access = AccessContext(auth.tenant, auth.reviewers[0].id)
            review_response = await client.get(url + "/review")
            assert review_response.status_code == 200, review_response.text
            review = review_response.json()
            assert review_response.headers["cache-control"] == "no-store"
            assert review["changed_paths"] == ["main.sh"]
            assert review["artifact_digest"] == runtime.material.candidate.digest
            assert review["candidate_head"] == runtime.material.head.oid
            assert review["diff"] and "main.sh" in review["diff"]
            assert all(
                r["candidate"]["passed"] == r["candidate"]["total"] > 0 for r in review["results"]
            )
            assert "report" not in review and "storage_key" not in review
            assert (
                await client.post(
                    url + "/decide", json=payload, headers={"Idempotency-Key": str(uuid4())}
                )
            ).status_code == 409
            request = {**payload, "review_digest": review["review_digest"]}
            try:
                s3.put_object(Bucket=store.bucket, Key=metadata.storage_key, Body=b"swapped")
                assert (await client.get(url + "/review")).status_code == 409
                assert (
                    await client.post(
                        url + "/decide", json=request, headers={"Idempotency-Key": str(uuid4())}
                    )
                ).status_code == 409
            finally:
                s3.put_object(
                    Bucket=store.bucket,
                    Key=metadata.storage_key,
                    Body=runtime.material.candidate.artifact,
                )
            headers = {"Idempotency-Key": str(uuid4())}
            approval = await client.post(url + "/decide", json=request, headers=headers)
            assert approval.status_code == 200, approval.text
            with pytest.raises(ValueError):
                await runtime.enter_delivering()
            replay = await client.post(url + "/decide", json=request, headers=headers)
            assert replay.status_code == 200 and replay.headers["idempotency-replayed"] == "true"
            access = AccessContext(auth.tenant, auth.reviewers[1].id)
            assert (
                await client.post(
                    url + "/decide", json=request, headers={"Idempotency-Key": str(uuid4())}
                )
            ).status_code == 412
            second = await client.get(url + "/review")
            assert second.status_code == 200, second.text
            assert second.json()["review_digest"] != review["review_digest"]
            approved = await client.post(
                url + "/decide",
                json={**payload, "review_digest": second.json()["review_digest"]},
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert approved.status_code == 200, approved.text
        # The exact approvals and real hold must precede the permit. A lifecycle
        # denial must leave no partially created budget reservation.
        async with sessions.begin() as session:
            await lock_authority(session, binding.tenant_id)
            assert (
                await session.scalar(
                    select(BudgetReservation.id).where(
                        BudgetReservation.tenant_id == binding.tenant_id,
                        BudgetReservation.operation_id == runtime.pins.operation_id,
                    )
                )
                is None
            )
            account = await session.scalar(
                select(BudgetAccount)
                .where(
                    BudgetAccount.tenant_id == binding.tenant_id,
                    BudgetAccount.scope == BudgetScope.MISSION,
                    BudgetAccount.scope_id == binding.mission_id,
                )
                .with_for_update()
            )
            assert account.reserved_requests == 0
            # Configure this disposable fixture with exactly enough remaining
            # request units. Rechecking spare quota would double-count the hold.
            spent_before = account.spent_requests
            account.limit_requests = spent_before + 2
        delivering = await runtime.enter_delivering()
        assert delivering.mission.state is MissionState.DELIVERING
        async with sessions() as session:
            reserved = await session.scalar(
                select(BudgetReservation).where(
                    BudgetReservation.tenant_id == binding.tenant_id,
                    BudgetReservation.operation_id == runtime.pins.operation_id,
                )
            )
            assert reserved is not None and reserved.status == ReservationStatus.RESERVED
            reserved_id = reserved.id
            account = await session.get(BudgetAccount, reserved.mission_account_id)
            assert account.spent_requests + account.reserved_requests == account.limit_requests
        allowed = await gateway.authorize(runtime.request)
        assert allowed.permit is not None, allowed.decision.reason_code
        with pytest.raises(ValueError):
            await runtime.settle_observed()

        fixture = ControlledGitHub(runtime)
        async with GitHubPRDelivery(runtime.pins, transport=httpx.MockTransport(fixture)) as http:
            bridge = FixtureOnlyPRBridge(runtime, http)
            delivery = PRDeliveryService(
                sessions,
                actor=binding.principal,
                runtime_resolver=runtime,
                remote=bridge,
                execution_fence=runtime,
            )
            unresolved = await delivery.dispatch(runtime.pins, runtime.request, allowed.permit)
            assert unresolved.state == DeliveryState.UNCERTAIN
            with pytest.raises(ValueError):
                await runtime.settle_observed()
            async with sessions() as session:
                hold = await get_budget_reservation(
                    session, tenant_id=binding.tenant_id, reservation_id=reserved_id
                )
                assert hold.status is ReservationStatus.STARTED
            assert (await auth.ledger.current()).state is MissionState.DELIVERING
            fixture.hide_observation = False
            observed = await delivery.reconcile(runtime.pins.operation_id)
            assert observed.state == DeliveryState.OBSERVED
            assert observed.remote_number == 17
            assert (
                await delivery.reconcile(runtime.pins.operation_id)
            ).state == DeliveryState.OBSERVED
            assert fixture.posts == len(fixture.items) == 1
        assert await runtime.remote.observe(
            runtime.pins,
            runtime.material.head,
            runtime.material.candidate,
        )
        assert git("status", "--porcelain") == b""
        assert (root / "main.sh").read_bytes() == BASE_SCRIPT
        async with sessions() as session:
            permit_row = await session.get(AuthorityPermit, allowed.permit.permit_id)
            hold = await get_budget_reservation(
                session,
                tenant_id=binding.tenant_id,
                reservation_id=permit_row.budget_reservation_id,
            )
            assert permit_row.budget_reservation_id == reserved_id
            assert permit_row.state == "claimed" and hold.status is ReservationStatus.STARTED
            assert hold.amount.steps == hold.amount.requests == 2
            started = await session.get(AuditEvent, runtime._intent_id)
            observed = await session.get(AuditEvent, runtime._observed_id)
            assert started.action == "delivery.local_git.started"
            assert observed.action == "delivery.local_git.observed"
            assert (
                started.details["pins"] == observed.details["pins"] == contract_digest(runtime.pins)
            )
        settled = await runtime.settle_observed()
        assert settled.id == reserved_id and settled.status is ReservationStatus.SETTLED
        assert settled.settlement.actual.requests == settled.settlement.actual.steps == 2
        assert settled.settlement.actual.cost_microusd == 0
        assert 0 < settled.settlement.actual.seconds <= settled.amount.seconds
        assert await runtime.settle_observed() == settled
        completed = await runtime.complete_observed()
        assert completed.mission.state is MissionState.COMPLETED_WITHOUT_OUTCOME
        assert completed.mission.delivered_artifact_digest == runtime.pins.artifact_digest
        async with sessions.begin() as session:
            permit_row = await session.get(AuthorityPermit, allowed.permit.permit_id)
            hold = await get_budget_reservation(
                session, tenant_id=binding.tenant_id, reservation_id=reserved_id
            )
            assert permit_row.state == "settled" and hold == settled
            account = await session.get(BudgetAccount, reserved.mission_account_id)
            assert account.reserved_requests == 0
            assert account.spent_requests == spent_before + 2
            lease = await get_resource_lease(session, actor=coordinator, lease_id=lease_id)
            assert lease.state is LeaseState.RECONCILIATION_REQUIRED
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        if runtime is not None:
            runtime.close()
