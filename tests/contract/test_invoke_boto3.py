"""Real boto3 bedrock-runtime client against the bridge with a fake model backend."""

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from bridge.app import create_app
from bridge.config import load_settings
from bridge.embedding import EmbeddingError
from bridge.limits import utc_day
from bridge.llm.base import LLMError
from bridge.usage import UsageLedger
from tests.fakes import FakeEmbedder, FakeLLM
from tests.live import client, free_port, serve

MODEL = "us.anthropic.claude-opus-4-6-v1"
ARN = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-opus-4-6-v1"
EMBED = "amazon.titan-embed-text-v2:0"
AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"  # pragma: allowlist secret


def request(prompt="Summarize this.", max_tokens=1000, **extra):
    return {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        **extra,
    }


@pytest.fixture
def bridge(base_env, tmp_path):
    def start(llm=None, embedder=None, **env):
        port = free_port()
        settings = load_settings(
            {
                **base_env,
                "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}",
                "BRIDGE_MODEL_MAP": json.dumps({MODEL: "claude-haiku-5-5", ARN: "claude-haiku-5-5"}),
                "BRIDGE_MAX_TOKENS_CAP": "128000",
                **env,
            }
        )
        ledger = UsageLedger(str(tmp_path / f"usage-{port}.sqlite3"))
        llm = llm or FakeLLM()
        embedder = embedder or FakeEmbedder(settings.embed_dimension)
        app = create_app(settings, ledger=ledger, llm=llm, embedder=embedder)
        ctx = serve(app, port)
        endpoint = ctx.__enter__()
        started.append(ctx)
        c = client("bedrock-runtime", endpoint)
        c.app, c.llm, c.embedder, c.ledger = app, llm, embedder, ledger
        return c

    started = []
    yield start
    for ctx in started:
        ctx.__exit__(None, None, None)


def invoke(c, body, model=MODEL, **kw):
    r = c.invoke_model(modelId=model, body=json.dumps(body, ensure_ascii=False).encode(), **kw)
    return json.loads(r["body"].read())


def test_invoke_returns_fields_codekb_reads(bridge):
    c = bridge()
    out = invoke(c, request())
    assert out["content"][0]["text"] == "summary text"
    assert out["stop_reason"] == "end_turn"
    assert out["usage"]["input_tokens"] == 100 and out["usage"]["output_tokens"] == 20
    assert c.app.state.counters["bedrock.invoke.claude"] == 1


def test_anthropic_version_stripped_and_model_mapped(bridge):
    c = bridge()
    invoke(c, request(thinking={"type": "adaptive"}, output_config={"effort": "low"}))
    model, body = c.llm.calls[0]
    assert model == "claude-haiku-5-5"
    assert "anthropic_version" not in body
    assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": "low"}
    assert body["max_tokens"] == 1000


def test_strip_fields_removes_only_listed(bridge):
    c = bridge(BRIDGE_STRIP_FIELDS="output_config")
    invoke(c, request(thinking={"type": "adaptive"}, output_config={"effort": "low"}))
    _, body = c.llm.calls[0]
    assert "output_config" not in body and body["thinking"] == {"type": "adaptive"}


def test_arn_model_id_routes(bridge):
    c = bridge()
    invoke(c, request(), model=ARN)
    assert c.llm.calls[0][0] == "claude-haiku-5-5"


@pytest.mark.parametrize(
    "kind,code,status",
    [
        ("validation", "ValidationException", 400),
        ("auth", "AccessDeniedException", 403),
        ("rate_limit", "ThrottlingException", 429),
        ("overloaded", "ServiceUnavailableException", 503),
        ("server", "ServiceUnavailableException", 503),
        ("timeout", "ModelTimeoutException", 408),
    ],
)
def test_error_mapping(bridge, kind, code, status):
    c = bridge(llm=FakeLLM(error=LLMError(kind, "upstream says no")))
    with pytest.raises(c.exceptions.ClientError) as e:
        invoke(c, request())
    assert e.value.response["Error"]["Code"] == code
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == status
    if kind == "auth":
        assert code != "ValidationException"


def test_validation_message_passthrough(bridge):
    c = bridge(llm=FakeLLM(error=LLMError("validation", "thinking: unsupported")))
    with pytest.raises(c.exceptions.ValidationException) as e:
        invoke(c, request())
    assert "thinking: unsupported" in e.value.response["Error"]["Message"]


