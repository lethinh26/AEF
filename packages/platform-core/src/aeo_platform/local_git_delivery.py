"""Canonical commit objects and atomic local ref publication in a private bare repo.

No worktree, user repo mutation, hooks, filters, remote URL, credential or network.
This adapter deliberately cannot publish a real GitHub branch.
"""

import asyncio
import hashlib
import os
import re
import stat
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from aeo_contracts.governance import contract_digest, digest_tool_arguments
from aeo_contracts.missions import MissionTarget
from aeo_contracts.pr_delivery import PRDeliveryPins

from aeo_platform.git_workspace import (
    MAX_FILE_BYTES,
    GitSnapshot,
    GitSnapshotLoader,
    changed_paths,
)


class LocalPublishDenied(ValueError):
    """Closed diagnostics; never include paths, source data or Git stderr."""


def _object(kind: str, body: bytes, length: int) -> tuple[str, bytes]:
    raw = kind.encode("ascii") + b" " + str(len(body)).encode("ascii") + b"\0" + body
    if length == 40:
        return hashlib.sha1(raw).hexdigest(), raw
    if length == 64:
        return hashlib.sha256(raw).hexdigest(), raw
    raise LocalPublishDenied("unsupported_object_format")


def _tree(snapshot: GitSnapshot):
    """Build the exact Git tree format; directory ordering follows Git's rule."""
    length = len(snapshot.base_commit)
    directory = {}
    objects = {}
    for path, body in snapshot.as_dict().items():
        oid, raw = _object("blob", body, length)
        objects[oid] = raw
        parts = path.split("/")
        node = directory
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = oid

    def build(node):
        entries = []
        for name, item in node.items():
            encoded = name.encode("ascii")
            if isinstance(item, dict):
                oid = build(item)
                mode = b"40000"
                sort_key = encoded + b"/"
            else:
                oid = item
                mode = b"100644"
                sort_key = encoded
            entries.append((sort_key, mode + b" " + encoded + b"\0" + bytes.fromhex(oid)))
        body = b"".join(entry for _, entry in sorted(entries))
        oid, raw = _object("tree", body, length)
        objects[oid] = raw
        return oid

    return build(directory), objects


@dataclass(frozen=True, slots=True, repr=False)
class CanonicalHead:
    oid: str
    tree: str
    base: str
    artifact_digest: str
    provenance_digest: str
    objects: tuple[tuple[str, bytes], ...] = field(repr=False)


def derive_head(
    baseline: GitSnapshot,
    candidate: GitSnapshot,
    *,
    tenant_id: UUID,
    mission_id: UUID,
    plan_version: int,
    verification_digest: str,
) -> CanonicalHead:
    """Pure deterministic derivation from exact custody bytes, never model SHA.

    The provenance digest binds the original baseline and verifier artifact as
    well as the mission identity. No clock, mutable refs, or ambient Git config.
    """
    if (
        not isinstance(tenant_id, UUID)
        or not isinstance(mission_id, UUID)
        or type(plan_version) is not int
        or plan_version < 1
        or not isinstance(verification_digest, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", verification_digest)
    ):
        raise LocalPublishDenied("invalid_provenance")
    if not changed_paths(baseline, candidate):
        raise LocalPublishDenied("empty_candidate")
    provenance = digest_tool_arguments(
        {
            "kind": "verified_git_head_v1",
            "tenant_id": str(tenant_id),
            "mission_id": str(mission_id),
            "plan_version": plan_version,
            "baseline_digest": baseline.digest,
            "artifact_digest": candidate.digest,
            "verification_digest": verification_digest,
        }
    )
    tree, objects = _tree(candidate)
    identity = "AEO Verified Delivery <delivery@aeo.invalid> 1 +0000"
    body = (
        f"tree {tree}\nparent {baseline.base_commit}\n"
        f"author {identity}\ncommitter {identity}\n\n"
        f"AEO verified candidate\n\nProvenance: {provenance}\n"
    ).encode("ascii")
    oid, raw = _object("commit", body, len(baseline.base_commit))
    objects[oid] = raw
    return CanonicalHead(
        oid,
        tree,
        baseline.base_commit,
        candidate.digest,
        provenance,
        tuple(sorted(objects.items())),
    )


def _safe_env():
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP"}
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        LC_ALL="C",
    )
    return env


