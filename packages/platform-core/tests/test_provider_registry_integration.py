"""Disposable PostgreSQL provider administration with controlled probe transport."""

import asyncio
import json
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.main import create_app
from aeo_contracts.governance import contract_digest
from aeo_contracts.missions import MissionState
from aeo_contracts.providers import ProviderProfile
from aeo_platform.authority import AuthorityError, database_clock, effective_epoch, lock_authority
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.db import get_session
from aeo_platform.models import IdempotencyKey
from aeo_platform.provider_models import (
    ProviderCurrent,
    ProviderGrantRecord,
    ProviderProbeAttempt,
    ProviderProfileVersion,
)
from aeo_platform.provider_probe import PROBE_FUNCTION, PROBE_MARKER, ProviderProbe
from aeo_platform.provider_registry import (
    AuthorizedProbeRunner,
    PostgresProviderRegistry,
    get_provider,
    publish_invocation_grant,
    publish_provider,
    revoke_provider,
)
from aeo_platform.provider_transport import ProbeHTTPResponse
from aeo_platform.runtime_authority import (
    LiveRuntimePolicySource,
    PostgresRuntimeAuthority,
    RuntimeDenied,
)
from httpx import ASGITransport, AsyncClient
from runtime_test_fixtures import FakeDNS, FakeTransport, FakeVault, configuration
from test_authority_integration import GovernanceGate, authority  # noqa: F401
from test_missions_integration import ledger  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Disposable DB required"
)


def probe_response():
    return ProbeHTTPResponse(
        status=200,
        body=json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "fixture",
                                    "type": "function",
                                    "function": {
                                        "name": PROBE_FUNCTION,
                                        "arguments": json.dumps({"marker": PROBE_MARKER}),
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        ).encode(),
    )


@pytest.fixture
async def registry(authority):  # noqa: F811
    await authority.provision()
    profile = ProviderProfile(
        tenant_id=authority.tenant,
        id="fixture-provider",
        version=1,
        model="fixture-model",
        base_url_secret_ref="secret://fixture/base_url",
        api_key_secret_ref="secret://fixture/key",
        outbound_hosts_allowlist=("provider.example",),
        timeout_seconds=10,
    )
    sessions = authority.ledger.sessions
    transport = FakeTransport([probe_response()])
    runner = AuthorizedProbeRunner(
        sessions,
        ProviderProbe(FakeVault(authority.tenant), FakeDNS(), transport),
        frozenset({contract_digest(profile)}),
    )
    try:
        yield authority, profile, runner, transport
    finally:
        async with sessions() as session, session.begin():
            await session.execute(
                IdempotencyKey.__table__.delete().where(
                    IdempotencyKey.tenant_id == authority.tenant
                )
            )
            for model in (
                ProviderGrantRecord,
                ProviderProbeAttempt,
                ProviderCurrent,
                ProviderProfileVersion,
            ):
                await session.execute(
                    model.__table__.delete().where(model.tenant_id == authority.tenant)
                )


async def test_provider_registry_masks_and_fences_versions(registry):
    a, profile, runner, transport = registry
    with pytest.raises(AuthorityError):
        await a.run(publish_provider, actor=a.reviewers[0], profile=profile, expected_version=0)
    created = await a.run(publish_provider, actor=a.owner, profile=profile, expected_version=0)
    assert "secret://" not in json.dumps(created)
    with pytest.raises(AuthorityError):
        await a.run(get_provider, actor=a.reviewers[0], provider_id=profile.id)
    key = uuid4()
    one, two = await asyncio.gather(
        *(
            runner.run(actor=a.owner, provider_id=profile.id, version=1, operation_id=key)
            for _ in range(2)
        )
    )
    assert len(transport.calls) == 1
    assert {one["state"], two["state"]} <= {"completed", "dispatch_uncertain"}
    replay = await runner.run(actor=a.owner, provider_id=profile.id, version=1, operation_id=key)
    assert replay["result"]["reason"] == "verified"
    with pytest.raises(AuthorityError):
        await runner.run(actor=a.owner, provider_id=profile.id, version=1, operation_id=uuid4())
    revised = profile.model_copy(update={"version": 2})
    with pytest.raises(AuthorityError):
        await a.run(publish_provider, actor=a.owner, profile=revised, expected_version=0)
    current = await a.run(publish_provider, actor=a.owner, profile=revised, expected_version=1)
    assert current["last_probe"] is None
    with pytest.raises(AuthorityError):
        await runner.run(actor=a.owner, provider_id=profile.id, version=2, operation_id=uuid4())
    revoked = await a.run(
        revoke_provider, actor=a.owner, provider_id=profile.id, expected_version=2
    )
    assert revoked["revoked"]


