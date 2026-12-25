"""Explicit deployment-installed local mission worker, disabled by default.

One installation owns one tenant/asset and one active dispatch. It consumes
actual scheduler leases, never a model/API-supplied runtime identity or path.
Remote branch creation and draft delivery require separate installation grants.
"""

import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Annotated
from uuid import UUID

import structlog
from aeo_contracts.governance import Digest, FrozenContract, Principal, PrincipalType
from aeo_contracts.pr_delivery import DeliveryState
from aeo_contracts.providers import ProviderName
from aeo_contracts.runtime import MAX_REQUEST_BYTES, RuntimeBinding
from aeo_contracts.verification import (
    MAX_ORACLE_BYTES,
    CommandRef,
    OwnerAuthority,
    RunnerProfile,
    TestApproval,
    TestRegistration,
)
from aeo_github.pr_delivery import GitHubPRDelivery
from aeo_platform.authority_gateway import APPROVAL_WINDOW, load_runtime_snapshot
from aeo_platform.config import get_settings
from aeo_platform.db import get_session_factory
from aeo_platform.docker_case_verifier import CLIAssertion, CLIOracle, DockerCLIExecutor
from aeo_platform.git_workspace import GitSnapshotLoader
from aeo_platform.local_mission_executor import LocalMissionExecutor
from aeo_platform.local_mission_start import LocalMissionStarter
from aeo_platform.local_verified_delivery import (
    LocalVerifiedDelivery,
    PublishedRepository,
    VerifiedDeliveryDenied,
)
from aeo_platform.logging import configure_logging
from aeo_platform.mission_dispatch import MissionDispatcher
from aeo_platform.mission_workspace_custody import WorkspaceCustody
from aeo_platform.object_store import ArtifactStore
from aeo_platform.outcome_observer import OutcomeObserver
from aeo_platform.pr_delivery import PRDeliveryService
from aeo_platform.provider_registry import PostgresProviderRegistry
from aeo_platform.provider_secrets import (
    MountedProviderSecrets,
    MountName,
    ProviderMountManifest,
    _read_mount,
)
from aeo_platform.provider_transport import PinnedHTTPSTransport, SystemDNSResolver
from aeo_platform.runtime_authority import LiveRuntimePolicySource, PostgresRuntimeAuthority
from aeo_platform.sandbox_custody import validate_journal_root
from aeo_platform.verification import ProtectedTestRegistry, RegisteredTest
from aeo_platform.workspace_tools import LocalRepository, LocalRepositoryRegistry, PublicTest
from pydantic import ConfigDict, Field, StringConstraints, model_validator

from aeo_worker.github_branch import publish_branch

logger = structlog.get_logger(__name__)


class MissionInstallationError(ValueError):
    """Sanitized installation failure; never expose paths/oracles/secret refs."""


class OracleMount(FrozenContract):
    registration: TestRegistration
    approval: TestApproval
    mount_name: MountName = Field(repr=False)


class PublicCase(FrozenContract):
    """Optional installed smoke case, never an acceptance oracle or model command."""

    command_ref: CommandRef
    case: CLIAssertion = Field(repr=False)


class GitHubDraft(FrozenContract):
    repository: Annotated[
        str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$")
    ]
    repository_id: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
    token_mount: MountName = Field(repr=False)
    publisher_token_mount: MountName | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def real_repository(self):
        if self.repository.casefold().startswith("fixture/") or self.repository.split("/")[1] in {
            ".",
            "..",
        }:
            raise ValueError("Invalid installed GitHub repository")
        return self


