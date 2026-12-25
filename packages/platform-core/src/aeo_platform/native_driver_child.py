"""Trusted, stdlib-only native dialogue child.

This file is executed directly with an isolated Python interpreter, not a
mission checkout. It has no provider, tool, database, credential or storage
adapter. The parent is the only effect executor and authority.
"""

import json
import re
import struct
import sys
from hashlib import sha256

MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_TURNS = 64
MAX_STEPS = 128
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_GENERATION = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_CALL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,199}")
PROVIDER_READY = "provider_ready"
TOOL_READY = "tool_ready"
CANDIDATE_READY = "candidate_ready"


def encode(value, *, sorted_keys=False):
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=sorted_keys
    ).encode("ascii")


def decode(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def reject(_):
        raise ValueError("nonfinite value")

    def bounded_int(value):
        if len(value) > 32:
            raise ValueError("integer limit")
        return int(value)

    value = json.loads(
        data.decode("ascii"),
        object_pairs_hook=unique,
        parse_constant=reject,
        parse_int=bounded_int,
    )
    # Also reject finite-looking exponents that decoded to infinity.
    encode(value)
    return value


def frame(value):
    body = encode(value)
    if not 0 < len(body) <= MAX_FRAME_BYTES:
        raise ValueError("frame limit")
    return struct.pack("!I", len(body)) + body


def digest(data):
    return "sha256:" + sha256(data).hexdigest()


def valid_generation(value):
    return type(value) is str and _GENERATION.fullmatch(value) is not None


def valid_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ValueError("unexpected fields")
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("counter limit")
    return value


def _call(value):
    exact(value, ("call_id", "name", "arguments"))
    if (
        type(value["call_id"]) is not str
        or not _CALL_ID.fullmatch(value["call_id"])
        or type(value["name"]) is not str
        or not _NAME.fullmatch(value["name"])
        or type(value["arguments"]) is not dict
        or len(encode(value["arguments"])) > 8192
    ):
        raise ValueError("invalid call")
    return value


def _result(value):
    exact(value, ("data_class", "content"))
    if (
        value["data_class"] not in ("public", "internal", "confidential", "restricted")
        or type(value["content"]) is not str
        or not 1 <= len(value["content"]) <= 16384
    ):
        raise ValueError("invalid result")
    return value


class Dialogue:
    """Reconstruct once, then advance only through parsed incremental results."""

    def __init__(self, generation, config, boundary, system):
        exact(config, ("task", "model", "max_output_tokens", "schemas"))
        exact(config["task"], ("data_class", "context"))
        exact(
            boundary,
            (
                "phase",
                "requests",
                "steps",
                "task_digest",
                "schema_digest",
                "system_digest",
                "history",
                "pending",
                "candidate_completion_digest",
            ),
        )
        task = config["task"]
        if (
            not valid_generation(generation)
            or type(system) is not str
            or task["data_class"] not in ("public", "internal")
            or type(task["context"]) is not str
            or not 1 <= len(task["context"]) <= 131072
            or type(config["model"]) is not str
            or not _MODEL.fullmatch(config["model"])
            or type(config["schemas"]) is not list
            or len(config["schemas"]) > 16
            or not all(type(item) is dict for item in config["schemas"])
            or digest(encode({"data_class": task["data_class"], "context": task["context"]}))
            != boundary["task_digest"]
            or digest(encode(config["schemas"])) != boundary["schema_digest"]
            or digest(system.encode("utf-8")) != boundary["system_digest"]
        ):
            raise ValueError("invalid initial pins")
        integer(config["max_output_tokens"], 1, 4096)
        self.generation = generation
        self.model = config["model"]
        self.max_output_tokens = config["max_output_tokens"]
        self.schemas = config["schemas"]
        self.phase = boundary["phase"]
        self.requests = integer(boundary["requests"], 0, MAX_TURNS)
        self.steps = integer(boundary["steps"], 0, MAX_STEPS)
        self.pending = boundary["pending"]
        self.candidate_digest = boundary["candidate_completion_digest"]
        history = boundary["history"]
        extra = int(self.phase != PROVIDER_READY)
        if (
            self.phase not in (PROVIDER_READY, TOOL_READY, CANDIDATE_READY)
            or type(history) is not list
            or len(history) > MAX_TURNS
            or self.requests != len(history) + extra
            or self.steps != 2 * len(history) + extra
            or (self.pending is not None) != (self.phase == TOOL_READY)
            or (self.candidate_digest is not None) != (self.phase == CANDIDATE_READY)
            or (self.candidate_digest is not None and not valid_digest(self.candidate_digest))
        ):
            raise ValueError("invalid initial cursor")
        self.messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": task["context"]},
        ]
        self.seen_ids = set()
        self.seen_proposals = set()
        for exchange in history:
            exact(exchange, ("call", "result"))
            call = self._remember(exchange["call"])
            self._append(call, _result(exchange["result"]))
        if self.pending is not None:
            self._remember(self.pending)

    def _remember(self, value):
        call = _call(value)
        proposal = digest(
            encode({"name": call["name"], "arguments": call["arguments"]}, sorted_keys=True)
        )
        if call["call_id"] in self.seen_ids or proposal in self.seen_proposals:
            raise ValueError("duplicate proposal")
        self.seen_ids.add(call["call_id"])
        self.seen_proposals.add(proposal)
        return call

    def _append(self, call, result):
        # Keep exact runtime_protocol.native_exchange_messages ordering.
        self.messages.extend(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call["call_id"],
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": encode(call["arguments"]).decode("ascii"),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call["call_id"], "content": result["content"]},
            ]
        )

    def next_action(self):
        action = {
            "generation": self.generation,
            "phase": self.phase,
            "steps": self.steps,
            "requests": self.requests,
        }
        if self.phase == PROVIDER_READY:
            document = {
                "model": self.model,
                "messages": self.messages,
                "stream": False,
                "max_tokens": self.max_output_tokens,
            }
            if self.schemas:
                document.update(
                    {
                        "tools": self.schemas,
                        "tool_choice": "auto",
                        "parallel_tool_calls": False,
                    }
                )
            action["document"] = document
        elif self.phase == TOOL_READY:
            action["call"] = self.pending
        else:
            action["candidate_digest"] = self.candidate_digest
        return action

    def provider_result(self, payload):
        exact(payload, ("call", "candidate_digest"))
        call, candidate = payload["call"], payload["candidate_digest"]
        if (
            self.phase != PROVIDER_READY
            or self.requests >= MAX_TURNS
            or self.steps >= MAX_STEPS
            or (call is None) == (candidate is None)
        ):
            raise ValueError("invalid provider transition")
        if call is not None:
            self.pending = self._remember(call)
            self.phase = TOOL_READY
        else:
            if not valid_digest(candidate):
                raise ValueError("invalid candidate digest")
            self.candidate_digest = candidate
            self.phase = CANDIDATE_READY
        self.requests += 1
        self.steps += 1

    def tool_result(self, payload):
        if self.phase != TOOL_READY or self.steps >= MAX_STEPS:
            raise ValueError("invalid tool transition")
        self._append(self.pending, _result(payload))
        self.pending = None
        self.phase = PROVIDER_READY
        self.steps += 1
        # Bound accumulated state as well as individual IPC frames.
        if len(encode(self.messages)) > MAX_FRAME_BYTES:
            raise ValueError("dialogue limit")


