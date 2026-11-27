"""Bounded source-operational reporting, not a completeness or SLO proof."""

import math
from datetime import datetime
from typing import Any

COLLECTIONS = ("commits", "pull_requests", "issues", "workflow_runs")
LAG_SAMPLE_LIMIT = 200


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Invalid timestamp")
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Missing timezone")
    return result


def _count(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 100_000:
        raise ValueError("Invalid count")
    return value


def poll_quality(cursor: Any, completed: datetime | None, now: datetime) -> dict[str, Any]:
    """Validate only the known polling receipt shape; never expose raw cursor data."""
    result: dict[str, Any] = {"status": "missing", "receipt": None}
    if cursor is None:
        return result
    if not isinstance(cursor, dict):
        return {**result, "status": "invalid"}
    version = cursor.get("schema_version")
    if type(version) is not int:
        return {**result, "status": "invalid"}
    if version != 2:
        return {**result, "status": "unsupported_schema"}
    try:
        observed = _timestamp(cursor["last_synced_at"])
        if completed is None or observed != completed or observed > now:
            raise ValueError("Receipt not bound to completed poll")
        watermarks = cursor["resource_watermarks"]
        counts = cursor["collection_counts"]
        if not isinstance(watermarks, dict) or set(watermarks) != set(COLLECTIONS):
            raise ValueError("Incomplete collection receipt")
        if any(_timestamp(value) != observed for value in watermarks.values()):
            raise ValueError("Watermark mismatch")
        if not isinstance(counts, dict) or set(counts) != set(COLLECTIONS):
            raise ValueError("Incomplete collection counts")
        counts = {key: _count(value) for key, value in counts.items()}
        fetched = _count(cursor["last_snapshot_count"])
        inserted = _count(cursor["last_inserted_count"])
        duplicates = _count(cursor["last_duplicate_count"])
        # Schema v2 records the four collections separately but every completed
        # repository poll also contains exactly one repository snapshot.
        if fetched != 1 + sum(counts.values()) or fetched != inserted + duplicates:
            raise ValueError("Unreconciled counts")
    except (KeyError, TypeError, ValueError, OverflowError):
        return {**result, "status": "invalid"}
    return {
        "status": "valid",
        "receipt": {
            "schema_version": 2,
            "completed_at": observed,
            "collection_counts": {"repository_snapshot": 1, **counts},
            "fetched": fetched,
            "inserted": inserted,
            "duplicates": duplicates,
            "duplicate_fraction": duplicates / fetched if fetched else None,
        },
    }


def lag_quality(
    timestamps: list[tuple[datetime | None, datetime]],
    now: datetime,
) -> dict[str, Any]:
    """Nearest-rank percentiles on latest visible persisted events only."""
    lags: list[float] = []
    missing = invalid = 0
    for occurred, observed in timestamps[:LAG_SAMPLE_LIMIT]:
        if observed.utcoffset() is None or observed > now:
            invalid += 1
        elif occurred is None:
            missing += 1
        elif occurred.utcoffset() is None or occurred > observed:
            invalid += 1
        else:
            lags.append((observed - occurred).total_seconds())
    lags.sort()
    return {
        "sample_limit": LAG_SAMPLE_LIMIT,
        "sample_size": min(len(timestamps), LAG_SAMPLE_LIMIT),
        "sample_truncated": len(timestamps) > LAG_SAMPLE_LIMIT,
        "valid_lag_count": len(lags),
        "missing_event_time_count": missing,
        "invalid_time_count": invalid,
        "p50_seconds": lags[math.ceil(len(lags) * 0.5) - 1] if lags else None,
        "p95_seconds": lags[math.ceil(len(lags) * 0.95) - 1] if lags else None,
    }


def source_freshness(source, now: datetime, receipt_valid: bool) -> dict[str, Any]:
    completed = source.last_sync_completed_at
    age = None
    if completed is not None and completed.utcoffset() is not None and completed <= now:
        age = (now - completed).total_seconds()
    threshold = 2 * source.sync_interval_seconds
    if source.status != "active":
        state = source.status
    elif source.sync_status == "failed" or source.last_error_code:
        state = "error"
    elif source.retry_after_at is not None and source.retry_after_at > now:
        state = "retry_wait"
    elif completed is None:
        state = "never_polled"
    elif age is None or not receipt_valid:
        state = "unavailable"
    else:
        state = "stale" if age > threshold else "recent"
    return {
        "status": state,
        "last_completed_at": completed,
        "age_seconds": age,
        "stale_after_seconds": threshold,
        "sync_interval_seconds": source.sync_interval_seconds,
        "retry_after_at": source.retry_after_at,
    }