class MissionWorkerManifest(FrozenContract):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    tenant_id: UUID
    asset_id: UUID
    coordinator_id: UUID
    verifier_id: UUID
    runner_id: UUID
    tool_runner_id: UUID
    outcome_observer_id: UUID | None = None
    provider_id: ProviderName
    provider_manifest_name: MountName = Field(repr=False)
    allowed_profile_digests: tuple[Digest, ...] = Field(min_length=1, max_length=8)
    git_executable: Path = Field(repr=False)
    object_repository: Path = Field(repr=False)
    docker_executable: Path = Field(repr=False)
    sandbox_journal_root: Path = Field(repr=False)
    docker_daemon: Annotated[str, StringConstraints(min_length=1, max_length=160)]
    image_id: Digest
    entrypoint: Annotated[str, StringConstraints(min_length=1, max_length=180)]
    case_timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=30)] = 10
    owner_authority: OwnerAuthority
    oracles: tuple[OracleMount, ...] = Field(min_length=1, max_length=16, repr=False)
    public_cases: tuple[PublicCase, ...] = Field(default=(), max_length=8, repr=False)
    native_driver_process: bool = Field(default=False, strict=True)
    auto_schedule: bool = Field(default=False, strict=True)
    github_draft: GitHubDraft | None = None
    poll_seconds: Annotated[int, Field(strict=True, ge=1, le=30)] = 2
    schedule_seconds: Annotated[int, Field(strict=True, ge=10, le=300)] = 30

    @model_validator(mode="after")
    def validate_scope(self):
        actors = [self.coordinator_id, self.verifier_id, self.runner_id, self.tool_runner_id]
        if self.outcome_observer_id is not None:
            actors.append(self.outcome_observer_id)
        owner = self.owner_authority
        names = [self.provider_manifest_name, *(item.mount_name for item in self.oracles)]
        if self.github_draft is not None:
            names.append(self.github_draft.token_mount)
            if self.github_draft.publisher_token_mount:
                names.append(self.github_draft.publisher_token_mount)
        if (
            len(set(actors)) != len(actors)
            or owner.owner.id in actors
            or not owner.active
            or (owner.tenant_id, owner.asset_id) != (self.tenant_id, self.asset_id)
            or len(set(names)) != len(names)
            or len(set(self.allowed_profile_digests)) != len(self.allowed_profile_digests)
            or len({item.registration.command_ref for item in self.oracles}) != len(self.oracles)
            or len({item.command_ref for item in self.public_cases}) != len(self.public_cases)
            or {item.command_ref for item in self.public_cases}
            & {item.registration.command_ref for item in self.oracles}
            or any(
                not path.is_absolute()
                for path in (
                    self.git_executable,
                    self.object_repository,
                    self.docker_executable,
                    self.sandbox_journal_root,
                )
            )
            or any(
                (item.registration.tenant_id, item.registration.asset_id)
                != (self.tenant_id, self.asset_id)
                or item.registration.verifier_id != self.verifier_id
                or item.registration.runner_id != self.runner_id
                or item.registration.owner_id != owner.owner.id
                or item.registration.authority_epoch != owner.authority_epoch
                or item.registration.profile is not RunnerProfile.SANDBOX_STRUCTURED_V1
                for item in self.oracles
            )
        ):
            raise ValueError("Invalid installed mission scope")
        return self


@dataclass(frozen=True, slots=True, repr=False)
class InstalledMissionWorker:
    manifest: MissionWorkerManifest
    dispatcher: MissionDispatcher
    observer: OutcomeObserver | None

    async def run(self):
        # Validate the actual pinned image without starting candidate code or
        # resolving a provider credential at startup.
        await self.dispatcher.executor.starter.sandbox.attest()
        async with asyncio.TaskGroup() as tasks:
            if self.observer is not None:
                tasks.create_task(self._observe_outcomes(self.observer))
            await self._dispatch_missions()

    async def _observe_outcomes(self, observer: OutcomeObserver) -> None:
        sessions = self.dispatcher.executor.starter.sessions
        cursor = None
        while True:
            try:
                sweep = await observer.sweep(sessions, after=cursor, finalize=True)
                cursor = sweep.next_cursor
                logger.info(
                    "mission_outcome_sweep",
                    checked=sweep.checked,
                    reports=sweep.reports,
                    failures=len(sweep.failures),
                )
            except Exception as error:
                logger.warning("mission_outcome_sweep_failed", error_type=type(error).__name__)
            await asyncio.sleep(self.manifest.schedule_seconds)

    async def _dispatch_missions(self) -> None:
        if self.manifest.native_driver_process:
            try:
                resumed = await self.dispatcher.recover_one()
                if resumed is not None:
                    logger.info("mission_recovered", state=resumed.state.value)
            except Exception as error:
                logger.warning("mission_recovery_unavailable", error_type=type(error).__name__)
        last_schedule: float | None = None
        while True:
            try:
                now = asyncio.get_running_loop().time()
                if last_schedule is None or now - last_schedule >= self.manifest.schedule_seconds:
                    last_schedule = now
                    expired = await self.dispatcher.sweep()
                    if self.manifest.auto_schedule:
                        scheduled = await self.dispatcher.schedule()
                        logger.info(
                            "mission_schedule_tick",
                            selected=len(scheduled.decision.selected_mission_ids),
                            reconciliation_required=expired,
                        )
                result = await self.dispatcher.dispatch_one()
                if result is not None:
                    logger.info(
                        "mission_execution_result",
                        mission_id=str(result.mission_id),
                        state=result.state.value,
                        reason=result.reason.value,
                        lease_state=result.lease_state.value,
                    )
            except Exception as error:
                # Unknown effects are fenced by the executor/sweeper. Never
                # log model responses, provider URLs or Pydantic input values.
                logger.warning("mission_worker_tick_failed", error_type=type(error).__name__)
            await asyncio.sleep(self.manifest.poll_seconds)


