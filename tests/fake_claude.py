"""A stand-in for the Claude Messages API that enforces the rules a Converse bridge can break.

It signs the thinking blocks it sends and refuses history whose signature does not match the
text, redacted data it never issued, tool results without their tool call, and empty text
blocks. A bridge that alters any of them gets a 400, as from the real API.
"""

import asyncio
import hashlib
import hmac
import itertools
import json
import threading
from dataclasses import dataclass, field

import anthropic
import httpx2

_SIGNING = b"fake-claude-signing"


def sign(nonce: str, text: str) -> str:
    return f"{nonce}." + hmac.new(_SIGNING, f"{nonce}|{text}".encode(), hashlib.sha256).hexdigest()


@dataclass
class Turn:
    """One answer. Each block is one of ("thinking", text), ("redacted",), ("text", s),
    ("tool_use", id, name, input) and ("future", s), a type the SDK does not know; a string
    input is sent as is, for truncated JSON."""

    blocks: list[tuple] = field(default_factory=lambda: [("text", "Hello from the fake model.")])
    stop_reason: str | None = None  # default: tool_use when there is a tool call, else end_turn
    usage: tuple[int, int, int, int] = (100, 20, 0, 0)  # input, output, cache read, cache write
    http_error: tuple[int, str, str] | None = None  # status, error type, message
    error_after: tuple[int, str] | None = None  # after n events, an SSE error event of this type
    end_after: int | None = None  # the connection ends after n events
    drop_after: int | None = None  # after n events, the connection fails
    pause_after: int | None = None  # after n events, wait for `gate`
    gate: threading.Event = field(default_factory=threading.Event)


class _Body(httpx2.AsyncByteStream):
    def __init__(self, fake: "FakeClaude", turn: Turn, events: list[dict]):
        self.fake, self.turn, self.events, self.done = fake, turn, events, False

    async def __aiter__(self):
        for n, event in enumerate(self.events):
            if n == self.turn.pause_after:
                while not self.turn.gate.is_set():
                    await asyncio.sleep(0.01)
            if n == self.turn.end_after:
                break
            if n == self.turn.drop_after:
                self.done = True
                raise httpx2.ReadError("connection lost")
            if self.turn.error_after and n == self.turn.error_after[0]:
                kind = self.turn.error_after[1]
                event = {"type": "error", "error": {"type": kind, "message": f"fake {kind}"}}
                yield f"event: error\ndata: {json.dumps(event)}\n\n".encode()
                break
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        self.done = True

    async def aclose(self) -> None:
        if not self.done:
            self.done = True
            self.fake.closed += 1


class FakeClaude:
    def __init__(self, *turns: Turn):
        self.script = list(turns)
        self.requests: list[dict] = []
        self.headers: list = []
        self.rejected: list[str] = []
        self.closed = 0  # streams the client closed before their end
        self._ids = itertools.count(1)
        self._redacted: set[str] = set()

    def client(self) -> "anthropic.AsyncAnthropic":
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))
        return anthropic.AsyncAnthropic(api_key="sk-test", max_retries=0, http_client=http)

    def _handle(self, request: "httpx2.Request") -> "httpx2.Response":
        body = json.loads(request.content)
        self.requests.append(body)
        self.headers.append(request.headers)
        problem = self._check(body)
        if problem:
            self.rejected.append(problem)
            return self._error(400, "invalid_request_error", problem)
        turn = self.next_turn(body)
        if turn.http_error:
            return self._error(*turn.http_error)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Body(self, turn, self._events(turn, body["model"])),
        )

    def next_turn(self, body: dict) -> Turn:
        return self.script.pop(0) if self.script else Turn()

    @staticmethod
    def _error(status: int, kind: str, message: str) -> "httpx2.Response":
        return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": message}})

    def _check(self, body: dict) -> str | None:
        calls: set[str] = set()
        for message in body["messages"]:
            blocks = message["content"]
            if isinstance(blocks, str):
                continue
            if not blocks:
                return "messages: content must not be empty"
            results = {b["tool_use_id"] for b in blocks if b["type"] == "tool_result"}
            if message["role"] == "user" and results != calls:
                return f"tool_result ids {sorted(results)} do not match tool_use ids {sorted(calls)}"
            calls = {b["id"] for b in blocks if b["type"] == "tool_use"}
            for b in blocks:
                inner = b.get("content", []) if b["type"] == "tool_result" else [b]
                if any(i["type"] == "text" and not i["text"] for i in inner):
                    return "messages: text content blocks must be non-empty"
                if b["type"] == "thinking":
                    nonce = b["signature"].split(".")[0]
                    if b["signature"] != sign(nonce, b["thinking"]):
                        return "messages: invalid signature in thinking block"
                if b["type"] == "redacted_thinking" and b["data"] not in self._redacted:
                    return "messages: invalid data in redacted_thinking block"
        return None

    def _events(self, turn: Turn, model: str) -> list[dict]:
        tokens_in, tokens_out, read, write = turn.usage
        usage = {
            "input_tokens": tokens_in,
            "output_tokens": 1,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write,
        }
        message = {
            "id": f"msg_{next(self._ids)}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        events: list[dict] = [{"type": "message_start", "message": message}]
        for i, block in enumerate(turn.blocks):
            start, deltas = self._block(block)
            events.append({"type": "content_block_start", "index": i, "content_block": start})
            events += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
            events.append({"type": "content_block_stop", "index": i})
        has_tool = any(b[0] == "tool_use" for b in turn.blocks)
        reason = turn.stop_reason or ("tool_use" if has_tool else "end_turn")
        delta = {"stop_reason": reason, "stop_sequence": None}
        events.append({"type": "message_delta", "delta": delta, "usage": {"output_tokens": tokens_out}})
        events.append({"type": "message_stop"})
        return events

    def _block(self, block: tuple) -> tuple[dict, list[dict]]:
        def pieces(text: str) -> list[str]:
            return [text[i : i + 7] for i in range(0, len(text), 7)]

        kind = block[0]
        if kind == "text":
            return {"type": "text", "text": ""}, [{"type": "text_delta", "text": p} for p in pieces(block[1])]
        if kind == "thinking":
            signature = sign(f"n{next(self._ids)}", block[1])
            return {"type": "thinking", "thinking": "", "signature": ""}, [
                *({"type": "thinking_delta", "thinking": p} for p in pieces(block[1])),
                {"type": "signature_delta", "signature": signature},
            ]
        if kind == "redacted":
            data = f"redacted+/={next(self._ids)}資"
            self._redacted.add(data)
            return {"type": "redacted_thinking", "data": data}, []
        if kind == "future":
            return {"type": "future_block", "note": block[1]}, [{"type": "future_delta", "note": block[1]}]
        _, tool_id, name, tool_input = block
        raw = tool_input if isinstance(tool_input, str) else json.dumps(tool_input)
        return {"type": "tool_use", "id": tool_id, "name": name, "input": {}}, [
            {"type": "input_json_delta", "partial_json": p} for p in ["", *pieces(raw)]
        ]
