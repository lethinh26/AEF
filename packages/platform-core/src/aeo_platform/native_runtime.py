"""Bounded native Chat Completions loop with committed budget and tool PEP."""

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from aeo_contracts.governance import DataClass, digest_tool_arguments
from aeo_contracts.runtime import (
    MAX_TURNS,
    RuntimeBinding,
    RuntimeOutcome,
    RuntimeReason,
    RuntimeTask,
)

from aeo_platform.provider_transport import ProbeTransport, ProviderFailure
from aeo_platform.runtime_authority import (
    PostgresRuntimeAuthority,
    RuntimeAccess,
    RuntimeDenied,
    TenantProviderBroker,
)
from aeo_platform.runtime_boundaries import (
    BoundaryCall,
    BoundaryExchange,
    BoundaryPhase,
    RuntimeBoundary,
    RuntimeBoundarySink,
    completion_digest,
    task_digest,
)
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_protocol import (
    SYSTEM,
    NativeCompletion,
    encode_document,
    extract_usage,
    native_document,
    native_exchange_messages,
    parse_completion,
    parse_document,
    scan_egress,
    sha256_bytes,
)
from aeo_platform.runtime_tools import RuntimeToolGateway


@dataclass(slots=True)
class _Counters:
    requests: int = 0
    steps: int = 0


