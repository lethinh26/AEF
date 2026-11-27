"""Deterministic greedy allocation and replay on frozen, non-authorizing inputs."""

from collections import Counter
from uuid import UUID

from aeo_contracts.budgets import UNIT_FIELDS
from aeo_contracts.portfolio import (
    CandidateDecision,
    EstimateBand,
    LeaseState,
    OccupiedResource,
    PlanningSnapshot,
    RepoAccess,
    ScheduleAction,
    ScheduleCandidate,
    SchedulerConfig,
    ScheduleReason,
)

_BANDS = {
    EstimateBand.UNKNOWN: 0,
    EstimateBand.LOW: 1,
    EstimateBand.MEDIUM: 2,
    EstimateBand.HIGH: 3,
}
_BLOCK_ACTIONS = {
    ScheduleReason.AUTHORITY_DENIED: ScheduleAction.ESCALATE,
    ScheduleReason.EVIDENCE_REQUIRED: ScheduleAction.GATHER_EVIDENCE,
    ScheduleReason.OPPORTUNITY_STALE: ScheduleAction.GATHER_EVIDENCE,
    ScheduleReason.DEPENDENCY_UNMET: ScheduleAction.WAIT,
    ScheduleReason.LEASE_ALREADY_EXISTS: ScheduleAction.WAIT,
    ScheduleReason.BUDGET_UNAVAILABLE: ScheduleAction.ESCALATE,
    ScheduleReason.BUDGET_CAPACITY: ScheduleAction.DEFER,
}


def queue_age(snapshot: PlanningSnapshot, candidate: ScheduleCandidate) -> int:
    return min(2**31 - 1, max(0, int((snapshot.observed_at - candidate.queued_at).total_seconds())))


def rank_key(snapshot: PlanningSnapshot, candidate: ScheduleCandidate, goal_count: int):
    """An older normal mission eventually beats arbitrary normal priority scores.

    Emergency is deliberately not preemptive. Aged normal work is ranked
    before non-aged normal work; the per-goal cap bounds share independently.
    """
    hint = candidate.priority
    age = queue_age(snapshot, candidate)
    starved = age >= snapshot.config.starvation_seconds
    deadline = (
        (hint.deadline - snapshot.observed_at).total_seconds()
        if hint.deadline is not None
        else float("inf")
    )
    # Unknown estimates remain unknown (zero contribution), not measured value.
    confidence = _BANDS[hint.confidence_band]
    value = (
        confidence * (_BANDS[hint.benefit_band] - _BANDS[hint.cost_band])
        if hint.benefit_band is not EstimateBand.UNKNOWN
        and hint.cost_band is not EstimateBand.UNKNOWN
        else 0
    )
    score = hint.priority + value - 5 * candidate.risk.rank
    return (
        not hint.emergency,
        not starved,
        goal_count,
        0 if starved else deadline,
        -age if starved else -score,
        -age,
        candidate.mission_id.int,
    )


