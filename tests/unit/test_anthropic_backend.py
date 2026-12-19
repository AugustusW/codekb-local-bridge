import json

import anthropic
import httpx2
import pytest

from bridge.errors import ConfigError
from bridge.llm.anthropic_backend import AnthropicBackend, map_sdk_error
from bridge.llm.base import LLMError
from tests.fake_claude import FakeClaude, Turn

REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(cls, status, message="upstream message"):
    body = {"type": "error", "error": {"type": "x", "message": message}}
    resp = httpx2.Response(status, request=REQ, json=body)
    return cls(message, response=resp, body=body)


@pytest.mark.parametrize(
    "err,kind",
    [
        (status_error(anthropic.BadRequestError, 400), "validation"),
        (status_error(anthropic.NotFoundError, 404), "validation"),
        (status_error(anthropic.AuthenticationError, 401), "auth"),
        (status_error(anthropic.PermissionDeniedError, 403), "auth"),
        (status_error(anthropic.RateLimitError, 429), "rate_limit"),
        (status_error(anthropic.InternalServerError, 500), "server"),
        (status_error(anthropic.OverloadedError, 529), "overloaded"),
        (status_error(anthropic.APIStatusError, 529), "overloaded"),
        (anthropic.APITimeoutError(REQ), "timeout"),
        (anthropic.APIConnectionError(request=REQ), "server"),
    ],
)
def test_anthropic_backend_maps_sdk_errors(err, kind):
    assert map_sdk_error(err).kind == kind


def test_validation_keeps_upstream_text():
    msg = "max_tokens: 128001 > 128000, which is the maximum allowed"
    assert map_sdk_error(status_error(anthropic.BadRequestError, 400, msg)).message == msg


def test_auth_message_does_not_echo_upstream():
    e = map_sdk_error(status_error(anthropic.AuthenticationError, 401, "invalid x-api-key sk-ant-abc"))
    assert "sk-ant" not in e.message


def _backend(tmp_path, handler, concurrency=2):
    key = tmp_path / "k"
    key.write_text("sk-test\n")
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    client = anthropic.AsyncAnthropic(api_key="sk-test", max_retries=0, http_client=http)
    return AnthropicBackend(str(key), concurrency, client=client)


def sse(message: dict) -> bytes:
    events = [
        (
            "message_start",
            {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
        ),
        (
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": message["content"][0]["text"]},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 4},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode()


MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-5-5",
    "content": [{"type": "text", "text": "中文 OK"}],
    "stop_sequence": None,
    "usage": {"input_tokens": 18, "output_tokens": 1},
}


async def test_invoke_always_streams_and_returns_message_dict(tmp_path):
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse(MESSAGE))

    b = _backend(tmp_path, handler)
    out = await b.invoke(
        "claude-haiku-5-5",
        {
            "max_tokens": 128000,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive"},
        },
    )
    assert seen[0]["stream"] is True
    assert seen[0]["max_tokens"] == 128000 and seen[0]["model"] == "claude-haiku-5-5"
    assert seen[0]["thinking"] == {"type": "adaptive"}
    assert out["content"][0]["text"] == "中文 OK"
    assert out["stop_reason"] == "end_turn"
    assert out["usage"]["input_tokens"] == 18 and out["usage"]["output_tokens"] == 4


async def test_unknown_body_fields_pass_through(tmp_path):
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse(MESSAGE))

    await _backend(tmp_path, handler).invoke(
        "m", {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}], "future_field": {"a": 1}}
    )
    assert seen[0]["future_field"] == {"a": 1}


async def test_upstream_error_is_mapped_and_not_retried(tmp_path):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx2.Response(
            529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
        )

    b = _backend(tmp_path, handler)
    with pytest.raises(LLMError) as e:
        await b.invoke("m", {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    assert e.value.kind == "overloaded"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "error_type,kind",
    [
        ("overloaded_error", "overloaded"),
        ("rate_limit_error", "rate_limit"),
        ("invalid_request_error", "validation"),
        ("authentication_error", "auth"),
        ("timeout_error", "timeout"),
        ("api_error", "server"),
    ],
)
@pytest.mark.parametrize("events,started", [(0, False), (1, True), (3, True)])
async def test_invoke_maps_an_error_event_by_its_type(tmp_path, error_type, kind, events, started):
    fake = FakeClaude(Turn(error_after=(events, error_type)))
    key = tmp_path / "k"
    key.write_text("sk-test\n")
    b = AnthropicBackend(str(key), 1, client=fake.client())
    with pytest.raises(LLMError) as e:
        await b.invoke("m", {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    assert (e.value.kind, e.value.started) == (kind, started)


def test_anthropic_backend_disables_sdk_retries(tmp_path):
    key = tmp_path / "k"
    key.write_text("sk-test\n")
    assert AnthropicBackend(str(key), 2).client.max_retries == 0


def test_non_streaming_path_does_not_exist():
    import inspect

    import bridge.llm.anthropic_backend as mod

    src = inspect.getsource(mod)
    assert src.count("messages.create(") == src.count("messages.create(**kwargs, stream=True)")
    assert "messages.stream" in src


async def test_check_requires_non_empty_key_file(tmp_path):
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(ConfigError):
        await AnthropicBackend(str(empty), 1).check()
    with pytest.raises(ConfigError):
        await AnthropicBackend(str(tmp_path / "missing"), 1).check()