def test_embed_dispatch(bridge):
    c = bridge()
    out = invoke(c, {"inputText": "def foo(): pass", "dimensions": 1024}, model=EMBED)
    assert len(out["embedding"]) == 1024
    assert c.embedder.calls == ["def foo(): pass"]
    assert c.llm.calls == []
    assert c.ledger.day_total(utc_day(c.app.state.now())) == 0
    assert c.app.state.counters["bedrock.invoke.embed.primary"] == 1


def test_embed_dimension_mismatch_rejected(bridge):
    c = bridge()
    with pytest.raises(c.exceptions.ValidationException):
        invoke(c, {"inputText": "x", "dimensions": 512}, model=EMBED)
    assert c.embedder.calls == []


@pytest.mark.parametrize(
    "error,code",
    [
        (EmbeddingError("too_long", "the input length exceeds the context length"), "ValidationException"),
        # The embedding model answered with another size: the bridge's setup is wrong, not the request.
        (EmbeddingError("dimension", "got 768"), "ServiceUnavailableException"),
        (EmbeddingError("unavailable", "refused"), "ServiceUnavailableException"),
    ],
)
def test_embed_errors(bridge, error, code):
    c = bridge(embedder=FakeEmbedder(1024, error=error))
    with pytest.raises(c.exceptions.ClientError) as e:
        invoke(c, {"inputText": "x"}, model=EMBED)
    assert e.value.response["Error"]["Code"] == code


def test_rejected_requests_never_reach_backend(bridge):
    c = bridge(BRIDGE_MAX_TOKENS_CAP="2000")
    endpoint = c.meta.endpoint_url
    cases = {
        "unsigned": lambda: __import__("httpx").post(
            f"{endpoint}/model/{MODEL}/invoke",
            content=json.dumps(request()),
            headers={"content-type": "application/json"},
        ),
        "wrong signature": lambda: invoke(client("bedrock-runtime", endpoint, secret="wrong"), request()),
        "text/plain": lambda: invoke(c, request(), contentType="text/plain"),
        "model not allowed": lambda: invoke(c, request(), model="us.anthropic.claude-other-v1"),
        "max_tokens over cap": lambda: invoke(c, request(max_tokens=2001)),
    }
    for name, call in cases.items():
        try:
            r = call()
        except c.exceptions.ClientError:
            continue
        assert getattr(r, "status_code", 200) >= 400, name
    assert c.llm.calls == []
    assert c.ledger.grand_total() == 0


def test_budget_exhausted_is_throttling_and_backend_not_called(bridge):
    c = bridge(BRIDGE_DAILY_TOKEN_LIMIT="500")
    with pytest.raises(c.exceptions.ThrottlingException) as e:
        invoke(c, request(max_tokens=1000))
    assert "Bridge token limit reached" in e.value.response["Error"]["Message"]
    assert c.llm.calls == []


def test_usage_settled_with_actual(bridge):
    c = bridge()
    invoke(c, request(max_tokens=50000))
    assert c.ledger.day_total(utc_day(c.app.state.now())) == 120


def test_reservation_kept_on_timeout(bridge):
    c = bridge(llm=FakeLLM(error=LLMError("timeout", "slow")))
    with pytest.raises(c.exceptions.ClientError):
        invoke(c, request(max_tokens=1000))
    assert c.ledger.day_total(utc_day(c.app.state.now())) >= 1000


def test_reservation_released_on_rate_limit(bridge):
    """User decision 2026-12-18 (I1 option A): a 429 is refused before processing, nothing billed."""
    c = bridge(llm=FakeLLM(error=LLMError("rate_limit", "slow down")))
    with pytest.raises(c.exceptions.ThrottlingException):
        invoke(c, request(max_tokens=1000))
    assert c.ledger.day_total(utc_day(c.app.state.now())) == 0


def test_reservation_kept_when_the_answer_had_begun(bridge):
    c = bridge(llm=FakeLLM(error=LLMError("rate_limit", "slow down", started=True)))
    with pytest.raises(c.exceptions.ThrottlingException):
        invoke(c, request(max_tokens=1000))
    assert c.ledger.day_total(utc_day(c.app.state.now())) >= 1000


