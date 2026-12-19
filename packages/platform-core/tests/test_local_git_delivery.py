"""Real Git object creation and atomic ref transactions, on synthetic repos only."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from aeo_contracts.missions import MissionTarget
from aeo_contracts.pr_delivery import PRDeliveryPins
from aeo_platform.git_workspace import GitSnapshot, GitSnapshotLoader
from aeo_platform.local_git_delivery import DisposableGitRemote, LocalPublishDenied, derive_head
from aeo_platform.local_verified_delivery import VerifiedDeliveryDenied
from aeo_worker import github_branch
from test_git_workspace import BASE_SCRIPT, FIXED_SCRIPT, local_repository  # noqa: F401


async def material(repository_fixture, *, github=False):
    root, git, commit, loader = repository_fixture
    baseline = await loader.load(commit)
    files = baseline.as_dict()
    files["main.sh"] = FIXED_SCRIPT
    files["src/deep/file.txt"] = b"Added nested file\n"
    del files["tests/visible.txt"]
    candidate = GitSnapshot.from_files(commit, files)
    tenant, mission = uuid4(), uuid4()
    target = MissionTarget(
        asset_id=uuid4(),
        base_commit=commit,
        base_branch="main",
        branch=f"aeo/{mission}" if github else "aeo/mission",
    )
    head = derive_head(
        baseline,
        candidate,
        tenant_id=tenant,
        mission_id=mission,
        plan_version=1,
        verification_digest="sha256:" + "a" * 64,
    )
    pins = PRDeliveryPins(
        operation_id=uuid4(),
        tenant_id=tenant,
        mission_id=mission,
        plan_version=1,
        target=target,
        artifact_digest=candidate.digest,
        repository="org/project" if github else "fixture/isolated",
        repository_id=1,
        head_commit=head.oid,
    )
    remote = await DisposableGitRemote.create(
        loader, baseline, tenant_id=tenant, mission_id=mission, target=target
    )
    return root, git, loader, baseline, candidate, head, pins, remote


async def test_create_only_push_uses_sealed_objects_and_no_ambient_credentials(
    request, monkeypatch
):
    _, git, loader, baseline, candidate, head, pins, remote = await material(
        request.getfixturevalue("local_repository"), github=True
    )
    spawn = asyncio.create_subprocess_exec
    writes = []
    ref = f"refs/heads/{pins.target.branch}"
    read = MagicMock(return_value=b"publish-test\n")
    monkeypatch.setattr(github_branch, "_read_mount", read)
    monkeypatch.setenv("GH_TOKEN", "ambient")

    async def local_only(*args, **options):
        if "push" not in args:
            return await spawn(*args, **options)
        assert args[-2:] == ("https://github.com/org/project.git", f"{head.oid}:{ref}")
        assert f"--force-with-lease={ref}:" in args
        env = options["env"]
        assert "GH_TOKEN" not in env and env["GIT_ALLOW_PROTOCOL"] == "https"
        assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
        assert "publish-test" not in str(args) and env["GIT_CONFIG_VALUE_0"] not in str(args)
        env.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_COUNT="0")
        writes.append(args)
        return await spawn(*args[:-2], str(remote.path), args[-1], **options)

    async def claimed(adapter, push):
        await push()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_only)
    runtime = SimpleNamespace(
        pins=pins,
        material=SimpleNamespace(baseline=baseline, head=head),
        publish_github_branch=claimed,
    )

    async def attempt():
        await github_branch.publish_branch(runtime, None, loader, None, "publisher", b"pr-test")

    try:
        await attempt()
        assert await remote.observe(pins, head, candidate)
        with pytest.raises(VerifiedDeliveryDenied, match="unconfirmed"):
            await attempt()
        await remote._run("update-ref", ref, head.base)
        with pytest.raises(VerifiedDeliveryDenied, match="unconfirmed"):
            await attempt()
        assert await remote._ref(pins.target.branch) == head.base
        for bad in (b"pr-test\n", b"bad\ntoken", b"\n"):
            read.return_value = bad
            with pytest.raises(VerifiedDeliveryDenied, match="token"):
                await attempt()
        assert len(writes) == 3 and git("status", "--porcelain") == b""
    finally:
        remote.close()


async def test_publisher_can_rebuild_reviewed_commit_without_moving_refs(local_repository):  # noqa: F811
    _, git, loader, baseline, candidate, head, pins, remote = await material(local_repository)
    try:
        rebuilt = derive_head(
            GitSnapshot.parse(baseline.artifact),
            GitSnapshot.parse(candidate.artifact),
            tenant_id=pins.tenant_id,
            mission_id=pins.mission_id,
            plan_version=pins.plan_version,
            verification_digest="sha256:" + "a" * 64,
        )
        refs = git("show-ref")
        for expected, raw in rebuilt.objects:
            header, body = raw.split(b"\0", 1)
            kind = header.split()[0].decode("ascii")
            actual = git("hash-object", "-w", "-t", kind, "--stdin", data=body)
            assert actual.strip().decode() == expected
        assert rebuilt.oid == head.oid == pins.head_commit
        assert (await loader.load(head.oid)).as_dict() == candidate.as_dict()
        assert git("show-ref") == refs
    finally:
        remote.close()


async def test_real_git_commit_is_canonical_and_published_once(local_repository):  # noqa: F811
    root, git, _, baseline, candidate, head, pins, remote = await material(local_repository)
    try:
        assert head == derive_head(
            baseline,
            candidate,
            tenant_id=pins.tenant_id,
            mission_id=pins.mission_id,
            plan_version=1,
            verification_digest="sha256:" + "a" * 64,
        )
        different = derive_head(
            baseline,
            candidate,
            tenant_id=pins.tenant_id,
            mission_id=pins.mission_id,
            plan_version=1,
            verification_digest="sha256:" + "b" * 64,
        )
        assert different.oid != head.oid and different.tree == head.tree
        assert await remote.absent(pins, head)
        await remote.publish(pins, head)
        evidence = await remote.observe(pins, head, candidate)
        assert evidence and evidence.startswith("sha256:")
        assert await remote.observe(pins, head, candidate) == evidence
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins, head)
        loader = GitSnapshotLoader(remote._git_executable, remote.path)
        actual = await loader.load(head.oid)
        assert actual.as_dict() == candidate.as_dict()
        assert (
            await remote._run("rev-parse", head.oid + "^")
        ).strip().decode() == baseline.base_commit
        assert (await remote._run("rev-parse", head.oid + "^{tree}")).strip().decode() == head.tree
        assert (
            await remote._run("rev-parse", "refs/heads/main")
        ).strip().decode() == baseline.base_commit
        assert git("status", "--porcelain") == b""
        assert (root / "main.sh").read_bytes() == BASE_SCRIPT
        assert git("show-ref", "--heads").decode().count("\n") == 1
    finally:
        remote.close()


async def test_atomic_base_race_and_conflicting_head_are_never_overwritten(
    local_repository,  # noqa: F811
    monkeypatch,
):
    _, _, _, _, candidate, head, pins, remote = await material(local_repository)
    try:
        original = DisposableGitRemote._run
        fired = False

        async def race(self, *args, **kwargs):
            nonlocal fired
            if self is remote and args == ("update-ref", "--stdin") and not fired:
                fired = True
                # Simulate a concurrent local writer after preflight but before
                # the native transaction. The new object already exists.
                await original(self, "update-ref", "refs/heads/main", head.oid, head.base)
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(DisposableGitRemote, "_run", race)
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins, head)
        assert fired
        assert await remote._ref("main") == head.oid
        assert await remote._ref(pins.target.branch) is None
        assert await remote.observe(pins, head, candidate) is None
        await original(remote, "update-ref", "refs/heads/main", head.base, head.oid)
        await original(remote, "update-ref", f"refs/heads/{pins.target.branch}", head.base)
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins, head)
        assert await remote._ref(pins.target.branch) == head.base
    finally:
        remote.close()


async def test_response_loss_recovers_by_git_read_only(local_repository, monkeypatch):  # noqa: F811
    _, _, _, _, candidate, head, pins, remote = await material(local_repository)
    try:
        original = DisposableGitRemote._run

        async def lose_response(self, *args, **kwargs):
            result = await original(self, *args, **kwargs)
            if self is remote and args == ("update-ref", "--stdin"):
                raise LocalPublishDenied("simulated_lost_response")
            return result

        monkeypatch.setattr(DisposableGitRemote, "_run", lose_response)
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins, head)
        assert await remote.observe(pins, head, candidate) is not None
        assert not await remote.absent(pins, head)
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins, head)
        assert await remote._ref(pins.target.branch) == head.oid
    finally:
        remote.close()


async def test_pin_mismatch_and_unchanged_candidate_denied(local_repository):  # noqa: F811
    _, _, _, baseline, candidate, head, pins, remote = await material(local_repository)
    try:
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins.model_copy(update={"tenant_id": uuid4()}), head)
        with pytest.raises(LocalPublishDenied):
            await remote.publish(pins.model_copy(update={"head_commit": "1" * 40}), head)
        with pytest.raises(LocalPublishDenied):
            derive_head(
                baseline,
                baseline,
                tenant_id=pins.tenant_id,
                mission_id=pins.mission_id,
                plan_version=1,
                verification_digest="sha256:" + "a" * 64,
            )
        assert await remote.absent(pins, head)
        await remote.publish(pins, head)
        assert await remote.observe(pins, head, baseline) is None
        assert await remote.observe(pins, head, candidate) is not None
    finally:
        remote.close()
