"""Synthetic installation documents; no provider credentials or network calls."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from aeo_contracts.governance import Principal, PrincipalType, RiskClass
from aeo_contracts.verification import OwnerAuthority, RunnerProfile, TestRegistration
from aeo_platform.docker_case_verifier import DockerCLIExecutor
from aeo_platform.object_store import ArtifactStore
from aeo_platform.provider_secrets import ProviderMountManifest, SecretMount
from aeo_platform.provider_transport import PinnedHTTPSTransport
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.verification import approve_test
from aeo_worker.mission_runtime import (
    MissionInstallationError,
    MissionWorkerManifest,
    OracleMount,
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
        provider_id="fixture-provider",
        provider_manifest_name="provider-manifest.json",
        allowed_profile_digests=(PROFILE,),
        git_executable=git,
        object_repository=objects.parent,
        docker_executable=docker,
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
        sessions, manifest, provider, bodies, root=tmp_path, store=ArtifactStore("fixture")
    )
    executor = worker.dispatcher.executor
    assert worker.manifest.auto_schedule is False
    assert worker.dispatcher.assets == {manifest.asset_id}
    assert executor.starter.authority.policy.require_resource_lease
    assert executor.allowed_profile_digests == {PROFILE}
    assert isinstance(executor.transport, PinnedHTTPSTransport)
    assert {entry.tenant_id for entry in executor.secrets.manifest.secrets} == {manifest.tenant_id}
    assert len(executor.starter.tests.entries) == 1
    assert executor.public_tests == ()
    assert not (tmp_path / "fixture-key").exists()


@pytest.mark.parametrize(
    "invalid", ["tenant", "identity", "profile", "mount_alias", "oracle", "runner"]
)
def test_invalid_installation_fails_closed(installation, tmp_path, invalid):
    manifest, provider, bodies = installation
    if invalid == "tenant":
        manifest = manifest.model_copy(update={"tenant_id": uuid4()})
    elif invalid == "identity":
        manifest = manifest.model_copy(update={"verifier_id": manifest.coordinator_id})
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
            root=tmp_path,
            store=ArtifactStore("fixture"),
        )
