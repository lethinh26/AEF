"""Opt-in real Git + PostgreSQL gateway + Docker + independent oracle."""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import boto3
import pytest
from aeo_contracts.budgets import BudgetUnits, ReservationRequest, ReservationStatus
from aeo_contracts.governance import Principal, PrincipalType
from aeo_contracts.missions import AcceptanceCriterion, AcceptanceKind, MissionState
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.runtime import RuntimeReason
from aeo_contracts.verification import VerificationResult
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.budgets import release_budget, reserve_budget
from aeo_platform.docker_case_verifier import CLIAssertion, DockerCLIExecutor
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.local_mission_start import LocalMissionStarter, StartDenied
from aeo_platform.local_mission_verification import LocalMissionVerifier, LocalVerificationDenied
from aeo_platform.mission_workspace_custody import CustodyDenied, WorkspaceCustody
from aeo_platform.models import ArtifactMetadata, ArtifactUploadReservation, AuditEvent
from aeo_platform.object_store import ArtifactStore
from aeo_platform.runtime_authority import (
    LiveRuntimePolicySource,
    PostgresRuntimeAuthority,
    ProtectedProviderRegistry,
    RuntimeDenied,
)
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.runtime_tool_authority import PostgresToolAuthorizationFactory
from aeo_platform.runtime_tools import RuntimeToolGateway, RuntimeToolRegistry
from aeo_platform.sandbox import SandboxError
from aeo_platform.verification import ProtectedTestRegistry, evaluate_verification_gate
from aeo_platform.workspace_tools import (
    LocalRepository,
    LocalRepositoryRegistry,
    PublicTest,
    workspace_tools,
)
from botocore.config import Config
from runtime_test_fixtures import configuration
from sqlalchemy import delete, select
from test_docker_case_verifier import cli_executor, make_verifier  # noqa: F401
from test_git_workspace import BASE_SCRIPT, FIXED_SCRIPT, call, local_repository  # noqa: F401
from test_portfolio_integration import authority, config, ledger, portfolio  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"),
    reason="Set explicit disposable migrated PostgreSQL DB",
)


