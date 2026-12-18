"""Real scheduler fences on model admission and tool mint/claim/poll.

Non-scheduler lifecycle gates, provider replies and tool bodies are fixtures.
"""

import os
from dataclasses import replace
from uuid import uuid4

import pytest
from aeo_contracts.missions import MissionState
from aeo_contracts.runtime import RuntimeReason
from aeo_platform.authority_gateway import PostgresAuthorizationStore, load_runtime_snapshot
from aeo_platform.governance import GatewayAuthorizer
from aeo_platform.runtime_authority import (
    LiveRuntimePolicySource,
    PostgresRuntimeAuthority,
    ProtectedProviderRegistry,
    ResourceLeaseFence,
)
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_tool_authority import PostgresToolAuthorizationFactory
from runtime_test_fixtures import configuration, response
from test_native_runtime_integration import RuntimeDBFixture
from test_portfolio_integration import authority, ledger, portfolio  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Requires disposable PostgreSQL DB"
)


@pytest.mark.parametrize("stop_phase", ["provider", "permit_claim", "permit_poll"])
async def test_runtime_requires_current_lease(portfolio, stop_phase):  # noqa: F811
    await portfolio.approve_all()
    await portfolio.configure()
    tick = await portfolio.tick()
    lease = await portfolio.lease(tick.decision.outcomes[0].lease_id)
    assert (await portfolio.claim(lease)).newly_claimed
    mission = await portfolio.ledger.current()
    for state in (MissionState.PLANNING, MissionState.EXECUTING):
        mission = (await portfolio.ledger.transition(mission, state)).mission
    sessions = portfolio.ledger.sessions
    binding, provider, _ = configuration(
        mission,
        authority_epoch=lease.authority_epoch,
        max_cost_microusd_per_request=20,
        input_price_microusd_per_million=100,
        output_price_microusd_per_million=100,
        max_model_requests=10,
        max_steps=10,
        max_elapsed_seconds=100,
    )
    source = LiveRuntimePolicySource(
        load_runtime_snapshot, ProtectedProviderRegistry((provider,)), require_resource_lease=True
    )
    live = PostgresRuntimeAuthority(sessions, source)
    ledger_service = PostgresRuntimeLedger(sessions, live)
    db = RuntimeDBFixture(portfolio.ledger, mission, binding, provider, live, ledger_service)
    missing = db.harness([response()])
    assert (await missing.run()).reason == RuntimeReason.AUTHORITY_DENIED
    assert not missing.transport.calls and not missing.vault.calls
    db.binding = binding.model_copy(
        update={
            "resource_lease_id": lease.id,
            "resource_lease_fence": lease.fence + 1,
        }
    )
    wrong = db.harness([response()])
    assert (await wrong.run()).reason == RuntimeReason.AUTHORITY_DENIED
    assert not wrong.transport.calls and not await db.reservations()
    db.binding = binding.model_copy(
        update={
            "resource_lease_id": lease.id,
            "resource_lease_fence": lease.fence,
        }
    )
    h = db.harness([response(), response(candidate="Lease-bound candidate")])
    h.runtime = replace(
        h.runtime,
        tools=replace(
            h.runtime.tools,
            authorizations=PostgresToolAuthorizationFactory(sessions, require_resource_lease=True),
        ),
    )
    assert (await h.run()).reason == RuntimeReason.CANDIDATE
    assert len(h.tool.executions) == 1

    # A resource fence can change without changing the governance epoch.
    # No subsequent external dispatch is permitted.
    if stop_phase == "provider":
        db.binding = db.binding.model_copy(update={"run_id": uuid4()})
        h = db.harness([response()])

        async def invalidate():
            await portfolio.configure(version=1)

        h.transport.callback = invalidate
        assert (await h.run()).reason == RuntimeReason.AUTHORITY_DENIED
        assert len(h.transport.calls) == 1 and not h.tool.executions
    else:
        request = portfolio.authority.request()
        store = PostgresAuthorizationStore(
            sessions,
            authenticated_principal=db.binding.principal,
            operation_id=uuid4(),
            runtime_facts_resolver=portfolio.authority.runtime,
            execution_fence=ResourceLeaseFence(db.binding),
        )
        gateway = GatewayAuthorizer(store)
        authorization = await gateway.authorize(request)
        permit = authorization.permit
        assert permit is not None
        if stop_phase == "permit_poll":
            assert await gateway.claim_for_execution(request, permit)
            assert await store.execution_current(permit)
        await portfolio.configure(version=1)
        assert not await gateway.claim_for_execution(request, permit)
        assert not await store.execution_current(permit)
        assert (await gateway.authorize(request)).permit is None

    invalid = db.harness([response()])
    assert (await invalid.run()).reason == RuntimeReason.AUTHORITY_DENIED
    assert not invalid.transport.calls and not invalid.vault.calls
