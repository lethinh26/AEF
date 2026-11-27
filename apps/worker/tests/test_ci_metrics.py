import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_github.normalize import normalize_workflow_run
from aeo_platform.ci_metrics import build_ci_snapshot

NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)


def row(
    run,
    attempt=1,
    *,
    created_days=2,
    updated_hours=1,
    status="completed",
    conclusion="success",
    changes=None,
):
    item = {
        "id": run,
        "run_attempt": attempt,
        "name": "CI",
        "head_branch": "main",
        "created_at": (NOW - timedelta(days=created_days)).isoformat(),
        "updated_at": (NOW - timedelta(hours=updated_hours)).isoformat(),
        "status": status,
        "conclusion": conclusion,
        **(changes or {}),
    }
    record = normalize_workflow_run(item)
    body = json.dumps(
        record.payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    observation = {
        "id": uuid4(),
        "source_event_id": record.source_event_id,
        "event_type": record.event_type,
        "classification": record.classification,
        "payload_digest": "sha256:" + hashlib.sha256(body).hexdigest(),
    }
    return {}, observation, "fixture", body


def test_latest_attempt_population_has_exact_denominator_and_evidence():
    latest = row(1, 2, conclusion="failure")
    success = row(2, created_days=3)
    rows = [
        row(1, updated_hours=3),
        latest,
        success,
        row(3, created_days=8),
        row(4, status="in_progress", conclusion=None),
    ]
    snapshot = build_ci_snapshot(rows, collected_at=NOW, workflow_since=None)
    seven = next(p for p in snapshot.populations if p.window == "7d")
    assert seven.successful == 1
    assert {r.observation_id for r in seven.evidence} == {latest[1]["id"], success[1]["id"]}
    assert not next(p for p in snapshot.populations if p.window == "1d").evidence
    assert len(next(p for p in snapshot.populations if p.window == "30d").evidence) == 3
    assert snapshot == build_ci_snapshot(
        list(reversed(rows)), collected_at=NOW, workflow_since=None
    )


def test_uncovered_windows_are_not_reported():
    snapshot = build_ci_snapshot([row(1)], collected_at=NOW, workflow_since=NOW - timedelta(days=3))
    assert [p.window for p in snapshot.populations] == ["1d"]


@pytest.mark.parametrize(
    "changes",
    [
        {"id": None},
        {"run_attempt": 0},
        {"created_at": None},
        {"updated_at": "2028-01-01T00:00:00Z"},
        {"status": "completed", "conclusion": "unknown"},
        {"status": "mystery"},
    ],
)
def test_schema_drift_cannot_be_a_healthy_empty_population(changes):
    assert (
        build_ci_snapshot([row(1, changes=changes)], collected_at=NOW, workflow_since=None) is None
    )


def test_contradictory_run_identity_and_digest_are_rejected():
    assert (
        build_ci_snapshot(
            [row(1), row(1, conclusion="failure")],
            collected_at=NOW,
            workflow_since=None,
        )
        is None
    )
    invalid = row(1)
    invalid[1]["payload_digest"] = "sha256:" + "0" * 64
    assert build_ci_snapshot([invalid], collected_at=NOW, workflow_since=None) is None