@dataclass(slots=True, repr=False)
class DisposableGitRemote:
    """Self-created isolated bare Git repo; its path is never caller-supplied.

    The installed adapter owns the temporary directory. The source object
    loader is read-only. A new instance cannot reopen an arbitrary repository.
    This is a local fixture boundary, not a production remote grant.
    """

    _temporary: tempfile.TemporaryDirectory
    _git_executable: Path
    _identity: tuple[int, int]
    tenant_id: UUID
    mission_id: UUID
    target: MissionTarget
    id: UUID
    _config_digest: bytes | None = field(default=None, repr=False)

    @property
    def path(self) -> Path:
        return Path(self._temporary.name)

    @classmethod
    async def create(
        cls,
        source: GitSnapshotLoader,
        baseline: GitSnapshot,
        *,
        tenant_id: UUID,
        mission_id: UUID,
        target: MissionTarget,
    ):
        target = MissionTarget.model_validate(target.model_dump(mode="python"))
        if (
            target.base_commit != baseline.base_commit
            or target.branch is None
            or not target.branch.startswith("aeo/")
            or target.branch == target.base_branch
        ):
            raise LocalPublishDenied("invalid_remote_target")
        # Re-read the pinned Git object from the trusted loader and require the
        # exact canonical baseline; no mutable worktree or caller SHA accepted.
        if (await source.load(target.base_commit)).artifact != baseline.artifact:
            raise LocalPublishDenied("base_snapshot_mismatch")
        raw_commit = await source._git(
            "cat-file", "commit", target.base_commit, limit=MAX_FILE_BYTES
        )
        tree, objects = _tree(baseline)
        oid, raw = _object("commit", raw_commit, len(target.base_commit))
        if oid != target.base_commit or not raw_commit.startswith(f"tree {tree}\n".encode("ascii")):
            raise LocalPublishDenied("base_tree_not_canonical")
        objects[oid] = raw
        temporary = tempfile.TemporaryDirectory(prefix="aeo-pr-git-")
        root = Path(temporary.name)
        info = root.stat()
        remote = cls(
            temporary,
            source.git_executable,
            (info.st_dev, info.st_ino),
            tenant_id,
            mission_id,
            target,
            uuid4(),
        )
        try:
            await remote._run(
                "init",
                "--bare",
                "--template=",
                "--object-format=" + ("sha1" if len(oid) == 40 else "sha256"),
                initialize=True,
            )
            remote._config_digest = hashlib.sha256((root / "config").read_bytes()).digest()
            remote._write_objects(tuple(objects.items()))
            # Only this pinned commit is imported. If it has parents, declare
            # the synthetic remote shallow rather than fetching unbounded history.
            headers = raw_commit.split(b"\n\n", 1)[0].splitlines()
            if any(header.startswith(b"parent ") for header in headers):
                with (root / "shallow").open("xb") as stream:
                    stream.write(oid.encode("ascii") + b"\n")
            await remote._run(
                "update-ref",
                "--no-deref",
                f"refs/heads/{target.base_branch}",
                oid,
                "0" * len(oid),
            )
            return remote
        except BaseException:
            remote.close()
            raise

    def close(self):
        self._temporary.cleanup()

    def _check_root(self, *, initialize=False):
        root = self.path
        if root.is_symlink() or root.is_junction() or not root.is_dir():
            raise LocalPublishDenied("private_remote_unavailable")
        info = root.stat()
        if (info.st_dev, info.st_ino) != self._identity:
            raise LocalPublishDenied("private_remote_replaced")
        if not initialize:
            # Private repo only, no links, alternates, worktree or external object store.
            for part in ("objects", "refs"):
                path = root / part
                if not path.is_dir() or path.is_symlink() or path.is_junction():
                    raise LocalPublishDenied("private_remote_replaced")
            for part in ("objects/info/alternates", "objects/info/http-alternates"):
                if (root / part).exists():
                    raise LocalPublishDenied("remote_alternates_denied")
            for name in ("config", "HEAD", "packed-refs", "shallow"):
                path = root / name
                if path.is_symlink() or path.is_junction():
                    raise LocalPublishDenied("private_remote_replaced")
            config = root / "config"
            if (
                self._config_digest is None
                or not config.is_file()
                or config.stat().st_size > 8192
                or hashlib.sha256(config.read_bytes()).digest() != self._config_digest
            ):
                raise LocalPublishDenied("private_remote_config_changed")
            for branch in (self.target.base_branch, self.target.branch):
                path = root / "refs"
                for part in ("heads", *branch.split("/")):
                    path = path / part
                    if path.is_symlink() or path.is_junction():
                        raise LocalPublishDenied("private_remote_replaced")

    async def _run(self, *args, data=None, initialize=False, allow_missing=False):
        self._check_root(initialize=initialize)
        prefix = [str(self._git_executable), "--no-pager", "--no-replace-objects"]
        if not initialize:
            prefix.extend(("--git-dir", str(self.path)))
        prefix.extend(
            (
                "-c",
                "protocol.allow=never",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.logAllRefUpdates=false",
            )
        )
        process = await asyncio.create_subprocess_exec(
            *prefix,
            *args,
            cwd=self.path,
            env=_safe_env(),
            stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(5):
                out, _ = await process.communicate(data)
                if len(out) > 256 * 1024:
                    raise LocalPublishDenied("git_output_limit")
                if allow_missing and process.returncode == 1:
                    return None
                if process.returncode != 0:
                    raise LocalPublishDenied("git_operation_unconfirmed")
                return out
        except TimeoutError:
            raise LocalPublishDenied("git_operation_unconfirmed") from None
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()

    def _write_objects(self, objects):
        self._check_root()
        for oid, raw in objects:
            if (
                len(oid) != len(self.target.base_commit)
                or any(char not in "0123456789abcdef" for char in oid)
                or (hashlib.sha1(raw) if len(oid) == 40 else hashlib.sha256(raw)).hexdigest() != oid
            ):
                raise LocalPublishDenied("invalid_object")
            folder = self.path / "objects" / oid[:2]
            folder.mkdir(exist_ok=True)
            if folder.is_symlink() or folder.is_junction():
                raise LocalPublishDenied("private_remote_replaced")
            path = folder / oid[2:]
            try:
                with path.open("xb") as stream:
                    stream.write(zlib.compress(raw))
            except FileExistsError:
                if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
                    raise LocalPublishDenied("private_remote_replaced") from None
                # Bound decompression and compare the actual object bytes.
                with path.open("rb") as stream:
                    compressed = stream.read(len(raw) + 1024)
                decoder = zlib.decompressobj()
                if (
                    decoder.decompress(compressed, len(raw) + 1) != raw
                    or not decoder.eof
                    or decoder.unused_data
                ):
                    raise LocalPublishDenied("remote_object_mismatch") from None

    async def _ref(self, branch):
        ref = f"refs/heads/{branch}"
        # Ref aliases are not valid published branch identity.
        if await self._run("symbolic-ref", "-q", ref, allow_missing=True) is not None:
            raise LocalPublishDenied("symbolic_remote_ref")
        if await self._run("show-ref", "--verify", "--quiet", ref, allow_missing=True) is None:
            return None
        out = await self._run("show-ref", "--verify", "--hash", ref)
        oid = out.strip().decode("ascii")
        if len(oid) != len(self.target.base_commit) or any(
            c not in "0123456789abcdef" for c in oid
        ):
            raise LocalPublishDenied("invalid_remote_ref")
        return oid

    def _matches(self, pins, head):
        if (
            pins.tenant_id != self.tenant_id
            or pins.mission_id != self.mission_id
            or pins.target != self.target
            or pins.head_commit != head.oid
            or pins.artifact_digest != head.artifact_digest
            or head.base != self.target.base_commit
        ):
            raise LocalPublishDenied("publish_binding_mismatch")

    async def absent(self, pins, head):
        self._matches(pins, head)
        return (
            await self._ref(self.target.base_branch) == self.target.base_commit
            and await self._ref(self.target.branch) is None
        )

    async def publish(self, pins: PRDeliveryPins, head: CanonicalHead):
        """CAS both refs using native Git transaction, create-only head.

        Objects installed before ref transaction are unreachable on a failed
        CAS. No ref is rewritten and no blind retry is safe after an unknown
        response. Caller must have a durable intent before invoking this.
        """
        self._matches(pins, head)
        if not await self.absent(pins, head):
            raise LocalPublishDenied("remote_ref_conflict")
        self._write_objects(head.objects)
        await self._run(
            "update-ref",
            "--stdin",
            data=(
                "start\noption no-deref\n"
                f"verify refs/heads/{self.target.base_branch} {head.base}\n"
                "option no-deref\n"
                f"create refs/heads/{self.target.branch} {head.oid}\n"
                "prepare\ncommit\n"
            ).encode("ascii"),
        )

    async def observe(self, pins: PRDeliveryPins, head: CanonicalHead, candidate: GitSnapshot):
        """Read actual Git refs and commit/tree bytes, never trust command exit."""
        self._matches(pins, head)
        if (
            candidate.digest != pins.artifact_digest
            or await self._ref(self.target.base_branch) != head.base
            or await self._ref(self.target.branch) != head.oid
        ):
            return None
        loader = GitSnapshotLoader(self._git_executable, self.path)
        observed = await loader.load(head.oid)
        raw = await loader._git("cat-file", "commit", head.oid, limit=MAX_FILE_BYTES)
        expected_raw = dict(head.objects)[head.oid]
        _, encoded = _object("commit", raw, len(head.oid))
        if (
            expected_raw != encoded
            or GitSnapshot.from_files(head.base, observed.as_dict()).artifact != candidate.artifact
            or await self._ref(self.target.base_branch) != head.base
            or await self._ref(self.target.branch) != head.oid
        ):
            return None
        return digest_tool_arguments(
            {
                "kind": "local_git_ref_observation_v1",
                "remote_id": str(self.id),
                "pins": contract_digest(pins),
                "base": head.base,
                "head": head.oid,
                "tree": head.tree,
                "artifact": candidate.digest,
            }
        )
