"""Actual protected CLI oracle against real local Git and Docker; no network."""

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from aeo_contracts.governance import Principal, PrincipalType, RiskClass
from aeo_contracts.verification import (
    OwnerAuthority,
    RunnerProfile,
    VerificationBinding,
    VerificationReason,
    VerificationResult,
)
from aeo_contracts.verification import (
    TestRegistration as Registration,
)
from aeo_platform.docker_case_verifier import (
    CLIAssertion,
    CLIOracle,
    DockerCLIExecutor,
    DockerProtectedRunner,
)
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.verification import (
    IndependentVerifier,
    ProtectedTestRegistry,
    approve_test,
    evaluate_verification_gate,
)
from test_git_workspace import BASE_SCRIPT, FIXED_SCRIPT, local_repository  # noqa: F401


@pytest.fixture
def cli_executor():
    executable = os.getenv("AEO_TEST_DOCKER_EXE")
    daemon = os.getenv("AEO_TEST_DOCKER_DAEMON")
    image = os.getenv("AEO_TEST_SANDBOX_IMAGE")
    if not all((executable, daemon, image)):
        pytest.skip("Explicit local Docker daemon/executable/pinned benign Alpine image required")
    return DockerCLIExecutor.create(Path(executable), daemon, image_id=image, entrypoint="main.sh")


def make_verifier(baseline, cli_executor, *, runtime_binding=None, owner=None, timeout_seconds=90):
    if runtime_binding is None:
        tenant, asset, mission = uuid4(), uuid4(), uuid4()
        executor = Principal(id=uuid4(), type=PrincipalType.AGENT_RUN, tenant_id=tenant)
        epoch = 1
    else:
        tenant, asset, mission = (
            runtime_binding.tenant_id,
            runtime_binding.asset_id,
            runtime_binding.mission_id,
        )
        executor = runtime_binding.principal
        epoch = runtime_binding.authority_epoch
    owner = owner or Principal(id=uuid4(), type=PrincipalType.HUMAN_USER, tenant_id=tenant)
    runner = Principal(id=uuid4(), type=PrincipalType.SERVICE_WORKER, tenant_id=tenant)
    verifier = Principal(id=uuid4(), type=PrincipalType.SERVICE_WORKER, tenant_id=tenant)
    authority = OwnerAuthority(
        tenant_id=tenant, asset_id=asset, owner=owner, authority_epoch=epoch, active=True
    )
    oracle = (
        CLIOracle(
            cases=(
                CLIAssertion(case_id="held_out_one", stdin="7\n", stdout="8\n"),
                CLIAssertion(case_id="held_out_two", stdin="19\n", stdout="20\n"),
            )
        )
        .model_dump_json()
        .encode()
    )
    from aeo_platform.verification import sha256_bytes

    registration = Registration(
        tenant_id=tenant,
        asset_id=asset,
        command_ref="test:held-out",
        version=1,
        owner_id=owner.id,
        runner_id=runner.id,
        verifier_id=verifier.id,
        profile=RunnerProfile.SANDBOX_STRUCTURED_V1,
        runner_version=cli_executor.version,
        oracle_digest=sha256_bytes(oracle),
        required_case_ids=("held_out_one", "held_out_two"),
        max_risk=RiskClass.R1,
        authority_epoch=epoch,
        timeout_seconds=timeout_seconds,
    )
    entry = approve_test(
        registration, oracle, authority=authority, authenticated_owner=owner, now=datetime.now(UTC)
    )
    registry = ProtectedTestRegistry((authority,), (entry,))
    actual_runner = DockerProtectedRunner(
        runner,
        cli_executor,
        tenant_id=tenant,
        asset_id=asset,
        mission_id=mission,
        authority_epoch=epoch,
        executor_principal=executor,
        goal_version=runtime_binding.goal_version if runtime_binding else 1,
        plan_version=runtime_binding.plan_version if runtime_binding else 1,
        policy_version=runtime_binding.policy_version if runtime_binding else 1,
        warrant_version=runtime_binding.warrant_version if runtime_binding else 1,
        base_commit=baseline.base_commit,
        input_digest=baseline.digest,
        protected_paths=("infra/production/**",),
        max_changed_files=3,
    )
    binding = VerificationBinding(
        tenant_id=tenant,
        asset_id=asset,
        mission_id=mission,
        goal_version=runtime_binding.goal_version if runtime_binding else 1,
        plan_version=runtime_binding.plan_version if runtime_binding else 1,
        policy_version=runtime_binding.policy_version if runtime_binding else 1,
        warrant_version=runtime_binding.warrant_version if runtime_binding else 1,
        authority_epoch=epoch,
        executor=executor,
        risk=RiskClass.R1,
        input_digest=baseline.digest,
        artifact_digest=baseline.digest,
    )
    return IndependentVerifier(registry, verifier, (actual_runner,)), binding, entry.pin


