"""Real local Git object fixtures and typed-tool gateway, without provider I/O."""

import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from aeo_contracts.runtime import RuntimeReason
from aeo_platform.git_workspace import (
    GitSnapshot,
    GitSnapshotLoader,
    WorkspaceDenied,
    canonical_path,
    changed_paths,
    make_diff,
)
from aeo_platform.runtime_authority import RuntimeDenied
from aeo_platform.runtime_protocol import NativeCall, sha256_bytes
from aeo_platform.runtime_tools import RuntimeToolRegistry
from aeo_platform.workspace_tools import MissionWorkspace, workspace_tools
from runtime_test_fixtures import configuration, harness, live_fixture_mission

BASE_SCRIPT = b'IFS= read -r number\nprintf "%s\\n" "$((number + 0))"\n'
FIXED_SCRIPT = b'IFS= read -r number\nprintf "%s\\n" "$((number + 1))"\n'
TEST_FILE = b"Owner-visible test example\n"


@pytest.fixture
def local_repository(tmp_path):
    executable = shutil.which("git")
    if executable is None:
        pytest.skip("Local Git executable required")
    root = tmp_path / "fixture"
    root.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
        }
    }
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
    )

    def git(*args, data=None):
        return subprocess.run(
            [
                executable,
                "-c",
                "core.autocrlf=false",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=" + os.devnull,
                *args,
            ],
            cwd=root,
            env=env,
            input=data,
            capture_output=True,
            check=True,
            timeout=15,
        ).stdout

    git("init", "--template=", "--object-format=sha1", "-b", "main")
    (root / "main.sh").write_bytes(BASE_SCRIPT)
    (root / "tests").mkdir()
    (root / "tests" / "visible.txt").write_bytes(TEST_FILE)
    (root / "infra" / "production").mkdir(parents=True)
    (root / "infra" / "production" / "config.txt").write_bytes(b"Protected config\n")
    git("add", "--", "main.sh", "tests", "infra")
    git("commit", "-m", "Synthetic fixture")
    commit = git("rev-parse", "HEAD").strip().decode("ascii")
    return root, git, commit, GitSnapshotLoader(Path(executable).resolve(), root / ".git")


@pytest.mark.asyncio
async def test_real_git_snapshot_ignores_mutable_worktree_and_untracked_files(local_repository):
    root, git, commit, loader = local_repository
    snapshot = await loader.load(commit)
    assert snapshot.base_commit == commit
    assert snapshot.as_dict()["main.sh"] == BASE_SCRIPT
    before = snapshot.digest
    (root / "main.sh").write_bytes(b"Changed working tree\n")
    (root / "untracked.txt").write_bytes(b"Untracked content\n")
    assert (await loader.load(commit)).digest == before
    git("add", "main.sh")
    git("commit", "-m", "Second synthetic fixture commit")
    assert (await loader.load(commit)).digest == before
    assert GitSnapshot.parse(snapshot.artifact).digest == before
    with pytest.raises(WorkspaceDenied):
        await loader.load("HEAD")
    with pytest.raises(WorkspaceDenied):
        GitSnapshot.parse(snapshot.artifact + b"extra")


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", ["symlink", "gitlink", "environment", "executable"])
async def test_snapshot_rejects_unsafe_git_entry_modes_and_paths(local_repository, unsafe):
    root, git, commit, loader = local_repository
    if unsafe == "symlink":
        oid = git("hash-object", "-w", "--stdin", data=b"../outside").strip().decode("ascii")
        git("update-index", "--add", "--cacheinfo", f"120000,{oid},link")
    elif unsafe == "gitlink":
        git("update-index", "--add", "--cacheinfo", f"160000,{commit},submodule")
    elif unsafe == "environment":
        (root / ".env.fixture").write_bytes(b"Synthetic fixture only\n")
        git("add", ".env.fixture")
    else:
        git("update-index", "--chmod=+x", "main.sh")
    git("commit", "-m", "Unsafe synthetic entry")
    new_commit = git("rev-parse", "HEAD").strip().decode("ascii")
    with pytest.raises(WorkspaceDenied):
        await loader.load(new_commit)


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "a/../../outside",
        "/root",
        "C:/file",
        "a\\b",
        "a//b",
        ".git/config",
        "src/.Git/config",
        ".env.fixture",
        "a/.env",
        "NUL.txt",
        "a/..",
        "a/.",
        "a.",
        "a:b",
        "a~1",
        "a/.ssh/config",
        "private.pem",
    ],
)
def test_canonical_path_fails_closed(path):
    with pytest.raises(WorkspaceDenied):
        canonical_path(path)


