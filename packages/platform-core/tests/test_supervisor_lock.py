import os
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aeo_platform.supervisor_lock import supervisor_lock


def test_other_process_must_exit_before_recovery(tmp_path):
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    info = root.stat()
    starter = SimpleNamespace(
        sandbox_journal_root=root, _journal_root_identity=(info.st_dev, info.st_ino)
    )
    lease = uuid4()
    with pytest.raises(FileNotFoundError):
        with supervisor_lock(starter, lease, recover=True):
            pytest.fail("missing marker")
    script = """
import sys, time
from pathlib import Path
from uuid import UUID
from types import SimpleNamespace
from aeo_platform.supervisor_lock import supervisor_lock
root = Path(sys.argv[1])
info = root.stat()
starter = SimpleNamespace(sandbox_journal_root=root, _journal_root_identity=(info.st_dev, info.st_ino))
with supervisor_lock(starter, UUID(sys.argv[2]), recover=False):
    print('ready', flush=True)
    time.sleep(20)
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(root), str(lease)], stdout=subprocess.PIPE
    ) as owner:
        try:
            assert owner.stdout.readline().strip() == b"ready"
            with pytest.raises(OSError):
                with supervisor_lock(starter, lease, recover=True):
                    pytest.fail("second supervisor")
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)
    with supervisor_lock(starter, lease, recover=True):
        assert owner.returncode != 0
    marker = root / f"supervisor-{lease.hex}.lock"
    marker.write_bytes(os.urandom(16))
    with pytest.raises(ValueError, match="invalid_supervisor_lock"):
        with supervisor_lock(starter, lease, recover=True):
            pytest.fail("corrupt marker")
