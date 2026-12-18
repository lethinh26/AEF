"""Synthetic installation documents; no provider credentials or network calls."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from aeo_contracts.governance import Principal, PrincipalType, RiskClass
from aeo_contracts.verification import OwnerAuthority, RunnerProfile, TestRegistration
from aeo_platform.docker_case_verifier import CLIAssertion, DockerCLIExecutor
from aeo_platform.object_store import ArtifactStore
from aeo_platform.outcome_observer import OutcomeSweep
from aeo_platform.provider_secrets import ProviderMountManifest, SecretMount
from aeo_platform.provider_transport import PinnedHTTPSTransport
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.verification import approve_test
from aeo_worker.mission_runtime import (
    InstalledMissionWorker,
    MissionInstallationError,
    MissionWorkerManifest,
    OracleMount,
    PublicCase,
    compose_installed_worker,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

PROFILE = "sha256:" + "1" * 64
IMAGE = "sha256:" + "2" * 64
ORACLE = b'{"cases":[{"case_id":"protected-case","stdin":"1","stdout":"2"}]}'


@pytest.fixture
def installation(tmp_path):
    git = tmp_path / "fixture-git"
    docker = tmp_path / "fixture-docker"
    git.write_bytes(b"constructor fixture, not executed")
    docker.write_bytes(b"constructor fixture, not executed")
    objects = tmp_path / "fixture-repo" / "objects"
    objects.mkdir(parents=True)
    journal = tmp_path / "journal"
    journal.mkdir(mode=0o700)
    (tmp_path / "secrets").mkdir(mode=0o700)
    tenant, asset, coordinator, verifier, runner, owner = (uuid4() for _ in range(6))
    actor = Principal(id=owner, tenant_id=tenant, type=PrincipalType.HUMAN_USER)
    authority = OwnerAuthority(
        tenant_id=tenant, asset_id=asset, owner=actor, authority_epoch=1, active=True
    )
    sandbox = DockerCLIExecutor.create(
        docker, "unix:///var/run/docker.sock", image_id=IMAGE, entrypoint="main.sh"
    )
    registration = TestRegistration(
        tenant_id=tenant,
        asset_id=asset,
        command_ref="test:protected",
        version=1,
        owner_id=owner,
        verifier_id=verifier,
        runner_id=runner,
        profile=RunnerProfile.SANDBOX_STRUCTURED_V1,
        runner_version=sandbox.version,
        oracle_digest=sha256_bytes(ORACLE),
        required_case_ids=("protected-case",),
        max_risk=RiskClass.R1,
        authority_epoch=1,
        timeout_seconds=20,
    )
    entry = approve_test(
        registration, ORACLE, authority=authority, authenticated_owner=actor, now=datetime.now(UTC)
    )
    manifest = MissionWorkerManifest(
        tenant_id=tenant,
        asset_id=asset,
        coordinator_id=coordinator,
        verifier_id=verifier,
        runner_id=runner,
        tool_runner_id=uuid4(),
        provider_id="fixture-provider",
        provider_manifest_name="provider-manifest.json",
        allowed_profile_digests=(PROFILE,),
        git_executable=git,
        object_repository=objects.parent,
        docker_executable=docker,
        sandbox_journal_root=journal,
        docker_daemon="unix:///var/run/docker.sock",
        image_id=IMAGE,
        entrypoint="main.sh",
        owner_authority=authority,
        oracles=(
            OracleMount(
                registration=entry.registration,
                approval=entry.approval,
                mount_name="protected-case.json",
            ),
        ),
    )
    provider = ProviderMountManifest(
        secrets=(
            SecretMount(
                tenant_id=tenant, reference="secret://fixture/base_url", mount_name="fixture-url"
            ),
            SecretMount(
                tenant_id=tenant, reference="secret://fixture/key", mount_name="fixture-key"
            ),
            SecretMount(tenant_id=uuid4(), reference="secret://other/key", mount_name="other-key"),
        ),
        approved_profile_digests=(PROFILE,),
    )
    return manifest, provider, {"protected-case.json": ORACLE}


def test_installed_composition_is_scoped_and_never_resolves_secret_on_startup(
    installation, tmp_path
):
    manifest, provider, bodies = installation
    sessions = async_sessionmaker()
    worker = compose_installed_worker(
        sessions,
        manifest,
        provider,
        bodies,
        root=tmp_path / "secrets",
        store=ArtifactStore("fixture"),
    )
    executor = worker.dispatcher.executor
    assert worker.manifest.auto_schedule is False
    assert worker.dispatcher.assets == {manifest.asset_id}
    assert executor.starter.authority.policy.require_resource_lease
    assert executor.starter.sandbox_journal_root == manifest.sandbox_journal_root.resolve()
    assert executor.starter.sandbox.require_custody
    assert executor.tool_runner_actor.id == manifest.tool_runner_id
    assert executor.allowed_profile_digests == {PROFILE}
    assert isinstance(executor.transport, PinnedHTTPSTransport)
    assert {entry.tenant_id for entry in executor.secrets.manifest.secrets} == {manifest.tenant_id}
    assert len(executor.starter.tests.entries) == 1
    assert executor.public_tests == ()
    assert not (tmp_path / "fixture-key").exists()


def test_installed_public_case_is_explicit_and_never_an_oracle(installation, tmp_path):
    manifest, provider, bodies = installation
    public = PublicCase(
        command_ref="test:smoke",
        case=CLIAssertion(case_id="public", stdin="1", stdout="2"),
    )
    updated = manifest.model_copy(update={"public_cases": (public,)})
    worker = compose_installed_worker(
        async_sessionmaker(),
        updated,
        provider,
        bodies,
        root=tmp_path / "secrets",
        store=ArtifactStore("fixture"),
    )
    (test,) = worker.dispatcher.executor.public_tests
    assert test.command_ref == public.command_ref and test.case == public.case
    assert test.executor.require_custody
    assert test.tenant_id == manifest.tenant_id and test.asset_id == manifest.asset_id
    alias = public.model_copy(update={"command_ref": manifest.oracles[0].registration.command_ref})
    with pytest.raises(MissionInstallationError):
        compose_installed_worker(
            async_sessionmaker(),
            manifest.model_copy(update={"public_cases": (alias,)}),
            provider,
            bodies,
            root=tmp_path / "secrets",
            store=ArtifactStore("fixture"),
        )


@pytest.mark.parametrize(
    "invalid",
    [
        "tenant",
        "identity",
        "profile",
        "mount_alias",
        "oracle",
        "runner",
        "tool_identity",
        "missing_journal",
        "relative_journal",
        "journal_alias",
    ],
)
def test_invalid_installation_fails_closed(installation, tmp_path, invalid):
    manifest, provider, bodies = installation
    if invalid == "tenant":
        manifest = manifest.model_copy(update={"tenant_id": uuid4()})
    elif invalid == "identity":
        manifest = manifest.model_copy(update={"verifier_id": manifest.coordinator_id})
    elif invalid == "tool_identity":
        manifest = manifest.model_copy(update={"tool_runner_id": manifest.runner_id})
    elif invalid == "missing_journal":
        manifest = manifest.model_copy(update={"sandbox_journal_root": tmp_path / "missing"})
    elif invalid == "relative_journal":
        manifest = manifest.model_copy(
            update={"sandbox_journal_root": manifest.sandbox_journal_root.name}
        )
    elif invalid == "journal_alias":
        manifest = manifest.model_copy(update={"sandbox_journal_root": tmp_path / "secrets"})
    elif invalid == "profile":
        provider = provider.model_copy(update={"approved_profile_digests": (IMAGE,)})
    elif invalid == "mount_alias":
        provider = provider.model_copy(
            update={
                "secrets": (
                    provider.secrets[0].model_copy(update={"mount_name": "protected-case.json"}),
                ),
            }
        )
    elif invalid == "oracle":
        bodies = {"protected-case.json": ORACLE.replace(b'"2"', b'"3"')}
    else:
        manifest = manifest.model_copy(update={"entrypoint": "another.sh"})
    with pytest.raises(MissionInstallationError, match="invalid_mission_installation"):
        compose_installed_worker(
            async_sessionmaker(),
            manifest,
            provider,
            bodies,
            root=tmp_path / "secrets",
            store=ArtifactStore("fixture"),
        )


async def test_run_keeps_dispatch_and_outcome_sweeps_independent():
    manifest = SimpleNamespace(auto_schedule=False, poll_seconds=0, schedule_seconds=0)
    dispatcher = AsyncMock()
    observer = AsyncMock()
    cursor = uuid4()
    dispatch_started = asyncio.Event()
    sweep_blocked = asyncio.Event()
    release_dispatch = asyncio.Event()
    next_dispatch = asyncio.Event()
    sweep_stopped = asyncio.Event()

    async def dispatch_one():
        if not dispatch_started.is_set():
            dispatch_started.set()
            await release_dispatch.wait()
        else:
            next_dispatch.set()
            await asyncio.Event().wait()

    async def sweep(factory, *, after, finalize):
        await dispatch_started.wait()
        if observer.sweep.await_count == 1:
            return OutcomeSweep(
                next_cursor=cursor, checked=1, reports=1, waiting_window=0,
                waiting_evidence=0, failures=(),
            )
        if observer.sweep.await_count == 2:
            raise RuntimeError("transient observer failure")
        sweep_blocked.set()
        try:
            await asyncio.Event().wait()
        finally:
            sweep_stopped.set()

    dispatcher.dispatch_one.side_effect = dispatch_one
    observer.sweep.side_effect = sweep
    worker = InstalledMissionWorker(manifest, dispatcher, observer)
    task = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(2):
            await sweep_blocked.wait()
            dispatcher.dispatch_one.assert_awaited_once()
            release_dispatch.set()
            await next_dispatch.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)

    assert sweep_stopped.is_set()
    dispatcher.executor.starter.sandbox.attest.assert_awaited_once()
    sessions = dispatcher.executor.starter.sessions
    assert observer.sweep.await_args_list == [
        call(sessions, after=None, finalize=True),
        call(sessions, after=cursor, finalize=True),
        call(sessions, after=cursor, finalize=True),
    ]