@pytest.mark.parametrize(
    "files",
    [
        {"A/file": b"1", "a/other": b"2"},
        {"A": b"1", "a": b"2"},
        {"dir": b"1", "dir/file": b"2"},
        {"a": b"\x00"},
        {"a": b"\xff"},
        {"a": b"Authorization: Bearer synthetic-private"},
    ],
)
def test_snapshot_rejects_aliases_binary_and_sensitive_content(files):
    with pytest.raises(WorkspaceDenied):
        GitSnapshot.from_files("a" * 40, files)


def mission_for_snapshot(snapshot, *, max_changed_files=10):
    mission = live_fixture_mission()
    spec = mission.spec.model_copy(
        update={
            "target": mission.spec.target.model_copy(update={"base_commit": snapshot.base_commit}),
            "constraints": mission.spec.constraints.model_copy(
                update={"max_changed_files": max_changed_files}
            ),
        }
    )
    return mission.model_copy(
        update={
            "spec": spec,
            "warrant": mission.warrant.model_copy(update={"base_commit": snapshot.base_commit}),
            "checkpoint": None,
        }
    )


async def tool_harness(snapshot, *, max_changed_files=10):
    binding, provider, mission = configuration(
        mission_for_snapshot(snapshot, max_changed_files=max_changed_files)
    )
    h = harness([], binding=binding, provider=provider, mission=mission)
    access = await h.authority.check(binding)
    workspace = MissionWorkspace.open(binding, access, snapshot)
    gateway = replace(h.runtime.tools, registry=RuntimeToolRegistry(workspace_tools(workspace)))
    return workspace, h, gateway


def call(workspace, name, *, call_id=None, **args):
    return NativeCall(
        call_id or name,
        name,
        {
            "base_commit": workspace.baseline.base_commit,
            "workspace_digest": workspace.digest,
            **args,
        },
    )


async def invoke(h, gateway, native_call):
    access = await h.authority.check(h.binding)
    result = await gateway.execute(h.binding, access, native_call)
    return json.loads(result.content)