@pytest.fixture
async def durable_store(durable, portfolio, monkeypatch):  # noqa: F811
    if not durable:
        yield None
        return
    endpoint = os.getenv("AEO_TEST_S3_ENDPOINT")
    assert urlsplit(endpoint).hostname in {"127.0.0.1", "localhost"}
    bucket = f"aeo-workspace-{uuid4().hex}"
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id="aeo-fixture",
        aws_secret_access_key="disposable_fixture_only",
        region_name="us-east-1",
        config=Config(signature_version="s3v4", retries={"max_attempts": 1}),
    )
    s3.create_bucket(Bucket=bucket)
    monkeypatch.setattr("aeo_platform.object_store.get_s3_client", lambda: s3)
    try:
        yield ArtifactStore(bucket), s3
    finally:
        tenant = portfolio.tenant
        async with portfolio.ledger.sessions.begin() as session:
            await session.execute(
                delete(ArtifactMetadata).where(ArtifactMetadata.tenant_id == tenant)
            )
            await session.execute(
                delete(ArtifactUploadReservation).where(
                    ArtifactUploadReservation.storage_key.startswith(
                        f"mission-workspaces/{tenant}/"
                    )
                )
            )
        for item in s3.list_objects_v2(Bucket=bucket).get("Contents", ()):
            s3.delete_object(Bucket=bucket, Key=item["Key"])
        s3.delete_bucket(Bucket=bucket)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "durable,fail_prepare,fail_verify",
    [
        (False, False, False),
        pytest.param(
            True,
            False,
            False,
            marks=pytest.mark.skipif(
                not os.getenv("AEO_TEST_S3_ENDPOINT"), reason="Set disposable S3 fixture endpoint"
            ),
        ),
        pytest.param(
            True,
            True,
            False,
            marks=pytest.mark.skipif(
                not os.getenv("AEO_TEST_S3_ENDPOINT"), reason="Set disposable S3 fixture endpoint"
            ),
        ),
        pytest.param(
            True,
            False,
            True,
            marks=pytest.mark.skipif(
                not os.getenv("AEO_TEST_S3_ENDPOINT"), reason="Set disposable S3 fixture endpoint"
            ),
        ),
    ],
)
async def test_real_workspace_gateway_and_protected_verifier(
    portfolio,  # noqa: F811
    local_repository,  # noqa: F811
    cli_executor,  # noqa: F811
    durable,
    fail_prepare,
    fail_verify,
    durable_store,
    tmp_path,
):
    root, git, commit, loader = local_repository
    auth = portfolio.authority
    # Use a fresh synthetic fixture's actual commit before its real lifecycle
    # and warrant are persisted, never mutate another mission's authority.
    auth.ledger.spec = auth.ledger.spec.model_copy(
        update={
            "target": auth.ledger.spec.target.model_copy(update={"base_commit": commit}),
        }
    )
    auth.proposed = auth.proposed.model_copy(update={"base_commit": commit})
    if durable:
        auth.ledger.spec = auth.ledger.spec.model_copy(
            update={
                "acceptance": (
                    AcceptanceCriterion(
                        id="regression",
                        kind=AcceptanceKind.TEST,
                        verifier_ref="test:held-out",
                        required=True,
                    ),
                ),
            }
        )
    portfolio.candidates[auth.proposed.id] = (auth.ledger, auth.proposed)
    await portfolio.approve_all()
    coordinator = Principal(id=uuid4(), tenant_id=auth.tenant, type=PrincipalType.SERVICE_WORKER)
    await portfolio.configure(config(scheduler_workers=(coordinator.id,), lease_seconds=120))
    tick = await portfolio.tick()
    resource_lease = await portfolio.lease(tick.decision.outcomes[0].lease_id)
    mission = await auth.ledger.current()
    if not durable:
        assert (await portfolio.claim(resource_lease)).newly_claimed
        for state in (MissionState.PLANNING, MissionState.EXECUTING):
            mission = (await auth.ledger.transition(mission, state)).mission
    sessions = auth.ledger.sessions
    binding, provider, _ = configuration(
        mission,
        authority_epoch=resource_lease.authority_epoch,
        max_cost_microusd_per_request=20,
        input_price_microusd_per_million=100,
        output_price_microusd_per_million=100,
        max_model_requests=10,
        max_steps=10,
        max_elapsed_seconds=100,
    )
    binding = binding.model_copy(
        update={
            "resource_lease_id": resource_lease.id,
            "resource_lease_fence": resource_lease.fence,
        }
    )
    policy = LiveRuntimePolicySource(
        load_runtime_snapshot, ProtectedProviderRegistry((provider,)), require_resource_lease=True
    )
    live = PostgresRuntimeAuthority(sessions, policy)
    registry = LocalRepositoryRegistry(
        (LocalRepository(binding.tenant_id, binding.asset_id, loader),)
    )
    if fail_prepare:
        cli_executor = DockerCLIExecutor.create(
            Path(os.environ["AEO_TEST_DOCKER_EXE"]),
            os.environ["AEO_TEST_DOCKER_DAEMON"],
            image_id="sha256:" + "0" * 64,
            entrypoint="main.sh",
        )
    verifier, verification_binding, pin = make_verifier(
        await loader.load(commit),
        cli_executor,
        runtime_binding=binding,
        owner=auth.owner,
        timeout_seconds=25 if durable else 90,
    )
    journal = tmp_path / "sandbox-journal"
    journal.mkdir(mode=0o700)
    tool_actor = Principal(id=uuid4(), tenant_id=auth.tenant, type=PrincipalType.SERVICE_WORKER)
    if durable:
        starter = LocalMissionStarter(
            sessions,
            registry,
            cli_executor,
            verifier.registry,
            live,
            sandbox_journal_root=journal,
        )
        missing = LocalMissionStarter(
            sessions,
            registry,
            cli_executor,
            ProtectedTestRegistry((), ()),
            live,
            sandbox_journal_root=journal,
        )
        with pytest.raises(StartDenied, match="required_oracle_unavailable"):
            await missing.start(coordinator, binding)
        assert (await auth.ledger.current()).state is MissionState.RESERVING
        if fail_prepare:
            with pytest.raises(SandboxError, match="case_image_unavailable"):
                await starter.start(coordinator, binding)
            assert (await auth.ledger.current()).state is MissionState.PLANNING
            assert (
                await portfolio.lease(resource_lease.id)
            ).state is LeaseState.RECONCILIATION_REQUIRED
            async with sessions() as session:
                rows = tuple(
                    await session.scalars(
                        select(BudgetReservation).where(
                            BudgetReservation.tenant_id == binding.tenant_id
                        )
                    )
                )
                assert len(rows) == 1 and rows[0].status == ReservationStatus.STARTED
                assert not tuple(
                    await session.scalars(
                        select(AuthorityPermit).where(
                            AuthorityPermit.tenant_id == binding.tenant_id
                        )
                    )
                )
            assert git("status", "--porcelain") == b""
            return
        workspace = await starter.start(coordinator, binding)
        assert (await auth.ledger.current()).state is MissionState.EXECUTING
        with pytest.raises(StartDenied, match="allocation_not_new"):
            await starter.start(coordinator, binding)
    else:
        workspace = await registry.open_workspace(live, binding)
    gateway = RuntimeToolGateway(
        RuntimeToolRegistry(
            workspace_tools(
                workspace,
                public_tests=(
                    PublicTest(
                        "test:public",
                        cli_executor.bind_custody(
                            root=journal,
                            sessions=sessions,
                            binding=binding,
                            executor=tool_actor,
                            coordinator=coordinator,
                            phase=MissionState.EXECUTING,
                        ),
                        CLIAssertion(case_id="public", stdin="1\n", stdout="2\n"),
                        binding.tenant_id,
                        binding.asset_id,
                        binding.authority_epoch,
                    ),
                ),
            )
        ),
        PostgresToolAuthorizationFactory(sessions, require_resource_lease=True),
        live,
        PostgresRuntimeLedger(sessions, live),
    )

    async def invoke(name, **args):
        access = await live.check(binding)
        result = await gateway.execute(binding, access, call(workspace, name, **args))
        return json.loads(result.content)

    listing = await invoke("list_files")
    assert listing["workspace_digest"] == workspace.baseline.digest
    original = await invoke("read_file", path="main.sh")
    assert original["content"].encode() == BASE_SCRIPT
    with pytest.raises(RuntimeDenied) as denied:
        await invoke(
            "apply_patch",
            call_id="unsafe",
            path="../outside",
            preimage_digest=None,
            replacement="unsafe",
        )
    assert denied.value.reason == RuntimeReason.TOOL_DENIED
    replacement = (
        b'IFS= read -r number\nif [ "$number" = 1 ]; then printf "2\\n"; else printf "0\\n"; fi\n'
        if fail_verify
        else FIXED_SCRIPT
    )
    fixed = await invoke(
        "apply_patch",
        call_id="repair",
        path="main.sh",
        preimage_digest=sha256_bytes(BASE_SCRIPT),
        replacement=replacement.decode(),
    )
    assert fixed["workspace_digest"] == workspace.digest
    diff = await invoke("git_diff")
    assert "printf" in diff["diff"]
    public = await invoke("run_tests", command_ref="test:public")
    assert public["status"] == "passed" and public["acceptance"] is False
    baseline, candidate = workspace.freeze()
    assert GitSnapshot.parse(candidate).as_dict()["main.sh"] == replacement
    if durable:
        store, s3 = durable_store
        custody = WorkspaceCustody(sessions, store)
        # A real unresolved reservation prevents a supposedly final checkpoint.
        outstanding = await portfolio.run(
            reserve_budget,
            request=ReservationRequest(
                tenant_id=binding.tenant_id,
                goal_id=binding.goal_id,
                goal_version=binding.goal_version,
                mission_id=binding.mission_id,
                operation_id=uuid4(),
                action_digest=sha256_bytes(b"fixture outstanding"),
                amount=BudgetUnits(cost_microusd=0, requests=1, steps=1, seconds=1),
                lease_seconds=30,
            ),
        )
        with pytest.raises(CustodyDenied, match="unreconciled_execution"):
            await custody.seal(coordinator, workspace, live)
        await portfolio.run(
            release_budget, tenant_id=binding.tenant_id, reservation_id=outstanding.id
        )
        sealed = await custody.seal(coordinator, workspace, live)
        assert sealed.state is MissionState.VERIFYING
        assert sealed.checkpoint.checkpoint.consumed_steps == 6
        assert sealed.checkpoint.checkpoint.consumed_model_requests == 0
        assert sealed.checkpoint.checkpoint.changed_files == 1
        assert sealed.checkpoint.checkpoint.artifact_digest == sha256_bytes(candidate)
        # New service instance reloads from durable DB/S3, not the closed workspace.
        custody = WorkspaceCustody(sessions, store)
        loaded = await custody.load(coordinator, binding)
        assert loaded.baseline.artifact == baseline and loaded.candidate.artifact == candidate
        baseline, candidate = loaded.baseline.artifact, loaded.candidate.artifact
        with pytest.raises(CustodyDenied):
            await custody.load(coordinator.model_copy(update={"tenant_id": uuid4()}), binding)
        async with sessions() as session:
            metadata = await session.get(
                ArtifactMetadata, sealed.checkpoint.checkpoint.artifacts[1].id
            )
        s3.put_object(Bucket=store.bucket, Key=metadata.storage_key, Body=b"swapped")
        with pytest.raises(CustodyDenied, match="artifact_digest_mismatch"):
            await custody.load(coordinator, binding)
        s3.put_object(Bucket=store.bucket, Key=metadata.storage_key, Body=candidate)
        assert (await custody.load(coordinator, binding)).candidate.artifact == candidate
    if durable:
        runner = verifier.runners[0]
        verifier = replace(
            verifier,
            runners=(
                replace(
                    runner,
                    executor=cli_executor.bind_custody(
                        root=journal,
                        sessions=sessions,
                        binding=binding,
                        executor=runner.identity,
                        coordinator=coordinator,
                        phase=MissionState.VERIFYING,
                    ),
                ),
            ),
        )
        independent = LocalMissionVerifier(custody, verifier, verifier.identity)
        verified = await independent.verify(coordinator, binding)
        assert verified.state is (
            MissionState.VERIFYING if fail_verify else MissionState.READY_TO_DELIVER
        )
        assert verified.verified_artifact_digest == (
            None if fail_verify else sha256_bytes(candidate)
        )
        assert verified.checkpoint.checkpoint.consumed_steps == 8
        assert len(verified.checkpoint.checkpoint.artifacts) == 3
        ref = verified.checkpoint.checkpoint.artifacts[2]
        async with sessions() as session:
            metadata = await session.get(ArtifactMetadata, ref.id)
        body = await store.get_bytes(metadata.storage_key, max_bytes=2 * 1024 * 1024)
        assert sha256_bytes(body) == ref.digest
        document = json.loads(body)
        assert document["observations"][0]["baseline"]["record"]["evidence"]["result"] == "FAIL"
        assert document["observations"][0]["candidate"]["record"]["evidence"]["result"] == (
            "FAIL" if fail_verify else "PASS"
        )
        with pytest.raises((LocalVerificationDenied, CustodyDenied)):
            await independent.verify(coordinator, binding)
    verification_binding = verification_binding.model_copy(
        update={"artifact_digest": sha256_bytes(candidate)}
    )
    # IndependentVerifier is synchronous; execute from a dedicated thread for
    # this test only, with no concurrent workspace mutation or cancellation.
    if not durable:
        evidence = await asyncio.to_thread(
            verifier.verify,
            verification_binding,
            pin,
            input_bytes=baseline,
            artifact=candidate,
        )
        assert evidence.evidence.result == VerificationResult.PASS
        gate = evaluate_verification_gate(
            verifier.registry,
            verification_binding,
            (pin,),
            (evidence,),
            input_bytes=baseline,
            artifact=candidate,
        )
        assert gate.satisfied
    assert (root / "main.sh").read_bytes() == BASE_SCRIPT and git("status", "--porcelain") == b""
    async with sessions() as session:
        permits = tuple(
            await session.scalars(
                select(AuthorityPermit).where(AuthorityPermit.tenant_id == binding.tenant_id)
            )
        )
        reservations = tuple(
            await session.scalars(
                select(BudgetReservation).where(BudgetReservation.tenant_id == binding.tenant_id)
            )
        )
        accounts = tuple(
            await session.scalars(
                select(BudgetAccount).where(BudgetAccount.tenant_id == binding.tenant_id)
            )
        )
        audit = tuple(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.tenant_id == binding.tenant_id,
                    AuditEvent.correlation_id == binding.run_id,
                )
            )
        )
    assert len(permits) == 5
    assert len(reservations) == 5 + 3 * int(durable)
    assert all(row.state == "settled" for row in permits)
    assert sum(row.status == ReservationStatus.SETTLED for row in reservations) == 5 + 2 * int(
        durable
    )
    assert sum(row.status == ReservationStatus.RELEASED for row in reservations) == int(durable)
    assert all(
        row.spent_requests == 5 + 3 * int(durable) and row.reserved_requests == 0
        for row in accounts
    )
    assert sum(row.action == "runtime.tool.denied" for row in audit) == 1
    serialized = json.dumps([row.details for row in audit])
    assert FIXED_SCRIPT.decode() not in serialized and "held_out_one" not in serialized
