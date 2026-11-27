"""Opt-in real executor, Docker/S3/PG evidence, Git CAS and controlled HTTP PR.

Only the READY->WAITING_APPROVAL->DELIVERING lifecycle gate is the existing
synthetic test harness. Provider HTTP and GitHub HTTP are controlled fixtures.
No live remote, credentials, or production data. Requires explicit opt-in.
"""

import asyncio
import json
import os
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from aeo_contracts.budgets import ReservationStatus
from aeo_contracts.governance import DecisionOutcome, Principal, PrincipalType, contract_digest
from aeo_contracts.missions import AcceptanceCriterion, AcceptanceKind, MissionState
from aeo_contracts.pr_delivery import DeliveryState
from aeo_github.pr_delivery import GitHubPRDelivery
from aeo_platform.authority import database_clock, effective_epoch, lock_authority
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budgets import get_budget_reservation
from aeo_platform.local_mission_executor import LocalMissionExecutor
from aeo_platform.local_mission_start import LocalMissionStarter
from aeo_platform.local_verified_delivery import LocalVerifiedDelivery
from aeo_platform.mission_workspace_custody import WorkspaceCustody
from aeo_platform.models import ArtifactMetadata, Asset, AuditEvent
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
from runtime_test_fixtures import FakeDNS, FakeTransport, FakeVault, configuration, response
from sqlalchemy import update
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
            return httpx.Response(200, json=self.items)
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

        gateway = runtime.authorizer()
        pending = await gateway.authorize(runtime.request)
        assert pending.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL, (
            pending.decision.reason_code
        )
        await auth.approval(pending.decision)
        await auth.approval(pending.decision, actor=auth.reviewers[1])
        # This fixture uses the existing lifecycle gate, not a production
        # approval->DELIVERING coordinator. Actual permit claim remains real.
        current = (await auth.ledger.transition(current, MissionState.WAITING_APPROVAL)).mission
        await auth.ledger.transition(current, MissionState.DELIVERING)
        allowed = await gateway.authorize(runtime.request)
        assert allowed.permit is not None, allowed.decision.reason_code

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
            observed = await delivery.dispatch(runtime.pins, runtime.request, allowed.permit)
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
            assert permit_row.state == "claimed" and hold.status is ReservationStatus.STARTED
            assert hold.amount.steps == hold.amount.requests == 2
            started = await session.get(AuditEvent, runtime._intent_id)
            observed = await session.get(AuditEvent, runtime._observed_id)
            assert started.action == "delivery.local_git.started"
            assert observed.action == "delivery.local_git.observed"
            assert (
                started.details["pins"] == observed.details["pins"] == contract_digest(runtime.pins)
            )
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        if runtime is not None:
            runtime.close()
