"""bedrock backend end to end: the real boto3 client as CodeKB -> bridge -> local fake Bedrock."""

import asyncio
import json
import logging

import boto3
import httpx
import pytest
from botocore.config import Config

from bridge.app import create_app
from bridge.config import load_settings
from bridge.health import startup_checks
from bridge.limits import utc_day
from bridge.llm.bedrock_backend import BedrockBackend
from bridge.usage import UsageLedger
from tests.fake_bedrock import ACCESS_KEY, ENDPOINT, REGION, SECRET, FakeBedrock, anthropic_reply
from tests.fakes import FakeEmbedder
from tests.live import free_port, serve
from tests.sigv4 import signed_headers

MODEL = "us.anthropic.claude-opus-4-6-v1"
TARGET = "global.anthropic.claude-haiku-5-5"
EMBED = "amazon.titan-embed-text-v2:0"
AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"  # pragma: allowlist secret


def request(prompt="Summarize this.", max_tokens=1000):
    return {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }


def raw(body: dict) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode()


def bedrock_settings(base_env, tmp_path, port, **env):
    secret = tmp_path / "bedrock.secret"
    secret.write_text(SECRET)
    base = {k: v for k, v in base_env.items() if k != "BRIDGE_ANTHROPIC_KEY_FILE"}
    return load_settings(
        {
            **base,
            "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}",
            "BRIDGE_MODEL_MAP": json.dumps({MODEL: TARGET}),
            "BRIDGE_LLM_BACKEND": "bedrock",
            "BRIDGE_BEDROCK_REGION": REGION,
            "BRIDGE_BEDROCK_ACCESS_KEY_ID": ACCESS_KEY,
            "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE": str(secret),
            **env,
        }
    )


def make_backend(fake: FakeBedrock) -> BedrockBackend:
    return BedrockBackend(
        region=REGION,
        endpoint_url=ENDPOINT,
        client=fake.client(),
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET,
    )


def one_shot_client(endpoint: str, secret: str = "test-secret-access-key"):
    # One attempt in total: boto3's retries would send a refused request twice and blur the
    # counts these tests read (tests.live.client still retries once in legacy mode).
    return boto3.client(
        "bedrock-runtime",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="BRIDGETESTKEY",
        aws_secret_access_key=secret,
        config=Config(retries={"total_max_attempts": 1}),
    )


@pytest.fixture
def bridge(base_env, tmp_path):
    started = []

    def start(fake: FakeBedrock | None = None, **env):
        port = free_port()
        settings = bedrock_settings(base_env, tmp_path, port, **env)
        fake = fake or FakeBedrock()
        ledger = UsageLedger(str(tmp_path / f"usage-{port}.sqlite3"))
        embedder = FakeEmbedder(settings.embed_dimension)
        app = create_app(settings, ledger=ledger, llm=make_backend(fake), embedder=embedder)
        ctx = serve(app, port)
        endpoint = ctx.__enter__()
        started.append(ctx)
        c = one_shot_client(endpoint)
        c.app, c.fake, c.ledger, c.embedder = app, fake, ledger, embedder
        return c

    yield start
    for ctx in started:
        ctx.__exit__(None, None, None)


def invoke(c, body, model=MODEL, **kw):
    r = c.invoke_model(modelId=model, body=raw(body) if isinstance(body, dict) else body, **kw)
    return json.loads(r["body"].read())


def today(c) -> int:
    return c.ledger.day_total(utc_day(c.app.state.now()))


def test_passthrough_end_to_end(bridge):
    c = bridge()
    out = invoke(c, request(), guardrailIdentifier="g1", guardrailVersion="1")
    assert out["content"][0]["text"] == "bedrock text"
    got = c.fake.received[0]
    assert got.raw_path == f"/model/{TARGET}/invoke"
    assert got.headers["x-amzn-bedrock-guardrailidentifier"] == "g1"
    assert got.headers["x-amzn-bedrock-guardrailversion"] == "1"
    assert c.app.state.counters["bedrock.invoke.forward"] == 1
    assert c.app.state.counters["bedrock.invoke.forward_no_guardrail"] == 0


def test_passthrough_body_unchanged_no_redaction(bridge):
    """Spec acceptance 8, bedrock half: no redaction, bytes unchanged, redaction setting on."""
    c = bridge()
    assert c.app.state.settings.redaction is True
    body = raw(request(prompt=f"說明這段程式 aws_key = '{AWS_ID}' 🔍"))
    invoke(c, body)
    sent = c.fake.received[0].body
    assert sent == body
    assert AWS_ID.encode() in sent and b"anthropic_version" in sent


def test_passthrough_strip_fields_not_applied(bridge):
    c = bridge(BRIDGE_STRIP_FIELDS="output_config")
    body = raw({**request(), "output_config": {"effort": "low"}})
    invoke(c, body)
    assert c.fake.received[0].body == body


