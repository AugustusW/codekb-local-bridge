"""Real boto3 bedrock-runtime client -> bridge -> a fake Claude that enforces the API's rules."""

import asyncio
import base64
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError, EventStreamError, ReadTimeoutError

from bridge.app import create_app
from bridge.config import load_settings
from bridge.limits import utc_day
from bridge.llm.anthropic_backend import AnthropicBackend
from bridge.usage import UsageLedger
from tests.fake_claude import FakeClaude, Turn
from tests.fakes import FakeEmbedder, FakeLLM
from tests.live import free_port, serve

MODEL = "us.anthropic.claude-opus-4-6-v1"
EMBED = "amazon.titan-embed-text-v2:0"
TELEGRAM = "123456789" + ":AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"  # pragma: allowlist secret
TOOLS = {
    "tools": [
        {"toolSpec": {"name": "search", "description": "d", "inputSchema": {"json": {"type": "object"}}}}
    ]
}


def client(endpoint, secret="test-secret-access-key", **config):
    # total_max_attempts: boto3's max_attempts=1 would still send a failed request twice.
    return boto3.client(
        "bedrock-runtime",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="BRIDGETESTKEY",
        aws_secret_access_key=secret,
        config=Config(retries={"total_max_attempts": 1}, max_pool_connections=20, **config),
    )


def user(*blocks):
    return {"role": "user", "content": list(blocks)}


def ask(text="What does this do?", max_tokens=1000, **extra):
    return {
        "modelId": MODEL,
        "messages": [user({"text": text})],
        "inferenceConfig": {"maxTokens": max_tokens},
        **extra,
    }


class Bridge:
    def __init__(self, app, boto, fake, ledger, endpoint):
        self.app, self.boto, self.fake, self.ledger, self.endpoint = app, boto, fake, ledger, endpoint

    @property
    def charged(self) -> int:
        """Everything that counts against the limits: settled plus still reserved."""
        return self.ledger.day_total(utc_day(time.time()))

    @property
    def reserved(self) -> int:
        return self.ledger.reserved_total()

    def stream(self, **kw):
        return self.boto.converse_stream(**(kw or ask()))["stream"]


@pytest.fixture
def bridge(base_env, tmp_path):
    started = []

    def start(*turns, llm=None, server=None, **env):
        port = free_port()
        settings = load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}", **env})
        ledger = UsageLedger(str(tmp_path / f"usage-{port}.sqlite3"))
        fake = FakeClaude(*turns)
        backend = AnthropicBackend("/unused", settings.converse_concurrency, client=fake.client())
        app = create_app(
            settings,
            ledger=ledger,
            llm=llm or FakeLLM(),
            converse_llm=backend,
            embedder=FakeEmbedder(settings.embed_dimension),
        )
        ctx = serve(app, port, **(server or {}))
        endpoint = ctx.__enter__()
        started.append(ctx)
        b = Bridge(app, client(endpoint), fake, ledger, endpoint)
        b.stop = lambda: ctx.__exit__(None, None, None)
        return b

    yield start
    for ctx in started:
        ctx.__exit__(None, None, None)


