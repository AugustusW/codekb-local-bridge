"""Launch the real bridge app with fake model and embedding backends, for contract tests
run from CodeKB's environment (scripts/run_codekb_contract.sh). Not used in production.

FAKE_LLM_MODE=normal | no_content (a response without `content`, the negative control)
             | converse | converse_broken (alters one character of every thinking signature).
"""

import json
import os

import bridge.converse_routes
from bridge.app import create_app
from bridge.config import load_settings
from bridge.converse import to_messages_request
from bridge.llm.anthropic_backend import AnthropicBackend
from bridge.usage import UsageLedger
from bridge.vectors.store import VectorStore
from tests.fake_claude import FakeClaude, Turn
from tests.fakes import FakeEmbedder, FakeLLM
from tests.strands_contract.scenarios import SECRET, TOO_LONG, TOOLS, TOOLS_USAGE


class ScenarioClaude(FakeClaude):
    """Answers by the scenario named in the first message, whatever else runs at the time."""

    def _check(self, body: dict) -> str | None:
        if SECRET in json.dumps(body):
            return "a secret reached the model unredacted"
        return super()._check(body)

    def next_turn(self, body: dict) -> Turn:
        first = body["messages"][0]["content"][0]["text"]
        step = sum(m["role"] == "assistant" for m in body["messages"])
        if TOO_LONG in first:
            return Turn(http_error=(400, "invalid_request_error", "prompt is too long: 9 tokens > 8 maximum"))
        if TOOLS in first and step == 0:
            blocks = [
                ("thinking", "I need both tools."),
                ("redacted",),
                ("text", "Looking. "),
                ("tool_use", "toolu_1", "lookup", {"query": "main"}),
                ("tool_use", "toolu_2", "refresh", ""),
            ]
            return Turn(blocks=blocks, usage=TOOLS_USAGE[0])
        if TOOLS in first and step == 1:
            blocks = [("thinking", ""), ("tool_use", "toolu_3", "lookup", {"query": "again"})]
            return Turn(blocks=blocks, usage=TOOLS_USAGE[1])
        if TOOLS in first:
            return Turn(blocks=[("text", "Final answer.")], usage=TOOLS_USAGE[2])
        return Turn()


def _broken(body: dict) -> dict:
    request = to_messages_request(body)
    for message in request["messages"]:
        for block in message["content"]:
            if block["type"] == "thinking":
                last = block["signature"][-1]
                block["signature"] = block["signature"][:-1] + ("0" if last != "0" else "1")
    return request


def _converse_app(settings, mode: str):
    if mode == "converse_broken":
        bridge.converse_routes.to_messages_request = _broken
    return create_app(
        settings,
        ledger=UsageLedger(settings.usage_db_path),
        llm=FakeLLM(),
        converse_llm=AnthropicBackend("/unused", 4, client=ScenarioClaude().client()),
        embedder=FakeEmbedder(settings.embed_dimension),
    )


def app():
    settings = load_settings()
    mode = os.environ.get("FAKE_LLM_MODE", "normal")
    if mode.startswith("converse"):
        return _converse_app(settings, mode)
    llm = FakeLLM(text="FAKE-SUMMARY-TEXT")
    if mode == "no_content":
        llm.response = {
            "id": "msg_x",
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "usage": {},
        }
    return create_app(
        settings,
        store=VectorStore(settings.database_url, settings.embed_dimension, settings.embed_model),
        ledger=UsageLedger(settings.usage_db_path),
        llm=llm,
        embedder=FakeEmbedder(settings.embed_dimension),
    )
