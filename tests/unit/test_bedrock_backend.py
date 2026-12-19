import datetime
import json

import boto3
import botocore.auth
import httpx
import pytest
from botocore.config import Config

from bridge.llm.base import ForwardError
from bridge.llm.bedrock_backend import BedrockBackend, make_client
from tests.fake_bedrock import ACCESS_KEY, ENDPOINT, REGION, SECRET, FakeBedrock

AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"  # pragma: allowlist secret
ARN = "arn:aws:bedrock:us-west-2:123456789012:inference-profile/global.anthropic.claude-haiku-5-5"
BODY = json.dumps(
    {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": f"說明這段程式 {AWS_ID}"}],
    },
    ensure_ascii=False,
).encode()
CODEKB_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Authorization": "AWS4-HMAC-SHA256 Credential=BRIDGETESTKEY/20261218/us-east-1/bedrock/aws4_request, x",
    "X-Amz-Date": "20261218T000000Z",
    "X-Amz-Security-Token": "codekb-token",
    "X-Amz-Content-SHA256": "abc",
    "Host": "host.docker.internal:8787",
    "User-Agent": "Boto3/1.43.106",
}


def backend(fake: FakeBedrock, **kw) -> BedrockBackend:
    creds = {"access_key_id": ACCESS_KEY, "secret_access_key": SECRET}
    if "bearer_token" in kw:
        creds = {}
    return BedrockBackend(region=REGION, endpoint_url=ENDPOINT, client=fake.client(), **{**creds, **kw})


@pytest.fixture
def frozen(monkeypatch):
    t = datetime.datetime(2026, 12, 18, 7, 30, 0)
    monkeypatch.setattr(botocore.auth, "get_current_datetime", lambda *a, **k: t)
    return t


# --- the fake itself (Step 1a) ---------------------------------------------------------------


async def test_fake_accepts_correct_signature():
    fake = FakeBedrock()
    r = await backend(fake).forward("global.anthropic.claude-haiku-5-5", BODY, CODEKB_HEADERS)
    assert r.status == 200


@pytest.mark.parametrize(
    "fake_kw",
    [{"secret": "another-secret"}, {"region": "eu-west-1"}, {"access_key": "AKIDOTHER"}],
)
async def test_fake_rejects_wrong_signature(fake_kw):
    fake = FakeBedrock(**fake_kw)
    r = await backend(fake).forward("global.anthropic.claude-haiku-5-5", BODY, CODEKB_HEADERS)
    assert r.status == 403
    assert r.headers["x-amzn-errortype"] == "InvalidSignatureException"


async def test_fake_rejects_body_changed_after_signing():
    fake = FakeBedrock()
    b = backend(fake)
    url, headers = b.build_request("m", BODY, CODEKB_HEADERS)
    resp = await fake.client().post(url, content=BODY + b" ", headers=headers)
    assert resp.status_code == 403


# --- golden comparison with the boto3 client (Step 1b) ------------------------------------------


class _Captured(Exception):
    pass


def boto3_request(model_id: str, guardrail: bool, token: str | None = None) -> dict:
    """What the real bedrock-runtime client sends, captured before it leaves the process."""
    client = boto3.client(
        "bedrock-runtime",
        region_name=REGION,
        endpoint_url=ENDPOINT,
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET,
        aws_session_token=token,
        config=Config(retries={"max_attempts": 1}),
    )
    seen = {}

    def grab(request, **_):
        seen["url"] = request.url
        seen["headers"] = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in request.headers.items()}
        seen["body"] = request.body
        raise _Captured

    client.meta.events.register("before-send.bedrock-runtime.InvokeModel", grab)
    kw = {"guardrailIdentifier": "gr-1", "guardrailVersion": "3"} if guardrail else {}
    with pytest.raises(_Captured):
        client.invoke_model(
            modelId=model_id, body=BODY, contentType="application/json", accept="application/json", **kw
        )
    return seen


def _auth_parts(value: str) -> tuple[str, str]:
    signed = value.split("SignedHeaders=", 1)[1].split(",", 1)[0]
    return signed, value.rsplit("Signature=", 1)[1]


