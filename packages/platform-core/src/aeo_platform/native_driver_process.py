"""Bounded IPC adapter for one trusted native dialogue child.

No provider/tool execution, authority, recovery or credential custody here.
The supervisor must independently validate every action against its trusted
boundary and authorize each external effect. An observed exit alone does not
establish that replay is safe.
"""

import asyncio
import os
import re
import struct
import sys
from pathlib import Path
from uuid import uuid4

from aeo_contracts.runtime import RuntimeTask, RuntimeToolOutput

from aeo_platform.native_driver_child import (
    MAX_FRAME_BYTES,
    decode,
    frame,
    valid_digest,
    valid_generation,
)
from aeo_platform.runtime_boundaries import (
    BoundaryCall,
    BoundaryPhase,
    RuntimeBoundary,
    task_digest,
)
from aeo_platform.runtime_protocol import SYSTEM, encode_document, scan_egress, sha256_bytes


class DriverError(Exception):
    """Bounded diagnostic; never includes IPC material."""


class DriverProtocolError(DriverError):
    def __init__(self):
        super().__init__("native_driver_protocol_error")


class DriverTimeout(DriverError):
    def __init__(self):
        super().__init__("native_driver_timeout")


class DriverExited(DriverError):
    """Only an actual observed OS exit, never a failed protocol/timeout."""

    def __init__(self, generation: str, returncode: int):
        self.generation = generation
        self.returncode = returncode
        super().__init__("native_driver_exited")


def _startup(config, boundary):
    if type(config) is not dict or set(config) != {"task", "model", "max_output_tokens", "schemas"}:
        raise ValueError("driver config")
    if not isinstance(boundary, RuntimeBoundary):
        raise ValueError("driver boundary")
    boundary = RuntimeBoundary.model_validate(boundary.model_dump(mode="python"))
    task = RuntimeTask.model_validate(config["task"])
    if (
        type(config["task"]) is not dict
        or task.data_class.value not in ("public", "internal")
        or type(config["model"]) is not str
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,199}", config["model"]) is None
        or type(config["max_output_tokens"]) is not int
        or not 1 <= config["max_output_tokens"] <= 4096
        or type(config["schemas"]) is not list
        or len(config["schemas"]) > 16
        or not all(type(item) is dict for item in config["schemas"])
        or task_digest(task) != boundary.task_digest
        or sha256_bytes(encode_document(config["schemas"])) != boundary.schema_digest
        or sha256_bytes(SYSTEM.encode("utf-8")) != boundary.system_digest
    ):
        raise ValueError("driver config pins")
    config = {**config, "task": task.model_dump(mode="json")}
    scan_egress(config)
    material = {
        "config": config,
        "boundary": boundary.model_dump(mode="json"),
        "system": SYSTEM,
    }
    return material, boundary