async def test_durable_grant_is_used_by_live_runtime_and_revocation_blocks(registry):
    a, profile, runner, _ = registry
    await a.run(publish_provider, actor=a.owner, profile=profile, expected_version=0)
    await runner.run(actor=a.owner, provider_id=profile.id, version=1, operation_id=uuid4())
    a.ledger.gate = GovernanceGate(a.proposed)
    mission = (await a.ledger.create()).mission
    for state in (MissionState.ELIGIBILITY_CHECK, MissionState.APPROVED):
        mission = (await a.ledger.transition(mission, state)).mission
    async with a.ledger.sessions() as session, session.begin():
        global_row, local = await lock_authority(session, a.tenant)
        now = await database_clock(session)
        binding, provider, _ = configuration(
            mission,
            authority_epoch=effective_epoch(global_row, local),
            expires_at=min(now + timedelta(seconds=60), mission.warrant.expires_at),
            max_model_requests=4,
            max_steps=5,
            max_elapsed_seconds=60,
        )
    assert provider.profile == profile
    grant = provider.grant
    with pytest.raises(AuthorityError):
        await a.run(
            publish_invocation_grant,
            actor=a.owner,
            provider_id=profile.id,
            grant=grant.model_copy(update={"principal_id": uuid4()}),
        )
    recorded = await a.run(
        publish_invocation_grant, actor=a.owner, provider_id=profile.id, grant=grant
    )
    assert recorded == await a.run(
        publish_invocation_grant, actor=a.owner, provider_id=profile.id, grant=grant
    )
    for state in (MissionState.RESERVING, MissionState.PLANNING, MissionState.EXECUTING):
        mission = (await a.ledger.transition(mission, state)).mission
    live = PostgresRuntimeAuthority(
        a.ledger.sessions,
        LiveRuntimePolicySource(load_runtime_snapshot, PostgresProviderRegistry()),
    )
    assert (await live.check(binding)).provider.grant == grant
    with pytest.raises(RuntimeDenied):
        await live.check(binding.model_copy(update={"asset_id": uuid4()}))
    await a.run(revoke_provider, actor=a.owner, provider_id=profile.id, expected_version=1)
    with pytest.raises(RuntimeDenied):
        await live.check(binding)


async def test_real_provider_http_admin_cas_and_probe_replay(registry):
    a, profile, runner, transport = registry
    app = create_app()
    access = AccessContext(a.tenant, a.owner.id)
    app.dependency_overrides[get_access_context] = lambda: access

    async def session():
        async with a.ledger.sessions() as value:
            yield value

    app.dependency_overrides[get_session] = session
    payload = profile.model_dump(mode="json")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        access = AccessContext(a.tenant, a.reviewers[0].id)
        assert (await client.get("/v1/providers")).status_code == 403
        access = AccessContext(a.tenant, a.owner.id)
        key = {"Idempotency-Key": str(uuid4())}
        created = await client.post("/v1/providers", json=payload, headers=key)
        assert created.status_code == 200, created.text
        assert "secret://" not in created.text
        assert (await client.post("/v1/providers", json=payload, headers=key)).headers[
            "Idempotency-Replayed"
        ] == "true"
        key = {"Idempotency-Key": str(uuid4())}
        body = {"provider_id": profile.id, "version": 1}
        assert (await client.post("/v1/providers/test", json=body, headers=key)).status_code == 503
        app.state.provider_probe_runner = runner
        probe = await client.post("/v1/providers/test", json=body, headers=key)
        assert probe.status_code == 200 and probe.json()["result"]["reason"] == "verified"
        assert (
            await client.post("/v1/providers/test", json=body, headers=key)
        ).json() == probe.json()
        assert len(transport.calls) == 1
        path = f"/v1/providers/{profile.id}"
        assert (
            await client.patch(
                path,
                json={**payload, "version": 2},
                headers={"Idempotency-Key": str(uuid4()), "If-Match": '"0"'},
            )
        ).status_code in (412, 422)
        assert (
            await client.post(
                path + "/revoke", headers={"Idempotency-Key": str(uuid4()), "If-Match": '"1"'}
            )
        ).json()["revoked"]
