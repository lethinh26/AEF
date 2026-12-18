import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_contracts.governance import ControlMode, ControlScope, DataClass, GovernanceControl
from aeo_contracts.runtime import MAX_REQUEST_BYTES, RuntimeReason
from aeo_platform.provider_transport import (
    PinnedEndpoint,
    PinnedHTTPSTransport,
    ProbeHTTPResponse,
    ProviderEndpoint,
    ProviderFailure,
)
from aeo_platform.runtime_authority import (
    ProtectedProviderRegistry,
    RuntimeDenied,
    TenantProviderBroker,
    validate_access,
)
from aeo_platform.runtime_protocol import parse_completion, parse_document
from aeo_platform.runtime_service import create_native_runtime
from aeo_platform.runtime_tool_authority import PostgresToolAuthorizationFactory
from pydantic import SecretStr
from runtime_test_fixtures import CONTEXT, KEY, configuration, harness, make_snapshot, response
from test_provider_transport import BASE_HEADERS, HOST, IP, fake_connection


@pytest.mark.asyncio
async def test_native_tool_round_trip_uses_permit_and_budget_on_every_turn():
    h = harness([response(), response(candidate="Candidate for independent verification")])
    outcome = await h.run()
    assert outcome.reason == RuntimeReason.CANDIDATE
    assert outcome.requests == 2 and outcome.steps == 3
    assert len(h.transport.calls) == 2
    assert len(h.store.claims) == len(h.tool.executions) == 1
    assert h.tool.prepares == 2
    first, second = h.transport.calls
    assert first["parallel_tool_calls"] is False
    assert first["stream"] is False
    assert first["messages"][1]["content"] == CONTEXT
    assert len(first["tools"]) == 1
    assert second["messages"][-2]["role"] == "assistant"
    assert second["messages"][-2]["tool_calls"][0]["id"] == "call_fixture"
    assert second["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call_fixture",
        "content": "Fixture content",
    }
    assert [item[0] for item in h.ledger.events] == [
        "started",
        "settled",
        "tool",
        "tool",
        "tool",
        "started",
        "settled",
    ]
    assert KEY not in repr(outcome) and CONTEXT not in repr(h.ledger.events)
    assert "Candidate for independent verification" not in repr(outcome)
    assert len(h.vault.calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"name": "host_shell_exec"}, RuntimeReason.UNKNOWN_TOOL),
        ({"arguments": '{"path":1}'}, RuntimeReason.INVALID_TOOL_ARGUMENTS),
        (
            {"arguments": '{"path":"fixture.txt","extra":true}'},
            RuntimeReason.INVALID_TOOL_ARGUMENTS,
        ),
        ({"arguments": '{"path":"a","path":"b"}'}, RuntimeReason.INVALID_TOOL_ARGUMENTS),
        ({"arguments": '{"path":"../outside"}'}, RuntimeReason.TOOL_DENIED),
        ({"arguments": '{"path":"fixture.txt","password":"x"}'}, RuntimeReason.EGRESS_DENIED),
        ({"arguments": json.dumps({"path": KEY})}, RuntimeReason.EGRESS_DENIED),
        ({"arguments": "{}"}, RuntimeReason.INVALID_TOOL_ARGUMENTS),
        ({"finish_reason": "length"}, RuntimeReason.INVALID_RESPONSE),
    ],
)
async def test_invalid_unsafe_unknown_tool_proposals_stop_before_execution(kwargs, reason):
    h = harness([response(**kwargs)])
    outcome = await h.run()
    assert outcome.reason == reason
    assert len(h.transport.calls) == 1
    assert not h.tool.executions and not h.store.claims
    assert h.ledger.events[0][0] == "started"
    assert h.ledger.events[1][0] == "settled"
    if kwargs.get("name") == "host_shell_exec" or kwargs.get("arguments") in (
        '{"path":1}',
        '{"path":"fixture.txt","extra":true}',
        "{}",
    ):
        phase, denial = h.ledger.events[-1]
        assert phase == "tool" and denial["phase"] == "denied"
        assert denial["reason"] == reason and denial["args_digest"] is None
        assert "decision_id" not in denial and "permit_id" not in denial


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["policy", "claim", "target", "authority", "budget", "settlement"])
async def test_gateway_and_budget_fail_closed(mode):
    h = harness([response()])
    if mode == "policy":
        h.store.deny = True
    elif mode == "claim":
        h.store.revoke_claim = True
    elif mode == "target":
        h.tool.change_target = True
    elif mode == "authority":
        h.authority.denied = True
    elif mode == "budget":
        h.ledger.denied = True
    elif mode == "settlement":
        h.ledger.settle_failure = True
    result = await h.run()
    assert result.reason in (
        RuntimeReason.TOOL_DENIED,
        RuntimeReason.AUTHORITY_DENIED,
        RuntimeReason.BUDGET_DENIED,
        RuntimeReason.RECONCILIATION_REQUIRED,
    )
    assert not h.tool.executions
    if mode in ("authority", "budget"):
        assert not h.transport.calls
    if mode in ("authority", "budget", "settlement"):
        assert not h.store.commits


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,data_class",
    [
        ("Authorization: Bearer synthetic-private", DataClass.INTERNAL),
        ("private_key: synthetic", DataClass.INTERNAL),
        ("secret://fixture/key", DataClass.INTERNAL),
        ("email me at private@example.invalid", DataClass.INTERNAL),
        (KEY, DataClass.INTERNAL),
        ("restricted project data", DataClass.RESTRICTED),
        ("downgraded internal context", DataClass.PUBLIC),
    ],
)
async def test_independent_egress_rejects_sensitive_or_downgraded_context(content, data_class):
    h = harness([])
    outcome = await h.run(content, data_class)
    assert outcome.reason == RuntimeReason.EGRESS_DENIED
    assert not h.transport.calls and not h.ledger.events


