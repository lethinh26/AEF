"""Deterministic tests for the real normalized CI discovery projection."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from aeo_contracts.discovery import InvestigationDecision
from aeo_github.normalize import normalize_workflow_run
from aeo_platform.models import Observation
from aeo_worker.ci_discovery import analyze_ci_observations
from aeo_worker.opportunity_analysis import (
    _evidence_id,
    _fingerprint,
    build_ci_failure_clusters,
    ci_failure_score,
    ci_failure_severity,
)
from pydantic import ValidationError

NOW = datetime(2026, 11, 22, 12, tzinfo=UTC)
TENANT = UUID(int=1)


def make_observation(
    asset_id,
    workflow,
    branch,
    index,
    *,
    at=None,
    attempt=1,
    state="failure",
    source="github:fixture/repo",
):
    at = at or NOW - timedelta(hours=index)
    normalized = normalize_workflow_run(
        {
            "id": index,
            "run_attempt": attempt,
            "name": workflow,
            "head_branch": branch,
            "status": "completed" if state in {"success", "failure"} else state,
            "conclusion": state if state in {"success", "failure"} else None,
            "created_at": (at - timedelta(hours=1)).isoformat(),
            "updated_at": at.isoformat(),
        }
    )
    return Observation(
        id=uuid4(),
        tenant_id=TENANT,
        asset_id=asset_id,
        source_key=source,
        source_event_id=normalized.source_event_id,
        event_type=normalized.event_type,
        title=normalized.title,
        summary=normalized.summary,
        occurred_at=normalized.occurred_at,
        observed_at=NOW,
        status="accepted",
        classification=normalized.classification,
    )


def test_ci_failure_clusters_require_repeated_signal_and_keep_branch_evidence():
    asset = uuid4()
    observations = [
        make_observation(asset, "Backend CI", "main", 1),
        make_observation(asset, "Backend CI", "release", 2),
        make_observation(asset, "Backend CI", "main", 3),
        make_observation(asset, "Frontend CI", "main", 4),
        make_observation(asset, "Frontend CI", "main", 5),
    ]
    clusters = build_ci_failure_clusters(observations)
    assert len(clusters) == 1
    assert clusters[0].workflow_name == "Backend CI"
    assert len(clusters[0].observations) == 3
    assert clusters[0].branches == frozenset({"main", "release"})


def test_repeated_workflow_updates_do_not_amplify_severity():
    asset = uuid4()
    repeated = [
        make_observation(asset, "Backend CI", "main", 1, at=NOW - timedelta(minutes=i + 1))
        for i in range(20)
    ]
    analysis = analyze_ci_observations(repeated, minimum_failures=3)
    assert analysis.complete and analysis.clusters == ()
    assert analysis.report.scanned_observations == 20
    assert analysis.report.distinct_runs == analysis.report.current_failed_runs == 1
    assert analysis.report.superseded_or_replayed_observations == 19
    observations = repeated + [
        make_observation(asset, "Backend CI", "main", index) for index in (2, 3)
    ]
    analysis = analyze_ci_observations(observations, minimum_failures=3)
    assert len(analysis.clusters) == 1
    assert len(analysis.clusters[0].observations) == 3
    assert repeated[0] in analysis.clusters[0].observations
    assert analyze_ci_observations(reversed(observations), minimum_failures=3) == analysis


def test_twenty_distinct_failures_form_one_investigation_cluster():
    asset = uuid4()
    observations = [make_observation(asset, "Backend CI", "main", index) for index in range(1, 21)]
    report = analyze_ci_observations(observations, minimum_failures=3)
    assert report.complete and len(report.clusters) == 1
    assert report.report.current_failed_runs == report.report.distinct_runs == 20
    assert report.report.candidate_clusters == 1
    assert len(report.clusters[0].observations) == 20


def test_latest_attempt_and_latest_update_win_before_grouping_by_workflow():
    asset = uuid4()
    failures = [make_observation(asset, "Backend CI", "main", index) for index in (1, 2, 3)]
    # A late old attempt has a later timestamp than the success on attempt 2.
    late = make_observation(asset, "Renamed workflow", "main", 1, at=NOW - timedelta(minutes=1))
    success = make_observation(
        asset, "Backend CI", "main", 1, at=NOW - timedelta(minutes=2), attempt=2, state="success"
    )
    result = analyze_ci_observations([*failures, late, success], minimum_failures=3)
    assert result.complete and result.report.current_failed_runs == 2 and not result.clusters
    new_success = make_observation(
        asset, "Backend CI", "main", 2, at=NOW - timedelta(minutes=1), state="success"
    )
    result = analyze_ci_observations([*failures, late, success, new_success], minimum_failures=2)
    assert result.report.current_failed_runs == 1 and not result.clusters


def test_equal_time_conflicting_heads_and_malformed_projection_fail_closed():
    asset = uuid4()
    observations = [make_observation(asset, "Backend CI", "main", index) for index in (1, 2, 3)]
    conflicting = make_observation(asset, "Backend CI", "main", 1, state="success")
    result = analyze_ci_observations([*observations, conflicting], minimum_failures=2)
    assert not result.complete and result.report.conflicting_runs == 1
    assert build_ci_failure_clusters([*observations, conflicting]) == []
    malformed = make_observation(asset, "Backend CI", "main", 4)
    malformed.summary = "inconsistent projection"
    result = analyze_ci_observations([*observations, malformed], minimum_failures=3)
    assert not result.complete and result.report.invalid_observations == 1
    assert not build_ci_failure_clusters([*observations, malformed])


def test_canonical_title_prevents_failure_marker_in_workflow_name_or_branch_from_becoming_a_signal():
    asset = uuid4()
    observations = [
        make_observation(
            asset, "CI finished with failure on injected", "main", index, state="success"
        )
        for index in range(1, 4)
    ]
    result = analyze_ci_observations(observations, minimum_failures=3)
    assert result.complete and result.report.current_failed_runs == 0
    assert not result.clusters


def test_ci_failure_cluster_requires_three_failures():
    asset = uuid4()
    assert (
        build_ci_failure_clusters(
            [make_observation(asset, "Backend CI", "main", i) for i in (1, 2)]
        )
        == []
    )


def test_rolling_window_and_future_input_fail_closed():
    asset = uuid4()
    observations = [make_observation(asset, "Backend CI", "main", index) for index in (1, 2, 3)]
    old = make_observation(asset, "Backend CI", "main", 4, at=NOW - timedelta(days=8))
    result = analyze_ci_observations(
        [*observations, old],
        minimum_failures=3,
        window_start=NOW - timedelta(days=7),
        window_end=NOW,
    )
    assert result.complete and result.report.scanned_observations == 3
    future = make_observation(asset, "Backend CI", "main", 5, at=NOW + timedelta(minutes=1))
    result = analyze_ci_observations(
        [*observations, future],
        minimum_failures=3,
        window_start=NOW - timedelta(days=7),
        window_end=NOW,
    )
    assert not result.complete and result.report.invalid_observations == 1


def test_severity_does_not_increase_causal_confidence_or_grant_authority():
    assert ci_failure_severity(3) == ci_failure_severity(9) == "medium"
    assert ci_failure_severity(10) == "high"
    assert ci_failure_score(3) == 55.0
    assert ci_failure_score(10) == 90.0
    assert ci_failure_score(20) == 100.0
    decision = InvestigationDecision(signal_severity="high")
    assert decision.confidence_band == "low"
    assert decision.disposition == "INVESTIGATE" and decision.risk_class == "R0"
    assert decision.write_authorized is False
    for overrides in (
        {"write_authorized": True},
        {"selected_action": "PATCH"},
        {"risk_class": "R3"},
    ):
        with pytest.raises(ValidationError):
            InvestigationDecision(signal_severity="high", **overrides)


def test_fingerprint_and_evidence_ids_are_stable():
    asset, opportunity, observation = uuid4(), uuid4(), uuid4()
    assert _fingerprint(asset, "Backend CI") == _fingerprint(asset, "backend ci")
    assert _evidence_id(opportunity, observation) == _evidence_id(opportunity, observation)


def test_ci_failure_clusters_keep_repositories_and_workflows_separate():
    first, second = uuid4(), uuid4()
    observations = [
        *(make_observation(first, "Backend CI", "main", i) for i in (1, 2, 3)),
        *(make_observation(first, "Frontend CI", "main", i) for i in (4, 5, 6)),
        *(make_observation(second, "Backend CI", "main", i) for i in (1, 2, 3)),
    ]
    assert {(c.asset_id, c.workflow_name) for c in build_ci_failure_clusters(observations)} == {
        (first, "Backend CI"),
        (first, "Frontend CI"),
        (second, "Backend CI"),
    }


def test_source_scoped_dedup_and_classification():
    asset = uuid4()
    observations = [
        make_observation(asset, "Backend CI", "main", 1, source=f"github:fixture/repo{i}")
        for i in range(3)
    ]
    result = analyze_ci_observations(observations, minimum_failures=3)
    assert result.complete and result.report.distinct_runs == 3 and not result.clusters
    observations[0].classification = "restricted"
    result = analyze_ci_observations(observations, minimum_failures=3)
    assert not result.complete and result.report.invalid_observations == 1
