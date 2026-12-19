import warnings

import pytest

from bridge.app import create_app
from bridge.config import load_settings
from bridge.errors import ConfigError
from bridge.llm.anthropic_backend import AnthropicBackend
from bridge.llm.base import LLMError
from tests.fake_claude import FakeClaude, Turn, sign

BODY = {"max_tokens": 128000, "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}


def backend(fake: FakeClaude) -> AnthropicBackend:
    return AnthropicBackend("/unused", 2, client=fake.client())


async def collect(fake: FakeClaude, body=BODY) -> list[dict]:
    return [e async for e in backend(fake).open_stream("claude-haiku-5-5", body)]


async def test_open_stream_yields_raw_events():
    fake = FakeClaude(Turn(blocks=[("thinking", "hm"), ("text", "Hi"), ("tool_use", "t", "n", {"a": 1})]))
    events = await collect(fake, {**BODY, "future_field": 1})
    kinds = {e["type"] for e in events}
    assert events[0]["type"] == "message_start" and events[-1]["type"] == "message_stop"
    # No events the SDK makes up (text, input_json, thinking, signature).
    assert kinds == {
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    }
    sent = fake.requests[0]
    assert sent["stream"] is True and sent["max_tokens"] == 128000 and sent["model"] == "claude-haiku-5-5"
    assert sent["future_field"] == 1


@pytest.mark.parametrize(
    "error_type,kind",
    [
        ("overloaded_error", "overloaded"),
        ("rate_limit_error", "rate_limit"),
        ("invalid_request_error", "validation"),
        ("authentication_error", "auth"),
        ("permission_error", "auth"),
        ("timeout_error", "timeout"),
        ("api_error", "server"),
        ("something_new", "server"),
    ],
)
async def test_stream_error_event_is_classified(error_type, kind):
    with pytest.raises(LLMError) as e:
        await collect(FakeClaude(Turn(error_after=(0, error_type))))
    assert e.value.kind == kind


async def test_http_error_before_the_stream_keeps_its_text():
    with pytest.raises(LLMError) as e:
        await collect(
            FakeClaude(Turn(http_error=(400, "invalid_request_error", "prompt is too long: 9 > 8")))
        )
    assert (e.value.kind, e.value.message) == ("validation", "prompt is too long: 9 > 8")


async def test_closing_the_generator_closes_upstream():
    fake = FakeClaude()
    stream = backend(fake).open_stream("m", BODY)
    await anext(stream)
    await anext(stream)
    assert fake.closed == 0
    await stream.aclose()
    assert fake.closed == 1


def _history(*blocks, results=()):
    return {
        "max_tokens": 5,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "q"}]},
            {"role": "assistant", "content": list(blocks)},
            {"role": "user", "content": [*results, {"type": "text", "text": "next"}]},
        ],
    }


@pytest.mark.parametrize(
    "body,problem",
    [
        (_history({"type": "thinking", "thinking": "changed", "signature": sign("n", "was")}), "signature"),
        (_history({"type": "redacted_thinking", "data": "made up"}), "redacted_thinking"),
        (_history({"type": "tool_use", "id": "t", "name": "n", "input": {}}), "tool_result"),
        (_history({"type": "text", "text": ""}), "non-empty"),
    ],
)
async def test_fake_claude_rejects_what_the_api_rejects(body, problem):
    with pytest.raises(LLMError, match=problem) as e:
        await collect(FakeClaude(), body)
    assert e.value.kind == "validation"


async def test_fake_claude_accepts_its_own_signature():
    ok = _history({"type": "thinking", "thinking": "was", "signature": sign("n", "was")})
    assert (await collect(FakeClaude(), ok))[-1]["type"] == "message_stop"


def test_converse_settings(base_env):
    s = load_settings(base_env)
    assert s.converse_concurrency == 4 and s.converse_cache is True
    s = load_settings({**base_env, "BRIDGE_CONVERSE_CONCURRENCY": "2", "BRIDGE_CONVERSE_CACHE": "OFF"})
    assert s.converse_concurrency == 2 and s.converse_cache is False


@pytest.mark.parametrize(
    "name,value", [("BRIDGE_CONVERSE_CONCURRENCY", "0"), ("BRIDGE_CONVERSE_CACHE", "maybe")]
)
def test_bad_converse_settings(base_env, name, value):
    with pytest.raises(ConfigError, match=name):
        load_settings({**base_env, name: value})


class Closable:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


async def test_shutdown_closes_both_backends_once(base_env):
    settings = load_settings(base_env)
    llm, converse = Closable(), Closable()
    app = create_app(settings, llm=llm, converse_llm=converse)
    async with app.router.lifespan_context(app):
        assert app.state.converse_llm is converse
    assert (llm.closed, converse.closed) == (1, 1)
    shared = Closable()
    app = create_app(settings, llm=shared, converse_llm=shared)
    async with app.router.lifespan_context(app):
        pass
    assert shared.closed == 1


async def test_aclose_without_a_client_does_nothing():
    await AnthropicBackend("/missing", 1).aclose()


@pytest.mark.parametrize("name", ["anthropic", "batch"])
def test_claude_backends_get_a_separate_converse_backend(base_env, monkeypatch, name):
    from bridge.app import app_from_env

    for k, v in {**base_env, "BRIDGE_LLM_BACKEND": name}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    state = app_from_env().state
    assert isinstance(state.converse_llm, AnthropicBackend) and state.converse_llm is not state.llm


async def test_unknown_content_does_not_reach_stderr():
    """pydantic warns about a type it does not know, quoting the value."""
    fake = FakeClaude(Turn(blocks=[("future", "SECRETTEXT")]), Turn(blocks=[("future", "SECRETTEXT")]))
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        events = await collect(fake)
        await backend(fake).invoke("claude-haiku-5-5", BODY)
    assert events[1]["content_block"]["note"] == "SECRETTEXT"  # the sample did take that path
    assert not [w for w in seen if "SECRETTEXT" in str(w.message)]


async def test_invoke_refuses_half_an_answer():
    """Without this, an analysis would store a summary that stops in the middle."""
    fake = FakeClaude(Turn(end_after=4))
    with pytest.raises(LLMError) as e:
        await backend(fake).invoke("claude-haiku-5-5", BODY)
    assert e.value.kind == "server"


async def test_invoke_sends_sdk_arguments_as_plain_fields():
    fake = FakeClaude()
    extra = {"extra_body": {"max_tokens": 999999}, "timeout": 1, "stream": False, "workspace_id": "injected"}
    await backend(fake).invoke("claude-haiku-5-5", {**BODY, **extra})
    sent = fake.requests[0]
    assert sent["max_tokens"] == 128000 and sent["stream"] is True
    assert sent["extra_body"] == {"max_tokens": 999999}
    assert "injected" not in str(fake.headers[0].raw)
