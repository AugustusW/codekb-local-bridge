"""Run inside CodeKB's image: the Strands version CodeKB ships, set up with CodeKB's own
model settings, against a bridge with a fake model. Plain asserts: the image has no pytest.

BRIDGE_URL: normal. LOW_BUDGET_URL: token limit too low for one answer. BROKEN_URL: the
negative control, a bridge that alters thinking signatures.
"""

import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, "/app")  # CodeKB

from scenarios import SECRET, TOO_LONG, TOOLS, TOOLS_USAGE  # noqa: E402
from src.core.llm_settings import Workload, resolve, strands_model_kwargs  # noqa: E402
from strands import Agent, tool  # noqa: E402
from strands.models import BedrockModel  # noqa: E402
from strands.types.exceptions import ContextWindowOverflowException  # noqa: E402

calls: list[str] = []


@tool
def lookup(query: str) -> str:
    """Look something up."""
    calls.append(f"lookup:{query}")
    return f"token = {SECRET}"


@tool
def refresh() -> str:
    """Takes no arguments and returns nothing."""
    calls.append("refresh")
    return ""


def make_agent(url: str, workload=Workload.CHAT, tools=(lookup, refresh)) -> tuple[Agent, list]:
    os.environ["AWS_ENDPOINT_URL_BEDROCK_RUNTIME"] = url
    model = BedrockModel(**strands_model_kwargs(resolve(workload)))
    requests: list = []
    model.client.meta.events.register("before-send.*", lambda request, **kw: requests.append(request.url))
    agent = Agent(model=model, tools=list(tools), system_prompt="You answer.", callback_handler=None)
    return agent, requests


async def chat_stream(url: str) -> tuple[list, dict]:
    agent, _ = make_agent(url)
    events = [e async for e in agent.stream_async(f"{TOOLS} What is main?")]
    return events, events[-1]["result"]


def test_chat_with_tools() -> None:
    calls.clear()
    events, result = asyncio.run(chat_stream(os.environ["BRIDGE_URL"]))
    assert sorted(calls) == ["lookup:again", "lookup:main", "refresh"], calls
    assert "".join(e["data"] for e in events if "data" in e) == "Looking. Final answer."
    assert "".join(e["reasoningText"] for e in events if "reasoningText" in e) == "I need both tools."
    names = {e["current_tool_use"]["name"] for e in events if e.get("current_tool_use")}
    assert names == {"lookup", "refresh"}, names
    assert result.stop_reason == "end_turn" and str(result).strip() == "Final answer."
    usage = result.metrics.accumulated_usage
    got = [usage[k] for k in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens")]
    assert got == [sum(column) for column in zip(*TOOLS_USAGE, strict=True)], usage
    assert usage["totalTokens"] == sum(got), usage


def test_overview_call() -> None:
    agent, requests = make_agent(os.environ["BRIDGE_URL"], Workload.OVERVIEW, tools=())
    assert str(agent("Write the overview.")).strip() == "Hello from the fake model."
    assert len(requests) == 1 and requests[0].endswith("/converse-stream"), requests


def test_context_overflow_is_recognised() -> None:
    agent, _ = make_agent(os.environ["BRIDGE_URL"])
    try:
        agent(TOO_LONG)
    except ContextWindowOverflowException:
        return
    raise AssertionError("no ContextWindowOverflowException")


def test_budget_refusal_is_immediate() -> None:
    agent, requests = make_agent(os.environ["LOW_BUDGET_URL"])
    started = time.monotonic()
    try:
        agent("hello")
    except Exception as e:
        assert "ServiceQuotaExceededException" in str(e) and "token limit" in str(e), e
    else:
        raise AssertionError("the request was not refused")
    assert len(requests) == 1, requests
    assert time.monotonic() - started < 5


def test_negative_control_altered_signature() -> None:
    try:
        asyncio.run(chat_stream(os.environ["BROKEN_URL"]))
    except Exception as e:
        assert "invalid signature" in str(e), e
        return
    raise AssertionError("an altered signature went unnoticed: this contract proves nothing")


if __name__ == "__main__":
    failed = 0
    for name, check in [(n, f) for n, f in list(globals().items()) if n.startswith("test_")]:
        try:
            check()
            print(f"ok   {name}")
        except Exception as e:
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)