@pytest.mark.asyncio
async def test_tool_result_secrets_are_not_sent_back_to_provider():
    h = harness([response()])
    h.tool.output = "Authorization: Bearer synthetic-secret"
    result = await h.run()
    assert result.reason == RuntimeReason.EGRESS_DENIED
    assert len(h.transport.calls) == len(h.tool.executions) == 1
    assert h.ledger.events[-1][1]["phase"] == "completed"
    assert "synthetic-secret" not in repr(h.ledger.events)


@pytest.mark.asyncio
async def test_exact_credential_echo_is_never_returned_as_candidate():
    h = harness([response(candidate=KEY)])
    result = await h.run()
    assert result.reason == RuntimeReason.EGRESS_DENIED
    assert result.candidate is None


@pytest.mark.asyncio
async def test_revocation_between_provider_and_tool_stops_execution():
    h = harness([response()])

    async def revoke():
        h.authority.denied = True

    h.transport.callback = revoke
    result = await h.run()
    assert result.reason == RuntimeReason.AUTHORITY_DENIED
    assert len(h.transport.calls) == 1
    assert not h.tool.executions
    assert h.ledger.events[-1][0] == "settled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second,reason",
    [
        (response(), RuntimeReason.DUPLICATE_CALL),
        (response(call_id="call_different"), RuntimeReason.NO_PROGRESS),
    ],
)
async def test_duplicate_id_or_repeated_proposal_never_executes_again(second, reason):
    h = harness([response(), second])
    result = await h.run()
    assert result.reason == reason
    assert len(h.transport.calls) == 2 and len(h.tool.executions) == 1


@pytest.mark.asyncio
async def test_hard_request_and_step_limits():
    h = harness([response()], max_model_requests=1)
    result = await h.run()
    assert result.reason == RuntimeReason.LIMIT_REACHED
    assert result.requests == 1 and len(h.tool.executions) == 1
    h = harness([response()], max_steps=1)
    result = await h.run()
    assert result.reason == RuntimeReason.LIMIT_REACHED
    assert result.steps == 1 and not h.tool.executions


@pytest.mark.asyncio
async def test_reported_usage_overrun_prevents_tool_and_settles():
    h = harness(
        [response(usage={"prompt_tokens": 40000, "completion_tokens": 100, "total_tokens": 40100})]
    )
    result = await h.run()
    assert result.reason == RuntimeReason.BUDGET_OVERRUN
    assert h.ledger.events[-1][2]["usage"].prompt_tokens == 40000
    assert not h.tool.executions


@pytest.mark.asyncio
async def test_settled_ledger_overrun_blocks_even_valid_candidate():
    h = harness([response(candidate="Fixture candidate")])
    h.ledger.overrun = True
    result = await h.run()
    assert result.reason == RuntimeReason.BUDGET_OVERRUN and result.candidate is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 401, 429, 500])
async def test_provider_status_failure_conservatively_settled_no_retry(status):
    h = harness([ProbeHTTPResponse(status, KEY.encode())])
    outcome = await h.run()
    assert outcome.reason == RuntimeReason.PROVIDER_FAILED
    assert len(h.transport.calls) == 1
    assert h.ledger.events[-1][0] == "settled"
    assert KEY not in repr(h.ledger.events)