def replay_schedule(
    snapshot: PlanningSnapshot,
    *,
    counterfactual_config: SchedulerConfig | None = None,
) -> tuple[CandidateDecision, ...]:
    """Recompute choices without issuing authority, lease or budget reservation.

    Alternate quota/ranking configurations are hypothetical; input capacity and
    evidence stay pinned to the original observation. Do not treat replay as a
    forecast of actual outcome, calibrated benefit, or a live grant.
    """
    snapshot = PlanningSnapshot.model_validate(snapshot.model_dump(mode="python"))
    if counterfactual_config is not None:
        alternative = SchedulerConfig.model_validate(
            counterfactual_config.model_dump(mode="python")
        )
        # A different budget floor would invalidate admission facts. Only
        # allow counterfactual capacity/order policy changes on this snapshot.
        if alternative.admission_floor != snapshot.config.admission_floor:
            raise ValueError("counterfactual replay cannot change the observed budget floor")
        snapshot = snapshot.model_copy(update={"config": alternative})
    config = snapshot.config
    occupied = [
        resource for resource in snapshot.occupied if resource.state is not LeaseState.RELEASED
    ]
    per_goal = Counter(resource.goal_id for resource in occupied)
    virtual: dict[UUID, dict[str, int]] = {}
    for candidate in snapshot.candidates:
        for capacity in candidate.capacities:
            amounts = {unit: getattr(capacity.remaining, unit) for unit in UNIT_FIELDS}
            previous = virtual.get(capacity.account_id, amounts)
            virtual[capacity.account_id] = {
                unit: min(previous[unit], amounts[unit]) for unit in UNIT_FIELDS
            }
    pending = list(snapshot.candidates)
    result = []
    while pending:
        candidate = min(pending, key=lambda item: rank_key(snapshot, item, per_goal[item.goal_id]))
        pending.remove(candidate)
        reason = candidate.preflight_block
        action = _BLOCK_ACTIONS.get(reason, ScheduleAction.ESCALATE)
        checked = False
        if reason is None:
            if candidate.unresolved_dependencies:
                reason, action = ScheduleReason.DEPENDENCY_UNMET, ScheduleAction.WAIT
            elif any(item.mission_id == candidate.mission_id for item in occupied):
                reason, action = ScheduleReason.LEASE_ALREADY_EXISTS, ScheduleAction.WAIT
            elif candidate.opportunity_id is not None and any(
                item.opportunity_id == candidate.opportunity_id for item in occupied
            ):
                reason, action = ScheduleReason.DUPLICATE_OPPORTUNITY, ScheduleAction.WAIT
            elif any(
                item.asset_id == candidate.asset_id
                and (item.access is RepoAccess.WRITE or candidate.access is RepoAccess.WRITE)
                for item in occupied
            ):
                reason, action = ScheduleReason.REPO_CONFLICT, ScheduleAction.WAIT
            elif per_goal[candidate.goal_id] >= config.per_goal_slots:
                reason, action = ScheduleReason.GOAL_SHARE, ScheduleAction.WAIT
            elif (
                len(occupied) >= min(config.mission_slots, config.provider_slots)
                or (
                    candidate.sandbox
                    and sum(item.sandbox for item in occupied) >= config.sandbox_slots
                )
                or (candidate.ci and sum(item.ci for item in occupied) >= config.ci_slots)
            ):
                reason, action = ScheduleReason.SLOT_CAPACITY, ScheduleAction.WAIT
            elif not candidate.priority.emergency and (
                sum(not item.emergency for item in occupied)
                >= min(config.mission_slots, config.provider_slots) - config.emergency_slots
                or (
                    candidate.sandbox
                    and sum(item.sandbox and not item.emergency for item in occupied)
                    >= config.sandbox_slots - config.emergency_slots
                )
                or (
                    candidate.ci
                    and sum(item.ci and not item.emergency for item in occupied)
                    >= config.ci_slots - config.emergency_slots
                )
            ):
                reason, action = ScheduleReason.EMERGENCY_RESERVE, ScheduleAction.WAIT
            else:
                checked = True
                if any(
                    virtual[capacity.account_id][unit] < getattr(config.admission_floor, unit)
                    for capacity in candidate.capacities
                    for unit in UNIT_FIELDS
                ):
                    reason, action = ScheduleReason.BUDGET_CAPACITY, ScheduleAction.DEFER
                else:
                    reason, action = ScheduleReason.SELECTED, ScheduleAction.ALLOCATE
                    for capacity in candidate.capacities:
                        for unit in UNIT_FIELDS:
                            virtual[capacity.account_id][unit] -= getattr(
                                config.admission_floor, unit
                            )
                    per_goal[candidate.goal_id] += 1
                    occupied.append(
                        OccupiedResource(
                            mission_id=candidate.mission_id,
                            goal_id=candidate.goal_id,
                            asset_id=candidate.asset_id,
                            opportunity_id=candidate.opportunity_id,
                            access=candidate.access,
                            emergency=candidate.priority.emergency,
                            sandbox=candidate.sandbox,
                            ci=candidate.ci,
                            state=LeaseState.ALLOCATED,
                        )
                    )
        result.append(
            CandidateDecision(
                mission_id=candidate.mission_id,
                action=action,
                reason=reason,
                queue_age_seconds=queue_age(snapshot, candidate),
                rank=len(result) + 1,
                budget_capacity_checked=checked,
            )
        )
    return tuple(result)
