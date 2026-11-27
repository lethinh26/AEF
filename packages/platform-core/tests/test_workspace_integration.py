"""Opt-in real Git + PostgreSQL gateway + Docker + independent oracle."""

import asyncio
import json
import os

import pytest
from aeo_contracts.budgets import ReservationStatus
from aeo_contracts.missions import MissionState
from aeo_contracts.runtime import RuntimeReason
from aeo_contracts.verification import VerificationResult
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.docker_case_verifier import CLIAssertion
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.models import AuditEvent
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
from aeo_platform.verification import evaluate_verification_gate
from aeo_platform.workspace_tools import (
    LocalRepository,
    LocalRepositoryRegistry,
    PublicTest,
    workspace_tools,
)
from runtime_test_fixtures import configuration
from sqlalchemy import select
from test_docker_case_verifier import cli_executor, make_verifier  # noqa: F401
from test_git_workspace import BASE_SCRIPT, FIXED_SCRIPT, call, local_repository  # noqa: F401
from test_portfolio_integration import authority, ledger, portfolio  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"),
    reason="Set explicit disposable migrated PostgreSQL DB",
)


@pytest.mark.asyncio
async def test_real_workspace_gateway_and_protected_verifier(
    portfolio,  # noqa: F811
    local_repository,  # noqa: F811
    cli_executor,  # noqa: F811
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
    portfolio.candidates[auth.proposed.id] = (auth.ledger, auth.proposed)
    await portfolio.approve_all()
    await portfolio.configure()
    tick = await portfolio.tick()
    resource_lease = await portfolio.lease(tick.decision.outcomes[0].lease_id)
    assert (await portfolio.claim(resource_lease)).newly_claimed
    mission = await auth.ledger.current()
    for state in (MissionState.PLANNING, MissionState.EXECUTING):
        mission = (await auth.ledger.transition(mission, state)).mission
    sessions = auth.ledger.sessions
    async with sessions() as session, session.begin():
        loaded = await load_runtime_snapshot(
            session,
            actor=mission.warrant.principal,
            mission_id=mission.spec.id,
        )
    assert loaded is not None
    _, snapshot = loaded
    binding, provider, _ = configuration(
        mission,
        authority_epoch=snapshot.authority_epoch,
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
    workspace = await registry.open_workspace(live, binding)
    gateway = RuntimeToolGateway(
        RuntimeToolRegistry(
            workspace_tools(
                workspace,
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
    fixed = await invoke(
        "apply_patch",
        call_id="repair",
        path="main.sh",
        preimage_digest=sha256_bytes(BASE_SCRIPT),
        replacement=FIXED_SCRIPT.decode(),
    )
    assert fixed["workspace_digest"] == workspace.digest
    diff = await invoke("git_diff")
    assert "+printf" in diff["diff"]
    public = await invoke("run_tests", command_ref="test:public")
    assert public["status"] == "passed" and public["acceptance"] is False
    baseline, candidate = workspace.freeze()
    assert GitSnapshot.parse(candidate).as_dict()["main.sh"] == FIXED_SCRIPT
    verifier, verification_binding, pin = make_verifier(
        workspace.baseline,
        cli_executor,
        runtime_binding=binding,
        owner=auth.owner,
    )
    verification_binding = verification_binding.model_copy(
        update={"artifact_digest": workspace.digest}
    )
    # IndependentVerifier is synchronous; execute from a dedicated thread for
    # this test only, with no concurrent workspace mutation or cancellation.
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
    assert len(permits) == len(reservations) == 5
    assert all(row.state == "settled" for row in permits)
    assert all(row.status == ReservationStatus.SETTLED for row in reservations)
    assert all(row.spent_requests == 5 and row.reserved_requests == 0 for row in accounts)
    assert sum(row.action == "runtime.tool.denied" for row in audit) == 1
    serialized = json.dumps([row.details for row in audit])
    assert FIXED_SCRIPT.decode() not in serialized and "held_out_one" not in serialized