@pytest.mark.asyncio
async def test_actual_read_search_patch_diff_via_runtime_gateway(local_repository):
    root, git, commit, loader = local_repository
    snapshot = await loader.load(commit)
    workspace, h, gateway = await tool_harness(snapshot)
    listing = await invoke(h, gateway, call(workspace, "list_files"))
    assert len(listing["files"]) == 3
    assert listing["workspace_digest"] == snapshot.digest
    read = await invoke(h, gateway, call(workspace, "read_file", path="main.sh"))
    assert read["content"].encode() == BASE_SCRIPT and read["digest"] == sha256_bytes(BASE_SCRIPT)
    search = await invoke(
        h, gateway, call(workspace, "search_code", query="printf", prefix="main.sh")
    )
    assert search["matches"][0]["path"] == "main.sh"
    replacement = call(
        workspace,
        "apply_patch",
        path="main.sh",
        preimage_digest=read["digest"],
        replacement=FIXED_SCRIPT.decode(),
    )
    changed = await invoke(h, gateway, replacement)
    assert changed["changed_files"] == 1 and changed["workspace_digest"] == workspace.digest
    diff = await invoke(h, gateway, call(workspace, "git_diff"))
    assert "-printf" in diff["diff"] and "+printf" in diff["diff"]
    original, artifact = workspace.freeze()
    assert (
        original == snapshot.artifact
        and GitSnapshot.parse(artifact).as_dict()["main.sh"] == FIXED_SCRIPT
    )
    assert changed_paths(snapshot, GitSnapshot.parse(artifact)) == ("main.sh",)
    assert (root / "main.sh").read_bytes() == BASE_SCRIPT
    assert git("status", "--porcelain") == b""
    assert len(h.store.claims) == 5
    assert h.store.commits[-1][0].target.artifact_digest == workspace.digest
    assert all(trace[0] == "tool" for trace in h.ledger.events)
    assert FIXED_SCRIPT.decode() not in repr(h.ledger.events)
    with pytest.raises(RuntimeDenied):
        await invoke(h, gateway, replace(replacement, call_id="replay"))
    assert workspace.digest == changed["workspace_digest"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        ".git/config",
        ".env.new",
        "infra/production/config.txt",
        "INFRA/PRODUCTION/new.txt",
        "tests/visible.txt/child",
    ],
)
async def test_unsafe_or_protected_patch_is_denied_before_claim(local_repository, path):
    _, _, commit, loader = local_repository
    snapshot = await loader.load(commit)
    workspace, h, gateway = await tool_harness(snapshot)
    previous = snapshot.as_dict().get(path)
    with pytest.raises(RuntimeDenied) as error:
        await invoke(
            h,
            gateway,
            call(
                workspace,
                "apply_patch",
                path=path,
                preimage_digest=sha256_bytes(previous) if previous is not None else None,
                replacement="Synthetic change",
            ),
        )
    assert error.value.reason == RuntimeReason.TOOL_DENIED
    assert workspace.digest == snapshot.digest and not h.store.claims
    assert h.ledger.events[-1][1]["phase"] == "denied"


@pytest.mark.asyncio
async def test_scope_preimage_max_changes_and_revoked_claim_fail_closed(local_repository):
    _, _, commit, loader = local_repository
    snapshot = await loader.load(commit)
    workspace, h, gateway = await tool_harness(snapshot, max_changed_files=1)
    with pytest.raises(RuntimeDenied):
        await invoke(
            h,
            gateway,
            call(workspace, "apply_patch", path="main.sh", preimage_digest=None, replacement="bad"),
        )
    h.store.revoke_claim = True
    with pytest.raises(RuntimeDenied):
        await invoke(
            h,
            gateway,
            call(
                workspace,
                "apply_patch",
                call_id="revoked",
                path="main.sh",
                preimage_digest=sha256_bytes(BASE_SCRIPT),
                replacement=FIXED_SCRIPT.decode(),
            ),
        )
    assert workspace.digest == snapshot.digest
    h.store.revoke_claim = False
    await invoke(
        h,
        gateway,
        call(
            workspace,
            "apply_patch",
            call_id="ok",
            path="main.sh",
            preimage_digest=sha256_bytes(BASE_SCRIPT),
            replacement=FIXED_SCRIPT.decode(),
        ),
    )
    digest = workspace.digest
    with pytest.raises(RuntimeDenied):
        await invoke(
            h,
            gateway,
            call(
                workspace,
                "apply_patch",
                call_id="excess",
                path="new.txt",
                preimage_digest=None,
                replacement="new",
            ),
        )
    assert workspace.digest == digest
    other, other_h, _ = await tool_harness(snapshot)
    with pytest.raises(RuntimeDenied):
        await invoke(other_h, gateway, call(other, "read_file", path="main.sh"))
    workspace.close()
    with pytest.raises(WorkspaceDenied):
        workspace.freeze()


def test_diff_includes_empty_file_creation():
    a = GitSnapshot.from_files("a" * 40, {"main.sh": BASE_SCRIPT})
    b = GitSnapshot.from_files("a" * 40, {"main.sh": BASE_SCRIPT, "empty.txt": b""})
    assert "empty.txt" in make_diff(a, b)