async def _deliver_draft(
    executor: LocalMissionExecutor,
    binding: RuntimeBinding,
    *,
    root: Path,
    draft: GitHubDraft,
):
    runtime = await LocalVerifiedDelivery.prepare(
        custody=executor.custody,
        coordinator=executor.coordinator,
        binding=binding,
        registry=executor.starter.tests,
        verifier=executor.verifier_actor,
        runner=executor.runner_actor,
        source=executor.draft_repository,
    )
    waiting = await runtime.wait_for_approval()
    async with asyncio.timeout(APPROVAL_WINDOW.total_seconds() + 5):
        while not await runtime.review_ready(waiting.event_id):
            await asyncio.sleep(2)
    await runtime.enter_delivering()
    grant = await runtime.authorizer().authorize(runtime.request)
    if grant.permit is None:
        raise VerifiedDeliveryDenied("draft_permit_required")
    token = await asyncio.to_thread(_read_mount, root, draft.token_mount, 8192)
    async with GitHubPRDelivery.installed(
        runtime.pins, token=token.decode("ascii").rstrip("\r\n")
    ) as remote:
        publisher = None
        if draft.publisher_token_mount:
            publisher = partial(
                publish_branch,
                runtime,
                remote,
                executor.starter.repositories.repositories[0].loader,
                root,
                draft.publisher_token_mount,
                token,
            )
        service = PRDeliveryService(
            executor.custody.sessions,
            actor=binding.principal,
            runtime_resolver=runtime,
            remote=remote,
            execution_fence=runtime,
            publish_branch=publisher,
        )
        result = await service.dispatch(runtime.pins, runtime.request, grant.permit)
        if result.state is DeliveryState.UNCERTAIN:
            result = await service.reconcile(runtime.pins.operation_id)
        if result.state is not DeliveryState.OBSERVED:
            raise VerifiedDeliveryDenied("draft_requires_reconciliation")
    return await runtime.complete_observed()


