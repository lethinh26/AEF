"""Production native-runtime composition; no implicit grants or tools."""

from aeo_contracts.runtime import MAX_REQUEST_BYTES
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.native_runtime import NativeRuntime
from aeo_platform.provider_probe import SecretResolver
from aeo_platform.provider_transport import PinnedHTTPSTransport, SystemDNSResolver
from aeo_platform.runtime_authority import (
    LiveRuntimePolicySource,
    PostgresRuntimeAuthority,
    ProviderGrantSource,
    TenantProviderBroker,
)
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_tool_authority import PostgresToolAuthorizationFactory
from aeo_platform.runtime_tools import RuntimeTool, RuntimeToolGateway, RuntimeToolRegistry


def create_native_runtime(
    sessions: async_sessionmaker[AsyncSession],
    *,
    provider_grants: ProviderGrantSource,
    secret_resolver: SecretResolver,
    registered_tools: tuple[RuntimeTool, ...],
) -> NativeRuntime:
    """Install trusted adapters at worker startup, never from a model response.

    Construction performs no network calls. The scheduler supplies the authenticated
    RuntimeBinding and classified task when invoking the service.
    """
    authority = PostgresRuntimeAuthority(
        sessions,
        LiveRuntimePolicySource(load_runtime_snapshot, provider_grants, require_resource_lease=True),
    )
    ledger = PostgresRuntimeLedger(sessions, authority)
    return NativeRuntime(
        authority=authority,
        broker=TenantProviderBroker(authority, secret_resolver, SystemDNSResolver()),
        ledger=ledger,
        tools=RuntimeToolGateway(
            RuntimeToolRegistry(registered_tools),
            PostgresToolAuthorizationFactory(sessions, require_resource_lease=True),
            authority,
            ledger,
        ),
        transport=PinnedHTTPSTransport(max_request_bytes=MAX_REQUEST_BYTES),
    )
