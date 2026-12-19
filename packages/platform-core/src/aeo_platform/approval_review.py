"""Read-only, bounded artifact review for an authenticated pending PR approval.

This is a presentation of the existing independently verified evidence, not
another verifier, a runner registry, or authorization to publish a branch.
"""

import unicodedata
from uuid import UUID, uuid5

from aeo_contracts.governance import (
    DRAFT_ACTIONS,
    ActionKind,
    DataClass,
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import AcceptanceKind, DeliveryKind, MissionState
from aeo_contracts.pr_delivery import PRDeliveryPins
from aeo_contracts.verification import EvidenceRecord, VerificationBinding, VerificationResult
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.authority import (
    AuthorityError,
    AuthorityErrorCode,
    current_policy,
    get_pending_approval,
    lock_authority,
)
from aeo_platform.config import runtime_redactor
from aeo_platform.git_workspace import MAX_SNAPSHOT_BYTES, GitSnapshot, changed_paths, make_diff
from aeo_platform.local_git_delivery import derive_head
from aeo_platform.local_verified_delivery import VerifiedDeliveryDenied, draft_request, github_asset
from aeo_platform.mission_models import MissionCheckpoint, MissionEvent
from aeo_platform.mission_workspace_custody import _scope
from aeo_platform.missions import _checkpoint_view, get_mission
from aeo_platform.models import ArtifactMetadata
from aeo_platform.object_store import ArtifactStore
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.test_reports import parse_json_bytes, parse_structured_report

MAX_REPORT_BYTES = 2 * 1024 * 1024


def _require(condition):
    if not condition:
        raise AuthorityError(AuthorityErrorCode.CONFLICT)


async def _read(session, store, binding, run_id, ref, classification, *, report=False):
    extension = "json" if report else "tar"
    media = "application/json" if report else "application/x-tar"
    limit = MAX_REPORT_BYTES if report else MAX_SNAPSHOT_BYTES
    key = (
        f"mission-workspaces/{binding.tenant_id}/{binding.mission_id}/{run_id}/"
        f"{ref.id}/{ref.digest[7:]}.{extension}"
    )
    row = await session.scalar(
        select(ArtifactMetadata)
        .where(
            ArtifactMetadata.id == ref.id,
            ArtifactMetadata.tenant_id == binding.tenant_id,
        )
        .with_for_update(read=True)
    )
    _require(
        row is not None
        and row.storage_key == key
        and row.media_type == media
        and row.classification == classification.value
        and row.sha256 == ref.digest[7:]
        and 0 < row.size_bytes <= limit
    )
    body = await store.get_bytes(key, max_bytes=limit)
    _require(len(body) == row.size_bytes and sha256_bytes(body) == ref.digest)
    return body


def _review_record(document, expected, verifier, ready_at, *, candidate):
    _require(isinstance(document, dict) and set(document) == {"record", "report"})
    record = EvidenceRecord.model_validate(document["record"])
    evidence = record.evidence
    receipt = evidence.receipt
    _require(
        evidence.binding == expected
        and evidence.verifier == verifier
        and evidence.produced_at <= ready_at
        and receipt is not None
        and receipt.binding == expected
        and receipt.pin == evidence.pin
        and receipt.runner.tenant_id == expected.tenant_id
        and receipt.runner.type is PrincipalType.SERVICE_WORKER
        and receipt.runner.id not in {expected.executor.id, verifier.id}
        and isinstance(document["report"], str)
    )
    raw = document["report"].encode("utf-8")
    counts = parse_structured_report(raw).counts
    _require(
        receipt.report_digest == sha256_bytes(raw)
        and counts == evidence.counts
        and counts.total > 0
        and counts.total == counts.passed + counts.failed
        and receipt.exit_code == (0 if counts.all_passed else 1)
        and evidence.result
        == (VerificationResult.PASS if counts.all_passed else VerificationResult.FAIL)
        and (not candidate or counts.all_passed)
    )
    return record, {"total": counts.total, "passed": counts.passed, "failed": counts.failed}


def _safe_diff(baseline, candidate):
    # Do not render invisible directional/control characters or silently
    # normalize a changed file's bytes. A partial/redacted diff is not review.
    redactor = runtime_redactor()
    for path in changed_paths(baseline, candidate):
        for tree in (baseline.as_dict(), candidate.as_dict()):
            body = tree.get(path)
            if body is None:
                continue
            value = body.decode("utf-8", errors="strict")
            _require(
                not any(
                    unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} and char not in "\n\t"
                    for char in value
                )
            )
            _require(redactor.text(value) == value and "secret://" not in value.lower())
    diff = make_diff(baseline, candidate)
    _require(bool(diff) and redactor.text(diff) == diff)
    return diff


