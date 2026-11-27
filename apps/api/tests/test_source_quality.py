from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aeo_api.source_quality import COLLECTIONS, lag_quality, poll_quality, source_freshness


def receipt(at, fetched=4, inserted=2):
    return {
        "schema_version": 2,
        "last_synced_at": at.isoformat(),
        "resource_watermarks": dict.fromkeys(COLLECTIONS, at.isoformat()),
        "collection_counts": {
            key: fetched - 1 if key == "workflow_runs" else 0 for key in COLLECTIONS
        },
        "last_snapshot_count": fetched,
        "last_inserted_count": inserted,
        "last_duplicate_count": fetched - inserted,
        "private_data": "never expose unknown raw fields",
    }


def test_poll_quality_reconciles_receipt_and_zero_denominator():
    now = datetime.now(UTC)
    report = poll_quality(receipt(now), now, now)
    assert report["status"] == "valid"
    assert report["receipt"]["duplicate_fraction"] == 0.5
    assert "private_data" not in str(report)
    assert report["receipt"]["collection_counts"]["repository_snapshot"] == 1
    assert poll_quality(receipt(now, 1, 1), now, now)["receipt"]["duplicate_fraction"] == 0
    assert poll_quality(receipt(now, 0, 0), now, now)["status"] == "invalid"
    assert poll_quality(None, now, now) == {"status": "missing", "receipt": None}


@pytest.mark.parametrize(
    "patch,status",
    [
        ({"schema_version": 3}, "unsupported_schema"),
        ({"schema_version": True}, "invalid"),
        ({"last_snapshot_count": True}, "invalid"),
        ({"last_snapshot_count": 5}, "invalid"),
        ({"last_duplicate_count": -1}, "invalid"),
        ({"resource_watermarks": {}}, "invalid"),
        ({"collection_counts": {"workflow_runs": 4}}, "invalid"),
        ({"last_synced_at": "2026-01-01T00:00:00"}, "invalid"),
    ],
)
def test_poll_quality_rejects_unknown_or_inconsistent_cursor(patch, status):
    now = datetime.now(UTC)
    assert poll_quality({**receipt(now), **patch}, now, now) == {
        "status": status,
        "receipt": None,
    }


def test_receipt_must_match_completed_poll_and_not_be_future():
    now = datetime.now(UTC)
    assert poll_quality(receipt(now), now - timedelta(seconds=1), now)["status"] == "invalid"
    future = now + timedelta(seconds=1)
    assert poll_quality(receipt(future), future, now)["status"] == "invalid"


def test_lag_percentiles_use_only_valid_visible_sample():
    now = datetime.now(UTC)
    sample = [(now - timedelta(seconds=n), now) for n in range(1, 101)]
    sample += [(None, now), (now + timedelta(seconds=1), now), (now, now + timedelta(seconds=1))]
    report = lag_quality(sample, now)
    assert report["sample_size"] == 103
    assert report["valid_lag_count"] == 100
    assert report["missing_event_time_count"] == 1
    assert report["invalid_time_count"] == 2
    assert report["p50_seconds"] == 50
    assert report["p95_seconds"] == 95
    assert lag_quality([], now)["p95_seconds"] is None
    assert lag_quality([(now, now)] * 201, now)["sample_truncated"]
    assert lag_quality([(now, now)] * 201, now)["sample_size"] == 200


def test_freshness_distinguishes_missing_stale_and_error():
    now = datetime.now(UTC)
    source = SimpleNamespace(
        status="active",
        sync_status="idle",
        last_error_code=None,
        retry_after_at=None,
        last_sync_completed_at=None,
        sync_interval_seconds=60,
    )
    assert source_freshness(source, now, False)["status"] == "never_polled"
    source.last_sync_completed_at = now - timedelta(seconds=121)
    assert source_freshness(source, now, True)["status"] == "stale"
    assert source_freshness(source, now, False)["status"] == "unavailable"
    source.last_sync_completed_at = now
    assert source_freshness(source, now, True)["status"] == "recent"
    source.retry_after_at = now + timedelta(seconds=60)
    assert source_freshness(source, now, True)["status"] == "retry_wait"
    source.sync_status = "failed"
    assert source_freshness(source, now, True)["status"] == "error"
    source.status = "paused"
    assert source_freshness(source, now, True)["status"] == "paused"
