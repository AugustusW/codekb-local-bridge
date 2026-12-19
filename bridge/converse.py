"""Bedrock Converse <-> Claude Messages. Pure functions: no network, no settings, no logging.

Reasoning blocks must reach the model exactly as it produced them, so their text, signature
and redacted data are copied, never normalised. Anything the Messages API has no equivalent
for is refused by name instead of being dropped.
"""

import base64
import binascii
import collections
import copy
import json

from .errors import AwsError
from .llm.base import LLMError

TOP_LEVEL = ("messages", "system", "inferenceConfig", "toolConfig", "additionalModelRequestFields")
INFERENCE = {
    "maxTokens": "max_tokens",
    "temperature": "temperature",
    "topP": "top_p",
    "stopSequences": "stop_sequences",
}
# Set from their own Converse fields; a second value here could get past the bridge's checks.
PROTECTED = frozenset(
    {"model", "messages", "system", "tools", "tool_choice", "stream", "anthropic_beta", *INFERENCE.values()}
)


def _bad(message: str) -> AwsError:
    return AwsError("ValidationException", message, 400)


def _expect(value, kind: type, where: str):
    if not isinstance(value, kind):
        raise _bad(
            f"{where} must be {'an object' if kind is dict else 'a list' if kind is list else 'a string'}"
        )
    return value


def _single(block, where: str) -> tuple[str, object]:
    """Converse blocks are unions: exactly one key names the type."""
    _expect(block, dict, where)
    if len(block) != 1:
        raise _bad(f"{where} must have exactly one member, got {sorted(map(str, block)) or 'none'}")
    return next(iter(block.items()))


def _field(obj: dict, name: str, kind: type, where: str):
    if name not in obj:
        raise _bad(f"{where}.{name} is required")
    return _expect(obj[name], kind, f"{where}.{name}")


def _cache_point(value, previous: list[dict]) -> None:
    point = _expect(value, dict, "cachePoint")
    if not previous or previous[-1].get("type") in ("thinking", "redacted_thinking"):
        raise _bad("cachePoint must follow a text, toolUse, toolResult or tool block")
    mark = {"type": "ephemeral"}
    if point.get("ttl"):
        mark["ttl"] = point["ttl"]
    previous[-1]["cache_control"] = mark


def _reasoning(value) -> dict:
    kind, inner = _single(value, "reasoningContent")
    if kind == "reasoningText":
        _expect(inner, dict, "reasoningText")
        signature = inner.get("signature")
        if not isinstance(signature, str) or not signature:
            raise _bad("reasoningText.signature is required")
        return {
            "type": "thinking",
            "thinking": _expect(inner.get("text", ""), str, "reasoningText.text"),
            "signature": signature,
        }
    if kind == "redactedContent":
        try:
            raw = base64.b64decode(_expect(inner, str, "redactedContent"), validate=True)
            return {"type": "redacted_thinking", "data": raw.decode("utf-8")}
        except (binascii.Error, ValueError):
            raise _bad("redactedContent is not valid") from None
    raise _bad(f"reasoningContent.{kind} is not supported")


def _tool_result(value) -> dict:
    result = _expect(value, dict, "toolResult")
    out: dict = {"type": "tool_result", "tool_use_id": _field(result, "toolUseId", str, "toolResult")}
    content = []
    for item in _expect(result.get("content") or [], list, "toolResult.content"):
        kind, inner = _single(item, "toolResult.content")
        if kind == "json":
            content.append({"type": "text", "text": json.dumps(inner, ensure_ascii=False)})
        elif kind == "text":
            if _expect(inner, str, "toolResult text"):
                content.append({"type": "text", "text": inner})
        else:
            raise _bad(f"toolResult content {kind} is not supported")
    if content:
        out["content"] = content
    if result.get("status") == "error":
        out["is_error"] = True
    return out


def _content(blocks, where: str) -> list[dict]:
    out: list[dict] = []
    for block in _expect(blocks, list, where):
        kind, value = _single(block, where)
        if kind == "text":
            if _expect(value, str, "text"):  # the Messages API refuses empty text blocks
                out.append({"type": "text", "text": value})
        elif kind == "toolUse":
            use = _expect(value, dict, "toolUse")
            out.append(
                {
                    "type": "tool_use",
                    "id": _field(use, "toolUseId", str, "toolUse"),
                    "name": _field(use, "name", str, "toolUse"),
                    "input": copy.deepcopy(_field(use, "input", dict, "toolUse")),
                }
            )
        elif kind == "toolResult":
            out.append(_tool_result(value))
        elif kind == "reasoningContent":
            out.append(_reasoning(value))
        elif kind == "cachePoint":
            _cache_point(value, out)
        else:
            raise _bad(f"Content block {kind} is not supported by the bridge")
    return out


