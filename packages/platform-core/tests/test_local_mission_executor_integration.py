"""Actual one-allocation execution; only provider I/O/identity are fixtures."""

import asyncio
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4, uuid5

import pytest
from aeo_contracts.governance import Principal, PrincipalType, contract_digest
from aeo_contracts.missions import AcceptanceCriterion, AcceptanceKind, MissionState
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.runtime import RuntimeReason
from aeo_platform.authority import AuthorityError, database_clock, effective_epoch, lock_authority
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budget_models import BudgetReservation
from aeo_platform.docker_case_verifier import CLIAssertion
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.local_mission_executor import LocalExecutionDenied, LocalMissionExecutor
from aeo_platform.local_mission_start import LocalMissionStarter
from aeo_platform.mission_dispatch import MissionDispatcher
from aeo_platform.mission_workspace_custody import CustodyDenied, WorkspaceCustody
from aeo_platform.models import ArtifactMetadata, AuditEvent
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
    revoke_provider,
)
from aeo_platform.provider_transport import ProbeHTTPResponse
from aeo_platform.runtime_authority import LiveRuntimePolicySource, PostgresRuntimeAuthority
from aeo_platform.runtime_boundaries import BoundaryPhase
from aeo_platform.runtime_boundary_custody import BOUNDARY_MEDIA_TYPE, RuntimeBoundaryCustody
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.runtime_tools import RuntimeToolRegistry
from aeo_platform.sandbox_custody import Phase, SandboxJournal
from aeo_platform.workspace_tools import (
    LocalRepository,
    LocalRepositoryRegistry,
    MissionWorkspace,
    PublicTest,
)
from runtime_test_fixtures import FakeDNS, FakeTransport, FakeVault, configuration, response
from sqlalchemy import select
from test_docker_case_verifier import cli_executor, make_verifier  # noqa: F401
from test_git_workspace import BASE_SCRIPT, FIXED_SCRIPT, local_repository  # noqa: F401
from test_portfolio_integration import authority, config, ledger, portfolio  # noqa: F401
from test_provider_registry_integration import probe_response
from test_workspace_integration import durable_store  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL") or not os.getenv("AEO_TEST_S3_ENDPOINT"),
    reason="Set disposable PostgreSQL and S3 test endpoints",
)


@pytest.fixture
def durable():
    return True