def test_reservation_taken_only_once_a_slot_is_free(bridge):
    """Requests waiting for a concurrency slot hold no reservation (pre-pr-review M3)."""
    gate = threading.Event()
    seen_reserved: list[int] = []

    class GatedLLM(FakeLLM):
        async def invoke(self, model, body):
            seen_reserved.append(c.ledger.day_total(utc_day(c.app.state.now())))
            if len(seen_reserved) == 1:
                await asyncio.to_thread(gate.wait, 10)
            return await super().invoke(model, body)

    c = bridge(llm=GatedLLM(), BRIDGE_MAX_CONCURRENCY="1")

    def run(_):
        return invoke(c, request(max_tokens=1000))

    slots = c.app.state.invoke_slots
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(run, i) for i in range(3)]
        try:
            # Wait until one request is at the model and the other two queue for the slot
            # (asyncio.Semaphore keeps waiters in _waiters), so a reserve-before-slot bug shows.
            deadline = time.time() + 5
            while time.time() < deadline and not (seen_reserved and len(slots._waiters or ()) == 2):
                time.sleep(0.01)
            assert len(slots._waiters or ()) == 2, "the other two requests never queued"
            reserved_while_queued = c.ledger.day_total(utc_day(c.app.state.now()))
        finally:
            gate.set()
        for f in futures:
            f.result(timeout=10)
    one_estimate = seen_reserved[0]
    assert reserved_while_queued == one_estimate  # not three reservations


def test_reservation_released_when_redaction_fails(bridge, monkeypatch):
    import bridge.bedrock_routes as routes

    def boom(payload):
        raise RuntimeError("redaction bug")

    monkeypatch.setattr(routes, "redact_messages", boom)
    c = bridge()
    with pytest.raises(c.exceptions.ClientError):
        invoke(c, request(max_tokens=1000))
    assert c.ledger.day_total(utc_day(c.app.state.now())) == 0
    assert c.llm.calls == []


def test_reservation_released_on_validation_error(bridge):
    c = bridge(llm=FakeLLM(error=LLMError("validation", "bad")))
    with pytest.raises(c.exceptions.ValidationException):
        invoke(c, request(max_tokens=1000))
    assert c.ledger.day_total(utc_day(c.app.state.now())) == 0


def test_secret_never_reaches_backend(bridge):
    c = bridge()
    invoke(c, request(prompt=f"config:\naws_key = '{AWS_ID}'"))
    assert AWS_ID not in json.dumps(c.llm.calls[0][1])
    assert c.app.state.counters["redaction.requests"] == 1


def test_redaction_off_passes_through(bridge):
    c = bridge(BRIDGE_REDACTION="off")
    invoke(c, request(prompt=f"aws_key = '{AWS_ID}'"))
    assert AWS_ID in json.dumps(c.llm.calls[0][1])


def test_invoke_accepts_8mb_body(bridge):
    c = bridge(BRIDGE_DAILY_TOKEN_LIMIT="100000000")
    big = "x = 1  # 中文註解\n" * 450_000
    assert len(big.encode()) > 8_000_000
    invoke(c, request(prompt=big))
    assert c.llm.calls[0][1]["messages"][0]["content"] == big


def test_invoke_roundtrips_cjk(bridge):
    c = bridge(llm=FakeLLM(text="這個函式負責解析設定檔 ✅"))
    out = invoke(c, request(prompt="說明這段程式 🔍"))
    assert out["content"][0]["text"] == "這個函式負責解析設定檔 ✅"
    assert c.llm.calls[0][1]["messages"][0]["content"] == "說明這段程式 🔍"


def test_logs_contain_no_body_or_credentials(bridge, caplog):
    caplog.set_level(logging.DEBUG)
    c = bridge()
    invoke(c, request(prompt=f"ZXQ-CANARY-BODY aws_key = '{AWS_ID}'"))
    c2 = client("bedrock-runtime", c.meta.endpoint_url, secret="wrong")
    with pytest.raises(c2.exceptions.ClientError):
        invoke(c2, request(prompt="ZXQ-CANARY-BODY"))
    # Only the server side: the boto3 client in this same process logs its own request at DEBUG.
    text = "\n".join(
        f"{r.getMessage()} {r.exc_text or ''}"
        for r in caplog.records
        if r.name.startswith(("bridge", "uvicorn"))
    )
    assert "ZXQ-CANARY-BODY" not in text
    assert AWS_ID not in text
    assert "test-secret-access-key" not in text
    assert "AWS4-HMAC-SHA256" not in text and "Signature=" not in text
    assert "invoke model=" in text  # the log line itself exists