def _read(stream):
    header = stream.read(4)
    if len(header) != 4:
        raise ValueError("truncated header")
    (size,) = struct.unpack("!I", header)
    integer(size, 1, MAX_FRAME_BYTES)
    body = stream.read(size)
    if len(body) != size:
        raise ValueError("truncated body")
    return decode(body)


def main():
    source, destination = sys.stdin.buffer, sys.stdout.buffer
    dialogue = None
    generation = None
    sequence = 0
    while True:
        try:
            message = exact(_read(source), ("generation", "sequence", "op", "payload"))
            proposed = message["generation"]
            if not valid_generation(proposed) or (
                generation is not None and generation != proposed
            ):
                raise ValueError("generation mismatch")
            if integer(message["sequence"], 0, 2**31 - 1) != sequence:
                raise ValueError("sequence mismatch")
            generation = proposed
            op, payload = message["op"], message["payload"]
            answer = None
            if dialogue is None and op == "start":
                exact(payload, ("config", "boundary", "system"))
                dialogue = Dialogue(
                    generation, payload["config"], payload["boundary"], payload["system"]
                )
            elif dialogue is not None and op == "next_action" and payload is None:
                answer = dialogue.next_action()
            elif dialogue is not None and op == "provider_result":
                dialogue.provider_result(payload)
            elif dialogue is not None and op == "tool_result":
                dialogue.tool_result(payload)
            elif not (dialogue is not None and op == "close" and payload is None):
                raise ValueError("invalid command")
            destination.write(
                frame(
                    {
                        "generation": generation,
                        "sequence": sequence,
                        "ok": True,
                        "payload": answer,
                    }
                )
            )
            destination.flush()
            sequence += 1
            if op == "close":
                return 0
        except Exception:
            # An explicit rejected protocol message is not an unexplained
            # process death. Never emit exception text, prompts or arguments.
            try:
                destination.write(
                    frame(
                        {
                            "generation": generation,
                            "sequence": sequence,
                            "ok": False,
                            "payload": None,
                        }
                    )
                )
                destination.flush()
            except Exception:
                pass
            return 2


if __name__ == "__main__":
    sys.exit(main())
