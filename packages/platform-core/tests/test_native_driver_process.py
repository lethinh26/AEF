"""Real trusted child processes; no source checkout or external services."""

import asyncio
from pathlib import Path

import pytest
from aeo_contracts.governance import DataClass
from aeo_contracts.runtime import RuntimeTask, RuntimeToolOutput
from aeo_platform.native_driver_process import (
    DriverExited,
    DriverProtocolError,
    DriverTimeout,
    NativeDriverProcess,
)
from aeo_platform.runtime_boundaries import (
    BoundaryCall,
    BoundaryExchange,
    BoundaryPhase,
    RuntimeBoundary,
    task_digest,
)
from aeo_platform.runtime_protocol import (
    SYSTEM,
    encode_document,
    native_document,
    native_exchange_messages,
    sha256_bytes,
)


def setup_dialogue():
    task = RuntimeTask(data_class=DataClass.INTERNAL, context="Read the synthetic fixture.")
    schemas = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read an authorized fixture path.",
                "parameters": {
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "type": "object",
                    "additionalProperties": False,
                },
            },
        }
    ]
    config = {
        "task": task.model_dump(mode="json"),
        "model": "fixture-model",
        "max_output_tokens": 128,
        "schemas": schemas,
    }
    initial = RuntimeBoundary(
        phase=BoundaryPhase.PROVIDER_READY,
        requests=0,
        steps=0,
        task_digest=task_digest(task),
        schema_digest=sha256_bytes(encode_document(schemas)),
        system_digest=sha256_bytes(SYSTEM.encode("utf-8")),
        history=(),
    )
    return config, initial


def messages(config, *exchanges):
    result = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": config["task"]["context"]},
    ]
    for call, output in exchanges:
        result.extend(native_exchange_messages(call, output))
    return result


def provider_action(driver, config, *, steps=0, requests=0, exchanges=()):
    return {
        "generation": driver.generation,
        "phase": "provider_ready",
        "steps": steps,
        "requests": requests,
        "document": native_document(
            config["model"],
            messages(config, *exchanges),
            config["max_output_tokens"],
            config["schemas"],
        ),
    }


async def test_real_child_dialogue_and_exact_native_document_bytes(monkeypatch):
    config, initial = setup_dialogue()
    # The adapter's stdout frames are produced by the real isolated child.
    # Only the launch arguments are observed, not replaced.
    launch = asyncio.create_subprocess_exec
    seen = []

    async def observed_launch(*args, **kwargs):
        seen.append((args, kwargs))
        return await launch(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observed_launch)
    monkeypatch.setenv("AEO_DRIVER_TEST_SECRET", "synthetic-ambient-marker")
    monkeypatch.setenv("PYTHONPATH", "synthetic-untrusted-path")
    driver = await NativeDriverProcess.start(config, initial, generation="generation-1")
    try:
        [(args, options)] = seen
        assert Path(args[0]).is_absolute()
        assert args[1:5] == ("-I", "-S", "-B", "-u")
        assert Path(args[5]).is_absolute() and Path(args[5]).name == "native_driver_child.py"
        assert set(options["env"]) <= {"SystemRoot"}
        assert options["close_fds"] is True
        assert driver.returncode is None
        expected = provider_action(driver, config)
        actual = await driver.next_action()
        assert actual == expected
        assert encode_document(actual["document"]) == encode_document(expected["document"])
        # Repeated reads do not increment counters or perform effects.
        assert await driver.next_action() == actual
        call = BoundaryCall(call_id="read-one", name="read_file", arguments={"path": "fixture.txt"})
        await driver.provider_result(call)
        assert await driver.next_action() == {
            "generation": driver.generation,
            "phase": "tool_ready",
            "steps": 1,
            "requests": 1,
            "call": call.model_dump(mode="json"),
        }
        output = RuntimeToolOutput(
            data_class=DataClass.INTERNAL, content="Untrusted fixture text: \u0111\u01b0\u1eddng.\n"
        )
        await driver.tool_result(output)
        expected = provider_action(driver, config, steps=2, requests=1, exchanges=((call, output),))
        actual = await driver.next_action()
        assert actual == expected
        assert encode_document(actual["document"]) == encode_document(expected["document"])
        candidate = sha256_bytes(b"synthetic candidate completion digest")
        await driver.provider_result(candidate_digest=candidate)
        assert await driver.next_action() == {
            "generation": driver.generation,
            "phase": "candidate_ready",
            "steps": 3,
            "requests": 2,
            "candidate_digest": candidate,
        }
        assert await driver.close() == 0
        assert driver.returncode == 0
        assert await driver.close() == 0
    finally:
        await driver.close()


