"""Real boto3 client -> bridge with the bedrock backend -> a fake Bedrock: Converse forwarded."""

import json
import time

import boto3
import httpx
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError, EventStreamError
from urllib3.exceptions import ReadTimeoutError

from bridge.app import create_app
from bridge.eventstream import encode_event, encode_exception
from bridge.limits import utc_day
from bridge.usage import UsageLedger
from tests.contract.test_invoke_bedrock_passthrough import MODEL, bedrock_settings, make_backend
from tests.fake_bedrock import FakeBedrock
from tests.fakes import FakeEmbedder
from tests.live import free_port, serve
from tests.sigv4 import signed_headers

# totalTokens is deliberately wrong: the bridge adds the four counts itself.
USAGE = {
    "inputTokens": 100,
    "outputTokens": 20,
    "cacheReadInputTokens": 300,
    "cacheWriteInputTokens": 4,
    "totalTokens": 1,
}
FRAMES = [
    encode_event("messageStart", {"role": "assistant"}),
    encode_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "你好"}}),
    encode_event("contentBlockStop", {"contentBlockIndex": 0}),
    encode_event("messageStop", {"stopReason": "end_turn"}),
    encode_event("metadata", {"usage": USAGE, "metrics": {"latencyMs": 5}}),
]
REPLY = {
    "output": {"message": {"role": "assistant", "content": [{"text": "hi"}]}},
    "stopReason": "end_turn",
    "usage": USAGE,
    "metrics": {"latencyMs": 5},
}


class Bridge:
    def __init__(self, app, endpoint, fake, ledger):
        self.app, self.endpoint, self.fake, self.ledger = app, endpoint, fake, ledger

    def client(self, **config):
        return boto3.client(
            "bedrock-runtime",
            endpoint_url=self.endpoint,
            region_name="us-east-1",
            aws_access_key_id="BRIDGETESTKEY",
            aws_secret_access_key="test-secret-access-key",
            config=Config(retries={"total_max_attempts": 1}, **config),
        )

    def stream(self, **kw):
        return list(self.client().converse_stream(**ask(**kw))["stream"])

    def post(self, op: str, body: bytes) -> httpx.Response:
        url = f"{self.endpoint}/model/{MODEL}/{op}"
        return httpx.post(url, content=body, headers=signed_headers("POST", url, body))

    @property
    def charged(self):
        return self.ledger.day_total(utc_day(self.app.state.now()))

    @property
    def reserved(self):
        return self.ledger.reserved_total()

    @property
    def counters(self):
        return self.app.state.counters


def ask(max_tokens=1000, **extra):
    return {
        "modelId": MODEL,
        "messages": [{"role": "user", "content": [{"text": "q"}]}],
        "inferenceConfig": {"maxTokens": max_tokens},
        **extra,
    }


def wire(**kw) -> bytes:
    return json.dumps({k: v for k, v in ask(**kw).items() if k != "modelId"}).encode()