def _system(blocks) -> list[dict]:
    for block in _expect(blocks, list, "system"):
        kind, _ = _single(block, "system")
        if kind not in ("text", "cachePoint"):
            raise _bad(f"system block {kind} is not supported by the bridge")
    return _content(blocks, "system")


def _tools(config) -> dict:
    _expect(config, dict, "toolConfig")
    tools: list[dict] = []
    for item in _expect(config.get("tools") or [], list, "toolConfig.tools"):
        kind, value = _single(item, "toolConfig.tools")
        if kind == "cachePoint":
            _cache_point(value, tools)
            continue
        if kind != "toolSpec":
            raise _bad(f"Tool type {kind} is not supported by the bridge")
        spec = _expect(value, dict, "toolSpec")
        tool = {"name": _field(spec, "name", str, "toolSpec")}
        if spec.get("description"):
            tool["description"] = spec["description"]
        schema = _field(spec, "inputSchema", dict, "toolSpec")
        tool["input_schema"] = copy.deepcopy(_field(schema, "json", dict, "inputSchema"))
        if spec.get("strict") is not None:
            tool["strict"] = spec["strict"]
        tools.append(tool)
    out: dict = {"tools": tools} if tools else {}
    if config.get("toolChoice"):
        kind, value = _single(config["toolChoice"], "toolChoice")
        if kind in ("auto", "any"):
            out["tool_choice"] = {"type": kind}
        elif kind == "tool":
            name = _field(_expect(value, dict, "toolChoice.tool"), "name", str, "toolChoice.tool")
            out["tool_choice"] = {"type": "tool", "name": name}
        else:
            raise _bad(f"toolChoice {kind} is not supported")
    return out


def converse_max_tokens(body: dict) -> object:
    config = body.get("inferenceConfig")
    return config.get("maxTokens") if isinstance(config, dict) else None


def converse_usage_tokens(usage: object) -> int | None:
    """Tokens billed according to a Converse usage object, or None if it does not say. Added
    up here: whether totalTokens includes the cache counts is not documented."""
    if not isinstance(usage, dict):
        return None
    counts = [usage.get(k) for k in ("inputTokens", "outputTokens")]
    counts += [usage.get(k) or 0 for k in ("cacheReadInputTokens", "cacheWriteInputTokens")]
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
        return None
    return sum(counts)


def to_messages_request(body: dict) -> dict:
    """The Messages API request for a Converse body, without `model` and `stream`."""
    for name, value in body.items():
        if name not in TOP_LEVEL and value not in (None, {}, [], ""):
            raise _bad(f"{name} is not supported by the bridge")
    messages = []
    for message in _field(body, "messages", list, "request"):
        _expect(message, dict, "messages")
        messages.append(
            {
                "role": _field(message, "role", str, "messages"),
                "content": _content(_field(message, "content", list, "messages"), "messages.content"),
            }
        )
    out: dict = {"messages": messages}
    if body.get("system"):
        out["system"] = _system(body["system"])
    if body.get("toolConfig"):
        out.update(_tools(body["toolConfig"]))
    for name, value in _expect(body.get("inferenceConfig") or {}, dict, "inferenceConfig").items():
        if name not in INFERENCE:
            raise _bad(f"inferenceConfig.{name} is not supported by the bridge")
        if value is not None:
            out[INFERENCE[name]] = value
    extra = _expect(body.get("additionalModelRequestFields") or {}, dict, "additionalModelRequestFields")
    for name, value in extra.items():
        if name in PROTECTED:
            raise _bad(f"additionalModelRequestFields.{name} is not supported by the bridge")
        if name != "anthropic_version":
            out[name] = copy.deepcopy(value)
    return out


def _has_breakpoint(payload: dict) -> bool:
    blocks = [*payload.get("system", []), *payload.get("tools", [])]
    for message in payload["messages"]:
        blocks += message["content"]
    return "cache_control" in payload or any("cache_control" in b for b in blocks)