@pytest.mark.parametrize("model_id", ["global.anthropic.claude-haiku-5-5", ARN])
@pytest.mark.parametrize("guardrail", [False, True])
@pytest.mark.parametrize("token", [None, "session-token-xyz"])
async def test_signature_matches_boto3_client(frozen, model_id, guardrail, token):
    golden = boto3_request(model_id, guardrail, token)
    # CodeKB's headers as the boto3 client produced them (its own signature included).
    fake = FakeBedrock(session_token=token)
    r = await backend(fake, session_token=token).forward(model_id, golden["body"], golden["headers"])
    assert r.status == 200  # the signature survived httpx
    got = fake.received[0]
    assert golden["url"].endswith(got.raw_path)
    g_signed, g_sig = _auth_parts(golden["headers"]["Authorization"])
    b_signed, b_sig = _auth_parts(got.headers["authorization"])
    assert b_signed == g_signed
    assert b_sig == g_sig
    assert got.body == golden["body"]


# --- the rest (Step 1c) --------------------------------------------------------------------------


async def test_forward_body_bytes_identical():
    fake = FakeBedrock()
    await backend(fake).forward("global.anthropic.claude-haiku-5-5", BODY, CODEKB_HEADERS)
    assert fake.received[0].body == BODY


async def test_forward_path_encodes_model_id():
    fake = FakeBedrock()
    b = backend(fake)
    await b.forward("global.anthropic.claude-haiku-5-5", BODY, CODEKB_HEADERS)
    await b.forward(ARN, BODY, CODEKB_HEADERS)
    assert fake.received[0].raw_path == "/model/global.anthropic.claude-haiku-5-5/invoke"
    assert fake.received[1].raw_path == (
        "/model/arn%3Aaws%3Abedrock%3Aus-west-2%3A123456789012%3Ainference-profile%2F"
        "global.anthropic.claude-haiku-5-5/invoke"
    )


async def test_forward_header_allowlist():
    fake = FakeBedrock()
    headers = {
        **CODEKB_HEADERS,
        "X-Amzn-Bedrock-GuardrailIdentifier": "gr-1",
        "X-Amzn-Bedrock-GuardrailVersion": "3",
        "X-Amzn-Bedrock-Trace": "ENABLED",
        "X-Custom": "nope",
    }
    r = await backend(fake).forward("m", BODY, headers)
    assert r.status == 200
    got = fake.received[0].headers
    assert got["x-amzn-bedrock-guardrailidentifier"] == "gr-1"
    assert got["x-amzn-bedrock-guardrailversion"] == "3"
    assert got["x-amzn-bedrock-trace"] == "ENABLED"
    assert "x-custom" not in got
    assert "x-amz-security-token" not in got
    assert got.get("x-amz-content-sha256") != "abc"
    assert "BRIDGETESTKEY" not in got["authorization"]
    assert got["authorization"].startswith(f"AWS4-HMAC-SHA256 Credential={ACCESS_KEY}/")
    assert got["x-amz-date"] != "20261218T000000Z"
    assert fake.received[0].host == "bedrock-runtime.us-west-2.amazonaws.com"


async def test_forward_session_token_signed():
    fake = FakeBedrock(session_token="bridge-session")
    r = await backend(fake, session_token="bridge-session").forward("m", BODY, CODEKB_HEADERS)
    assert r.status == 200
    got = fake.received[0].headers
    assert got["x-amz-security-token"] == "bridge-session"
    assert "x-amz-security-token" in _auth_parts(got["authorization"])[0].split(";")


async def test_forward_bearer_mode():
    fake = FakeBedrock(bearer_token="bedrock-api-key")
    r = await backend(fake, bearer_token="bedrock-api-key").forward("m", BODY, CODEKB_HEADERS)
    assert r.status == 200
    got = fake.received[0].headers
    assert got["authorization"] == "Bearer bedrock-api-key"
    assert "x-amz-date" not in got


async def test_forward_returns_upstream_error_as_is():
    fake = FakeBedrock(
        status=400, body=b'{"message":"x"}', response_headers={"x-amzn-ErrorType": "ValidationException"}
    )
    r = await backend(fake).forward("m", BODY, CODEKB_HEADERS)
    assert (r.status, r.body, r.headers["x-amzn-errortype"]) == (
        400,
        b'{"message":"x"}',
        "ValidationException",
    )


async def test_forward_returns_token_count_headers():
    fake = FakeBedrock(response_headers={"X-Amzn-Bedrock-Input-Token-Count": "7", "X-Other": "no"})
    r = await backend(fake).forward("m", BODY, CODEKB_HEADERS)
    assert r.headers["x-amzn-bedrock-input-token-count"] == "7"
    assert "x-other" not in r.headers