def until(check, seconds=5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


@pytest.fixture
def bridge(base_env, tmp_path):
    started = []

    def start(fake, **env):
        port = free_port()
        settings = bedrock_settings(base_env, tmp_path, port, **env)
        ledger = UsageLedger(str(tmp_path / f"usage-{port}.sqlite3"))
        llm = make_backend(fake)
        app = create_app(
            settings,
            ledger=ledger,
            llm=llm,
            converse_llm=llm,
            embedder=FakeEmbedder(settings.embed_dimension),
        )
        ctx = serve(app, port)
        started.append(ctx)
        return Bridge(app, ctx.__enter__(), fake, ledger)

    yield start
    for ctx in started:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_bytes_are_identical(bridge, size):
    data = b"".join(FRAMES)
    b = bridge(FakeBedrock(chunks=[data[i : i + size] for i in range(0, len(data), size)]))
    body = wire(guardrailConfig={"guardrailIdentifier": "gr-1", "guardrailVersion": "3"})
    r = b.post("converse-stream", body)
    assert r.status_code == 200 and r.headers["content-type"] == "application/vnd.amazon.eventstream"
    assert r.content == data
    assert b.fake.received[0].body == body
    assert b.fake.received[0].raw_path == "/model/global.anthropic.claude-haiku-5-5/converse-stream"
    assert b.charged == 424 and b.reserved == 0 and b.fake.closed == 1


def test_settled_before_the_client_sees_metadata(bridge):
    b = bridge(FakeBedrock(chunks=FRAMES))
    settle = b.ledger.settle
    b.ledger.settle = lambda *a: (time.sleep(0.2), settle(*a))
    seen = []
    for event in b.client().converse_stream(**ask())["stream"]:
        seen += event
        if "metadata" in event:
            assert b.reserved == 0 and b.charged == 424
    assert seen[-1] == "metadata"


def test_non_stream_usage_is_charged(bridge):
    b = bridge(FakeBedrock(body=json.dumps(REPLY).encode()))
    r = b.client().converse(**ask())
    assert r["output"]["message"]["content"] == [{"text": "hi"}]
    assert b.fake.received[0].raw_path.endswith("/converse")
    assert b.charged == 424 and b.reserved == 0
    assert b.counters["bedrock.converse.forward"] == 1
    assert b.counters["bedrock.converse.tokens.cache_read"] == 300
    assert b.counters["bedrock.converse.tokens.cache_write"] == 4
    assert b.counters["bedrock.converse.forward_no_guardrail"] == 1


@pytest.mark.parametrize("usage", [None, {}, {"inputTokens": 5}, {"inputTokens": "5", "outputTokens": 1}])
def test_no_usable_usage_keeps_reservation(bridge, usage):
    b = bridge(FakeBedrock(body=json.dumps({**REPLY, "usage": usage}).encode()))
    assert b.post("converse", wire()).status_code == 200
    assert b.charged == b.reserved > 1000
    assert b.counters["bedrock.converse.forward_no_usage"] == 1


@pytest.mark.parametrize("tail", [[], [encode_exception("throttlingException", "slow down")]])
def test_no_metadata_keeps_reservation(bridge, tail):
    b = bridge(FakeBedrock(chunks=FRAMES[:2] + tail))
    assert b.post("converse-stream", wire()).content == b"".join(FRAMES[:2] + tail)
    assert b.charged == b.reserved > 1000
    assert b.counters["bedrock.converse.forward_no_usage"] == 1


def test_bad_crc_is_forwarded_and_counted(bridge):
    bad = FRAMES[1][:-1] + bytes([FRAMES[1][-1] ^ 1])
    data = [FRAMES[0], bad, *FRAMES[2:]]
    b = bridge(FakeBedrock(chunks=data))
    assert b.post("converse-stream", wire()).content == b"".join(data)
    assert b.charged == 424  # the events after it are still read
    assert b.counters["bedrock.converse.forward_unreadable"] == 1


def test_not_an_event_stream_is_forwarded(bridge):
    b = bridge(FakeBedrock(chunks=[b"<html>", b"not frames at all</html>"]))
    assert b.post("converse-stream", wire()).content == b"<html>not frames at all</html>"
    assert b.charged == b.reserved > 1000


@pytest.mark.parametrize("cut", ["dropped", "truncated"])
def test_connection_lost_mid_event(bridge, cut):
    """The rest of a half-received event is held back, so the error event stays readable."""
    half = FRAMES[1][:20]
    b = bridge(FakeBedrock(chunks=[FRAMES[0], half], drop_after=2 if cut == "dropped" else None))
    stream = b.client().converse_stream(**ask())["stream"]
    assert "messageStart" in next(iter(stream))
    with pytest.raises(EventStreamError, match="modelStreamErrorException"):
        list(stream)
    assert b.charged == b.reserved > 1000


def test_client_leaves_keeps_reservation_and_closes_upstream(bridge):
    b = bridge(FakeBedrock(chunks=FRAMES, pause_after=1))
    stream = b.client().converse_stream(**ask())["stream"]
    next(iter(stream))
    stream.close()
    assert until(lambda: b.fake.closed == 1 and b.app.state.converse_slots._value == 4)
    assert b.charged == b.reserved > 1000


def test_client_leaves_before_bedrock_answers_the_stream(bridge):
    b = bridge(FakeBedrock(chunks=FRAMES, pause_after=0))
    with pytest.raises(ReadTimeoutError):
        list(b.client(read_timeout=0.3).converse_stream(**ask())["stream"])
    assert until(lambda: b.fake.closed == 1 and b.app.state.converse_slots._value == 4)


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
@pytest.mark.parametrize(
    "status,code,kept",
    [
        (400, "ValidationException", False),
        (429, "ThrottlingException", False),
        (503, "ServiceUnavailableException", True),
    ],
)
def test_refusals(bridge, op, status, code, kept):
    fake = FakeBedrock(
        status=status, body=b'{"message":"upstream says no"}', response_headers={"x-amzn-ErrorType": code}
    )
    b = bridge(fake)
    with pytest.raises(ClientError) as e:
        getattr(b.client(), op)(**ask())
    assert e.value.response["Error"] == {"Code": code, "Message": "upstream says no"}
    assert (b.charged > 1000) is kept
    assert b.app.state.converse_slots._value == 4
    assert b.counters[f"bedrock.converse.error.{status}"] == 1


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
def test_redirect_is_503(bridge, op):
    b = bridge(FakeBedrock(status=302, body=b"", response_headers={"location": "https://evil.example.com/"}))
    with pytest.raises(ClientError) as e:
        getattr(b.client(), op)(**ask())
    assert e.value.response["Error"]["Code"] == "ServiceUnavailableException"
    assert len(b.fake.received) == 1


@pytest.mark.parametrize("op", ["converse", "converse_stream"])
@pytest.mark.parametrize(
    "exc,code,kept",
    [
        (httpx.ConnectError("refused"), "ServiceUnavailableException", False),
        (httpx.ReadTimeout("slow"), "ModelTimeoutException", True),
    ],
)
def test_transport_errors(bridge, op, exc, code, kept):
    b = bridge(FakeBedrock(raise_exc=exc))
    with pytest.raises(ClientError) as e:
        getattr(b.client(), op)(**ask())
    assert e.value.response["Error"]["Code"] == code
    assert (b.charged > 1000) is kept


@pytest.mark.parametrize(
    "body",
    [
        wire().replace(b'{"maxTokens": 1000}', b'{"maxTokens": 999999, "maxTokens": 10}'),
        wire(additionalModelRequestFields={"max_tokens": 999999}),
        wire(max_tokens=999999),
        wire(max_tokens=0),
        wire(inferenceConfig={}),
    ],
    ids=["duplicate", "second place", "too large", "zero", "missing"],
)
@pytest.mark.parametrize("op", ["converse", "converse-stream"])
def test_max_tokens_is_checked(bridge, op, body):
    b = bridge(FakeBedrock(chunks=FRAMES))
    r = b.post(op, body)
    assert r.status_code == 400 and r.headers["x-amzn-errortype"] == "ValidationException"
    assert b.fake.received == [] and b.charged == 0


def test_budget_refusal(bridge):
    b = bridge(FakeBedrock(chunks=FRAMES), BRIDGE_DAILY_TOKEN_LIMIT="500")
    with pytest.raises(ClientError) as e:
        b.stream()
    assert e.value.response["Error"]["Code"] == "ServiceQuotaExceededException"
    assert b.fake.received == []
