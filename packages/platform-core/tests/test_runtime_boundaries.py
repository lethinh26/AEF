"""Native runtime publishes only validated safe-boundary evidence."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from aeo_contracts.runtime import RuntimeReason
from aeo_platform.mission_workspace_custody import CustodyDenied
from aeo_platform.native_driver_process import NativeDriverProcess
from aeo_platform.runtime_boundaries import BoundaryPhase, RuntimeBoundary
from aeo_platform.runtime_boundary_custody import RuntimeBoundaryCustody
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


@pytest.mark.parametrize("drift", [None, "workspace", "permit"])
async def test_reload_requires_matching_live_workspace_and_permits(monkeypatch, drift):
    workspace = SimpleNamespace(_lock=asyncio.Lock(), digest="current", _executed={1})
    custody = RuntimeBoundaryCustody(None, None, None, workspace, None, None)

    async def load(self, binding):
        assert workspace._lock.locked()
        return SimpleNamespace(
            candidate=SimpleNamespace(digest="old" if drift == "workspace" else "current"),
            executed_permit_ids=frozenset() if drift == "permit" else frozenset({1}),
            boundary="committed",
        )

    monkeypatch.setattr(RuntimeBoundaryCustody, "load_latest", load)
    if drift:
        with pytest.raises(CustodyDenied, match="boundary_live_workspace_mismatch"):
            await custody.reload_live(None)
    else:
        assert await custody.reload_live(None) == "committed"


async def test_supervised_dialogue_gates_each_effect(monkeypatch):
    h, recorder = with_recorder([response(), response(candidate="finished")])
    h.runtime = replace(h.runtime, native_driver_process=True)
    actions = []
    original = NativeDriverProcess.next_action

    async def observe(driver):
        action = await original(driver)
        assert action["steps"] == recorder.records[-1].steps
        actions.append((driver, action))
        return action

    monkeypatch.setattr(NativeDriverProcess, "next_action", observe)
    assert (await h.run()).reason is RuntimeReason.CANDIDATE
    assert [a["phase"] for _, a in actions] == [r.phase.value for r in recorder.records]
    assert len({driver.pid for driver, _ in actions}) == 1
    assert actions[0][0].returncode == 0
    assert [a["document"] for _, a in actions if "document" in a] == h.transport.calls
    assert len(h.tool.executions) == len(h.store.claims) == 1


@pytest.mark.parametrize("step", range(4))
async def test_corrupt_action_stops_before_effect_and_reaps_child(monkeypatch, step):
    h, _ = with_recorder([response(), response(candidate="finished")])
    h.runtime = replace(h.runtime, native_driver_process=True)
    original = NativeDriverProcess.next_action
    children = []

    async def corrupt(driver):
        action = await original(driver)
        if action["steps"] == step:
            children.append(driver)
            if "document" in action:
                action["document"]["model"] = "other"
            elif "call" in action:
                action["call"]["arguments"]["path"] = "other"
            else:
                action["candidate_digest"] = "sha256:" + "0" * 64
        return action

    monkeypatch.setattr(NativeDriverProcess, "next_action", corrupt)
    assert (await h.run()).reason is RuntimeReason.RECONCILIATION_REQUIRED
    assert len(h.transport.calls) == (step + 1) // 2
    assert len(h.tool.executions) == step // 2
    assert len(children) == 1 and children[0].returncode is not None


async def test_supervised_call_requires_checkpoint_even_if_gateway_would_allow(monkeypatch):
    h, recorder = with_recorder([response()])
    h.runtime = replace(h.runtime, native_driver_process=True)
    monkeypatch.setattr(type(h.runtime), "_checkpointable_call", lambda *_: False)
    assert (await h.run()).reason is RuntimeReason.TOOL_DENIED
    assert not h.tool.executions and not h.store.claims
    assert [r.steps for r in recorder.records] == [0]


@pytest.mark.parametrize("step", range(4))
async def test_one_observed_exit_reloads_committed_cursor_without_replay(monkeypatch, step):
    h, recorder = with_recorder([response(), response(candidate="finished")])
    h.runtime = replace(h.runtime, native_driver_process=True)
    original = NativeDriverProcess.next_action
    generations = set()
    loads = []

    async def reload(binding):
        assert binding == h.binding
        loads.append(recorder.records[-1].steps)
        return recorder.records[-1]

    async def crash(driver):
        generations.add(driver.generation)
        if recorder.records[-1].steps == step and len(generations) == 1:
            await driver.kill()
        return await original(driver)

    recorder.reload_live = reload
    monkeypatch.setattr(NativeDriverProcess, "next_action", crash)
    assert (await h.run()).reason is RuntimeReason.CANDIDATE
    assert loads == [step] and len(generations) == 2
    assert [r.steps for r in recorder.records] == [0, 1, 2, 3]
    assert len(h.transport.calls) == 2 and len(h.tool.executions) == 1
    assert len(h.store.claims) == 1


@pytest.mark.parametrize("mode", ["stale", "second_exit", "revoked", "cancelled"])
async def test_supervised_stop_never_replays_or_claims_pending_tool(monkeypatch, mode):
    h, recorder = with_recorder([response()])
    h.runtime = replace(h.runtime, native_driver_process=True)
    original = NativeDriverProcess.next_action
    children = set()

    async def reload(binding):
        if mode == "revoked":
            h.authority.denied = True
        return recorder.records[0 if mode == "stale" else -1]

    async def interrupt(driver):
        children.add(driver)
        if recorder.records[-1].steps == 1:
            if mode == "cancelled":
                raise asyncio.CancelledError
            if len(children) == 1 or mode == "second_exit":
                await driver.kill()
        return await original(driver)

    recorder.reload_live = reload
    monkeypatch.setattr(NativeDriverProcess, "next_action", interrupt)
    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await h.run()
    else:
        expected = (
            RuntimeReason.AUTHORITY_DENIED
            if mode == "revoked"
            else RuntimeReason.RECONCILIATION_REQUIRED
        )
        assert (await h.run()).reason is expected
    assert len(h.transport.calls) == 1 and not h.store.claims and not h.tool.executions
    assert all(child.returncode is not None for child in children)
    assert len(children) == (2 if mode == "second_exit" else 1)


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
@pytest.mark.parametrize("supervised", [False, True])
async def test_failed_boundary_write_stops_before_next_effect(step, calls, tools, supervised):
    h, recorder = with_recorder([response(), response(candidate="done")], fail_step=step)
    h.runtime = replace(h.runtime, native_driver_process=supervised)
    assert (await h.run()).reason is RuntimeReason.RECONCILIATION_REQUIRED
    assert len(h.transport.calls) == calls
    assert len(h.tool.executions) == tools
    assert [r.steps for r in recorder.records] == list(range(step))


@pytest.mark.parametrize(
    "reply",
    [response(name="unknown_tool"), response(arguments='{"path":42}')],
)
@pytest.mark.parametrize("supervised", [False, True])
async def test_invalid_proposal_is_audited_without_pending_capsule(reply, supervised):
    h, recorder = with_recorder([reply])
    h.runtime = replace(h.runtime, native_driver_process=supervised)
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
