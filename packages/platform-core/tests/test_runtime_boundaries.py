"""Native runtime publishes only validated safe-boundary evidence."""

from dataclasses import replace

import pytest
from aeo_contracts.runtime import RuntimeReason
from aeo_platform.runtime_boundaries import BoundaryPhase, RuntimeBoundary
from pydantic import ValidationError
from runtime_test_fixtures import CONTEXT, KEY, harness, response


class Recorder:
    def __init__(self, fail_step=None):
        self.records = []
        self.fail_step = fail_step

    async def record(self, binding, access, boundary):
        if boundary.steps == self.fail_step:
            raise ValueError("fixture storage failure")
        self.records.append(boundary)


def with_recorder(replies, *, fail_step=None):
    h = harness(replies)
    recorder = Recorder(fail_step)
    h.runtime = replace(h.runtime, boundaries=recorder)
    return h, recorder


async def test_exact_native_boundary_cursors_and_completion_receipts():
    candidate = "Transient candidate message"
    h, recorder = with_recorder([response(), response(candidate=candidate)])
    assert (await h.run()).reason is RuntimeReason.CANDIDATE
    records = recorder.records
    assert [(r.steps, r.requests, r.phase) for r in records] == [
        (0, 0, BoundaryPhase.PROVIDER_READY),
        (1, 1, BoundaryPhase.TOOL_READY),
        (2, 1, BoundaryPhase.PROVIDER_READY),
        (3, 2, BoundaryPhase.CANDIDATE_READY),
    ]
    assert records[1].pending == records[2].history[0].call
    assert records[2].history[0].result.content == "Fixture content"
    assert records[3].history == records[2].history
    assert records[3].provider_completions == tuple(
        e[2]["completion_digest"] for e in h.ledger.events if e[0] == "settled"
    )
    assert len(h.transport.calls) == 2 and len(h.tool.executions) == 1
    for record in records:
        payload = record.model_dump_json()
        assert CONTEXT not in payload and KEY not in payload and candidate not in payload
        assert RuntimeBoundary.model_validate_json(payload) == record
    with pytest.raises(ValidationError, match="boundary_cursor_mismatch"):
        RuntimeBoundary.model_validate(records[2].model_dump() | {"steps": 0})
    with pytest.raises(ValidationError, match="boundary_duplicate_call"):
        RuntimeBoundary.model_validate(
            records[2].model_dump() | {"steps": 4, "requests": 2, "history": records[2].history * 2}
        )


@pytest.mark.parametrize("step,calls,tools", [(0, 0, 0), (1, 1, 0), (2, 1, 1)])
async def test_failed_boundary_write_stops_before_next_effect(step, calls, tools):
    h, recorder = with_recorder([response(), response(candidate="done")], fail_step=step)
    assert (await h.run()).reason is RuntimeReason.RECONCILIATION_REQUIRED
    assert len(h.transport.calls) == calls
    assert len(h.tool.executions) == tools
    assert [r.steps for r in recorder.records] == list(range(step))


@pytest.mark.parametrize(
    "reply",
    [response(name="unknown_tool"), response(arguments='{"path":42}')],
)
async def test_invalid_proposal_is_audited_without_pending_capsule(reply):
    h, recorder = with_recorder([reply])
    await h.run()
    assert [r.steps for r in recorder.records] == [0]
    assert len(h.transport.calls) == 1 and not h.tool.executions
    assert any(e[0] == "tool" and e[1]["phase"] == "denied" for e in h.ledger.events)


async def test_literal_credential_in_tool_output_cannot_become_capsule():
    h, recorder = with_recorder([response(), response(candidate="done")])
    h.tool.output = KEY
    assert (await h.run()).reason is RuntimeReason.EGRESS_DENIED
    assert [r.steps for r in recorder.records] == [0, 1]
    assert len(h.transport.calls) == 1 and len(h.tool.executions) == 1