class NativeDriverProcess:
    """One generation, one child, serialized command/response exchange."""

    def __init__(self, process, generation, timeout_seconds, boundary):
        self._process = process
        self._generation = generation
        self._timeout = timeout_seconds
        self._sequence = 0
        self._lock = asyncio.Lock()
        self._failure = None
        self._phase = boundary.phase
        self._steps = boundary.steps
        self._requests = boundary.requests
        self._pending = boundary.pending
        self._candidate = boundary.candidate_completion_digest

    @classmethod
    async def start(
        cls,
        config: dict,
        boundary: RuntimeBoundary,
        *,
        generation: str | None = None,
        timeout_seconds: float = 5.0,
    ) -> "NativeDriverProcess":
        generation = uuid4().hex if generation is None else generation
        try:
            if (
                not valid_generation(generation)
                or type(timeout_seconds) not in (int, float)
                or not 0 < timeout_seconds <= 30
            ):
                raise ValueError("driver generation or timeout")
            material, boundary = _startup(config, boundary)
            # Check the complete startup frame before spawning.
            startup_frame = frame(
                {"generation": generation, "sequence": 0, "op": "start", "payload": material}
            )
            # Own an isolated JSON snapshot before the first await: caller
            # mutations of the config's nested lists/dicts cannot change pins.
            material = decode(startup_frame[4:])["payload"]
            executable = Path(sys.executable).resolve(strict=True)
            root = Path(__file__).resolve(strict=True).parent
            script = (root / "native_driver_child.py").resolve(strict=True)
            if script.parent != root or not executable.is_file() or not script.is_file():
                raise ValueError("trusted driver paths")
        except Exception:
            raise DriverProtocolError() from None
        # No PATH, Python import hooks, app environment, DB URL, or provider
        # secrets. Windows needs SystemRoot for OS loader support.
        environment = {}
        if os.name == "nt" and "SystemRoot" in os.environ:
            environment["SystemRoot"] = os.environ["SystemRoot"]
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                str(executable),
                "-I",
                "-S",
                "-B",
                "-u",
                str(script),
                cwd=str(root),
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                close_fds=True,
            )
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                process = await asyncio.shield(spawn)
        except TimeoutError:
            # Do not abandon an OS launch that may already have created a
            # child. asyncio's subprocess cancellation closes its transport.
            spawn.cancel()
            try:
                process = await spawn
            except (asyncio.CancelledError, Exception):
                pass
            else:
                await cls(process, generation, timeout_seconds, boundary)._terminate()
            raise DriverTimeout() from None
        except asyncio.CancelledError:
            # Once OS launch starts, take custody of the exact returned process
            # even if the caller cancels. Never enumerate unrelated processes.
            try:
                process = await spawn
            except Exception:
                raise asyncio.CancelledError from None
            driver = cls(process, generation, timeout_seconds, boundary)
            await driver._terminate()
            raise
        except Exception:
            raise DriverProtocolError() from None
        driver = cls(process, generation, timeout_seconds, boundary)
        async with driver._lock:
            await driver._exchange("start", material)
        return driver

    @property
    def generation(self) -> str:
        return self._generation

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    async def _observed_exit(self):
        try:
            code = await asyncio.wait_for(self._process.wait(), self._timeout)
        except TimeoutError:
            raise DriverProtocolError() from None
        if type(code) is not int:
            raise DriverProtocolError()
        return DriverExited(self.generation, code)

    async def _terminate(self) -> int:
        if self.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                # The exact owned child may have exited in the meantime.
                pass
        try:
            # Drain the owned pipes after kill so a paused stdout transport
            # cannot prevent wait() from observing process termination.
            await asyncio.wait_for(self._process.communicate(), self._timeout)
            code = await asyncio.wait_for(self._process.wait(), self._timeout)
        except TimeoutError:
            raise DriverProtocolError() from None
        if type(code) is not int:
            raise DriverProtocolError()
        return code

    async def _poison(self, failure):
        self._failure = failure
        await self._terminate()

    async def _read_response(self):
        try:
            header = await self._process.stdout.readexactly(4)
        except asyncio.IncompleteReadError as error:
            if error.partial:
                raise DriverProtocolError() from None
            raise await self._observed_exit() from None
        (size,) = struct.unpack("!I", header)
        if not 0 < size <= MAX_FRAME_BYTES:
            raise DriverProtocolError()
        try:
            body = await self._process.stdout.readexactly(size)
            value = decode(body)
        except Exception:
            raise DriverProtocolError() from None
        if (
            type(value) is not dict
            or set(value) != {"generation", "sequence", "ok", "payload"}
            or value["generation"] != self.generation
            or type(value["sequence"]) is not int
            or value["sequence"] != self._sequence
            or value["ok"] is not True
        ):
            raise DriverProtocolError()
        return value["payload"]

    async def _exchange(self, op, payload):
        """Requires the instance lock. Poison on protocol error or timeout."""
        if self._failure is not None:
            raise self._failure
        if self.returncode is not None:
            raise DriverExited(self.generation, self.returncode)
        try:
            data = frame(
                {
                    "generation": self.generation,
                    "sequence": self._sequence,
                    "op": op,
                    "payload": payload,
                }
            )
            async with asyncio.timeout(self._timeout):
                try:
                    self._process.stdin.write(data)
                    await self._process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    raise await self._observed_exit() from None
                result = await self._read_response()
            if op != "next_action" and result is not None:
                raise DriverProtocolError()
            self._sequence += 1
            return result
        except DriverExited:
            raise
        except TimeoutError:
            failure = DriverTimeout()
            await self._poison(failure)
            raise failure from None
        except asyncio.CancelledError:
            await self._poison(DriverProtocolError())
            raise
        except Exception:
            failure = DriverProtocolError()
            await self._poison(failure)
            raise failure from None

    async def next_action(self) -> dict:
        async with self._lock:
            value = await self._exchange("next_action", None)
            try:
                field = {
                    BoundaryPhase.PROVIDER_READY: "document",
                    BoundaryPhase.TOOL_READY: "call",
                    BoundaryPhase.CANDIDATE_READY: "candidate_digest",
                }[self._phase]
                if (
                    type(value) is not dict
                    or set(value) != {"generation", "phase", "steps", "requests", field}
                    or value["generation"] != self.generation
                    or value["phase"] != self._phase.value
                    or type(value["steps"]) is not int
                    or value["steps"] != self._steps
                    or type(value["requests"]) is not int
                    or value["requests"] != self._requests
                ):
                    raise ValueError("driver cursor")
                if field == "document":
                    if type(value[field]) is not dict:
                        raise ValueError("driver document")
                    scan_egress(value[field])
                elif field == "call":
                    if encode_document(value[field]) != encode_document(
                        self._pending.model_dump(mode="json")
                    ):
                        raise ValueError("driver call")
                elif value[field] != self._candidate:
                    raise ValueError("driver candidate")
            except Exception:
                failure = DriverProtocolError()
                await self._poison(failure)
                raise failure from None
            return value

    async def provider_result(
        self, call: BoundaryCall | None = None, candidate_digest: str | None = None
    ):
        async with self._lock:
            try:
                if (
                    self._phase is not BoundaryPhase.PROVIDER_READY
                    or (call is None) == (candidate_digest is None)
                    or (call is not None and not isinstance(call, BoundaryCall))
                    or (candidate_digest is not None and not valid_digest(candidate_digest))
                ):
                    raise ValueError("driver provider transition")
                call = (
                    BoundaryCall.model_validate(call.model_dump(mode="python"))
                    if call is not None
                    else None
                )
                payload = {
                    "call": call.model_dump(mode="json") if call is not None else None,
                    "candidate_digest": candidate_digest,
                }
            except Exception:
                failure = DriverProtocolError()
                await self._poison(failure)
                raise failure from None
            await self._exchange("provider_result", payload)
            self._requests += 1
            self._steps += 1
            self._pending = call
            self._candidate = candidate_digest
            self._phase = (
                BoundaryPhase.TOOL_READY if call is not None else BoundaryPhase.CANDIDATE_READY
            )

    async def tool_result(self, result: RuntimeToolOutput):
        async with self._lock:
            try:
                if self._phase is not BoundaryPhase.TOOL_READY or not isinstance(
                    result, RuntimeToolOutput
                ):
                    raise ValueError("driver tool transition")
                payload = RuntimeToolOutput.model_validate(
                    result.model_dump(mode="python")
                ).model_dump(mode="json")
                scan_egress(payload)
            except Exception:
                failure = DriverProtocolError()
                await self._poison(failure)
                raise failure from None
            await self._exchange("tool_result", payload)
            self._steps += 1
            self._pending = None
            self._phase = BoundaryPhase.PROVIDER_READY

    async def kill(self) -> int:
        """Terminate and observe only this owned child; no implicit restart."""
        async with self._lock:
            return await self._terminate()

    async def close(self) -> int:
        """Request orderly exit or return the already observed exit code."""
        async with self._lock:
            if self._failure is not None or self.returncode is not None:
                return await self._terminate()
            try:
                await self._exchange("close", None)
                return (await self._observed_exit()).returncode
            except DriverExited as error:
                return error.returncode
            except DriverError as error:
                await self._poison(error)
                raise
            except asyncio.CancelledError:
                await self._poison(DriverProtocolError())
                raise
