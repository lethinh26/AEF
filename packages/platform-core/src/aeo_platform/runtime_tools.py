"""Native tool dispatcher: validate actual arguments, authorize and claim, then execute."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid5

from aeo_contracts.governance import (
    ActionKind,
    ActionPermit,
    ActionRequest,
    ActionTarget,
    DecisionOutcome,
    Environment,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.runtime import RuntimeBinding, RuntimeReason, RuntimeToolOutput
from pydantic import BaseModel, ValidationError

from aeo_platform.runtime_authority import PostgresRuntimeAuthority, RuntimeAccess, RuntimeDenied
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_protocol import NativeCall, encode_document, scan_egress, sha256_bytes
from aeo_platform.runtime_tool_authority import (
    ToolAuthorizationFactory,
    ToolExecutionResult,
    ToolFactsAdapter,
)

_SUPPORTED = {ActionKind.READ_CODE, ActionKind.BRANCH_PATCH, ActionKind.RUN_TESTS}


class RuntimeTool(ToolFactsAdapter, Protocol):
    """Trusted installed tool adapter; not executable code supplied by model.

    prepare must resolve actual normalized arguments and canonical targets,
    register any required protected request facts for the durable PEP, and
    perform no side effects. execute must use the *same* validated arguments
    and claimed permit (no separate direct/unprotected execution route).
    """

    name: str
    description: str
    kind: ActionKind
    argument_model: type[BaseModel]

    async def prepare(
        self, binding: RuntimeBinding, access: RuntimeAccess, arguments: BaseModel
    ) -> ActionTarget: ...

    async def execute(
        self,
        request: ActionRequest,
        arguments: BaseModel,
        permit: ActionPermit,
        *,
        current: Callable[[], Awaitable[bool]],
    ) -> ToolExecutionResult: ...


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeToolRegistry:
    tools: tuple[RuntimeTool, ...] = field(repr=False)

    def __post_init__(self):
        import re

        if type(self.tools) is not tuple or len(self.tools) > 16:
            raise ValueError("Invalid runtime tool registry")
        names = set()
        for tool in self.tools:
            if (
                not isinstance(tool.name, str)
                or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", tool.name) is None
                or tool.name in names
                or tool.kind not in _SUPPORTED
                or not isinstance(tool.description, str)
                or not 1 <= len(tool.description) <= 512
                or not isinstance(tool.argument_model, type)
                or not issubclass(tool.argument_model, BaseModel)
                or tool.argument_model.model_config.get("extra") != "forbid"
                or not tool.argument_model.model_config.get("frozen")
            ):
                raise ValueError("Invalid registered runtime tool")
            names.add(tool.name)
            schema = tool.argument_model.model_json_schema()
            if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
                raise ValueError("Tool arguments require a closed object schema")
            scan_egress({"name": tool.name, "description": tool.description, "parameters": schema})

    def available(self, access: RuntimeAccess) -> tuple[RuntimeTool, ...]:
        warrant = access.mission.warrant
        if warrant is None:
            return ()
        allowed = set(warrant.scope.actions) & set(
            access.mission.spec.permissions.requested_actions
        ) - set(warrant.forbidden_actions) - set(access.mission.spec.constraints.forbidden_actions)
        return tuple(tool for tool in self.tools if tool.kind in allowed)

    def schemas(self, access: RuntimeAccess) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.argument_model.model_json_schema(),
                },
            }
            for tool in self.available(access)
        ]


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeToolGateway:
    registry: RuntimeToolRegistry
    authorizations: ToolAuthorizationFactory
    authority: PostgresRuntimeAuthority
    ledger: PostgresRuntimeLedger

    async def execute(
        self,
        binding: RuntimeBinding,
        access: RuntimeAccess,
        call: NativeCall,
        *,
        deny_only: bool = False,
    ) -> RuntimeToolOutput:
        # A parsed native proposal has a bounded protocol call ID even if the
        # tool is unavailable or its arguments are invalid. Record a closed
        # denial before returning; never hash or retain unvalidated arguments.
        call_digest = sha256_bytes(call.call_id.encode("ascii"))
        operation_id = uuid5(binding.run_id, "tool:" + call_digest)
        try:
            tool = next(
                (tool for tool in self.registry.available(access) if tool.name == call.name), None
            )
            if tool is None:
                raise RuntimeDenied(RuntimeReason.UNKNOWN_TOOL)
            scan_egress(call.arguments)
            try:
                # Strict schema validation before target resolution or permit acquisition.
                arguments = tool.argument_model.model_validate(call.arguments, strict=True)
                normalized = arguments.model_dump(mode="json")
                scan_egress(normalized)
                args_digest = digest_tool_arguments(normalized)
            except (ValidationError, TypeError, ValueError):
                raise RuntimeDenied(RuntimeReason.INVALID_TOOL_ARGUMENTS) from None
            if deny_only:
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
        except RuntimeDenied as error:
            await self.ledger.tool_trace(
                binding,
                operation_id=operation_id,
                phase="denied",
                args_digest=None,
                call_digest=call_digest,
                reason=error.reason,
            )
            raise
        await self.ledger.tool_trace(
            binding,
            operation_id=operation_id,
            phase="proposed",
            args_digest=args_digest,
            call_digest=call_digest,
        )
        decision_id = permit_id = None
        claimed = False
        settled = False
        authorization_session = None
        permit = None
        try:
            fresh = await self.authority.check(binding)
            if fresh.grant_digest != access.grant_digest or tool not in self.registry.available(
                fresh
            ):
                raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
            target = await tool.prepare(binding, fresh, arguments)
            warrant = fresh.mission.warrant
            if (
                not isinstance(target, ActionTarget)
                or warrant is None
                or target.kind != tool.kind
                or target.asset_id != binding.asset_id
                or target.environment != Environment.SANDBOX
                or target.args_digest != args_digest
                or target.base_commit != warrant.base_commit
            ):
                raise RuntimeDenied(RuntimeReason.INVALID_TOOL_ARGUMENTS)
            request = ActionRequest(
                principal=binding.principal,
                mission_id=binding.mission_id,
                goal_id=binding.goal_id,
                warrant_version=binding.warrant_version,
                plan_version=binding.plan_version,
                policy_version=binding.policy_version,
                target=target,
            )
            authorization_session = self.authorizations.open(
                binding, operation_id, request, arguments, tool
            )
            authorization = await authorization_session.authorizer.authorize(request)
            decision_id = authorization.decision.decision_id
            permit = authorization.permit
            if authorization.decision.outcome != DecisionOutcome.ALLOW or permit is None:
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            permit_id = permit.permit_id
            if (
                permit.binding.goal_version != binding.goal_version
                or permit.binding.authority_epoch != binding.authority_epoch
                or permit.binding.request_digest != contract_digest(request)
            ):
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            # Re-resolve actual target (canonical paths, preimages, artifact)
            # immediately before the durable claim. The real PEP also checks
            # actual filesystem isolation at the side-effect boundary.
            fresh = await self.authority.check(binding)
            if fresh.grant_digest != access.grant_digest:
                raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
            if (
                await tool.prepare(binding, fresh, arguments) != target
                or digest_tool_arguments(arguments.model_dump(mode="json")) != args_digest
            ):
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            if not await authorization_session.authorizer.claim_for_execution(request, permit):
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            claimed = True
            await self.ledger.tool_trace(
                binding,
                operation_id=operation_id,
                phase="claimed",
                args_digest=args_digest,
                call_digest=call_digest,
                decision_id=decision_id,
                permit_id=permit_id,
            )
            if (
                datetime.now(UTC) >= permit.expires_at
                or digest_tool_arguments(arguments.model_dump(mode="json")) != args_digest
            ):
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            if not await authorization_session.current(permit):
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            timeout = min(
                await authorization_session.execution_timeout(permit),
                (fresh.deadline - datetime.now(UTC)).total_seconds(),
            )
            if timeout <= 0:
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED)
            started_at = time.monotonic()
            async with asyncio.timeout(timeout):
                execution = await tool.execute(
                    request,
                    arguments,
                    permit,
                    current=lambda: authorization_session.current(permit),
                )
            execution = ToolExecutionResult.model_validate(execution.model_dump(mode="python"))
            result = execution.output
            result_digest = sha256_bytes(encode_document(result.model_dump(mode="json")))
            overrun = await authorization_session.complete(
                permit,
                execution,
                elapsed=time.monotonic() - started_at,
                result_digest=result_digest,
            )
            settled = True
            if overrun:
                raise RuntimeDenied(RuntimeReason.BUDGET_OVERRUN)
            if result.data_class not in fresh.provider.grant.allowed_data_classes or (
                fresh.asset_data_class.value == "internal" and result.data_class.value == "public"
            ):
                raise RuntimeDenied(RuntimeReason.EGRESS_DENIED)
            scan_egress(result.content)
            if len(result.content.encode("utf-8")) > 16384:
                raise RuntimeDenied(RuntimeReason.EGRESS_DENIED)
            await self.ledger.tool_trace(
                binding,
                operation_id=operation_id,
                phase="completed",
                args_digest=args_digest,
                call_digest=call_digest,
                decision_id=decision_id,
                permit_id=permit_id,
                result_digest=result_digest,
            )
            return result
        except RuntimeDenied as error:
            if claimed and not settled and authorization_session is not None and permit is not None:
                await authorization_session.uncertain(permit)
            await self.ledger.tool_trace(
                binding,
                operation_id=operation_id,
                phase="completed" if settled else ("uncertain" if claimed else "denied"),
                args_digest=args_digest,
                call_digest=call_digest,
                decision_id=decision_id,
                permit_id=permit_id,
                reason=error.reason,
            )
            raise
        except asyncio.CancelledError:
            if claimed and not settled and authorization_session is not None and permit is not None:
                try:
                    async with asyncio.timeout(10):
                        await authorization_session.uncertain(permit)
                except Exception:
                    pass
            raise
        except Exception:
            if claimed and not settled and authorization_session is not None and permit is not None:
                await authorization_session.uncertain(permit)
            await self.ledger.tool_trace(
                binding,
                operation_id=operation_id,
                phase="uncertain" if claimed else "denied",
                args_digest=args_digest,
                call_digest=call_digest,
                decision_id=decision_id,
                permit_id=permit_id,
                reason=RuntimeReason.TOOL_FAILED,
            )
            raise RuntimeDenied(
                RuntimeReason.RECONCILIATION_REQUIRED if claimed else RuntimeReason.TOOL_FAILED
            ) from None
