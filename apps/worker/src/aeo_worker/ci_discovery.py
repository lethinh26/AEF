"""Bounded CI signal reconciliation over persisted normalized observation metadata.

These projections are investigation inputs, not authenticated root-cause proof.
The poll ingester owns normalization; no summary can grant action authority.
"""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from aeo_contracts.discovery import DiscoveryDedupReport
from aeo_platform.models import Observation

MAX_DISCOVERY_OBSERVATIONS = 5_000
MAX_DISCOVERY_CLUSTERS = 200
MAX_EXISTING_FINDINGS = 5_000
_ALLOWED_STATES = frozenset(
    {
        "success",
        "failure",
        "neutral",
        "cancelled",
        "skipped",
        "timed_out",
        "action_required",
        "stale",
        "startup_failure",
        "queued",
        "in_progress",
        "waiting",
        "requested",
        "pending",
    }
)


@dataclass(frozen=True)
class CIFailureCluster:
    asset_id: UUID
    workflow_name: str
    branches: frozenset[str]
    observations: tuple[Observation, ...]

    @property
    def first_seen_at(self) -> datetime:
        return min(item.occurred_at for item in self.observations if item.occurred_at)

    @property
    def last_seen_at(self) -> datetime:
        return max(item.occurred_at for item in self.observations if item.occurred_at)

    @property
    def signal_digest(self) -> str:
        """Same logical failure population, independent of update/attempt IDs."""
        signals = [_parse(item) for item in self.observations]
        keys = sorted(
            (
                str(signal.observation.tenant_id),
                signal.observation.source_key,
                str(signal.observation.asset_id),
                signal.run_id,
                signal.workflow.casefold(),
                signal.branch,
            )
            for signal in signals
        )
        return hashlib.sha256(json.dumps(keys, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class _RunSignal:
    observation: Observation
    run_id: int
    attempt: int
    occurred_at: datetime
    workflow: str
    state: str
    branch: str

    @property
    def version(self):
        return self.attempt, self.occurred_at

    @property
    def value(self):
        return self.workflow, self.state, self.branch


@dataclass(frozen=True)
class CIAnalysis:
    clusters: tuple[CIFailureCluster, ...]
    report: DiscoveryDedupReport
    input_digest: str

    @property
    def complete(self):
        return not (self.report.conflicting_runs or self.report.invalid_observations)


def input_digest(observations: Iterable[Observation]) -> str:
    # Bind the actual projection used by the rule, not only row IDs. No raw
    # body or observation text is copied into the audit record.
    documents = sorted(
        (
            {
                "id": str(item.id),
                "tenant": str(item.tenant_id),
                "asset": str(item.asset_id),
                "source": item.source_key,
                "event": item.source_event_id,
                "type": item.event_type,
                "time": item.occurred_at.isoformat() if item.occurred_at else None,
                "status": item.status,
                "classification": item.classification,
                "payload_digest": item.payload_digest,
                "title_digest": hashlib.sha256((item.title or "").encode()).hexdigest(),
                "summary_digest": hashlib.sha256((item.summary or "").encode()).hexdigest(),
            }
            for item in observations
        ),
        key=lambda item: item["id"],
    )
    return hashlib.sha256(
        json.dumps(documents, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _parse(item: Observation) -> _RunSignal:
    if (
        item.asset_id is None
        or item.event_type != "github.workflow_run.observed"
        or item.status != "accepted"
        or item.classification not in {"public", "internal"}
        or item.occurred_at is None
        or item.occurred_at.utcoffset() is None
        or not isinstance(item.source_event_id, str)
        or not isinstance(item.title, str)
        or not isinstance(item.summary, str)
        or len(item.title) > 400
        or len(item.summary) > 800
    ):
        raise ValueError("invalid CI projection")
    kind, run, attempt, timestamp = item.source_event_id.split(":", 3)
    if (
        kind != "workflow_run"
        or not run.isascii()
        or not run.isdecimal()
        or len(run) > 19
        or not attempt.isascii()
        or not attempt.isdecimal()
        or len(attempt) > 10
        or not 1 <= int(run) <= 2**63 - 1
        or not 1 <= int(attempt) <= 2**31 - 1
        or str(int(run)) != run
        or str(int(attempt)) != attempt
    ):
        raise ValueError("invalid workflow identity")
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.utcoffset() is None or parsed != item.occurred_at:
        raise ValueError("event timestamp mismatch")
    # rpartition prevents a workflow name or branch containing "finished with
    # failure on" from being interpreted as the conclusion. Require both
    # canonical projection fields to agree; do not parse arbitrary alert text.
    workflow, separator, state = item.title.rpartition(" · ")
    if not separator or not workflow.strip() or state not in _ALLOWED_STATES:
        raise ValueError("unrecognized workflow state")
    prefix = f"Workflow {workflow} finished with {state} on "
    if not item.summary.startswith(prefix):
        raise ValueError("inconsistent CI projection")
    branch = item.summary.removeprefix(prefix).strip()
    if not branch:
        raise ValueError("empty workflow branch")
    return _RunSignal(
        item, int(run), int(attempt), parsed.astimezone(UTC), workflow.strip(), state, branch
    )


def analyze_ci_observations(
    observations: Iterable[Observation],
    *,
    minimum_failures: int,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> CIAnalysis:
    if not 2 <= minimum_failures <= MAX_DISCOVERY_OBSERVATIONS:
        raise ValueError("invalid minimum failure threshold")
    # The caller's SQL query has a hard cap. Also enforce it for direct users.
    selected = []
    signals = defaultdict(list)
    invalid = 0
    for item in observations:
        at = item.occurred_at
        if at is not None and at.utcoffset() is not None and window_start and at < window_start:
            continue
        if len(selected) >= MAX_DISCOVERY_OBSERVATIONS:
            raise ValueError("discovery observation limit exceeded")
        selected.append(item)
        try:
            signal = _parse(item)
            if window_end is not None and signal.occurred_at > window_end:
                raise ValueError("future event")
        except (ValueError, TypeError, AttributeError, OverflowError):
            invalid += 1
            continue
        signals[(item.tenant_id, item.source_key, item.asset_id, signal.run_id)].append(signal)

    grouped = defaultdict(list)
    conflicts = 0
    failures = 0
    for entries in signals.values():
        latest_version = max(entry.version for entry in entries)
        latest = tuple(entry for entry in entries if entry.version == latest_version)
        if len({entry.value for entry in latest}) != 1:
            conflicts += 1
            continue
        winner = min(latest, key=lambda entry: str(entry.observation.id))
        if winner.state != "failure":
            continue
        failures += 1
        grouped[
            (
                winner.observation.tenant_id,
                winner.observation.source_key,
                winner.observation.asset_id,
                winner.workflow.casefold(),
            )
        ].append(winner)

    clusters = []
    for (_tenant, _source, asset_id, _name), entries in grouped.items():
        if len(entries) < minimum_failures:
            continue
        ordered = sorted(
            entries, key=lambda entry: (entry.occurred_at, str(entry.observation.id)), reverse=True
        )
        clusters.append(
            CIFailureCluster(
                asset_id=asset_id,
                workflow_name=ordered[0].workflow,
                branches=frozenset(entry.branch for entry in ordered),
                observations=tuple(entry.observation for entry in ordered),
            )
        )
    clusters.sort(
        key=lambda cluster: (
            -len(cluster.observations),
            str(cluster.asset_id),
            cluster.workflow_name.casefold(),
            str(cluster.observations[0].id),
        )
    )
    return CIAnalysis(
        tuple(clusters),
        DiscoveryDedupReport(
            scanned_observations=len(selected),
            distinct_runs=len(signals),
            superseded_or_replayed_observations=len(selected) - len(signals) - invalid,
            conflicting_runs=conflicts,
            invalid_observations=invalid,
            current_failed_runs=failures,
            candidate_clusters=len(clusters),
        ),
        input_digest(selected),
    )
