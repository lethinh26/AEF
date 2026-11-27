from datetime import UTC, datetime
from uuid import uuid4

from aeo_worker.world_model import build_repository_claims


def test_repository_claims_are_deterministic_and_preserve_source_values() -> None:
    tenant_id = uuid4()
    observed_at = datetime(2026, 11, 22, tzinfo=UTC)
    payload = {
        "kind": "repository",
        "full_name": "example/project",
        "default_branch": "main",
        "language": None,
        "private": True,
        "archived": False,
        "fork": False,
    }

    first = build_repository_claims(
        tenant_id, "https://github.com/example/project", payload, observed_at
    )
    second = build_repository_claims(
        tenant_id, "https://github.com/example/project", payload, observed_at
    )

    assert [claim["id"] for claim in first] == [claim["id"] for claim in second]
    assert {claim["predicate"] for claim in first} == {
        "repository.default_branch",
        "repository.language",
        "repository.private",
        "repository.archived",
        "repository.fork",
    }
    language_claim = next(claim for claim in first if claim["predicate"] == "repository.language")
    assert language_claim["object_value"] is None
    assert all(claim["confidence"] == 1.0 for claim in first)


def test_repository_claim_id_changes_when_observed_value_changes() -> None:
    tenant_id = uuid4()
    observed_at = datetime(2026, 11, 22, tzinfo=UTC)
    subject_ref = "https://github.com/example/project"
    before = build_repository_claims(
        tenant_id,
        subject_ref,
        {"kind": "repository", "default_branch": "main"},
        observed_at,
    )
    after = build_repository_claims(
        tenant_id,
        subject_ref,
        {"kind": "repository", "default_branch": "develop"},
        observed_at,
    )

    assert before[0]["id"] != after[0]["id"]


def test_non_repository_observation_does_not_create_inventory_claims() -> None:
    assert build_repository_claims(
        uuid4(),
        "https://github.com/example/project",
        {"kind": "commit", "sha": "abc123"},
        datetime.now(UTC),
    ) == []