def add_auto_cache(payload: dict) -> dict:
    """Let the API cache the prompt of a tool loop, which is sent again on every step. A request
    without tools is a single call: writing a cache nobody reads would only cost more."""
    if not payload.get("tools") or _has_breakpoint(payload):
        return payload
    return {**payload, "cache_control": {"type": "ephemeral"}}


def _takes_cache_point(block: object) -> bool:
    """Blocks a cache point may follow. After others, such as an empty text, Bedrock could refuse it."""
    if not isinstance(block, dict):
        return False
    text = block.get("text")
    return "toolResult" in block or (isinstance(text, str) and bool(text.strip()))


def add_cache_points(body: dict) -> dict | None:
    """The same for a Converse request that goes to Amazon Bedrock, which has no automatic
    breakpoint. A copy with a cache point after each of the last two user messages: the earlier
    one reads what the previous step wrote, however many tool calls came since (Claude looks back
    only about 20 blocks), the last one writes for the next step. None: send it as it is."""
    tools, system, messages = body.get("toolConfig"), body.get("system") or [], body.get("messages")
    tools = tools.get("tools") if isinstance(tools, dict) else None
    if not tools or not all(isinstance(v, list) for v in (tools, system, messages)):
        return None
    if not all(isinstance(m, dict) and isinstance(m.get("content"), list) for m in messages):
        return None
    blocks = [*tools, *system, *(block for m in messages for block in m["content"])]
    if any(isinstance(b, dict) and "cachePoint" in b for b in blocks):
        return None
    last = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "user" and m["content"] and _takes_cache_point(m["content"][-1])
    ][-2:]
    if not last:
        return None
    point = {"cachePoint": {"type": "default"}}
    return {
        **body,
        "messages": [
            {**m, "content": [*m["content"], point]} if i in last else m for i, m in enumerate(messages)
        ],
    }


STOP_REASONS = {
    "end_turn": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "stop_sequence": "stop_sequence",
    "model_context_window_exceeded": "model_context_window_exceeded",
    "refusal": "content_filtered",
}


def converse_stop_reason(reason: str | None) -> tuple[str, bool]:
    """The Converse stop reason, and whether the Claude one was unknown to the bridge."""
    if reason in STOP_REASONS:
        return STOP_REASONS[reason], False
    return "end_turn", True


def converse_usage(usage: dict) -> dict:
    out = {
        "inputTokens": int(usage.get("input_tokens") or 0),
        "outputTokens": int(usage.get("output_tokens") or 0),
        "cacheReadInputTokens": int(usage.get("cache_read_input_tokens") or 0),
        "cacheWriteInputTokens": int(usage.get("cache_creation_input_tokens") or 0),
    }
    return {**out, "totalTokens": sum(out.values())}


def _redacted(data: str) -> str:
    return base64.b64encode(data.encode("utf-8")).decode("ascii")


def to_converse_response(events: list[tuple[str, dict]]) -> dict:
    """The answer of the non-streaming Converse operation, from the events of the whole stream."""
    blocks: dict[int, dict] = {}
    tool_input: dict[int, str] = {}
    out: dict = {}
    for name, event in events:
        index = event.get("contentBlockIndex")
        if name == "contentBlockStart":
            blocks[index] = {"toolUse": dict(event["start"]["toolUse"])}
            tool_input[index] = ""
        elif name == "contentBlockDelta":
            delta = event["delta"]
            if "text" in delta:
                blocks.setdefault(index, {"text": ""})["text"] += delta["text"]
            elif "toolUse" in delta:
                tool_input[index] += delta["toolUse"]["input"]
            elif "redactedContent" in delta["reasoningContent"]:
                blocks[index] = delta
            else:
                new = {"reasoningContent": {"reasoningText": {"text": ""}}}
                text = blocks.setdefault(index, new)["reasoningContent"]["reasoningText"]
                for member, value in delta["reasoningContent"].items():
                    text[member] = text.get(member, "") + value
        elif name == "messageStop":
            out["stopReason"] = event["stopReason"]
        elif name == "metadata":
            out |= event
    for index, raw in tool_input.items():
        try:
            blocks[index]["toolUse"]["input"] = json.loads(raw or "{}")
        except ValueError:
            raise _cut_off() from None
    content = [blocks[i] for i in sorted(blocks)]
    return {"output": {"message": {"role": "assistant", "content": content}}, **out}


