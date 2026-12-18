"""Bounded Git object snapshot and isolated in-memory branch overlay.

No worktree checkout, archive attributes, filters, mutable Git refs, subprocess
execution of repository content, or writes to a source repository.
"""

import asyncio
import difflib
import io
import os
import re
import tarfile
from dataclasses import dataclass, field
from hashlib import sha1, sha256
from pathlib import Path

from aeo_platform.governance import _protected, _secret_path, _valid_path
from aeo_platform.runtime_protocol import scan_egress, sha256_bytes

MAX_FILES = 256
MAX_FILE_BYTES = 64 * 1024
MAX_TREE_BYTES = 1024 * 1024
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
_PATH = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_SHA = re.compile(r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")


class WorkspaceDenied(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)


def canonical_path(path: str) -> str:
    if (
        not isinstance(path, str)
        or len(path) > 180
        or not _PATH.fullmatch(path)
        or not _valid_path(path)
        or _secret_path(path)
        or len(path.split("/")) > 16
        or any(len(part) > 64 for part in path.split("/"))
        or any(
            part.lower() in {".gitmodules", ".gitattributes", ".ssh", ".aws"}
            for part in path.split("/")
        )
        or any(part.lower().endswith((".pem", ".key", ".p12", ".pfx")) for part in path.split("/"))
        or any(
            part.lower() in {"id_rsa", "id_ed25519", "credentials", "secrets.json"}
            for part in path.split("/")
        )
    ):
        raise WorkspaceDenied("unsafe_path")
    return path


def _text(content: bytes) -> str:
    if type(content) is not bytes or len(content) > MAX_FILE_BYTES:
        raise WorkspaceDenied("file_limit")
    try:
        value = content.decode("utf-8", errors="strict")
        lines = value.splitlines()
        if len(lines) > 4096 or any(len(line) > 8192 for line in lines):
            raise ValueError
        if any(ord(char) < 32 and char not in "\n\r\t" for char in value) or "\x7f" in value:
            raise ValueError
        scan_egress(value)
        return value
    except Exception:
        raise WorkspaceDenied("unsafe_content") from None


@dataclass(frozen=True, slots=True, repr=False)
class SnapshotFile:
    path: str
    content: bytes = field(repr=False)

    def __post_init__(self):
        canonical_path(self.path)
        _text(self.content)

    @property
    def digest(self):
        return sha256_bytes(self.content)


def _archive_entry(archive: tarfile.TarFile, name: str, content: bytes):
    info = tarfile.TarInfo(name)
    info.size = len(content)
    info.mode = 0o444
    info.mtime = info.uid = info.gid = 0
    archive.addfile(info, io.BytesIO(content))


@dataclass(frozen=True, slots=True, repr=False)
class GitSnapshot:
    """Canonical USTAR manifest: base SHA and sorted regular text files only."""

    base_commit: str
    files: tuple[SnapshotFile, ...]

    def __post_init__(self):
        if (
            not isinstance(self.base_commit, str)
            or not _SHA.fullmatch(self.base_commit)
            or type(self.files) is not tuple
            or len(self.files) > MAX_FILES
        ):
            raise WorkspaceDenied("snapshot_limit")
        paths = set()
        directories = {}
        canonical_names = set()
        total = 0
        for item in self.files:
            if not isinstance(item, SnapshotFile):
                raise WorkspaceDenied("invalid_file")
            path = canonical_path(item.path)
            _text(item.content)
            total += len(item.content)
            key = path.casefold()
            if key in paths:
                raise WorkspaceDenied("path_collision")
            paths.add(key)
            canonical_names.add(path)
            parts = path.split("/")
            for index in range(1, len(parts)):
                ancestor = "/".join(parts[:index])
                previous = directories.setdefault(ancestor.casefold(), ancestor)
                if previous != ancestor:
                    raise WorkspaceDenied("path_collision")
        if paths & directories.keys() or total > MAX_TREE_BYTES:
            raise WorkspaceDenied("snapshot_limit")
        if tuple(item.path for item in self.files) != tuple(sorted(canonical_names)):
            raise WorkspaceDenied("noncanonical_snapshot")

    @classmethod
    def from_files(cls, commit: str, files: dict[str, bytes]):
        return cls(commit, tuple(SnapshotFile(path, data) for path, data in sorted(files.items())))

    def as_dict(self) -> dict[str, bytes]:
        return {file.path: file.content for file in self.files}

    @property
    def artifact(self) -> bytes:
        target = io.BytesIO()
        try:
            with tarfile.open(fileobj=target, mode="w", format=tarfile.USTAR_FORMAT) as archive:
                _archive_entry(archive, "base_commit", self.base_commit.encode("ascii"))
                for item in self.files:
                    _archive_entry(archive, "repo/" + item.path, item.content)
        except (ValueError, OSError):
            raise WorkspaceDenied("invalid_archive") from None
        data = target.getvalue()
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise WorkspaceDenied("snapshot_limit")
        return data

    @property
    def digest(self) -> str:
        return sha256_bytes(self.artifact)

    @classmethod
    def parse(cls, artifact: bytes):
        """Never extract supplied archives. Rebuild and compare canonical bytes."""
        if type(artifact) is not bytes or len(artifact) > MAX_SNAPSHOT_BYTES:
            raise WorkspaceDenied("snapshot_limit")
        try:
            with tarfile.open(fileobj=io.BytesIO(artifact), mode="r:") as archive:
                files = {}
                base = None
                for member in archive:
                    if (
                        not member.isfile()
                        or member.type != tarfile.REGTYPE
                        or member.size > MAX_FILE_BYTES
                        or len(files) > MAX_FILES
                    ):
                        raise WorkspaceDenied("invalid_archive")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise WorkspaceDenied("invalid_archive")
                    content = stream.read(MAX_FILE_BYTES + 1)
                    if len(content) != member.size:
                        raise WorkspaceDenied("invalid_archive")
                    if member.name == "base_commit" and base is None:
                        base = content.decode("ascii")
                    elif member.name.startswith("repo/"):
                        path = canonical_path(member.name[5:])
                        if path in files:
                            raise WorkspaceDenied("invalid_archive")
                        files[path] = content
                    else:
                        raise WorkspaceDenied("invalid_archive")
            snapshot = cls.from_files(base, files)
            if snapshot.artifact != artifact:
                raise WorkspaceDenied("noncanonical_snapshot")
            return snapshot
        except WorkspaceDenied:
            raise
        except Exception:
            raise WorkspaceDenied("invalid_archive") from None


@dataclass(frozen=True, slots=True, repr=False)
class GitSnapshotLoader:
    """Operator-pinned, local, dedicated object mirror. No caller path/ref input."""

    git_executable: Path
    object_repository: Path

    def __post_init__(self):
        if (
            not self.git_executable.is_absolute()
            or not self.git_executable.is_file()
            or not self.object_repository.is_absolute()
            or not self.object_repository.is_dir()
            or not (self.object_repository / "objects").is_dir()
            or (self.object_repository / "objects" / "info" / "alternates").exists()
            or (self.object_repository / "objects" / "info" / "http-alternates").exists()
        ):
            raise WorkspaceDenied("repository_not_provisioned")

    async def _git(self, *args: str, limit: int) -> bytes:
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
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_OPTIONAL_LOCKS": "0",
                "LC_ALL": "C",
            }
        )
        process = await asyncio.create_subprocess_exec(
            str(self.git_executable),
            "--no-pager",
            "--no-replace-objects",
            "--git-dir",
            str(self.object_repository),
            "-c",
            "protocol.allow=never",
            "-c",
            "core.fsmonitor=false",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        output = bytearray()
        try:
            async with asyncio.timeout(5):
                while chunk := await process.stdout.read(8192):
                    if len(output) + len(chunk) > limit:
                        raise WorkspaceDenied("git_output_limit")
                    output.extend(chunk)
                if await process.wait() != 0:
                    raise WorkspaceDenied("git_object_unavailable")
            return bytes(output)
        except TimeoutError:
            raise WorkspaceDenied("git_timeout") from None
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()

    async def load(self, commit: str) -> GitSnapshot:
        if not isinstance(commit, str) or not _SHA.fullmatch(commit):
            raise WorkspaceDenied("invalid_commit")
        try:
            async with asyncio.timeout(45):
                if await self._git("cat-file", "-t", commit, limit=32) != b"commit\n":
                    raise WorkspaceDenied("invalid_commit")
                raw_commit = await self._git("cat-file", "commit", commit, limit=MAX_FILE_BYTES)
                algorithm = sha1 if len(commit) == 40 else sha256
                if (
                    algorithm(
                        f"commit {len(raw_commit)}\0".encode("ascii") + raw_commit
                    ).hexdigest()
                    != commit
                ):
                    raise WorkspaceDenied("git_object_mismatch")
                root_line = raw_commit.split(b"\n", 1)[0]
                if not root_line.startswith(b"tree "):
                    raise WorkspaceDenied("git_object_mismatch")
                root_oid = root_line[5:].decode("ascii")
                if not _SHA.fullmatch(root_oid) or len(root_oid) != len(commit):
                    raise WorkspaceDenied("git_object_mismatch")
                tree = await self._git("ls-tree", "-r", "-t", "-l", "-z", commit, limit=128 * 1024)
                rows = []
                tree_ids = {root_oid}
                total = 0
                names = set()
                for line in tree.split(b"\x00"):
                    if not line:
                        continue
                    header, raw_path = line.split(b"\t", 1)
                    mode, object_type, oid, size = header.decode("ascii").split()
                    path = canonical_path(raw_path.decode("ascii"))
                    if (
                        not _SHA.fullmatch(oid)
                        or len(oid) != len(commit)
                        or path.casefold() in names
                    ):
                        raise WorkspaceDenied("unsupported_git_entry")
                    names.add(path.casefold())
                    if len(names) > MAX_FILES * 2:
                        raise WorkspaceDenied("snapshot_limit")
                    if mode == "040000" and object_type == "tree" and size == "-":
                        tree_ids.add(oid)
                        continue
                    # Reject symlinks, submodules, nonregular and executable files.
                    # Executable bits are not modeled by this text-only slice.
                    if mode != "100644" or object_type != "blob":
                        raise WorkspaceDenied("unsupported_git_entry")
                    count = int(size)
                    total += count
                    if count < 0 or count > MAX_FILE_BYTES or total > MAX_TREE_BYTES:
                        raise WorkspaceDenied("snapshot_limit")
                    rows.append((path, oid, count))
                    if len(rows) > MAX_FILES:
                        raise WorkspaceDenied("snapshot_limit")
                # Check case-insensitive directory aliases and file/directory
                # collisions before reading any file content.
                GitSnapshot.from_files(commit, {path: b"" for path, _, _ in rows})
                for oid in sorted(tree_ids):
                    raw_tree = await self._git("cat-file", "tree", oid, limit=128 * 1024)
                    if (
                        algorithm(f"tree {len(raw_tree)}\0".encode("ascii") + raw_tree).hexdigest()
                        != oid
                    ):
                        raise WorkspaceDenied("git_object_mismatch")
                files = {}
                for path, oid, count in rows:
                    content = await self._git("cat-file", "blob", oid, limit=count)
                    algorithm = sha1 if len(oid) == 40 else sha256
                    if (
                        len(content) != count
                        or algorithm(f"blob {count}\0".encode("ascii") + content).hexdigest() != oid
                    ):
                        raise WorkspaceDenied("git_object_mismatch")
                    files[path] = content
                return GitSnapshot.from_files(commit, files)
        except (UnicodeError, ValueError, TimeoutError) as error:
            if isinstance(error, WorkspaceDenied):
                raise
            raise WorkspaceDenied("snapshot_unavailable") from None


def changed_paths(baseline: GitSnapshot, candidate: GitSnapshot) -> tuple[str, ...]:
    if baseline.base_commit != candidate.base_commit:
        raise WorkspaceDenied("base_mismatch")
    old, new = baseline.as_dict(), candidate.as_dict()
    return tuple(sorted(path for path in old.keys() | new.keys() if old.get(path) != new.get(path)))


def validate_changes(
    baseline: GitSnapshot, candidate: GitSnapshot, protected: tuple[str, ...], maximum: int
):
    paths = changed_paths(baseline, candidate)
    if len(paths) > maximum or any(_protected(path, protected) for path in paths):
        raise WorkspaceDenied("protected_or_excess_changes")
    return paths


def make_diff(baseline: GitSnapshot, candidate: GitSnapshot) -> str:
    old, new = baseline.as_dict(), candidate.as_dict()
    result = []
    length = 0
    for path in changed_paths(baseline, candidate):
        header = f"diff --git a/{path} b/{path}\n"
        if path not in old:
            header += "new file mode 100644\n"
        elif path not in new:
            header += "deleted file mode 100644\n"
        length += len(header.encode("ascii"))
        if length > 12000:
            raise WorkspaceDenied("diff_output_limit")
        result.append(header)
        for line in difflib.unified_diff(
            _text(old.get(path, b"")).splitlines(keepends=True),
            _text(new.get(path, b"")).splitlines(keepends=True),
            fromfile="a/" + path if path in old else "/dev/null",
            tofile="b/" + path if path in new else "/dev/null",
            lineterm="\n",
        ):
            if not line.endswith("\n"):
                line += "\n\\ No newline at end of file\n"
            length += len(line.encode("utf-8"))
            if length > 12000:
                raise WorkspaceDenied("diff_output_limit")
            result.append(line)
    return "".join(result)