def test_passthrough_four_limits_still_apply(bridge):
    c = bridge(BRIDGE_DAILY_TOKEN_LIMIT="5000")
    bad = one_shot_client(c.meta.endpoint_url, secret="wrong")
    with pytest.raises(bad.exceptions.ClientError):
        invoke(bad, request())
    with pytest.raises(c.exceptions.ValidationException):
        invoke(c, request(), model="anthropic.not-allowed")
    with pytest.raises(c.exceptions.ValidationException, match="max_tokens"):
        invoke(c, request(max_tokens=200000))
    with pytest.raises(c.exceptions.ThrottlingException):
        invoke(c, request(max_tokens=6000))
    assert c.fake.received == []
    assert c.app.state.counters["bedrock.invoke.budget_refused"] == 1


def test_passthrough_duplicate_keys_rejected(bridge):
    c = bridge()
    # Python's json keeps the last value (1, under the cap); a parser that keeps the first would
    # see 500000. Either way the request must not be forwarded.
    body = b'{"anthropic_version":"bedrock-2023-05-31","max_tokens":500000,"messages":[],"max_tokens":1}'
    with pytest.raises(c.exceptions.ValidationException, match="repeats the key 'max_tokens'"):
        invoke(c, body)
    assert c.fake.received == []
    assert today(c) == 0


def test_passthrough_settles_actual_usage(bridge):
    c = bridge()
    invoke(c, request(max_tokens=50000))
    assert today(c) == 120


@pytest.mark.parametrize(
    ("status", "error_type", "kept"),
    [
        (400, "ValidationException", False),
        (401, "UnrecognizedClientException", False),
        (403, "AccessDeniedException", False),
        (404, "ResourceNotFoundException", False),
        (413, "ValidationException", False),
        (422, "ValidationException", False),
        (429, "ThrottlingException", False),
        (424, "ModelErrorException", True),
        (500, "InternalServerException", True),
        (503, "ServiceUnavailableException", True),
    ],
)
def test_passthrough_reservation_by_status(bridge, status, error_type, kept):
    fake = FakeBedrock(
        status=status,
        body=b'{"message":"upstream says no"}',
        response_headers={"x-amzn-ErrorType": error_type},
    )
    c = bridge(fake, BRIDGE_DAILY_TOKEN_LIMIT="100000000")
    with pytest.raises(c.exceptions.ClientError) as ei:
        invoke(c, request(max_tokens=1000))
    assert ei.value.response["Error"]["Code"] == error_type
    assert ei.value.response["ResponseMetadata"]["HTTPStatusCode"] == status
    assert (today(c) >= 1000) is kept
    assert c.app.state.counters[f"bedrock.invoke.forward_error.{status}"] == 1


def test_passthrough_upstream_error_message_reaches_boto3(bridge):
    fake = FakeBedrock(
        status=400,
        body=b'{"message":"max_tokens: too large"}',
        response_headers={"x-amzn-ErrorType": "ValidationException"},
    )
    c = bridge(fake)
    with pytest.raises(c.exceptions.ValidationException) as ei:
        invoke(c, request())
    assert ei.value.response["Error"]["Message"] == "max_tokens: too large"


@pytest.mark.parametrize(
    ("status", "code"),
    [(503, "InternalServerException"), (429, "ThrottlingException"), (400, "ValidationException")],
)
def test_passthrough_missing_error_type_filled(bridge, status, code):
    c = bridge(FakeBedrock(status=status, body=b'{"message":"no type"}'))
    with pytest.raises(c.exceptions.ClientError) as ei:
        invoke(c, request())
    assert ei.value.response["Error"]["Code"] == code


