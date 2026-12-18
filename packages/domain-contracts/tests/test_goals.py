from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_contracts.goals import (
    GoalLifecycle,
    GoalMetadata,
    GoalSpec,
    MeasurementSample,
    evaluate_goal_health,
    next_lifecycle,
)
from pydantic import ValidationError

NOW = datetime(2026, 11, 21, tzinfo=UTC)


def test_goal_metadata_requires_a_real_owner_id():
    with pytest.raises(ValidationError):
        GoalMetadata.model_validate({"id": uuid4(), "tenant_id": uuid4(), "version": 1})


def spec_data():
    return {
        "objective": "Reduce checkout errors",
        "asset_scope": [str(uuid4())],
        "horizon": "2027-03-31",
        "measures": [
            {
                "id": "availability",
                "sli": "successful / eligible",
                "target": 0.999,
                "window": "30d",
                "source": "otel://checkout/availability",
                "minimum_samples": 100,
            }
        ],
        "guardrails": [
            {
                "kind": "metric_threshold",
                "id": "availability_floor",
                "metric_id": "availability",
                "comparison": "gte",
                "threshold": 0.995,
            }
        ],
        "autonomy_profile": "branch_only",
        "spending": {"budget_usd_per_month": 100, "per_mission_usd": 10},
        "stop_conditions": ["owner_revoked", "source_stale"],
    }


def sample(**changes):
    return MeasurementSample(
        **{
            "metric_id": "availability",
            "goal_version": 1,
            "measured_at": NOW - timedelta(hours=1),
            "source": "otel://checkout/availability",
            "window": "30d",
            "value": 0.998,
            "sample_count": 100,
            **changes,
        }
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"asset_scope": []},
        {"measures": []},
        {"autonomy_profile": "production_admin"},
        {"spending": {"usd_per_month": 10, "usd_per_mission": 11}},
        {"spending": {"usd_per_month": 0, "usd_per_mission": 0}},
        {"objective": "   "},
        {"guardrails": []},
        {"stop_conditions": []},
    ],
)
def test_spec_rejects_incomplete_or_unbounded_charter(changes):
    with pytest.raises(ValidationError):
        GoalSpec.model_validate({**spec_data(), **changes})


def test_aliases_canonicalize_and_duplicates_are_rejected():
    spec = GoalSpec.model_validate(spec_data())
    assert spec.spending.usd_per_month == 100
    assert spec.measures[0].min_sample_size == 100
    data = spec_data()
    data["measures"] *= 2
    with pytest.raises(ValidationError):
        GoalSpec.model_validate(data)


def test_lifecycle_requires_validation_and_fresh_measurement():
    assert next_lifecycle(GoalLifecycle.DRAFT, "validate") is GoalLifecycle.VALIDATING
    with pytest.raises(ValueError):
        next_lifecycle(GoalLifecycle.DRAFT, "activate", healthy=True)
    with pytest.raises(ValueError):
        next_lifecycle(GoalLifecycle.VALIDATING, "activate")
    assert (
        next_lifecycle(GoalLifecycle.VALIDATING, "activate", healthy=True) is GoalLifecycle.ACTIVE
    )
    assert next_lifecycle(GoalLifecycle.ACTIVE, "degrade") is GoalLifecycle.DEGRADED
    assert next_lifecycle(GoalLifecycle.DEGRADED, "suspend") is GoalLifecycle.SUSPENDED
    with pytest.raises(ValueError):
        next_lifecycle(GoalLifecycle.CLOSED, "activate", healthy=True)
    assert next_lifecycle(GoalLifecycle.CLOSED, "reopen") is GoalLifecycle.DRAFT


@pytest.mark.parametrize(
    "samples,reason",
    [
        ([], "missing"),
        ([sample(goal_version=2)], "missing"),
        ([sample(measured_at=NOW - timedelta(hours=25))], "stale"),
        ([sample(sample_count=99)], "insufficient_samples"),
        ([sample(source="otel://untrusted")], "source_mismatch"),
        ([sample(window="1d")], "window_mismatch"),
        ([sample(measured_at=NOW + timedelta(seconds=1))], "future_timestamp"),
        ([sample(), sample(sample_count=0, measured_at=NOW)], "insufficient_samples"),
    ],
)
def test_unusable_measurements_do_not_authorize_writes(samples, reason):
    result = evaluate_goal_health(
        GoalSpec.model_validate(spec_data()),
        samples,
        goal_version=1,
        lifecycle=GoalLifecycle.ACTIVE,
        last_reviewed_at=NOW,
        now=NOW,
    )
    assert not result.healthy
    assert not result.write_eligible
    assert result.measurements[0].reason == reason
    assert result.measurements[0].value is None
    assert result.guardrails[0].status == "unavailable"
    assert result.guardrails[0].value is None