def until(check, seconds=3.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return bool(check())


def text_of(events) -> str:
    return "".join(
        e["contentBlockDelta"]["delta"].get("text", "") for e in events if "contentBlockDelta" in e
    )


def assemble(events) -> dict:
    """The assistant message as a Converse client keeps it for the next request."""
    blocks: dict[int, dict] = {}
    for e in events:
        if "contentBlockStart" in e:
            use = e["contentBlockStart"]["start"]["toolUse"]
            blocks[e["contentBlockStart"]["contentBlockIndex"]] = {"toolUse": {**use, "input": ""}}
        if "contentBlockDelta" in e:
            i, d = e["contentBlockDelta"]["contentBlockIndex"], e["contentBlockDelta"]["delta"]
            if "text" in d:
                blocks.setdefault(i, {"text": ""})["text"] += d["text"]
            elif "toolUse" in d:
                blocks[i]["toolUse"]["input"] += d["toolUse"]["input"]
            elif "redactedContent" in d["reasoningContent"]:
                blocks[i] = {"reasoningContent": d["reasoningContent"]}
            else:
                r = blocks.setdefault(i, {"reasoningContent": {"reasoningText": {"text": ""}}})
                inner = r["reasoningContent"]["reasoningText"]
                for k, v in d["reasoningContent"].items():
                    inner[k] = inner.get(k, "") + v
    for b in blocks.values():
        if "toolUse" in b:
            b["toolUse"]["input"] = json.loads(b["toolUse"]["input"] or "{}")
    return {"role": "assistant", "content": [blocks[i] for i in sorted(blocks)]}


# --- normal operation ------------------------------------------------------------------


def test_converse_stream_text(bridge):
    b = bridge(Turn(usage=(100, 20, 30, 7)))
    events = list(b.stream())
    assert next(iter(events[0])) == "messageStart" and text_of(events) == "Hello from the fake model."
    assert events[-2] == {"messageStop": {"stopReason": "end_turn"}}
    meta = events[-1]["metadata"]
    assert meta["usage"] == {
        "inputTokens": 100,
        "outputTokens": 20,
        "cacheReadInputTokens": 30,
        "cacheWriteInputTokens": 7,
        "totalTokens": 157,
    }
    assert meta["metrics"]["latencyMs"] >= 0
    assert b.charged == 157 and b.reserved == 0
    assert b.fake.requests[0]["model"] == "claude-haiku-5-5"
    assert b.app.state.counters["bedrock.converse.claude"] == 1


def test_first_bytes_arrive_before_the_end(bridge):
    turn = Turn(pause_after=4)
    b = bridge(turn)
    stream = iter(b.stream())
    got = [next(stream), next(stream)]
    assert not turn.gate.is_set() and text_of(got)
    turn.gate.set()
    assert next(iter(list(stream)[-1])) == "metadata"


def test_non_stream_converse(bridge):
    b = bridge(Turn(blocks=[("thinking", "hm"), ("text", "Hi")], usage=(10, 5, 0, 0)))
    out = b.boto.converse(**ask())
    assert out["output"]["message"]["content"][-1] == {"text": "Hi"}
    assert out["stopReason"] == "end_turn" and out["usage"]["totalTokens"] == 15
    assert b.charged == 15 and b.reserved == 0


def test_non_stream_converse_with_tools(bridge):
    blocks = [
        ("thinking", ""),
        ("redacted",),
        ("tool_use", "t1", "search", {"q": "a"}),
        ("tool_use", "t2", "x", ""),
    ]
    b = bridge(Turn(blocks=blocks), Turn())
    out = b.boto.converse(**ask(toolConfig=TOOLS))
    answer = out["output"]["message"]
    assert out["stopReason"] == "tool_use"
    assert [c["toolUse"]["input"] for c in answer["content"] if "toolUse" in c] == [{"q": "a"}, {}]
    # The fake refuses the history unless signature and redacted data came through unchanged.
    results = [{"toolResult": {"toolUseId": i, "content": [{"text": "r"}]}} for i in ("t1", "t2")]
    b.boto.converse(**{**ask(toolConfig=TOOLS), "messages": [*ask()["messages"], answer, user(*results)]})
    assert b.fake.rejected == []


def test_non_stream_tool_call_cut_off(bridge):
    """Half of the arguments must not look like a tool call the client can run."""
    b = bridge(Turn(blocks=[("tool_use", "t1", "search", '{"q": "a')], stop_reason="max_tokens"))
    with pytest.raises(ClientError) as e:
        b.boto.converse(**ask(toolConfig=TOOLS))
    assert e.value.response["Error"]["Code"] == "ValidationException"
    assert "maxTokens" in e.value.response["Error"]["Message"]
    assert b.charged == 120 and b.reserved == 0


def test_sdk_arguments_in_the_request_cannot_override_it(bridge):
    b = bridge()
    extra = {
        "extra_body": {"max_tokens": 999999, "model": "claude-opus-x"},
        "extra_headers": {"x-injected": "1"},
        "timeout": 1,
        "workspace_id": "injected",
        "user_profile_id": "injected",
        "output_format": {"type": "json_schema", "schema": {}},
    }
    list(b.stream(**ask(additionalModelRequestFields=extra)))
    sent = b.fake.requests[0]
    assert sent["max_tokens"] == 1000 and sent["model"] == "claude-haiku-5-5"
    # Passed on as the unknown fields they are, for the API to judge.
    assert {k: sent[k] for k in extra} == extra
    assert "injected" not in str(b.fake.headers[0].raw)


def test_tool_loop_keeps_reasoning_and_redacts_results(bridge):
    first = Turn(
        blocks=[
            ("thinking", "I should search"),
            ("redacted",),
            ("text", "Searching."),
            ("tool_use", "t1", "search", {"q": "a"}),
            ("tool_use", "t2", "search", {}),
        ]
    )
    again = Turn(blocks=[("thinking", ""), ("tool_use", "t3", "search", {"q": "b"})])
    b = bridge(first, again, Turn())
    messages = ask()["messages"]
    for _ in range(2):
        events = list(b.stream(**{**ask(toolConfig=TOOLS), "messages": messages}))
        assert events[-2] == {"messageStop": {"stopReason": "tool_use"}}
        answer = assemble(events)
        results = [
            {"toolResult": {"toolUseId": c["toolUse"]["toolUseId"], "content": [{"text": text}]}}
            for c, text in zip(
                (c for c in answer["content"] if "toolUse" in c), (f"token {TELEGRAM}", ""), strict=False
            )
        ]
        messages = [*messages, answer, user(*results)]
    assert text_of(b.stream(**{**ask(toolConfig=TOOLS), "messages": messages}))
    assert b.fake.rejected == []  # the fake verified every signature and every redacted block
    second, third = b.fake.requests[1], b.fake.requests[2]
    history = second["messages"][1]["content"]
    assert [c["type"] for c in history] == ["thinking", "redacted_thinking", "text", "tool_use", "tool_use"]
    assert history[0]["thinking"] == "I should search"
    assert [c["tool_use_id"] for c in second["messages"][2]["content"]] == ["t1", "t2"]
    assert TELEGRAM not in json.dumps(b.fake.requests)
    # What was sent before is sent again unchanged, or prompt caching and signatures would break.
    assert third["messages"][: len(second["messages"])] == second["messages"]


def test_auto_cache_by_default_for_requests_with_tools(bridge):
    off = bridge(BRIDGE_CONVERSE_CACHE="off")
    list(off.stream(**ask(toolConfig=TOOLS)))
    assert "cache_control" not in off.fake.requests[0]
    on = bridge()
    list(on.stream(**ask(toolConfig=TOOLS)))
    list(on.stream(**ask()))
    assert on.fake.requests[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in on.fake.requests[1]


# --- refusals before the model ---------------------------------------------------------


def refused(b, call) -> tuple[str, str]:
    with pytest.raises(ClientError) as e:
        call()
    assert b.fake.requests == [] and b.charged == 0
    return e.value.response["Error"]["Code"], e.value.response["Error"]["Message"]


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_checks_before_the_model(bridge, op):
    b = bridge(BRIDGE_MAX_TOKENS_CAP="5000")
    call = getattr(b.boto, op)
    assert refused(b, lambda: call(**{**ask(), "modelId": "other"}))[0] == "ValidationException"
    assert refused(b, lambda: call(**{**ask(), "modelId": EMBED}))[0] == "ValidationException"
    for config in ({}, {"maxTokens": 5001}):
        code, message = refused(b, lambda c=config: call(**{**ask(), "inferenceConfig": c}))
        assert code == "ValidationException" and "max_tokens" in message
    image = user({"image": {"format": "png", "source": {"bytes": b"x"}}})
    assert "image" in refused(b, lambda: call(**{**ask(), "messages": [image]}))[1]
    wrong = client(b.endpoint, secret="wrong")
    assert refused(b, lambda: getattr(wrong, op)(**ask()))[0] == "InvalidSignatureException"
    unsigned = client(b.endpoint, signature_version=UNSIGNED)
    with pytest.raises(ClientError) as e:
        getattr(unsigned, op)(**ask())
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403 and b.fake.requests == []


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_budget_refused(bridge, op):
    b = bridge(BRIDGE_DAILY_TOKEN_LIMIT="500")
    code, message = refused(b, lambda: getattr(b.boto, op)(**ask()))
    # Not a throttling code: Strands would retry that for minutes while the user waits.
    assert code == "ServiceQuotaExceededException" and "limit" in message
    assert b.app.state.counters["bedrock.converse.budget_refused"] == 1


# --- upstream failures -----------------------------------------------------------------


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_upstream_400_before_start(bridge, op):
    text = "prompt is too long: 1000001 tokens > 1000000 maximum"
    b = bridge(Turn(http_error=(400, "invalid_request_error", text)))
    with pytest.raises(ClientError) as e:
        getattr(b.boto, op)(**ask())
    assert e.value.response["Error"] == {"Code": "ValidationException", "Message": text}
    assert b.charged == 0


@pytest.mark.parametrize(
    "error,code,released",
    [
        ("rate_limit_error", "ThrottlingException", True),
        ("authentication_error", "AccessDeniedException", True),
        ("invalid_request_error", "ValidationException", True),
        ("overloaded_error", "ServiceUnavailableException", False),
        ("timeout_error", "ModelTimeoutException", False),
        ("api_error", "ServiceUnavailableException", False),
    ],
)
@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_error_event_before_start(bridge, op, error, code, released):
    b = bridge(Turn(error_after=(0, error)))
    with pytest.raises(ClientError) as e:
        getattr(b.boto, op)(**ask())
    assert e.value.response["Error"]["Code"] == code
    assert (b.charged == 0) is released and (b.reserved == 0) is released


@pytest.mark.parametrize(
    "turn,code",
    [
        (Turn(error_after=(4, "overloaded_error")), "serviceUnavailableException"),
        (Turn(error_after=(4, "rate_limit_error")), "throttlingException"),
        (Turn(end_after=4), "modelStreamErrorException"),
        (Turn(drop_after=4), "modelStreamErrorException"),
    ],
)
def test_failure_mid_stream(bridge, turn, code):
    b = bridge(turn)
    events = []
    with pytest.raises(EventStreamError) as e:
        for event in b.stream():
            events.append(event)
    assert text_of(events) and e.value.response["Error"]["Code"] == code
    # The input is known exactly; the hidden output is not, so the cap is charged.
    assert b.charged == 100 + 1000 and b.reserved == 0


@pytest.mark.parametrize(
    "turn,code",
    [
        (Turn(error_after=(4, "overloaded_error")), "ServiceUnavailableException"),
        (Turn(error_after=(4, "rate_limit_error")), "ThrottlingException"),
        (Turn(end_after=4), "ServiceUnavailableException"),
        (Turn(drop_after=4), "ServiceUnavailableException"),
    ],
)
def test_non_stream_failure_mid_answer(bridge, turn, code):
    """Half an answer is an error, never a 200, and is charged as in a stream."""
    b = bridge(turn)
    with pytest.raises(ClientError) as e:
        b.boto.converse(**ask())
    assert e.value.response["Error"]["Code"] == code
    assert b.charged == 100 + 1000 and b.reserved == 0


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
@pytest.mark.parametrize("turn", [Turn(drop_after=0), Turn(end_after=0)], ids=["dropped", "empty"])
def test_connection_lost_before_start_keeps_the_reservation(bridge, op, turn):
    b = bridge(turn)
    with pytest.raises(ClientError) as e:
        getattr(b.boto, op)(**ask())
    assert e.value.response["Error"]["Code"] == "ServiceUnavailableException"
    assert b.charged == b.reserved > 1000


def test_failure_after_the_final_usage_charges_the_real_usage(bridge):
    # message_start, block start, 4 text deltas, block stop, message_delta, then the cut
    b = bridge(Turn(end_after=8))
    with pytest.raises(EventStreamError):
        list(b.stream())
    assert b.charged == 120 and b.reserved == 0


# --- the client leaves -----------------------------------------------------------------


def slots_free(b) -> bool:
    return b.app.state.converse_slots._value == b.app.state.settings.converse_concurrency


@pytest.mark.parametrize("pause_after", [1, 4], ids=["silent after message_start", "mid text"])
def test_client_leaves(bridge, pause_after):
    b = bridge(Turn(pause_after=pause_after))  # the gate is never opened
    stream = b.stream()
    next(iter(stream))
    stream.close()
    assert until(lambda: b.fake.closed == 1)
    assert until(lambda: b.charged == 100 + 1000 and b.reserved == 0)
    assert until(lambda: slots_free(b))
    assert b.app.state.counters["bedrock.converse.disconnected"] == 1


def test_client_closes_right_after_metadata(bridge):
    b = bridge(*[Turn() for _ in range(20)])
    for _ in range(20):
        stream = b.stream()
        for event in stream:
            if "messageStop" in event:
                break
        stream.close()
    assert until(lambda: slots_free(b))
    assert b.charged == 20 * 120 and b.reserved == 0


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_client_leaves_before_the_first_event(bridge, op):
    b = bridge(Turn(pause_after=0))  # the model has the request but has not answered
    with pytest.raises(ReadTimeoutError):
        getattr(client(b.endpoint, read_timeout=0.3), op)(**ask())
    assert until(lambda: b.fake.closed == 1 and slots_free(b))
    assert b.charged == b.reserved > 1000  # it may have been billed


def test_settled_before_the_client_sees_the_end(bridge):
    b = bridge()
    settle = b.ledger.settle
    b.ledger.settle = lambda *a: (time.sleep(0.2), settle(*a))
    for event in b.stream():
        if "messageStop" in event:
            assert b.reserved == 0 and b.charged == 120


def test_client_leaves_while_queued(bridge):
    running = Turn(pause_after=2)
    b = bridge(running, BRIDGE_CONVERSE_CONCURRENCY="1")
    stream = b.stream()
    next(iter(stream))
    impatient = client(b.endpoint, read_timeout=0.3)
    with pytest.raises(ReadTimeoutError):
        impatient.converse_stream(**ask())
    running.gate.set()
    list(stream)
    assert until(lambda: slots_free(b))
    assert len(b.fake.requests) == 1 and b.charged == 120  # the abandoned one never reached the model


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_shutdown_settles_answers_in_progress(bridge, op):
    b = bridge(Turn(pause_after=4), server={"timeout_graceful_shutdown": 1})
    impatient = client(b.endpoint, read_timeout=20)

    def call():
        answer = getattr(impatient, op)(**ask())
        return list(answer["stream"])

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(call)
        assert until(lambda: b.app.state.converse_slots._value < 4 and b.reserved and b.fake.requests)
        time.sleep(0.2)  # the first events have arrived
        started = time.time()
        b.stop()  # what SIGTERM does
        assert time.time() - started < 5
        assert waiting.exception(10) is not None
    after = UsageLedger(b.ledger.path)
    after.open()
    assert after.reserved_total() == 0 and after.grand_total() == 100 + 1000
    after.close()


# --- concurrency -----------------------------------------------------------------------


def test_slots_cover_the_stream(bridge):
    turn = Turn(pause_after=4)
    b = bridge(turn, Turn(), BRIDGE_CONVERSE_CONCURRENCY="1")
    stream = iter(b.stream())
    next(stream)
    with ThreadPoolExecutor(1) as pool:
        second = pool.submit(lambda: list(b.stream()))
        time.sleep(0.3)
        assert len(b.fake.requests) == 1  # the first answer is still streaming
        turn.gate.set()
        list(stream)
        assert text_of(second.result(5))
    assert len(b.fake.requests) == 2


def test_chat_runs_while_analysis_slots_are_full(bridge):
    class StuckLLM(FakeLLM):
        release = threading.Event()

        async def invoke(self, model, body):
            while not self.release.is_set():
                await asyncio.sleep(0.01)
            return await super().invoke(model, body)

    b = bridge(llm=StuckLLM(), BRIDGE_MAX_CONCURRENCY="1")
    body = {"anthropic_version": "x", "max_tokens": 10, "messages": [{"role": "user", "content": "a"}]}
    with ThreadPoolExecutor(1) as pool:
        analysis = pool.submit(b.boto.invoke_model, modelId=MODEL, body=json.dumps(body))
        try:
            assert until(lambda: b.app.state.invoke_slots.locked())
            assert text_of(b.stream())
            assert not analysis.done()
        finally:
            StuckLLM.release.set()
        analysis.result(5)


# --- logs ------------------------------------------------------------------------------


def test_logs_have_no_content(bridge, caplog):
    caplog.set_level(logging.DEBUG, logger="bridge")
    b = bridge(
        Turn(blocks=[("text", "ANSWERTEXT"), ("tool_use", "t", "search", {"q": "TOOLINPUT"})]),
        Turn(end_after=4),
    )
    list(b.stream(**ask("PROMPTTEXT " + TELEGRAM, toolConfig=TOOLS)))
    with pytest.raises(EventStreamError):
        list(b.stream(**ask("PROMPTTEXT")))
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("bridge"))
    assert "converse" in logged
    for secret in ("ANSWERTEXT", "TOOLINPUT", "PROMPTTEXT", TELEGRAM, "test-secret-access-key"):
        assert secret not in logged


def test_redacted_content_is_bytes_for_the_client(bridge):
    b = bridge(Turn(blocks=[("redacted",), ("text", "x")]))
    deltas = [e["contentBlockDelta"]["delta"] for e in b.stream() if "contentBlockDelta" in e]
    raw = deltas[0]["reasoningContent"]["redactedContent"]
    assert isinstance(raw, bytes) and raw.decode().startswith("redacted+/=")
    assert base64.b64encode(raw)


def test_token_counters_split_by_kind(bridge):
    """Cached tokens count in full in the ledger, so only these show what the cache saves."""
    b = bridge(Turn(usage=(10, 5, 900, 40)))
    list(b.stream())
    assert b.charged == 955
    counted = {k.rsplit(".", 1)[1]: v for k, v in b.app.state.counters.items() if ".tokens." in k}
    assert counted == {"input": 10, "output": 5, "cache_read": 900, "cache_write": 40}