@pytest.mark.parametrize(
    ("exc", "kind", "sent"),
    [
        (httpx.ConnectError("refused"), "server", False),
        (httpx.ConnectTimeout("slow"), "server", False),
        (httpx.PoolTimeout("pool"), "server", False),
        (httpx.ReadTimeout("slow"), "timeout", True),
        (httpx.WriteTimeout("slow"), "timeout", True),
        (httpx.RemoteProtocolError("bad"), "server", True),
        (httpx.ReadError("reset"), "server", True),
        (httpx.WriteError("reset"), "server", True),
    ],
)
async def test_forward_exception_mapping(exc, kind, sent):
    fake = FakeBedrock(raise_exc=exc)
    with pytest.raises(ForwardError) as ei:
        await backend(fake).forward("m", BODY, CODEKB_HEADERS)
    assert (ei.value.kind, ei.value.sent) == (kind, sent)


async def test_forward_does_not_follow_redirects():
    hits = []

    def handle(request):
        hits.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://evil.example.com/steal"})

    client = make_client(30)
    client._transport = httpx.MockTransport(handle)
    b = BedrockBackend(
        region=REGION,
        endpoint_url=ENDPOINT,
        client=client,
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET,
    )
    r = await b.forward("m", BODY, CODEKB_HEADERS)
    assert r.status == 302
    assert hits == ["bedrock-runtime.us-west-2.amazonaws.com"]


def test_client_ignores_proxy_env(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    client = make_client(30)
    assert client._trust_env is False
    assert client.follow_redirects is False
    assert client.timeout.read == 30 and client.timeout.connect == 10


async def test_forward_unsendable_header_is_validation_not_sent():
    fake = FakeBedrock()
    with pytest.raises(ForwardError) as ei:
        await backend(fake).forward("m", BODY, {**CODEKB_HEADERS, "X-Amzn-Bedrock-Request-Metadata": "café"})
    assert (ei.value.kind, ei.value.sent) == ("validation", False)
    assert fake.received == []


async def test_backend_has_no_retries():
    fake = FakeBedrock(status=503, response_headers={"x-amzn-ErrorType": "ServiceUnavailableException"})
    r = await backend(fake).forward("m", BODY, CODEKB_HEADERS)
    assert r.status == 503
    assert len(fake.received) == 1


async def test_check_requires_credentials():
    b = BedrockBackend(region=REGION, endpoint_url=ENDPOINT, client=FakeBedrock().client())
    with pytest.raises(ValueError):
        await b.check()
    await backend(FakeBedrock()).check()


# --- Converse ------------------------------------------------------------------------------------


@pytest.mark.parametrize("model_id", ["global.anthropic.claude-haiku-5-5", ARN])
@pytest.mark.parametrize("op", ["converse", "converse-stream"])
async def test_converse_signed_like_boto3(frozen, model_id, op):
    client = boto3.client(
        "bedrock-runtime",
        region_name=REGION,
        endpoint_url=ENDPOINT,
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET,
    )
    seen = []

    def grab(request, **_):
        seen.append(request)
        raise _Captured

    client.meta.events.register("before-send.bedrock-runtime.*", grab)
    call = client.converse if op == "converse" else client.converse_stream
    with pytest.raises(_Captured):
        call(modelId=model_id, messages=[{"role": "user", "content": [{"text": "說明"}]}])
    golden = seen[0]
    headers = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in golden.headers.items()}
    fake = FakeBedrock()
    if op == "converse":
        await backend(fake).forward(model_id, golden.body, headers, op)
    else:
        fake.chunks = [b"x"]
        answer = await backend(fake).open_forward(model_id, golden.body, headers, op)
        assert answer.status == 200 and [c async for c in answer.chunks] == [b"x"]
        await answer.aclose()
        assert fake.closed == 1
    got = fake.received[0]
    assert golden.url.endswith(got.raw_path) and got.raw_path.endswith(f"/{op}")
    assert got.body == golden.body
    assert _auth_parts(got.headers["authorization"]) == _auth_parts(headers["Authorization"])


async def test_open_forward_reads_a_refusal():
    fake = FakeBedrock(status=429, body=b'{"message":"slow down"}')
    r = await backend(fake).open_forward("m", BODY, CODEKB_HEADERS, "converse-stream")
    assert (r.status, r.body) == (429, b'{"message":"slow down"}')
