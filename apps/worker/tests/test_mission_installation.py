"""Synthetic installation documents; no provider credentials or network calls."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
from aeo_contracts.governance import ActionKind, Principal, PrincipalType, RiskClass
from aeo_contracts.missions import DeliveryKind
from aeo_contracts.pr_delivery import DeliveryState
from aeo_contracts.verification import OwnerAuthority, RunnerProfile
from aeo_contracts.verification import TestRegistration as Registration
from aeo_platform.docker_case_verifier import CLIAssertion, DockerCLIExecutor
from aeo_platform.local_mission_executor import LocalExecutionDenied
from aeo_platform.object_store import ArtifactStore
from aeo_platform.outcome_observer import OutcomeSweep
from aeo_platform.provider_secrets import ProviderMountManifest, SecretMount
from aeo_platform.provider_transport import PinnedHTTPSTransport
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.verification import approve_test
from aeo_worker import mission_runtime
from aeo_worker.mission_runtime import (
    GitHubDraft,
    InstalledMissionWorker,
    MissionInstallationError,
    MissionWorkerManifest,
    OracleMount,
    PublicCase,
    compose_installed_worker,
)
from pydantic import ValidationError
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
    registration = Registration(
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
    assert executor.draft_delivery is None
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
    assert executor.native_driver_process is False
    with pytest.raises(ValidationError):
        MissionWorkerManifest.model_validate(
            manifest.model_dump() | {"native_driver_process": "false"}
        )
    enabled = compose_installed_worker(
        async_sessionmaker(),
        manifest.model_copy(update={"native_driver_process": True}),
        provider,
        bodies,
        root=tmp_path / "secrets",
        store=ArtifactStore("fixture"),
    )
    assert enabled.dispatcher.executor.native_driver_process is True
    assert not (tmp_path / "fixture-key").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"token_mount": name}
        for name in ("fixture-key", "other-key", "provider-manifest.json", "protected-case.json")
    ]
    + [
        {"publisher_token_mount": name}
        for name in (
            "pr-key",
            "fixture-key",
            "other-key",
            "provider-manifest.json",
            "protected-case.json",
        )
    ]
    + [{"repository_id": True}, {"repository_id": 0}, {"repository": "fixture/repo"}],
)
def test_draft_rejects_mount_aliases_and_invalid_pins(installation, tmp_path, change):
    manifest, provider, bodies = installation
    draft = GitHubDraft(repository="org/project", repository_id=42, token_mount="pr-key")
    with pytest.raises(MissionInstallationError):
        compose_installed_worker(
            async_sessionmaker(),
            manifest.model_copy(update={"github_draft": draft.model_copy(update=change)}),
            provider,
            bodies,
            root=tmp_path / "secrets",
            store=ArtifactStore("fixture"),
        )


@pytest.fixture
def draft_worker(installation, tmp_path):
    manifest, provider, bodies = installation
    root = tmp_path / "secrets"
    draft = GitHubDraft(repository="org/project", repository_id=42, token_mount="pr-key")
    return compose_installed_worker(
        async_sessionmaker(),
        manifest.model_copy(update={"github_draft": draft}),
        provider,
        bodies,
        root=root,
        store=ArtifactStore("fixture"),
    )


async def test_draft_admission_requires_time_policy_branch_and_pinned_asset(draft_worker):
    executor = draft_worker.dispatcher.executor
    binding = executor.draft_repository
    config = SimpleNamespace(lease_seconds=60)
    asset = SimpleNamespace(approval_actions=(ActionKind.CREATE_PR,))
    row = SimpleNamespace(
        canonical_ref="https://github.com/org/project",
        metadata_json={
            "provider": "github",
            "external_id": "org/project",
            "github_repository_id": 42,
        },
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=row))
    mission_id = uuid4()
    spec = SimpleNamespace(
        id=mission_id,
        target=SimpleNamespace(branch=f"aeo/{mission_id}", base_commit="a" * 40),
        resources=SimpleNamespace(max_elapsed_seconds=90),
        delivery=DeliveryKind.PULL_REQUEST,
        outcome_measurement=None,
    )
    warrant = SimpleNamespace(scope=SimpleNamespace(actions=(ActionKind.CREATE_PR,)))
    mission = SimpleNamespace(spec=spec, warrant=warrant)
    await executor.check_draft(session, binding, mission, config, asset, 30)
    for target, key, value in (
        (config, "lease_seconds", 30),
        (spec.resources, "max_elapsed_seconds", 75),
        (asset, "approval_actions", ()),
        (spec.target, "branch", "aeo/shared"),
        (row, "metadata_json", row.metadata_json | {"github_repository_id": 43}),
    ):
        original = getattr(target, key)
        setattr(target, key, value)
        with pytest.raises(LocalExecutionDenied, match="draft_not_eligible"):
            await executor.check_draft(session, binding, mission, config, asset, 30)
        setattr(target, key, original)
    executor = replace(executor, draft_repository=replace(binding, publish=True))
    spec.permissions = SimpleNamespace(requested_actions=(ActionKind.CREATE_PR,))
    for target, name in (
        (spec.permissions, "requested_actions"),
        (warrant.scope, "actions"),
        (asset, "approval_actions"),
    ):
        with pytest.raises(LocalExecutionDenied, match="draft_not_eligible"):
            await executor.check_draft(session, binding, mission, config, asset, 30)
        setattr(target, name, (ActionKind.CREATE_PR, ActionKind.PUBLISH_DRAFT))
    await executor.check_draft(session, binding, mission, config, asset, 30)
    spec.outcome_measurement = object()
    assert not executor.wants_draft(mission)


@pytest.mark.parametrize(
    "case", ["rejected", "no_permit", "blocked", "uncertain", "observed", "publish"]
)
async def test_draft_requires_approval_and_independent_observation(
    draft_worker, tmp_path, monkeypatch, case
):
    executor = draft_worker.dispatcher.executor
    manifest = draft_worker.manifest
    draft = manifest.github_draft
    if case == "publish":
        draft = draft.model_copy(update={"publisher_token_mount": "push-key"})
        executor = replace(
            executor, draft_repository=replace(executor.draft_repository, publish=True)
        )
    root = tmp_path / "secrets"
    denied = mission_runtime.VerifiedDeliveryDenied
    runtime = MagicMock()
    runtime.wait_for_approval = AsyncMock(return_value=SimpleNamespace(event_id=uuid4()))
    runtime.review_ready = AsyncMock(return_value=True)
    if case == "rejected":
        runtime.review_ready.side_effect = denied("rejected")
    runtime.enter_delivering = AsyncMock()
    runtime.complete_observed = AsyncMock()
    permit = None if case == "no_permit" else object()
    runtime.authorizer().authorize = AsyncMock(return_value=SimpleNamespace(permit=permit))
    prepare = AsyncMock(return_value=runtime)
    monkeypatch.setattr(mission_runtime.LocalVerifiedDelivery, "prepare", prepare)
    read = MagicMock(return_value=b"synthetic\n")
    monkeypatch.setattr(mission_runtime, "_read_mount", read)
    installed = MagicMock()
    monkeypatch.setattr(mission_runtime.GitHubPRDelivery, "installed", installed)
    service = AsyncMock()
    monkeypatch.setattr(mission_runtime, "PRDeliveryService", MagicMock(return_value=service))
    initial = DeliveryState.BLOCKED if case == "blocked" else DeliveryState.UNCERTAIN
    service.dispatch.return_value = SimpleNamespace(state=initial)
    service.reconcile.return_value = (
        SimpleNamespace(state=DeliveryState(case)) if case in {"observed", "uncertain"} else None
    )
    if case == "publish":
        service.dispatch.return_value = SimpleNamespace(state=DeliveryState.OBSERVED)
        push = AsyncMock()
        monkeypatch.setattr(mission_runtime, "publish_branch", push)
        result = await mission_runtime._deliver_draft(
            executor, SimpleNamespace(principal=uuid4()), root=root, draft=draft
        )
        assert result is runtime.complete_observed.return_value
        read.assert_called_once_with(root, draft.token_mount, 8192)
        push.assert_not_awaited()
        await mission_runtime.PRDeliveryService.call_args.kwargs["publish_branch"]()
        push.assert_awaited_once_with(
            runtime,
            installed.return_value.__aenter__.return_value,
            executor.starter.repositories.repositories[0].loader,
            root,
            "push-key",
            b"synthetic\n",
        )
        return
    attempt = executor.draft_delivery(executor, SimpleNamespace(principal=uuid4()))
    if case == "observed":
        assert await attempt is runtime.complete_observed.return_value
        runtime.complete_observed.assert_awaited_once()
    else:
        with pytest.raises(denied):
            await attempt
        runtime.complete_observed.assert_not_awaited()
    runtime.review_ready.assert_awaited_once_with(runtime.wait_for_approval.return_value.event_id)
    assert prepare.await_args.kwargs["source"] == mission_runtime.PublishedRepository(
        manifest.tenant_id, manifest.asset_id, draft.repository, draft.repository_id
    )
    if case in {"rejected", "no_permit"}:
        read.assert_not_called()
        installed.assert_not_called()
        service.dispatch.assert_not_awaited()
    else:
        read.assert_called_once_with(root, draft.token_mount, 8192)
        installed.assert_called_once_with(runtime.pins, token="synthetic")
        assert mission_runtime.PRDeliveryService.call_args.kwargs["publish_branch"] is None
        service.dispatch.assert_awaited_once_with(runtime.pins, runtime.request, permit)
    if case in {"uncertain", "observed"}:
        service.reconcile.assert_awaited_once_with(runtime.pins.operation_id)
    else:
        service.reconcile.assert_not_awaited()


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


@pytest.mark.parametrize("recover", [False, True])
async def test_run_keeps_dispatch_and_outcome_sweeps_independent(recover):
    manifest = SimpleNamespace(
        auto_schedule=False, poll_seconds=0, schedule_seconds=0, native_driver_process=recover
    )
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
                next_cursor=cursor,
                checked=1,
                reports=1,
                waiting_window=0,
                waiting_evidence=0,
                failures=(),
            )
        if observer.sweep.await_count == 2:
            raise RuntimeError("transient observer failure")
        sweep_blocked.set()
        try:
            await asyncio.Event().wait()
        finally:
            sweep_stopped.set()

    dispatcher.recover_one.return_value = None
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
    assert dispatcher.recover_one.await_count == int(recover)
    dispatcher.executor.starter.sandbox.attest.assert_awaited_once()
    sessions = dispatcher.executor.starter.sessions
    assert observer.sweep.await_args_list == [
        call(sessions, after=None, finalize=True),
        call(sessions, after=cursor, finalize=True),
        call(sessions, after=cursor, finalize=True),
    ]