async def _load(session, actor, decision_id, store):
    pending = await get_pending_approval(session, actor=actor, decision_id=decision_id)
    binding = pending.binding
    _require(binding.action_kind in DRAFT_ACTIONS and binding.artifact_digest is not None)
    _, local = await lock_authority(session, actor.tenant_id)
    policy = await current_policy(session, local)
    asset = next((item for item in policy.assets if item.asset_id == binding.asset_id), None)
    if asset is None or asset.data_class not in {DataClass.PUBLIC, DataClass.INTERNAL}:
        raise AuthorityError(AuthorityErrorCode.DENIED)
    mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=binding.mission_id)
    _require(
        mission is not None
        and mission.warrant is not None
        and mission.checkpoint is not None
        and mission.spec.delivery is DeliveryKind.PULL_REQUEST
        and mission.spec.target.asset_id == binding.asset_id
        and mission.spec.goal_id == binding.goal_id
        and mission.spec.goal_version == binding.goal_version
        and mission.current_plan_version == binding.plan_version
        and mission.warrant.version == binding.warrant_version
        and mission.warrant.policy_version == binding.policy_version
        and mission.warrant.principal.id == binding.principal_id
        and mission.state
        in {MissionState.READY_TO_DELIVER, MissionState.WAITING_APPROVAL, MissionState.DELIVERING}
    )
    current = mission.checkpoint
    cp = current.checkpoint
    run = cp.task_id
    op = uuid5(run, "independent-verification")
    _require(
        len(cp.artifacts) == 3
        and not cp.has_unknown_effects
        and cp.plan_version == binding.plan_version
        and cp.policy_version == binding.policy_version
        and cp.warrant_version == binding.warrant_version
        and cp.base_commit == mission.spec.target.base_commit
        and cp.artifact_digest
        == cp.workspace_digest
        == binding.artifact_digest
        == mission.verified_artifact_digest
        == mission.candidate_artifact_digest
    )
    base, candidate, report = cp.artifacts
    _require(
        base.id == uuid5(run, "baseline")
        and candidate.id == uuid5(run, "candidate")
        and report.id == uuid5(op, "evidence")
        and candidate.digest == binding.artifact_digest
    )

    async def event(operation):
        return await session.scalar(
            select(MissionEvent).where(
                MissionEvent.tenant_id == actor.tenant_id,
                MissionEvent.mission_id == binding.mission_id,
                MissionEvent.operation_id == operation,
            )
        )

    sealed = await event(uuid5(run, "seal-checkpoint"))
    verifying = await event(uuid5(run, "enter-verifying"))
    verified = await event(uuid5(op, "checkpoint"))
    ready = await event(uuid5(op, "ready"))
    _require(
        sealed is not None
        and verifying is not None
        and verified is not None
        and ready is not None
        and sealed.checkpoint_id is not None
        and verifying.previous_event_id == sealed.id
        and verifying.state == MissionState.VERIFYING
        and verified.previous_event_id == verifying.id
        and verified.checkpoint_id == current.id
        and verified.sequence == current.sequence
        and ready.previous_event_id == verified.id
        and ready.sequence == current.sequence + 1 <= mission.row_version
        and ready.state == MissionState.READY_TO_DELIVER
        and ready.previous_state == MissionState.VERIFYING
        and ready.actor_type == PrincipalType.SERVICE_WORKER
        and ready.actor_id == verified.actor_id
        and ready.actor_id not in {binding.principal_id, sealed.actor_id}
        and ready.plan_version == binding.plan_version
        and ready.artifact_digest == candidate.digest
        and ready.verification_id == report.id
        and ready.verification_digest == ready.evidence_digest == report.digest
        and ready.spec_digest == contract_digest(mission.spec)
        and ready.warrant_digest == contract_digest(mission.warrant)
    )
    old_row = await session.scalar(
        select(MissionCheckpoint).where(
            MissionCheckpoint.tenant_id == actor.tenant_id,
            MissionCheckpoint.mission_id == binding.mission_id,
            MissionCheckpoint.id == sealed.checkpoint_id,
        )
    )
    _require(old_row is not None)
    old = _checkpoint_view(old_row)
    _require(
        old.sequence == sealed.sequence
        and old.checkpoint.artifacts == (base, candidate)
        and old.checkpoint.artifact_digest == candidate.digest
        and not old.checkpoint.has_unknown_effects
    )
    baseline = GitSnapshot.parse(await _read(session, store, binding, run, base, asset.data_class))
    tree = GitSnapshot.parse(await _read(session, store, binding, run, candidate, asset.data_class))
    _scope(mission, asset, baseline, tree)
    paths = changed_paths(baseline, tree)
    _require(
        baseline.digest == base.digest
        and tree.digest == candidate.digest
        and bool(paths)
        and len(paths) == cp.changed_files
    )
    document = parse_json_bytes(
        await _read(session, store, binding, run, report, asset.data_class, report=True),
        max_bytes=MAX_REPORT_BYTES,
    )
    criteria = tuple(item for item in mission.spec.acceptance if item.required)
    _require(
        isinstance(document, dict)
        and document.get("kind") == "verification.local_cli_v1"
        and document.get("input_checkpoint_digest") == old.digest
        and isinstance(document.get("observations"), list)
        and 1 <= len(criteria) <= 4
        and len(document["observations"]) == len(criteria)
        and all(c.kind is AcceptanceKind.TEST for c in criteria)
    )
    verifier = Principal(
        id=ready.actor_id, type=PrincipalType.SERVICE_WORKER, tenant_id=actor.tenant_id
    )
    vb = VerificationBinding(
        tenant_id=binding.tenant_id,
        asset_id=binding.asset_id,
        mission_id=binding.mission_id,
        goal_version=binding.goal_version,
        plan_version=binding.plan_version,
        policy_version=binding.policy_version,
        warrant_version=binding.warrant_version,
        authority_epoch=binding.authority_epoch,
        executor=mission.warrant.principal,
        risk=mission.warrant.scope.max_risk,
        input_digest=base.digest,
        artifact_digest=candidate.digest,
    )
    results = []
    runs = set()
    for row, criterion in zip(document["observations"], criteria, strict=True):
        _require(isinstance(row, dict) and row.get("criterion_id") == criterion.id)
        before, before_counts = _review_record(
            row["baseline"],
            vb.model_copy(update={"artifact_digest": base.digest}),
            verifier,
            ready.recorded_at,
            candidate=False,
        )
        after, after_counts = _review_record(
            row["candidate"], vb, verifier, ready.recorded_at, candidate=True
        )
        _require(
            before.evidence.pin == after.evidence.pin
            and before.evidence.pin.command_ref == criterion.verifier_ref
            and before.evidence.receipt.runner == after.evidence.receipt.runner
            and before_counts["total"] == after_counts["total"]
        )
        for record in (before, after):
            run_id = record.evidence.receipt.run_id
            _require(run_id not in runs)
            runs.add(run_id)
        results.append(
            {"criterion_id": criterion.id, "baseline": before_counts, "candidate": after_counts}
        )
    head = derive_head(
        baseline,
        tree,
        tenant_id=binding.tenant_id,
        mission_id=binding.mission_id,
        plan_version=binding.plan_version,
        verification_digest=report.digest,
    )
    diff = _safe_diff(baseline, tree)
    # Recheck after object reads: time and the current queue may have changed.
    _require(await get_pending_approval(session, actor=actor, decision_id=decision_id) == pending)
    _require(
        await get_mission(session, tenant_id=actor.tenant_id, mission_id=binding.mission_id)
        == mission
    )
    material = {
        "decision_id": str(decision_id),
        "binding_digest": pending.binding_digest,
        "artifact_digest": candidate.digest,
        "baseline_digest": base.digest,
        "checkpoint_digest": current.digest,
        "verification_digest": report.digest,
        "base_commit": cp.base_commit,
        "base_branch": mission.spec.target.base_branch,
        "branch": mission.spec.target.branch,
        "candidate_head": head.oid,
        "changed_paths": list(paths),
        "diff": diff,
        "results": results,
    }
    if binding.action_kind is ActionKind.PUBLISH_DRAFT:
        metadata = await github_asset(session, binding)
        _require(
            pending.operation_id == uuid5(run, binding.action_kind.value)
            and mission.spec.target.branch == f"aeo/{binding.mission_id}"
            and len(head.oid) == 40
            and "local_pr_fixture" not in metadata
            and type(metadata.get("github_repository_id")) is int
            and 0 < metadata["github_repository_id"] <= 2**63 - 1
            and not metadata["external_id"].casefold().startswith("fixture/")
            and DRAFT_ACTIONS <= set(asset.approval_actions)
            and DRAFT_ACTIONS <= set(mission.warrant.scope.actions)
        )
        pins = PRDeliveryPins(
            operation_id=pending.operation_id,
            tenant_id=binding.tenant_id,
            mission_id=binding.mission_id,
            plan_version=binding.plan_version,
            target=mission.spec.target,
            artifact_digest=candidate.digest,
            repository=metadata["external_id"],
            repository_id=metadata["github_repository_id"],
            head_commit=head.oid,
        )
        request = draft_request(
            binding, mission.warrant.principal, pins, paths, binding.action_kind
        )
        _require(contract_digest(request) == binding.request_digest)
        material.update(repository=pins.repository, repository_id=str(pins.repository_id))
    _require(runtime_redactor().document(material) == material)
    return {
        **material,
        "review_digest": digest_tool_arguments({**material, "reviewer": str(actor.id)}),
    }


async def read_approval_review(
    session: AsyncSession, *, actor: Principal, decision_id: UUID, store: ArtifactStore
):
    """Never expose parser, storage or secret-bearing exception details."""
    try:
        return await _load(session, actor, decision_id, store)
    except AuthorityError:
        raise
    except VerifiedDeliveryDenied:
        raise AuthorityError(AuthorityErrorCode.CONFLICT) from None
    except Exception:
        raise AuthorityError(AuthorityErrorCode.UNAVAILABLE) from None
