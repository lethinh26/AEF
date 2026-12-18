"""Exact bounded review presentation; no external provider or secrets."""

import pytest
from aeo_contracts.redaction import Redactor
from aeo_platform import approval_review
from aeo_platform.authority import AuthorityError
from aeo_platform.git_workspace import GitSnapshot, WorkspaceDenied


def _snapshot(content: bytes) -> GitSnapshot:
    return GitSnapshot.from_files("a" * 40, {"main.py": content})


def test_review_diff_retains_exact_visible_change(monkeypatch):
    monkeypatch.setattr(approval_review, "runtime_redactor", lambda: Redactor(()))
    diff = approval_review._safe_diff(_snapshot(b"x = 1\n"), _snapshot(b"x = 2\n"))
    assert "-x = 1\n+x = 2\n" in diff


@pytest.mark.parametrize(
    "content",
    [
        b"x = 2\r\n",
        "x = 2 # \u202ehidden\n".encode(),
        "x = 2 # \u200bhidden\n".encode(),
        "x = 2 # \u2028hidden\n".encode(),
        b"x = 'synthetic-known-marker'\n",
    ],
)
def test_review_denies_hidden_or_redacted_bytes(monkeypatch, content):
    monkeypatch.setattr(
        approval_review, "runtime_redactor", lambda: Redactor(("synthetic-known-marker",))
    )
    with pytest.raises((AuthorityError, WorkspaceDenied)):
        approval_review._safe_diff(_snapshot(b"x = 1\n"), _snapshot(content))


def test_review_denies_oversized_diff_without_truncation(monkeypatch):
    monkeypatch.setattr(approval_review, "runtime_redactor", lambda: Redactor(()))
    before = _snapshot(b"# old\n" * 1000)
    after = _snapshot(b"# new\n" * 1000)
    with pytest.raises(WorkspaceDenied, match="diff_output_limit"):
        approval_review._safe_diff(before, after)