def test_fresh_measurement_below_target_is_evidence_not_automatic_success():
    result = evaluate_goal_health(
        GoalSpec.model_validate(spec_data()),
        [sample()],
        goal_version=1,
        lifecycle=GoalLifecycle.ACTIVE,
        last_reviewed_at=NOW,
        now=NOW,
    )
    assert result.healthy and result.write_eligible
    assert result.measurements[0].value == 0.998
    assert result.measurements[0].target == 0.999
    assert result.guardrails[0].status == "pass"


@pytest.mark.parametrize(
    "comparison,threshold,value,expected",
    [
        ("gte", 0.995, 0.995, "pass"),
        ("gte", 0.995, 0.99, "breached"),
        ("lte", 0.01, 0.01, "pass"),
        ("lte", 0.01, 0.02, "breached"),
        ("eq", 0.0, 0.0, "pass"),
        ("eq", 0.0, 0.001, "breached"),
    ],
)
def test_metric_guardrail_thresholds(comparison, threshold, value, expected):
    data = spec_data()
    data["guardrails"][0].update(comparison=comparison, threshold=threshold)
    health = evaluate_goal_health(
        GoalSpec.model_validate(data),
        [sample(value=value)],
        goal_version=1,
        lifecycle=GoalLifecycle.ACTIVE,
        last_reviewed_at=NOW,
        now=NOW,
    )
    assert health.guardrails[0].status == expected
    assert health.write_eligible is (expected == "pass")
    assert health.healthy is (expected == "pass")


@pytest.mark.parametrize("legacy", ["no duplicates", {"id": "rule", "expression": "no duplicates"}])
def test_legacy_guardrail_round_trip_and_fail_closed_write(legacy):
    data = spec_data()
    data["guardrails"].append(legacy)
    spec = GoalSpec.model_validate(data)
    assert spec.model_dump(mode="json")["guardrails"] == data["guardrails"]
    for profile in ("branch_only", "read_only"):
        health = evaluate_goal_health(
            spec.model_copy(update={"autonomy_profile": profile}),
            [sample()],
            goal_version=1,
            lifecycle=GoalLifecycle.ACTIVE,
            last_reviewed_at=NOW,
            now=NOW,
        )
        assert health.guardrails[1].status == "unverified"
        assert not health.write_eligible
        assert health.healthy is (profile == "read_only")


@pytest.mark.parametrize(
    "change",
    [
        {"metric_id": "unknown"},
        {"comparison": "execute"},
        {"threshold": float("nan")},
        {"threshold": True},
        {"expression": "unsafe"},
    ],
)
def test_invalid_metric_guardrail_rejected(change):
    data = spec_data()
    data["guardrails"][0].update(change)
    with pytest.raises(ValidationError):
        GoalSpec.model_validate(data)


def test_metric_guardrail_duplicate_id_and_ci_ratio():
    data = spec_data()
    data["guardrails"].append(dict(data["guardrails"][0]))
    with pytest.raises(ValidationError):
        GoalSpec.model_validate(data)
    data["guardrails"].pop()
    data["measures"][0].update(source="github://actions/run-success-rate", window="7d")
    data["guardrails"][0]["threshold"] = 2.0
    with pytest.raises(ValidationError):
        GoalSpec.model_validate(data)


def test_review_overdue_and_read_only_and_suspended_block_write():
    spec = GoalSpec.model_validate(spec_data())
    stale_review = evaluate_goal_health(
        spec,
        [sample()],
        goal_version=1,
        lifecycle=GoalLifecycle.ACTIVE,
        last_reviewed_at=NOW - timedelta(days=31),
        now=NOW,
    )
    assert stale_review.review_due and not stale_review.write_eligible
    for lifecycle, profile in [
        (GoalLifecycle.SUSPENDED, "branch_only"),
        (GoalLifecycle.ACTIVE, "read_only"),
    ]:
        result = evaluate_goal_health(
            spec.model_copy(update={"autonomy_profile": profile}),
            [sample()],
            goal_version=1,
            lifecycle=lifecycle,
            last_reviewed_at=NOW,
            now=NOW,
        )
        assert not result.write_eligible