def test_actual_docker_protected_oracle_rejects_deleted_test_and_accepts_fixed_candidate(
    local_repository,  # noqa: F811
    cli_executor,  # noqa: F811
):
    root, git, commit, loader = local_repository
    baseline = asyncio.run(loader.load(commit))
    verifier, binding, pin = make_verifier(baseline, cli_executor)

    def verify(candidate):
        scoped = binding.model_copy(update={"artifact_digest": candidate.digest})
        record = verifier.verify(
            scoped, pin, input_bytes=baseline.artifact, artifact=candidate.artifact
        )
        return record, evaluate_verification_gate(
            verifier.registry,
            scoped,
            (pin,),
            (record,),
            input_bytes=baseline.artifact,
            artifact=candidate.artifact,
        )

    record, gate = verify(baseline)
    assert record.evidence.result == VerificationResult.FAIL
    assert record.evidence.counts.failed == 2 and not gate.satisfied
    # Deleting repository tests cannot delete the independently held oracle.
    deleted = baseline.as_dict()
    del deleted["tests/visible.txt"]
    deleted = GitSnapshot.from_files(commit, deleted)
    record, gate = verify(deleted)
    assert record.evidence.result == VerificationResult.FAIL
    assert record.evidence.counts.total == 2 and not gate.satisfied
    # Candidate-generated files remain in the isolated container, not the artifact.
    fixed = baseline.as_dict()
    fixed["main.sh"] = b'printf "generated" > generated.txt\n' + FIXED_SCRIPT
    fixed = GitSnapshot.from_files(commit, fixed)
    record, gate = verify(fixed)
    assert record.evidence.result == VerificationResult.PASS and gate.satisfied
    assert record.evidence.counts.total == record.evidence.counts.passed == 2
    assert record.evidence.verified_artifact_digest == fixed.digest
    assert record.evidence.receipt.runner_version == cli_executor.version
    assert "held_out_one" not in record.model_dump_json()
    assert not (root / "generated.txt").exists()
    assert "generated.txt" not in GitSnapshot.parse(fixed.artifact).as_dict()
    assert (root / "main.sh").read_bytes() == BASE_SCRIPT and git("status", "--porcelain") == b""
    # A recomputed artifact digest does not authorize changing protected files.
    protected = fixed.as_dict()
    protected["infra/production/config.txt"] = b"Unauthorized change\n"
    record, gate = verify(GitSnapshot.from_files(commit, protected))
    assert record.evidence.result == VerificationResult.BLOCKED and not gate.satisfied
    # Swapping bytes after the verifier binding is made fails before Docker.
    swapped = verifier.verify(binding, pin, input_bytes=baseline.artifact, artifact=fixed.artifact)
    assert swapped.evidence.reason == VerificationReason.ARTIFACT_MISMATCH


def test_protected_oracle_does_not_accept_self_reported_test_results(
    local_repository,  # noqa: F811
    cli_executor,  # noqa: F811
):
    _, _, commit, loader = local_repository
    baseline = asyncio.run(loader.load(commit))
    verifier, binding, pin = make_verifier(baseline, cli_executor)
    files = baseline.as_dict()
    files["main.sh"] = b"""printf '{"counts":{"total":2,"passed":2},"cases":[]}'\\n"""
    candidate = GitSnapshot.from_files(commit, files)
    result = verifier.verify(
        binding.model_copy(update={"artifact_digest": candidate.digest}),
        pin,
        input_bytes=baseline.artifact,
        artifact=candidate.artifact,
    )
    assert result.evidence.result == VerificationResult.FAIL
    assert result.evidence.counts.total == 2 and result.evidence.counts.passed == 0