def compose_installed_worker(
    sessions, manifest, provider_manifest, oracle_bytes, *, root: Path, store
):
    """Internal composition from already protected installation documents."""
    try:
        manifest = MissionWorkerManifest.model_validate(manifest.model_dump(mode="python"))
        journal_root = validate_journal_root(manifest.sandbox_journal_root)
        # No custody metadata in a source mirror or protected credential/oracle
        # mount, and do not treat their parent as the private journal.
        for protected_root in (root, manifest.object_repository):
            protected_root = protected_root.resolve(strict=True)
            if journal_root.is_relative_to(protected_root) or protected_root.is_relative_to(
                journal_root
            ):
                raise MissionInstallationError("sandbox_journal_path_overlap")
        provider_manifest = ProviderMountManifest.model_validate(
            provider_manifest.model_dump(mode="python")
        )
        if not set(manifest.allowed_profile_digests) <= set(
            provider_manifest.approved_profile_digests
        ):
            raise MissionInstallationError("provider_not_installed")
        entries = tuple(s for s in provider_manifest.secrets if s.tenant_id == manifest.tenant_id)
        if not entries:
            raise MissionInstallationError("provider_scope_unavailable")
        scoped = provider_manifest.model_copy(
            update={
                "secrets": entries,
                "approved_profile_digests": manifest.allowed_profile_digests,
            }
        )
        # Oracle files and credential mounts cannot alias one another.
        protected = {
            manifest.provider_manifest_name,
            *(item.mount_name for item in manifest.oracles),
        }
        draft_repository = draft_delivery = None
        if manifest.github_draft is not None:
            draft = manifest.github_draft
            protected.add(draft.token_mount)
            if draft.publisher_token_mount:
                protected.add(draft.publisher_token_mount)
            draft_repository = PublishedRepository(
                manifest.tenant_id,
                manifest.asset_id,
                draft.repository,
                draft.repository_id,
                publish=draft.publisher_token_mount is not None,
            )
            draft_delivery = partial(_deliver_draft, root=root, draft=draft)
        if protected & {item.mount_name for item in provider_manifest.secrets}:
            raise MissionInstallationError("installation_mount_alias")
        sandbox = DockerCLIExecutor.create(
            manifest.docker_executable,
            manifest.docker_daemon,
            image_id=manifest.image_id,
            entrypoint=manifest.entrypoint,
            timeout_seconds=manifest.case_timeout_seconds,
            require_custody=True,
        )
        tests = []
        if set(oracle_bytes) != {item.mount_name for item in manifest.oracles}:
            raise MissionInstallationError("oracle_mount_mismatch")
        for item in manifest.oracles:
            body = oracle_bytes[item.mount_name]
            if type(body) is not bytes or not 0 < len(body) <= MAX_ORACLE_BYTES:
                raise MissionInstallationError("invalid_oracle")
            oracle = CLIOracle.model_validate_json(body)
            if (
                item.registration.runner_version != sandbox.version
                or set(item.registration.required_case_ids)
                != {case.case_id for case in oracle.cases}
                or item.registration.timeout_seconds
                < len(oracle.cases) * manifest.case_timeout_seconds
            ):
                raise MissionInstallationError("oracle_profile_mismatch")
            tests.append(RegisteredTest(item.registration, item.approval, body))
        registry = ProtectedTestRegistry((manifest.owner_authority,), tuple(tests))
        repositories = LocalRepositoryRegistry(
            (
                LocalRepository(
                    manifest.tenant_id,
                    manifest.asset_id,
                    GitSnapshotLoader(manifest.git_executable, manifest.object_repository),
                ),
            )
        )
        authority = PostgresRuntimeAuthority(
            sessions,
            LiveRuntimePolicySource(
                load_runtime_snapshot,
                PostgresProviderRegistry(),
                require_resource_lease=True,
            ),
        )
        starter = LocalMissionStarter(
            sessions,
            repositories,
            sandbox,
            registry,
            authority,
            sandbox_journal_root=journal_root,
        )

        def principal(identity):
            return Principal(
                id=identity, tenant_id=manifest.tenant_id, type=PrincipalType.SERVICE_WORKER
            )

        observer = None
        if manifest.outcome_observer_id is not None:
            actor = principal(manifest.outcome_observer_id)
            observer = OutcomeObserver(authenticated_principal=actor, configured_principal=actor)
        executor = LocalMissionExecutor(
            principal(manifest.coordinator_id),
            principal(manifest.verifier_id),
            principal(manifest.runner_id),
            starter,
            WorkspaceCustody(sessions, store),
            manifest.provider_id,
            frozenset(manifest.allowed_profile_digests),
            MountedProviderSecrets(scoped, root),
            SystemDNSResolver(),
            PinnedHTTPSTransport(max_request_bytes=MAX_REQUEST_BYTES),
            public_tests=tuple(
                PublicTest(
                    item.command_ref,
                    sandbox,
                    item.case,
                    manifest.tenant_id,
                    manifest.asset_id,
                    manifest.owner_authority.authority_epoch,
                )
                for item in manifest.public_cases
            ),
            native_driver_process=manifest.native_driver_process,
            outcome_observer=observer,
            tool_runner_actor=principal(manifest.tool_runner_id),
            draft_repository=draft_repository,
            draft_delivery=draft_delivery,
        )
        return InstalledMissionWorker(manifest, MissionDispatcher(executor), observer)
    except Exception:
        raise MissionInstallationError("invalid_mission_installation") from None


def load_installed_worker(sessions, manifest_name: str, *, store):
    root = Path("/run/secrets")
    try:
        manifest = MissionWorkerManifest.model_validate_json(
            _read_mount(root, manifest_name, 65536)
        )
        if manifest.github_draft is not None and manifest_name in {
            manifest.github_draft.token_mount,
            manifest.github_draft.publisher_token_mount,
        }:
            raise MissionInstallationError("installation_mount_alias")
        provider = ProviderMountManifest.model_validate_json(
            _read_mount(root, manifest.provider_manifest_name, 65536)
        )
        if manifest_name in {
            manifest.provider_manifest_name,
            *(item.mount_name for item in manifest.oracles),
            *(item.mount_name for item in provider.secrets),
        }:
            raise MissionInstallationError("installation_mount_alias")
        # Check names before reading oracle files, never interpret a credential
        # mount as a test document.
        if {manifest.provider_manifest_name, *(item.mount_name for item in manifest.oracles)} & {
            item.mount_name for item in provider.secrets
        }:
            raise MissionInstallationError("installation_mount_alias")
        bodies = {
            item.mount_name: _read_mount(root, item.mount_name, MAX_ORACLE_BYTES)
            for item in manifest.oracles
        }
        return compose_installed_worker(
            sessions, manifest, provider, bodies, root=root, store=store
        )
    except Exception:
        raise MissionInstallationError("mission_installation_unavailable") from None


async def run_installed_mission_worker():
    settings = get_settings()
    configure_logging(settings.log_level)
    if not settings.mission_worker_manifest_name:
        raise MissionInstallationError("mission_worker_not_configured")
    installed = load_installed_worker(
        get_session_factory(),
        settings.mission_worker_manifest_name,
        store=ArtifactStore(),
    )
    await installed.run()