def _cut_off() -> LLMError:
    # Not a server error: the same request would most likely be cut off again.
    return LLMError("validation", "The answer ended inside a tool call; raise inferenceConfig.maxTokens")


class StreamTranslator:
    """Raw Messages stream events in, (event type, payload) pairs for ConverseStream out.

    Nothing is emitted for message_delta and message_stop: the caller settles the ledger first
    and then sends what finish() returns, so a client that leaves on the last event cannot
    interrupt the settlement.
    """

    def __init__(self) -> None:
        self.usage: dict = {}
        self.final = False  # the final usage has arrived
        self.stopped = False  # the message is complete
        self.unknown: collections.Counter = collections.Counter()  # type names only, never content
        self._started = False
        self._stop_reason: str | None = None

    @property
    def input_tokens(self) -> int | None:
        if not self._started:
            return None
        usage = converse_usage(self.usage)
        return usage["totalTokens"] - usage["outputTokens"]

    def _merge_usage(self, usage: dict | None) -> None:
        # message_delta counts are cumulative: they replace the earlier ones.
        self.usage.update({k: v for k, v in (usage or {}).items() if v is not None})

    def feed(self, event: dict) -> list[tuple[str, dict]]:
        kind = event.get("type")
        if kind == "message_start":
            self._started = True
            self._merge_usage(event["message"].get("usage"))
            return [("messageStart", {"role": "assistant"})]
        if kind == "content_block_start":
            return self._block_start(event["index"], event["content_block"])
        if kind == "content_block_delta":
            return self._block_delta(event["index"], event["delta"])
        if kind == "content_block_stop":
            return [("contentBlockStop", {"contentBlockIndex": event["index"]})]
        if kind == "message_delta":
            self._merge_usage(event.get("usage"))
            self._stop_reason = event["delta"].get("stop_reason")
            self.final = True
        elif kind == "message_stop":
            self.stopped = self.final  # without the final usage it is not complete
        elif kind != "ping":
            self.unknown[str(kind)] += 1
        return []

    def _block_start(self, index: int, block: dict) -> list[tuple[str, dict]]:
        kind = block.get("type")
        if kind == "tool_use":
            use = {"toolUseId": block["id"], "name": block["name"]}
            return [("contentBlockStart", {"contentBlockIndex": index, "start": {"toolUse": use}})]
        if kind == "text":
            return self._delta(index, {"text": block.get("text")})
        if kind == "thinking":
            return self._reasoning(index, "text", block.get("thinking")) + self._reasoning(
                index, "signature", block.get("signature")
            )
        if kind == "redacted_thinking":
            return self._reasoning(index, "redactedContent", _redacted(block["data"]))
        self.unknown[str(kind)] += 1
        return []

    def _block_delta(self, index: int, delta: dict) -> list[tuple[str, dict]]:
        kind = delta.get("type")
        if kind == "text_delta":
            return self._delta(index, {"text": delta["text"]})
        if kind == "thinking_delta":
            return self._reasoning(index, "text", delta["thinking"])
        if kind == "signature_delta":
            return self._reasoning(index, "signature", delta["signature"])
        if kind == "input_json_delta":
            # Sent even when empty: for a tool without arguments it is the only piece, and Strands
            # reports a tool call to the user interface on this event.
            tool_use = {"toolUse": {"input": delta["partial_json"]}}
            return [("contentBlockDelta", {"contentBlockIndex": index, "delta": tool_use})]
        self.unknown[str(kind)] += 1
        return []

    @staticmethod
    def _delta(index: int, value: dict) -> list[tuple[str, dict]]:
        if not all(value.values()):
            return []  # an empty piece carries nothing
        return [("contentBlockDelta", {"contentBlockIndex": index, "delta": value})]

    def _reasoning(self, index: int, member: str, value: str | None) -> list[tuple[str, dict]]:
        return self._delta(index, {"reasoningContent": {member: value}}) if value else []

    def finish(self, latency_ms: int) -> list[tuple[str, dict]]:
        reason, unknown = converse_stop_reason(self._stop_reason)
        if unknown:
            self.unknown[str(self._stop_reason)] += 1
        return [
            ("messageStop", {"stopReason": reason}),
            ("metadata", {"usage": converse_usage(self.usage), "metrics": {"latencyMs": latency_ms}}),
        ]
