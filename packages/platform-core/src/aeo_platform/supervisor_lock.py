"""Same-installation supervisor ownership, released by the OS on process exit."""

import os
import stat
import time
from contextlib import contextmanager

from aeo_platform.sandbox_custody import _linked, validate_journal_root


@contextmanager
def supervisor_lock(starter, lease_id, *, recover):
    root = validate_journal_root(starter.sandbox_journal_root)
    info = root.stat()
    if starter._journal_root_identity != (info.st_dev, info.st_ino):
        raise ValueError("journal_root_replaced")
    path = root / f"supervisor-{lease_id.hex}.lock"
    if path.exists() and _linked(path):
        raise ValueError("invalid_supervisor_lock")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if not recover:
        flags |= os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(path, flags, 0o600), "r+b", buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid_supervisor_lock")
        if os.name == "nt":
            import msvcrt

            # Windows can defer byte-range unlock briefly after TerminateProcess.
            for attempt in range(6):
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    if not recover or attempt == 5:
                        raise
                    time.sleep(0.01)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if recover:
            if stream.read(17) != lease_id.bytes:
                raise ValueError("invalid_supervisor_lock")
        else:
            stream.write(lease_id.bytes)
            os.fsync(stream.fileno())
        yield