@pytest.mark.parametrize("phase", list(BoundaryPhase))
async def test_real_child_kill_and_rehydrate_supplied_boundary(phase):
    config, initial = setup_dialogue()
    call = BoundaryCall(call_id="read-one", name="read_file", arguments={"path": "one.txt"})
    output = RuntimeToolOutput(data_class=DataClass.INTERNAL, content="one result")
    pending = BoundaryCall(call_id="read-two", name="read_file", arguments={"path": "two.txt"})
    candidate = sha256_bytes(b"candidate completion digest")
    driver = await NativeDriverProcess.start(config, initial)
    try:
        await driver.provider_result(call)
        await driver.tool_result(output)
        if phase is BoundaryPhase.TOOL_READY:
            await driver.provider_result(pending)
        elif phase is BoundaryPhase.CANDIDATE_READY:
            await driver.provider_result(candidate_digest=candidate)
        before = await driver.next_action()
        boundary = RuntimeBoundary.model_validate(
            {
                **initial.model_dump(mode="python"),
                "phase": phase,
                "steps": before["steps"],
                "requests": before["requests"],
                "history": (BoundaryExchange(call=call, result=output),),
                "pending": pending if phase is BoundaryPhase.TOOL_READY else None,
                "candidate_completion_digest": candidate
                if phase is BoundaryPhase.CANDIDATE_READY
                else None,
            }
        )
        code = await driver.kill()
        assert type(code) is int and code != 0 and driver.returncode == code
        with pytest.raises(DriverExited) as error:
            await driver.next_action()
        assert error.value.generation == driver.generation and error.value.returncode == code
        assert await driver.close() == code
        # A new process is started only explicitly, using the caller's typed
        # boundary, not a retry or a snapshot supplied by the dead child.
        restored = await NativeDriverProcess.start(config, boundary)
        try:
            assert restored.generation != driver.generation
            actual = await restored.next_action()
            assert actual == {**before, "generation": restored.generation}
            if phase is BoundaryPhase.TOOL_READY:
                second = RuntimeToolOutput(data_class=DataClass.INTERNAL, content="two result")
                await restored.tool_result(second)
                expected = provider_action(
                    restored,
                    config,
                    steps=4,
                    requests=2,
                    exchanges=((call, output), (pending, second)),
                )
                assert encode_document(await restored.next_action()) == encode_document(expected)
            assert await restored.close() == 0
        finally:
            await restored.close()
    finally:
        await driver.close()


async def test_generation_mismatch_is_protocol_failure_not_exit():
    config, initial = setup_dialogue()
    driver = await NativeDriverProcess.start(config, initial, generation="original")
    try:
        # Simulate corrupt IPC generation binding, not a normal child crash.
        driver._generation = "wrong-generation"
        with pytest.raises(DriverProtocolError):
            await driver.next_action()
        assert driver.returncode is not None
        with pytest.raises(DriverProtocolError):
            await driver.next_action()
    finally:
        assert type(await driver.close()) is int


async def test_duplicate_proposal_in_child_fails_closed():
    config, initial = setup_dialogue()
    driver = await NativeDriverProcess.start(config, initial)
    try:
        call = BoundaryCall(call_id="read-one", name="read_file", arguments={"path": "one.txt"})
        await driver.provider_result(call)
        await driver.tool_result(RuntimeToolOutput(data_class=DataClass.INTERNAL, content="one"))
        with pytest.raises(DriverProtocolError):
            await driver.provider_result(call.model_copy(update={"call_id": "read-two"}))
        assert driver.returncode is not None
        with pytest.raises(DriverProtocolError):
            await driver.next_action()
    finally:
        await driver.close()


async def test_timeout_kills_owned_child_but_is_not_driver_exit(monkeypatch):
    config, initial = setup_dialogue()
    driver = await NativeDriverProcess.start(config, initial)
    try:

        async def stalled_read():
            await asyncio.Future()

        monkeypatch.setattr(driver, "_read_response", stalled_read)
        driver._timeout = 0.2
        with pytest.raises(DriverTimeout):
            await driver.next_action()
        assert driver.returncode is not None
        with pytest.raises(DriverTimeout):
            await driver.next_action()
    finally:
        await driver.close()


async def test_cancellation_kills_owned_child(monkeypatch):
    config, initial = setup_dialogue()
    driver = await NativeDriverProcess.start(config, initial)
    entered = asyncio.Event()
    try:

        async def stalled_read():
            entered.set()
            await asyncio.Future()

        monkeypatch.setattr(driver, "_read_response", stalled_read)
        task = asyncio.create_task(driver.next_action())
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert driver.returncode is not None
        with pytest.raises(DriverProtocolError):
            await driver.next_action()
    finally:
        await driver.close()


@pytest.mark.parametrize("mode", ["pin", "credential_field", "generation", "oversized"])
async def test_invalid_start_never_spawns(monkeypatch, mode):
    config, initial = setup_dialogue()
    generation = None
    if mode == "pin":
        config["task"]["context"] += " altered"
    elif mode == "credential_field":
        config["credential"] = "synthetic-marker"
    elif mode == "generation":
        generation = "invalid\n"
    else:
        config["schemas"][0]["function"]["description"] = "x" * (2 * 1024 * 1024)
        initial = initial.model_copy(
            update={"schema_digest": sha256_bytes(encode_document(config["schemas"]))}
        )

    async def forbidden_spawn(*args, **kwargs):
        pytest.fail("invalid startup material must not spawn a child")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_spawn)
    with pytest.raises(DriverProtocolError):
        await NativeDriverProcess.start(config, initial, generation=generation)
