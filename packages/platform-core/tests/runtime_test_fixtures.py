"""Synthetic adapters only. No external network, provider or credentials."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from aeo_contracts.authority import RuntimeFacts
from aeo_contracts.budgets import BudgetUnits
from aeo_contracts.governance import (
    ActionFacts,
    ActionKind,
    ActionState,
    ActionTarget,
    AssetACL,
    Charter,
    DataClass,
    Environment,
    FrozenContract,
    PolicySnapshot,
    RiskClass,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import MissionState
from aeo_contracts.providers import ProbeReason, ProviderProbeResult, ProviderProfile
from aeo_contracts.runtime import (
    ApprovedProvider,
    InvocationGrant,
    RuntimeBinding,
    RuntimeReason,
    RuntimeTask,
    RuntimeToolOutput,
)
from aeo_platform.governance import GatewayAuthorizer
from aeo_platform.native_runtime import NativeRuntime
from aeo_platform.provider_transport import ProbeHTTPResponse
from aeo_platform.runtime_authority import (
    RuntimeDenied,
    TenantProviderBroker,
    validate_access,
)
from aeo_platform.runtime_ledger import StartedRequest
from aeo_platform.runtime_tool_authority import ToolExecutionResult
from aeo_platform.runtime_tools import RuntimeToolGateway, RuntimeToolRegistry
from mission_test_fixtures import sample_view, sample_warrant
from pydantic import SecretStr

KEY = "synthetic-only-value"
CONTEXT = "Inspect the approved fixture."
DIGEST = "sha256:" + "a" * 64


def make_snapshot(mission, *, controls=(), epoch=1):
    warrant, spec = mission.warrant, mission.spec
    return PolicySnapshot(
        policy_version=warrant.policy_version,
        authority_epoch=epoch,
        valid_until=datetime.now(UTC) + timedelta(seconds=30),
        authenticated_principal=warrant.principal,
        warrant=warrant,
        charter=Charter(
            tenant_id=spec.tenant_id,
            goal_id=spec.goal_id,
            goal_version=spec.goal_version,
            owner_id=spec.human_contact_id,
            organization_active=True,
            goal_active=True,
            owner_active=True,
            source_fresh=True,
            organization_scope=warrant.scope,
            goal_scope=warrant.scope,
        ),
        asset_acl=AssetACL(
            tenant_id=spec.tenant_id,
            asset_id=spec.target.asset_id,
            authorized_principals=(warrant.principal.id,),
            human_approvers=(spec.human_contact_id,),
            scope=warrant.scope,
            data_class=DataClass.INTERNAL,
            protected_paths=spec.constraints.protected_paths,
        ),
        controls=controls,
    )


def live_fixture_mission():
    now = datetime.now(UTC)
    view = sample_view(MissionState.EXECUTING)
    return view.model_copy(
        update={
            "started_at": now - timedelta(seconds=1),
            "created_at": now - timedelta(seconds=2),
            "updated_at": now,
            "warrant": sample_warrant(view.spec, now=now),
        }
    )


def configuration(mission=None, **grant_changes):
    mission = mission or live_fixture_mission()
    spec, warrant = mission.spec, mission.warrant
    profile = ProviderProfile(
        tenant_id=spec.tenant_id,
        id="fixture-provider",
        version=1,
        model="fixture-model",
        base_url_secret_ref="secret://fixture/base_url",
        api_key_secret_ref="secret://fixture/key",
        outbound_hosts_allowlist=("provider.example",),
        timeout_seconds=10,
    )
    probe = ProviderProbeResult(
        tenant_id=spec.tenant_id,
        profile_id=profile.id,
        profile_version=profile.version,
        tested_at=datetime.now(UTC),
        reason=ProbeReason.VERIFIED,
        http_status=200,
        native_tool_calls=True,
    )
    grant = InvocationGrant(
        **(
            {
                "tenant_id": spec.tenant_id,
                "mission_id": spec.id,
                "asset_id": spec.target.asset_id,
                "principal_id": warrant.principal.id,
                "profile_digest": contract_digest(profile),
                "authority_epoch": 1,
                "allowed_data_classes": (DataClass.INTERNAL,),
                "region": "fixture-region",
                "retention_policy_digest": DIGEST,
                "contract_approved": True,
                "expires_at": datetime.now(UTC) + timedelta(minutes=3),
                "max_cost_microusd_per_request": 1000,
                "input_price_microusd_per_million": 10000,
                "output_price_microusd_per_million": 10000,
                "max_input_tokens": 32000,
                "max_output_tokens": 128,
                "max_request_bytes": 32768,
                "max_model_requests": 4,
                "max_steps": 10,
                "max_elapsed_seconds": 120,
                "price_version": 1,
            }
            | grant_changes
        )
    )
    provider = ApprovedProvider(profile=profile, probe=probe, grant=grant)
    binding = RuntimeBinding(
        run_id=uuid4(),
        mission_id=spec.id,
        goal_id=spec.goal_id,
        goal_version=spec.goal_version,
        asset_id=spec.target.asset_id,
        principal=warrant.principal,
        plan_version=warrant.plan_version,
        warrant_version=warrant.version,
        policy_version=warrant.policy_version,
        authority_epoch=grant.authority_epoch,
        provider_id=profile.id,
        provider_version=profile.version,
        profile_digest=contract_digest(profile),
    )
    return binding, provider, mission


@dataclass(repr=False)
class FakeAuthority:
    mission: object
    provider: ApprovedProvider
    denied: bool = False
    controls: tuple = ()

    async def check(self, binding):
        if self.denied:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
        return validate_access(
            binding,
            self.mission,
            make_snapshot(self.mission, controls=self.controls),
            self.provider,
            now=datetime.now(UTC),
        )


@dataclass(repr=False)
class FakeVault:
    tenant_id: object
    calls: list = field(default_factory=list)

    async def resolve(self, tenant_id, reference):
        assert tenant_id == self.tenant_id
        self.calls.append((tenant_id, reference))
        return SecretStr("https://provider.example/v1" if reference.endswith("/base_url") else KEY)


class FakeDNS:
    async def resolve(self, hostname):
        assert hostname == "provider.example"
        return ("93.184.216.34",)


def response(
    *,
    name="read_fixture",
    arguments=None,
    call_id="call_fixture",
    candidate=None,
    usage=None,
    **choice,
):
    if candidate is None:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps({"path": "fixture.txt"})
                        if arguments is None
                        else arguments,
                    },
                }
            ],
        }
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": candidate}
        finish = "stop"
    return ProbeHTTPResponse(
        200,
        json.dumps(
            {
                "object": "chat.completion",
                "model": "fixture-model",
                "choices": [{"index": 0, "message": message, "finish_reason": finish, **choice}],
                "usage": usage
                if usage is not None
                else {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            }
        ).encode(),
    )


@dataclass(repr=False)
class FakeTransport:
    replies: list
    calls: list = field(default_factory=list)
    callback: object = None

    async def post(self, target, *, credential, body, timeout_seconds, max_response_bytes):
        assert target.ip == "93.184.216.34" and target.endpoint.hostname == "provider.example"
        assert credential.get_secret_value() == KEY
        assert KEY.encode() not in body
        self.calls.append(json.loads(body))
        if self.callback:
            await self.callback()
        result = self.replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


@dataclass(repr=False)
class FakeLedger:
    events: list = field(default_factory=list)
    denied: bool = False
    overrun: bool = False
    settle_failure: bool = False

    async def start(self, binding, access, *, turn, body_digest, timeout_seconds):
        if self.denied:
            raise RuntimeDenied(RuntimeReason.BUDGET_DENIED)
        self.events.append(("started", turn, body_digest))
        return StartedRequest(uuid4(), uuid4(), uuid4(), body_digest, timeout_seconds, 1000, turn)

    async def settle(self, binding, access, started, **kwargs):
        self.events.append(("settled", started.turn, kwargs))
        if self.settle_failure:
            raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED)
        return self.overrun

    async def tool_trace(self, binding, **kwargs):
        self.events.append(("tool", kwargs))


@dataclass(repr=False)
class FakeAtomicStore:
    """Actual GatewayAuthorizer evaluator/permit validation, fake atomic persistence."""

    mission: object
    deny: bool = False
    revoke_claim: bool = False
    commits: list = field(default_factory=list)
    claims: list = field(default_factory=list)

    async def load_action_state(self, request):
        return ActionState(
            snapshot=make_snapshot(self.mission),
            facts=ActionFacts(
                request_digest=contract_digest(request),
                risk=RiskClass.R0,
                tool_args_validated=True,
                canonical_paths_verified=True,
                sandbox_attested=True,
                data_policy_allowed=not self.deny,
                budget_available=True,
                lease_available=True,
                rate_available=True,
                evidence_ready=True,
                required_approvals=0,
            ),
        )

    async def commit_authorization(self, request, state, decision, permit):
        self.commits.append((request, decision, permit))
        return True

    async def claim_for_execution(self, request, permit):
        if self.revoke_claim or permit in self.claims:
            return False
        self.claims.append(permit)
        return True

    async def append_claim_denial(self, denial):
        pass


@dataclass(repr=False)
class FakeToolAuthorizations:
    store: FakeAtomicStore

    def open(self, binding, operation_id, request, arguments, adapter):
        return self

    @property
    def authorizer(self):
        return GatewayAuthorizer(self.store)

    async def current(self, permit):
        return permit in self.store.claims and not self.store.revoke_claim

    async def execution_timeout(self, permit):
        return 2.0

    async def complete(self, permit, result, *, elapsed, result_digest):
        return False

    async def uncertain(self, permit):
        pass


class ReadArgs(FrozenContract):
    path: str


@dataclass(repr=False)
class FixtureReadTool:
    name: str = "read_fixture"
    description: str = "Read a bounded fixture file."
    kind: ActionKind = ActionKind.READ_CODE
    argument_model: type = ReadArgs
    executions: list = field(default_factory=list)
    prepares: int = 0
    output: str = "Fixture content"
    change_target: bool = False

    async def prepare(self, binding, access, arguments):
        self.prepares += 1
        return ActionTarget(
            kind=self.kind,
            asset_id=binding.asset_id,
            environment=Environment.SANDBOX,
            args_digest=digest_tool_arguments(arguments.model_dump(mode="json")),
            base_commit=access.mission.warrant.base_commit,
            paths=(("other.txt" if self.change_target and self.prepares > 1 else arguments.path),),
        )

    async def resolve_facts(self, session, *, request, phase, arguments):
        now = datetime.now(UTC)
        return RuntimeFacts(
            request_digest=contract_digest(request),
            args_digest=digest_tool_arguments(arguments.model_dump(mode="json")),
            observed_at=now,
            expires_at=now + timedelta(seconds=20),
            risk=RiskClass.R0,
            tool_args_validated=True,
            canonical_paths_verified=arguments.path == "fixture.txt",
            sandbox_attested=True,
            data_policy_allowed=True,
            lease_available=True,
            rate_available=True,
            evidence_ready=True,
            reservation=BudgetUnits(cost_microusd=10, requests=1, steps=1, seconds=2),
        )

    async def execute(self, request, arguments, permit, *, current):
        assert await current()
        self.executions.append((request, permit))
        return ToolExecutionResult(
            output=RuntimeToolOutput(data_class=DataClass.INTERNAL, content=self.output),
            actual=BudgetUnits(cost_microusd=10, requests=1, steps=1, seconds=1),
            cost_measured=False,
        )


@dataclass(repr=False)
class Harness:
    binding: RuntimeBinding
    runtime: NativeRuntime
    authority: object
    ledger: object
    store: FakeAtomicStore
    tool: FixtureReadTool
    transport: FakeTransport
    vault: FakeVault

    async def run(self, context=CONTEXT, data_class=DataClass.INTERNAL):
        return await self.runtime.run(
            self.binding, RuntimeTask(data_class=data_class, context=context)
        )


def harness(
    replies,
    *,
    binding=None,
    provider=None,
    mission=None,
    authority=None,
    ledger=None,
    **grant_changes,
):
    if binding is None:
        binding, provider, mission = configuration(mission, **grant_changes)
    authority = authority or FakeAuthority(mission, provider)
    ledger = ledger or FakeLedger()
    store = FakeAtomicStore(mission)
    tool = FixtureReadTool()
    vault = FakeVault(binding.tenant_id)
    transport = FakeTransport(list(replies))
    gateway = RuntimeToolGateway(
        RuntimeToolRegistry((tool,)), FakeToolAuthorizations(store), authority, ledger
    )
    runtime = NativeRuntime(
        authority, TenantProviderBroker(authority, vault, FakeDNS()), ledger, gateway, transport
    )
    return Harness(binding, runtime, authority, ledger, store, tool, transport, vault)