@pytest.fixture
async def providers_cleanup(portfolio):  # noqa: F811
    yield
    async with portfolio.ledger.sessions.begin() as session:
        for model in (
            ProviderGrantRecord,
            ProviderProbeAttempt,
            ProviderCurrent,
            ProviderProfileVersion,
        ):
            await session.execute(
                model.__table__.delete().where(model.tenant_id == portfolio.tenant)
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "driver_exit",
        "restart_2",
        "restart_3",
        "restart_7",
        "429",
        "revoked",
        "outcome_required",
    ],
)
async def test_supervised_native_mission_execution(
    portfolio,  # noqa: F811
    local_repository,  # noqa: F811
    cli_executor,  # noqa: F811
    durable_store,  # noqa: F811
    providers_cleanup,
    mode,
    tmp_path,
    monkeypatch,
):
    class SupervisorExit(BaseException):
        pass

    restart = int(mode[-1]) if mode.startswith("restart_") else None
    supervised = mode == "driver_exit" or restart is not None
    if supervised:
        mode = "success"
    root, git, commit, loader = local_repository
    auth = portfolio.authority
    spec = auth.ledger.spec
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
            "outcome_measurement": spec.outcome_measurement if mode == "outcome_required" else None,
        }
    )
    auth.proposed = auth.proposed.model_copy(update={"base_commit": commit})
    portfolio.candidates[auth.proposed.id] = (auth.ledger, auth.proposed)
    await portfolio.approve_all()
    mission = await auth.ledger.current()
    sessions = auth.ledger.sessions
    coordinator = Principal(id=uuid4(), tenant_id=auth.tenant, type=PrincipalType.SERVICE_WORKER)
    await portfolio.configure(
        config(
            scheduler_workers=(coordinator.id,),
            lease_seconds=120,
            mission_slots=1,
            per_goal_slots=1,
        )
    )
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
    probe_transport = FakeTransport([probe_response()])
    probe = AuthorizedProbeRunner(
        sessions,
        ProviderProbe(vault, FakeDNS(), probe_transport),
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
    registry = PostgresProviderRegistry()
    async with sessions.begin() as session:
        binding = await registry.preview_approved(
            session,
            coordinator=coordinator,
            mission_id=mission.spec.id,
            provider_id=provider.profile.id,
        )
    assert binding.resource_lease_id is None
    baseline = await loader.load(commit)
    oracle, _, _ = make_verifier(
        baseline, cli_executor, runtime_binding=binding, owner=auth.owner, timeout_seconds=25
    )
    journal = tmp_path / "sandbox-journal"
    journal.mkdir(mode=0o700)
    tool_actor = Principal(id=uuid4(), tenant_id=auth.tenant, type=PrincipalType.SERVICE_WORKER)
    starter = LocalMissionStarter(
        sessions,
        LocalRepositoryRegistry((LocalRepository(binding.tenant_id, binding.asset_id, loader),)),
        cli_executor,
        oracle.registry,
        PostgresRuntimeAuthority(
            sessions,
            LiveRuntimePolicySource(
                load_runtime_snapshot,
                registry,
                require_resource_lease=True,
            ),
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
    transport = FakeTransport([patch, response(candidate="Candidate prepared")])
    if mode == "success":
        fixed = GitSnapshot.from_files(commit, baseline.as_dict() | {"main.sh": FIXED_SCRIPT})
        transport.replies = [
            patch,
            response(
                name="run_tests",
                call_id="public-smoke",
                arguments=json.dumps(
                    {
                        "base_commit": commit,
                        "workspace_digest": fixed.digest,
                        "command_ref": "test:public",
                    }
                ),
            ),
            response(candidate="Candidate prepared"),
        ]
    if supervised:
        from aeo_platform.native_driver_process import NativeDriverProcess

        transport.replies.insert(
            1,
            response(
                name="read_file",
                call_id="inspect-repair",
                arguments=json.dumps(
                    {"base_commit": commit, "workspace_digest": fixed.digest, "path": "main.sh"}
                ),
            ),
        )
        generations = []
        original_action = NativeDriverProcess.next_action

        async def interrupt(driver):
            generations.append(driver.generation)
            if restart and len(generations) == restart + 1:
                with pytest.raises(OSError):
                    await dispatcher.recover_one()
                raise SupervisorExit
            if not restart and len(generations) == 8:  # Initial cursor is step zero.
                await driver.kill()
            return await original_action(driver)

        monkeypatch.setattr(NativeDriverProcess, "next_action", interrupt)
    if mode == "429":
        transport.replies = [ProbeHTTPResponse(429, b"")]
    if mode == "revoked":

        async def revoke_mid_request():
            await auth.run(
                revoke_provider,
                actor=auth.owner,
                provider_id=provider.profile.id,
                expected_version=1,
            )
            # The actual lease heartbeat must interrupt a still-running request.
            await asyncio.sleep(8)

        transport.callback = revoke_mid_request
    store, _ = durable_store
    restored = []
    if mode == "success":
        original_record = RuntimeBoundaryCustody.record

        async def record_and_reload(writer, binding, access, boundary):
            await original_record(writer, binding, access, boundary)
            if boundary.steps != 2:
                return
            fresh = MissionWorkspace(writer.workspace.lease, writer.workspace.baseline)
            reader = replace(
                writer,
                workspace=fresh,
                registry=RuntimeToolRegistry(
                    tuple(replace(tool, workspace=fresh) for tool in writer.registry.tools)
                ),
            )
            loaded = await reader.load_latest(binding)
            assert loaded.boundary == boundary
            assert loaded.boundary.phase is BoundaryPhase.PROVIDER_READY
            assert loaded.boundary.history[0].call.call_id == "repair"
            assert loaded.candidate.digest == fixed.digest
            assert loaded.candidate.as_dict()["main.sh"] == FIXED_SCRIPT
            assert len(loaded.executed_permit_ids) == 1
            assert fresh._candidate.digest == baseline.digest and not fresh._executed
            with pytest.raises(CustodyDenied, match="boundary_binding_mismatch"):
                await reader.load_latest(binding.model_copy(update={"run_id": uuid4()}))
            async with sessions() as session:
                artifact = await session.get(
                    ArtifactMetadata, uuid5(binding.run_id, "runtime-boundary:2")
                )
                key, size = artifact.storage_key, artifact.size_bytes
            body = await store.get_bytes(key, max_bytes=size)
            corrupted = body[:-1] + b" "
            assert corrupted != body
            await store.put_bytes(
                key, corrupted, content_type=BOUNDARY_MEDIA_TYPE, sha256=sha256_bytes(corrupted)[7:]
            )
            try:
                with pytest.raises(CustodyDenied, match="boundary_digest_mismatch"):
                    await reader.load_latest(binding)
            finally:
                await store.put_bytes(
                    key, body, content_type=BOUNDARY_MEDIA_TYPE, sha256=sha256_bytes(body)[7:]
                )
            restored.append((reader, binding))

        async def check_inflight_suffix():
            if len(transport.calls) == 2:
                assert len(restored) == 1
                reader, binding = restored[0]
                with pytest.raises(CustodyDenied):
                    await reader.load_latest(binding)

        monkeypatch.setattr(RuntimeBoundaryCustody, "record", record_and_reload)
        transport.callback = check_inflight_suffix
    executor = LocalMissionExecutor(
        coordinator,
        oracle.identity,
        oracle.runners[0].identity,
        starter,
        WorkspaceCustody(sessions, store),
        provider.profile.id,
        frozenset({contract_digest(provider.profile)}),
        vault,
        FakeDNS(),
        transport,
        public_tests=(
            PublicTest(
                "test:public",
                cli_executor,
                CLIAssertion(case_id="public", stdin="1\n", stdout="2\n"),
                binding.tenant_id,
                binding.asset_id,
                binding.authority_epoch,
            ),
        ),
        heartbeat_seconds=1,
        native_driver_process=supervised,
        tool_runner_actor=tool_actor,
    )
    dispatcher = MissionDispatcher(executor)
    decision = await dispatcher.schedule()
    if mode == "outcome_required":
        assert not decision.decision.selected_mission_ids
        assert decision.decision.outcomes[0].reason.value == "config_unavailable"
        # A manual operator allocation cannot bypass the runtime boundary.
        decision = await portfolio.tick()
        lease_id = decision.decision.outcomes[0].lease_id
        with pytest.raises(LocalExecutionDenied, match="outcome_baseline_required"):
            await executor.run_allocated(lease_id)
        assert not transport.calls
        assert (await portfolio.lease(lease_id)).state is LeaseState.ALLOCATED
        assert (await auth.ledger.current()).state is MissionState.RESERVING
        return

    assert decision.decision.selected_mission_ids == (mission.spec.id,)
    lease_id = decision.decision.outcomes[0].lease_id
    async with sessions.begin() as session:
        binding = await registry.bind_allocated(
            session, coordinator=coordinator, lease_id=lease_id, provider_id=provider.profile.id
        )
    if restart:
        with pytest.raises(SupervisorExit):
            await dispatcher.dispatch_one()
        result = await MissionDispatcher(replace(executor)).recover_one()
    else:
        result = await dispatcher.dispatch_one()
    assert result is not None
    current = await auth.ledger.current()
    async with sessions() as session:
        traces = tuple(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.tenant_id == auth.tenant,
                    AuditEvent.correlation_id == binding.run_id,
                )
            )
        )
        holds = tuple(
            await session.scalars(
                select(BudgetReservation).where(BudgetReservation.tenant_id == auth.tenant)
            )
        )
        permits = tuple(
            await session.scalars(
                select(AuthorityPermit).where(AuthorityPermit.tenant_id == auth.tenant)
            )
        )
    assert result.run_id == binding.run_id and result.state == current.state
    assert git("status", "--porcelain") == b"" and (root / "main.sh").read_bytes() == BASE_SCRIPT
    if mode == "success":
        assert (
            result.state is MissionState.READY_TO_DELIVER
            and result.reason is RuntimeReason.CANDIDATE
        ), [(row.action, row.reason_code) for row in traces]
        assert result.lease_state is LeaseState.ACTIVE
        if restart:
            assert len(generations) == 8 + (restart != 7)
            if restart != 7:
                assert generations[-1] != generations[0]
        elif supervised:
            assert len(generations) == 9 and len(set(generations[:8])) == 1
            assert generations[-1] != generations[0]
        assert len(transport.calls) == 3 + supervised and len(permits) == 2 + supervised
        assert len(holds) == 7 + 2 * supervised
        assert all(row.status == "settled" for row in holds)
        assert current.checkpoint.checkpoint.consumed_steps == 8 + 2 * supervised
        assert len(restored) == 1
        assert sorted(
            row.details["step"] for row in traces if row.action == "runtime.boundary.committed"
        ) == list(range(6 + 2 * supervised))
        snapshots = await executor.custody.load(coordinator, binding)
        assert snapshots.candidate.as_dict()["main.sh"] == FIXED_SCRIPT
        assert current.verified_artifact_digest == snapshots.candidate.digest
        assert len(current.checkpoint.checkpoint.artifacts) == 3
        for actor, expected in (
            (coordinator, 1),
            (tool_actor, 1),
            (oracle.runners[0].identity, 4),
        ):
            records = SandboxJournal(journal, binding, actor)
            assert len(records.operation_ids()) == expected
            for operation in records.operation_ids():
                record = records.load(operation)
                assert record.intent.executor == actor and record.intent.binding == binding
                assert [event.phase for event in record.events] == list(Phase)
        assert "held_out_one" not in repr(transport.calls) and "held_out_two" not in repr(
            transport.calls
        )
    else:
        assert (
            result.state is MissionState.BLOCKED
            and result.lease_state is LeaseState.RECONCILIATION_REQUIRED
        )
        assert (
            len(transport.calls) == 1 and not permits and current.verified_artifact_digest is None
        )
        blocked = next(row for row in traces if row.action == "runtime.execution.blocked")
        if mode == "429":
            assert result.reason is RuntimeReason.PROVIDER_FAILED
            assert blocked.details["provider_rate_limited"] is True
            assert datetime.fromisoformat(
                blocked.details["review_not_before"]
            ) - datetime.fromisoformat(blocked.details["observed_at"]) == timedelta(minutes=10)
        else:
            assert result.reason is RuntimeReason.RECONCILIATION_REQUIRED
            assert any(
                row.reason_code == "cancelled"
                for row in traces
                if row.action == "runtime.provider.settled"
            )
    assert (await portfolio.lease(lease_id)).row_version > 2  # actual heartbeats
    calls = len(transport.calls)
    with pytest.raises(AuthorityError):
        await executor.run_allocated(lease_id)
    assert await dispatcher.dispatch_one() is None
    assert len(transport.calls) == calls