async def test_passthrough_unsendable_header_releases(base_env, tmp_path):
    """A header value that is not ASCII cannot be forwarded: 400, nothing sent, budget released."""
    fake = FakeBedrock()
    settings = bedrock_settings(base_env, tmp_path, 1, BRIDGE_ALLOWED_HOSTS="testserver")
    ledger = UsageLedger(str(tmp_path / "h.sqlite3"))
    ledger.open()
    app = create_app(settings, ledger=ledger, llm=make_backend(fake), embedder=FakeEmbedder(1024))
    body = raw(request(max_tokens=1000))
    headers = signed_headers(
        "POST", f"http://testserver/model/{MODEL}/invoke", body, headers={"Content-Type": "application/json"}
    )
    headers["X-Amzn-Bedrock-Request-Metadata"] = "caf\xe9".encode("latin-1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        r = await http.post(f"/model/{MODEL}/invoke", content=body, headers=headers)
    assert r.status_code == 400
    assert r.headers["x-amzn-errortype"] == "ValidationException"
    assert fake.received == []
    assert ledger.day_total(utc_day(app.state.now())) == 0


@pytest.mark.parametrize(
    ("exc", "status", "code", "kept"),
    [
        (httpx.ReadTimeout("slow"), 408, "ModelTimeoutException", True),
        (httpx.ConnectError("refused"), 503, "ServiceUnavailableException", False),
        (httpx.RemoteProtocolError("bad"), 503, "ServiceUnavailableException", True),
    ],
)
def test_passthrough_transport_errors(bridge, exc, status, code, kept):
    c = bridge(FakeBedrock(raise_exc=exc))
    with pytest.raises(c.exceptions.ClientError) as ei:
        invoke(c, request(max_tokens=1000))
    assert ei.value.response["Error"]["Code"] == code
    assert ei.value.response["ResponseMetadata"]["HTTPStatusCode"] == status
    assert (today(c) >= 1000) is kept


def test_passthrough_redirect_not_followed(bridge):
    fake = FakeBedrock(status=302, body=b"", response_headers={"location": "https://evil.example.com/"})
    c = bridge(fake)
    with pytest.raises(c.exceptions.ServiceUnavailableException):
        invoke(c, request(max_tokens=1000))
    assert len(fake.received) == 1
    assert today(c) >= 1000


def test_passthrough_no_usage_keeps_reservation(bridge):
    reply = anthropic_reply()
    del reply["usage"]
    c = bridge(FakeBedrock(body=json.dumps(reply).encode()))
    invoke(c, request(max_tokens=1000))
    assert today(c) >= 1000
    assert c.app.state.counters["bedrock.invoke.forward_no_usage"] == 1


def test_passthrough_non_object_json_keeps_reservation(bridge):
    c = bridge(FakeBedrock(body=b"[]"))
    r = c.invoke_model(modelId=MODEL, body=raw(request(max_tokens=1000)))
    assert r["body"].read() == b"[]"
    assert today(c) >= 1000
    assert c.app.state.counters["bedrock.invoke.forward_no_usage"] == 1


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"X-Amzn-Bedrock-Input-Token-Count": "70", "X-Amzn-Bedrock-Output-Token-Count": "5"}, 75),
        ({"X-Amzn-Bedrock-Input-Token-Count": "70"}, None),
        ({"X-Amzn-Bedrock-Input-Token-Count": "70", "X-Amzn-Bedrock-Output-Token-Count": "-5"}, None),
    ],
)
def test_passthrough_usage_from_headers(bridge, headers, expected):
    reply = anthropic_reply()
    del reply["usage"]
    c = bridge(FakeBedrock(body=json.dumps(reply).encode(), response_headers=headers))
    invoke(c, request(max_tokens=1000))
    if expected is None:
        assert today(c) >= 1000
    else:
        assert today(c) == expected


def test_passthrough_counts_missing_guardrail(bridge):
    c = bridge()
    invoke(c, request())
    invoke(c, request(), guardrailIdentifier="g1", guardrailVersion="1")
    assert c.app.state.counters["bedrock.invoke.forward_no_guardrail"] == 1


def test_embed_still_local_under_bedrock(bridge):
    c = bridge()
    r = c.invoke_model(modelId=EMBED, body=json.dumps({"inputText": "hello"}))
    assert len(json.loads(r["body"].read())["embedding"]) == 1024
    assert c.fake.received == []
    assert c.embedder.calls == ["hello"]


def test_passthrough_logs_no_body_or_credentials(bridge, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    c = bridge()
    invoke(c, request(prompt=f"ZXQ-CANARY-BODY aws_key = '{AWS_ID}'"))
    text = "\n".join(
        f"{r.getMessage()} {r.exc_text or ''}"
        for r in caplog.records
        if r.name.startswith(("bridge", "uvicorn"))
    )
    assert "ZXQ-CANARY-BODY" not in text
    assert AWS_ID not in text
    assert SECRET not in text
    assert "Signature=" not in text
    assert "forward model=" in text


async def test_passthrough_client_disconnect_keeps_reservation(base_env, tmp_path):
    """A caller that goes away while the forward is in flight: the upstream may bill, so keep."""
    started = asyncio.Event()

    async def slow(request):
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json=anthropic_reply())

    settings = bedrock_settings(base_env, tmp_path, 1, BRIDGE_ALLOWED_HOSTS="testserver")
    ledger = UsageLedger(str(tmp_path / "u.sqlite3"))
    ledger.open()
    backend = BedrockBackend(
        region=REGION,
        endpoint_url=ENDPOINT,
        client=httpx.AsyncClient(transport=httpx.MockTransport(slow)),
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET,
    )
    app = create_app(settings, ledger=ledger, llm=backend, embedder=FakeEmbedder(1024))
    body = raw(request(max_tokens=1000))
    headers = signed_headers(
        "POST", f"http://testserver/model/{MODEL}/invoke", body, headers={"Content-Type": "application/json"}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        task = asyncio.create_task(http.post(f"/model/{MODEL}/invoke", content=body, headers=headers))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(0.2)
    assert ledger.day_total(utc_day(app.state.now())) >= 1000


async def test_startup_warns_redaction_inactive_for_bedrock(base_env, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    settings = bedrock_settings(base_env, tmp_path, 1)

    class Store:
        async def open(self):
            return None

    class Embedder:
        async def check(self):
            return {"primary": {"ok": True, "dimension": 1024, "digest": "a"}, "fallback": None}

    await startup_checks(
        settings, Store(), UsageLedger(str(tmp_path / "w.db")), Embedder(), make_backend(FakeBedrock())
    )
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "bedrock backend sends request bodies unchanged" in r.getMessage()
    ]
    assert len(warnings) == 1