@pytest.mark.asyncio
async def test_cancelled_request_is_settled_and_not_replayed():
    h = harness([response()])
    started = asyncio.Event()

    async def wait():
        started.set()
        await asyncio.sleep(60)

    h.transport.callback = wait
    task = asyncio.create_task(h.run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h.ledger.events[-1][0] == "settled"
    assert h.ledger.events[-1][2]["reason"] == RuntimeReason.CANCELLED
    assert len(h.transport.calls) == 1 and not h.tool.executions


@pytest.mark.asyncio
async def test_broker_does_not_issue_credential_for_other_tenant_or_stale_binding():
    h = harness([])
    wrong = h.binding.model_copy(
        update={"principal": h.binding.principal.model_copy(update={"tenant_id": uuid4()})}
    )
    access = await h.authority.check(h.binding)
    with pytest.raises(RuntimeDenied):
        await TenantProviderBroker(h.authority, h.vault, h.runtime.broker.dns).acquire(
            wrong, access
        )
    assert not h.vault.calls


@pytest.mark.parametrize("change", ["expired", "epoch", "revoked", "probe", "contract", "mission"])
def test_live_authority_binding_and_probe_pins(change):
    binding, provider, mission = configuration()
    snapshot = make_snapshot(mission)
    if change == "expired":
        provider = provider.model_copy(
            update={
                "grant": provider.grant.model_copy(
                    update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
                )
            }
        )
    elif change == "epoch":
        snapshot = snapshot.model_copy(update={"authority_epoch": 2})
    elif change == "revoked":
        snapshot = snapshot.model_copy(
            update={
                "controls": (
                    GovernanceControl(
                        id=uuid4(),
                        mode=ControlMode.REVOKE,
                        scope=ControlScope(tenant_id=binding.tenant_id),
                    ),
                )
            }
        )
    elif change == "probe":
        provider = provider.model_copy(
            update={
                "probe": provider.probe.model_copy(
                    update={"tested_at": datetime.now(UTC) - timedelta(days=2)}
                )
            }
        )
    elif change == "contract":
        provider = provider.model_copy(
            update={"grant": provider.grant.model_copy(update={"contract_approved": False})}
        )
    elif change == "mission":
        from aeo_contracts.missions import MissionState

        mission = mission.model_copy(update={"state": MissionState.CANCEL_REQUESTED})
    with pytest.raises(RuntimeDenied):
        validate_access(binding, mission, snapshot, provider, now=datetime.now(UTC))


@pytest.mark.parametrize("change", ["parallel", "model", "legacy", "usage", "empty", "stream"])
def test_strict_response_parser(change):
    document = json.loads(response().body)
    message = document["choices"][0]["message"]
    if change == "parallel":
        message["tool_calls"] *= 2
    elif change == "model":
        document["model"] = "different"
    elif change == "legacy":
        message["function_call"] = {"name": "read_fixture"}
    elif change == "usage":
        document["usage"]["total_tokens"] = 0
    elif change == "empty":
        document["choices"] = []
    elif change == "stream":
        document["object"] = "chat.completion.chunk"
    with pytest.raises(RuntimeDenied):
        parse_completion(document, requested_model="fixture-model")


@pytest.mark.parametrize("payload", [b'{"choices":[],"choices":[]}', b'{"x":NaN}', b"x" * 1025])
def test_malformed_provider_response(payload):
    with pytest.raises(RuntimeDenied):
        parse_document(payload, 1024)


def test_production_factory_wires_real_permit_store_without_network():
    h = harness([])
    runtime = create_native_runtime(
        None,  # Construction does not open any DB connection.
        provider_grants=ProtectedProviderRegistry((h.authority.provider,)),
        secret_resolver=h.vault,
        registered_tools=(h.tool,),
    )
    assert isinstance(runtime.tools.authorizations, PostgresToolAuthorizationFactory)
    assert runtime.tools.authorizations.require_resource_lease
    assert runtime.authority.policy.require_resource_lease
    assert isinstance(runtime.transport, PinnedHTTPSTransport)
    assert runtime.broker.authority is runtime.authority is runtime.ledger.authority
    assert not h.vault.calls


@pytest.mark.asyncio
async def test_runtime_opt_in_request_cap_preserves_probe_default(monkeypatch):
    calls, writer = fake_connection(monkeypatch, BASE_HEADERS + b"Content-Length: 2\r\n\r\n{}")
    target = PinnedEndpoint(ProviderEndpoint(HOST, "/v1/chat/completions"), IP)
    body = b" " * 4097
    kwargs = dict(credential=SecretStr(KEY), body=body, timeout_seconds=1, max_response_bytes=1024)
    with pytest.raises(ProviderFailure):
        await PinnedHTTPSTransport().post(target, **kwargs)
    assert not calls
    result = await PinnedHTTPSTransport(max_request_bytes=MAX_REQUEST_BYTES).post(target, **kwargs)
    assert result.status == 200 and writer.buffer.endswith(body) and len(calls) == 1
    with pytest.raises(ProviderFailure):
        PinnedHTTPSTransport(max_request_bytes=MAX_REQUEST_BYTES + 1)
