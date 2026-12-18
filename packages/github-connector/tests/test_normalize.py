import pytest
from aeo_contracts.redaction import Redactor
from aeo_github.normalize import (
    normalize_issue,
    normalize_repository,
    normalize_workflow_run,
    redact_observation,
    sanitize_text,
)


def test_issue_normalization_redacts_secrets_and_personal_email() -> None:
    item = {
        "number": 17,
        "title": "Checkout retries fail",
        "body": "Please use api_key=super-secret-value and contact dev@example.com",
        "state": "open",
        "created_at": "2026-11-20T10:00:00Z",
        "updated_at": "2026-11-21T10:00:00Z",
        "html_url": "https://github.com/example/project/issues/17",
        "user": {"login": "contributor"},
        "labels": [{"name": "bug"}],
    }

    observation = normalize_issue(item)

    assert observation.source_event_id == "issue:17:2026-11-21T10:00:00Z"
    assert observation.event_type == "github.issue.observed"
    assert "super-secret-value" not in observation.payload["body"]
    assert "dev@example.com" not in observation.payload["body"]
    assert observation.payload["labels"] == ["bug"]


def test_workflow_run_normalization_preserves_ci_outcome() -> None:
    observation = normalize_workflow_run(
        {
            "id": 123,
            "run_number": 8,
            "run_attempt": 2,
            "name": "Backend CI",
            "status": "completed",
            "conclusion": "failure",
            "head_branch": "main",
            "head_sha": "abc123",
            "created_at": "2026-11-20T10:00:00Z",
            "updated_at": "2026-11-20T10:05:00Z",
            "html_url": "https://github.com/example/project/actions/runs/123",
        }
    )

    assert observation.payload["conclusion"] == "failure"
    assert observation.payload["run_attempt"] == 2
    assert observation.source_event_id == "workflow_run:123:2:2026-11-20T10:05:00Z"


def test_workflow_run_updates_create_new_observations_for_the_same_attempt() -> None:
    base = {
        "id": 123,
        "run_number": 8,
        "run_attempt": 1,
        "name": "Backend CI",
        "head_branch": "main",
        "head_sha": "abc123",
        "created_at": "2026-11-20T10:00:00Z",
        "html_url": "https://github.com/example/project/actions/runs/123",
    }
    in_progress = normalize_workflow_run(
        {**base, "status": "in_progress", "conclusion": None, "updated_at": "2026-11-20T10:02:00Z"}
    )
    failed = normalize_workflow_run(
        {**base, "status": "completed", "conclusion": "failure", "updated_at": "2026-11-20T10:05:00Z"}
    )

    assert in_progress.source_event_id != failed.source_event_id
    assert in_progress.payload["status"] == "in_progress"
    assert failed.payload["conclusion"] == "failure"


def test_text_redactor_handles_github_tokens_and_bearer_values() -> None:
    value = (
        "ghp_123456789012345678901234567890123456 and "
        "Bearer abcdefghijklmnopqrstuvwxyz and sk-123456789012345678901234"
    )
    redacted = sanitize_text(value)
    assert "ghp_" not in redacted
    assert "abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "sk-123456789012345678901234" not in redacted


def test_central_ingress_redacts_metadata_and_drops_url_queries():
    record = normalize_repository({
        "id": 123,
        "full_name": "owner/repo",
        "default_branch": "fixture-opaque",
        "language": "Python",
        "html_url": "https://github.com/owner/repo?token=fixture-query#fixture-fragment",
    })
    clean = redact_observation(record, Redactor(("fixture-opaque",)))
    assert clean.payload["default_branch"] == "[REDACTED]"
    assert "fixture-opaque" not in clean.summary
    assert clean.external_url == "https://github.com/owner/repo"
    assert clean.payload["html_url"] == clean.external_url


def test_central_ingress_rejects_secret_in_event_identity():
    record = normalize_repository({"id": "fixture-opaque"})
    with pytest.raises(ValueError, match="Sensitive source event identity"):
        redact_observation(record, Redactor(("fixture-opaque",)))


@pytest.mark.parametrize("url", [
    "https://user:fixture-password@github.com/owner/repo",
    "https://github.com:8443/owner/repo",
    "https://github.com/owner/fixture%2Dopaque",
])
def test_central_ingress_rejects_unsafe_url(url):
    record = normalize_repository({"id": 123, "html_url": url})
    assert redact_observation(record, Redactor(("fixture-opaque",))).external_url is None