@dataclass(frozen=True, slots=True, repr=False)
class NativeRuntime:
    authority: PostgresRuntimeAuthority
    broker: TenantProviderBroker
    ledger: PostgresRuntimeLedger
    tools: RuntimeToolGateway
    transport: ProbeTransport
    boundaries: RuntimeBoundarySink | None = None

    async def run(self, binding: RuntimeBinding, task: RuntimeTask) -> RuntimeOutcome:
        """Called only by the trusted scheduler. Result is transient candidate or stop.

        No automatic retry/resume, provider fallback, approval or delivery.
        Durable request operation IDs and tool intent records prohibit replay.
        """
        counters = _Counters()
        try:
            binding = RuntimeBinding.model_validate(binding.model_dump(mode="python"))
            task = RuntimeTask.model_validate(task.model_dump(mode="python"))
        except Exception:
            raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED) from None

        def outcome(reason, candidate=None):
            return RuntimeOutcome(
                run_id=binding.run_id,
                reason=reason,
                requests=counters.requests,
                steps=counters.steps,
                candidate=candidate,
            )

        try:
            async with asyncio.timeout(30):
                initial = await self.authority.check(binding)
            remaining = (initial.deadline - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                return outcome(RuntimeReason.TIMEOUT)
            grant = initial.provider.grant
            resources = initial.mission.spec.resources
            max_requests = min(MAX_TURNS, grant.max_model_requests, resources.max_model_requests)
            max_steps = min(128, grant.max_steps, resources.max_steps)
            if task.data_class not in grant.allowed_data_classes or (
                initial.asset_data_class == DataClass.INTERNAL
                and task.data_class == DataClass.PUBLIC
            ):
                return outcome(RuntimeReason.EGRESS_DENIED)
            messages = [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": task.context},
            ]
            scan_egress(messages)
            seen_ids: set[str] = set()
            seen_proposals: set[str] = set()
            history: list[BoundaryExchange] = []
            task_pin = task_digest(task)
            system_pin = sha256_bytes(SYSTEM.encode("utf-8"))
            schema_pin = None

            def boundary(phase, *, pending=None, candidate=None):
                return RuntimeBoundary(
                    phase=phase,
                    requests=counters.requests,
                    steps=counters.steps,
                    task_digest=task_pin,
                    system_digest=system_pin,
                    schema_digest=schema_pin,
                    history=tuple(history),
                    pending=pending,
                    candidate_completion_digest=candidate,
                )

            # The deadline starts from the real persisted mission start, not
            # from a model response or a restarted runtime's local clock.
            async with asyncio.timeout(remaining):
                while counters.requests < max_requests and counters.steps < max_steps:
                    access = await self.authority.check(binding)
                    if access.grant_digest != initial.grant_digest:
                        return outcome(RuntimeReason.AUTHORITY_DENIED)
                    profile = access.provider.profile
                    schemas = self.tools.registry.schemas(access)
                    current_schema_pin = sha256_bytes(encode_document(schemas))
                    if schema_pin is not None and schema_pin != current_schema_pin:
                        return outcome(RuntimeReason.AUTHORITY_DENIED)
                    schema_pin = current_schema_pin
                    document = native_document(
                        profile.model, messages, grant.max_output_tokens, schemas
                    )
                    scan_egress(document)
                    body = encode_document(document)
                    # A conservative byte ceiling + framing margin is not an
                    # exact tokenizer estimate. Actual reported token overrun
                    # stops the run; trusted operator pricing remains required.
                    token_upper_estimate = len(body) + 256 * (len(messages) + len(schemas) + 1)
                    if (
                        len(body) > grant.max_request_bytes
                        or token_upper_estimate > grant.max_input_tokens
                    ):
                        return outcome(RuntimeReason.LIMIT_REACHED)
                    answer = await self._invoke(
                        binding,
                        access,
                        document,
                        body,
                        counters,
                        initial_boundary=(
                            boundary(BoundaryPhase.PROVIDER_READY)
                            if self.boundaries is not None and counters.requests == 0
                            else None
                        ),
                    )
                    # A revoked/changed mission never consumes returned content.
                    access = await self.authority.check(binding)
                    if access.grant_digest != initial.grant_digest:
                        return outcome(RuntimeReason.AUTHORITY_DENIED)
                    if answer.candidate is not None:
                        if self.boundaries is not None:
                            await self.boundaries.record(
                                binding,
                                access,
                                boundary(
                                    BoundaryPhase.CANDIDATE_READY,
                                    candidate=completion_digest(answer),
                                ),
                            )
                        return outcome(RuntimeReason.CANDIDATE, answer.candidate)
                    call = answer.call
                    if call is None:
                        return outcome(RuntimeReason.INVALID_RESPONSE)
                    if counters.steps >= max_steps:
                        return outcome(RuntimeReason.LIMIT_REACHED)
                    if call.call_id in seen_ids:
                        return outcome(RuntimeReason.DUPLICATE_CALL)
                    proposal = digest_tool_arguments(
                        {"name": call.name, "arguments": call.arguments}
                    )
                    if proposal in seen_proposals:
                        return outcome(RuntimeReason.NO_PROGRESS)
                    seen_ids.add(call.call_id)
                    seen_proposals.add(proposal)
                    if self.boundaries is not None and self._checkpointable_call(access, call):
                        await self.boundaries.record(
                            binding,
                            access,
                            boundary(
                                BoundaryPhase.TOOL_READY, pending=BoundaryCall.from_native(call)
                            ),
                        )
                    counters.steps += 1
                    result = await self.tools.execute(binding, access, call)
                    # Keep protocol roles and call IDs; never interpolate
                    # provider/tool output into privileged system instructions.
                    messages.extend(native_exchange_messages(call, result))
                    if self.boundaries is not None:
                        # The completed tool result must pass the same literal
                        # credential scan before becoming a protected artifact.
                        access = await self.authority.check(binding)
                        if access.grant_digest != initial.grant_digest:
                            return outcome(RuntimeReason.AUTHORITY_DENIED)
                        credential_lease = await self.broker.acquire(binding, access)
                        scan_egress(
                            messages, known_values=(credential_lease.credential.get_secret_value(),)
                        )
                        del credential_lease
                        history.append(
                            BoundaryExchange(call=BoundaryCall.from_native(call), result=result)
                        )
                        await self.boundaries.record(
                            binding, access, boundary(BoundaryPhase.PROVIDER_READY)
                        )
                return outcome(RuntimeReason.LIMIT_REACHED)
        except RuntimeDenied as error:
            return outcome(error.reason)
        except TimeoutError:
            return outcome(RuntimeReason.TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception:
            return outcome(RuntimeReason.RECONCILIATION_REQUIRED)

    def _checkpointable_call(self, access, call):
        # Screening is not authority. Unknown/malformed proposals still reach
        # the gateway's metadata-only denial audit, not a recovery artifact.
        tool = next(
            (tool for tool in self.tools.registry.available(access) if tool.name == call.name), None
        )
        if tool is None:
            return False
        try:
            normalized = tool.argument_model.model_validate(call.arguments, strict=True)
            scan_egress(normalized.model_dump(mode="json"))
        except (RuntimeDenied, ValueError, TypeError):
            return False
        return True

    async def _invoke(
        self,
        binding: RuntimeBinding,
        access: RuntimeAccess,
        document: dict,
        body: bytes,
        counters: _Counters,
        *,
        initial_boundary: RuntimeBoundary | None = None,
    ) -> NativeCompletion:
        grant, profile = access.provider.grant, access.provider.profile
        remaining = (access.deadline - datetime.now(UTC)).total_seconds()
        timeout = min(profile.timeout_seconds, 30, math.floor(remaining))
        if timeout < 1:
            raise RuntimeDenied(RuntimeReason.TIMEOUT)
        claim_attempted = False
        try:
            async with asyncio.timeout(timeout):
                lease = await self.broker.acquire(binding, access)
                # Match exact actual secret literal as well as common patterns.
                scan_egress(document, known_values=(lease.credential.get_secret_value(),))
                if initial_boundary is not None:
                    await self.boundaries.record(binding, access, initial_boundary)
                claim_attempted = True
                started = await self.ledger.start(
                    binding,
                    access,
                    turn=counters.requests + 1,
                    body_digest=sha256_bytes(body),
                    timeout_seconds=timeout,
                )
        except TimeoutError:
            # The database commit may have completed after timeout. No wire call
            # or automatic retry; the started hold must be reconciled.
            raise RuntimeDenied(
                RuntimeReason.RECONCILIATION_REQUIRED if claim_attempted else RuntimeReason.TIMEOUT
            ) from None
        counters.requests += 1
        counters.steps += 1
        start = time.monotonic()
        usage = response_digest = reported_model_digest = http_status = answer = None
        reason = None
        cancelled = False
        try:
            async with asyncio.timeout(timeout):
                current = await self.authority.check(binding)
                if current.grant_digest != access.grant_digest:
                    raise RuntimeDenied(RuntimeReason.AUTHORITY_DENIED)
                self.broker.validate_lease(lease, binding, current)
                remaining = min(
                    timeout - (time.monotonic() - start),
                    (current.deadline - datetime.now(UTC)).total_seconds(),
                    (lease.expires_at - datetime.now(UTC)).total_seconds(),
                )
                if remaining <= 0:
                    raise RuntimeDenied(RuntimeReason.TIMEOUT)
                response = await self.transport.post(
                    lease.target,
                    credential=lease.credential,
                    body=body,
                    timeout_seconds=remaining,
                    max_response_bytes=profile.max_response_bytes,
                )
                if type(response.status) is not int or not 200 <= response.status <= 599:
                    raise RuntimeDenied(RuntimeReason.INVALID_RESPONSE)
                http_status = response.status
                if http_status != 200:
                    raise RuntimeDenied(RuntimeReason.PROVIDER_FAILED)
                if (
                    type(response.body) is not bytes
                    or len(response.body) > profile.max_response_bytes
                ):
                    raise RuntimeDenied(RuntimeReason.INVALID_RESPONSE)
                response_digest = sha256_bytes(response.body)
                response_document = parse_document(response.body, profile.max_response_bytes)
                usage = extract_usage(response_document)
                if usage is not None and (
                    usage.prompt_tokens > grant.max_input_tokens
                    or usage.completion_tokens > grant.max_output_tokens
                ):
                    raise RuntimeDenied(RuntimeReason.BUDGET_OVERRUN)
                answer = parse_completion(response_document, requested_model=profile.model)
                reported_model_digest = answer.reported_model_digest
                if answer.call:
                    scan_egress(
                        {
                            "id": answer.call.call_id,
                            "name": answer.call.name,
                            "args": answer.call.arguments,
                        },
                        known_values=(lease.credential.get_secret_value(),),
                    )
                elif answer.candidate is not None:
                    scan_egress(
                        answer.candidate, known_values=(lease.credential.get_secret_value(),)
                    )
        except RuntimeDenied as error:
            reason = error.reason
        except TimeoutError:
            reason = RuntimeReason.TIMEOUT
        except asyncio.CancelledError:
            cancelled = True
            reason = RuntimeReason.CANCELLED
        except ProviderFailure as error:
            reason = (
                RuntimeReason.TIMEOUT
                if error.reason.value == "timeout"
                else RuntimeReason.PROVIDER_FAILED
            )
        except Exception:
            reason = RuntimeReason.PROVIDER_FAILED

        # A committed STARTED claim is never released based on timeout or
        # unknown outcome. Attempt conservative settlement even after cancel.
        # If this fails, retain the started hold for trusted reconciliation.
        try:
            async with asyncio.timeout(15):
                overrun = await self.ledger.settle(
                    binding,
                    access,
                    started,
                    usage=usage,
                    response_digest=response_digest,
                    elapsed_seconds=time.monotonic() - start,
                    reason=reason,
                    http_status=http_status,
                    reported_model_digest=reported_model_digest,
                    completion_digest=(
                        completion_digest(answer)
                        if self.boundaries is not None and reason is None and answer is not None
                        else None
                    ),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            if cancelled:
                raise asyncio.CancelledError from None
            raise RuntimeDenied(RuntimeReason.RECONCILIATION_REQUIRED) from None
        if cancelled:
            raise asyncio.CancelledError
        if overrun:
            raise RuntimeDenied(RuntimeReason.BUDGET_OVERRUN)
        if reason is not None or answer is None:
            raise RuntimeDenied(reason or RuntimeReason.INVALID_RESPONSE)
        return answer
