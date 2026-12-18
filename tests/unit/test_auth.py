import datetime
import socket
import threading
import time

import boto3
import pytest
import uvicorn
from botocore.config import Config
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from bridge.auth import verify_request
from bridge.config import load_settings
from bridge.errors import AwsError, aws_error_response
from tests.sigv4 import signed_headers

BODY = b'{"anthropic_version":"bedrock-2023-05-31","max_tokens":5}'


def _app(settings, service, now_offset=0.0):
    app = FastAPI()

    @app.exception_handler(AwsError)
    async def _h(request, exc):
        return aws_error_response(exc.code, exc.message, exc.status)

    @app.api_route("/{rest:path}", methods=["GET", "POST"])
    async def _any(request: Request, rest: str):
        body = await request.body()
        await verify_request(request, body, settings, service, time.time() + now_offset)
        return {"ok": True}

    return app


@pytest.fixture
def settings(base_env):
    return load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": "testserver"})


def _call(settings, path, *, service="bedrock", sign_service=None, now_offset=0.0, body=BODY, **kw):
    url = f"http://testserver{path}"
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(kw.pop("extra_headers", {}))
    h = signed_headers("POST", url, body, service=sign_service or service, headers=hdrs, **kw)
    return TestClient(_app(settings, service, now_offset)).post(path, content=body, headers=h)


@pytest.mark.parametrize("service,path", [("bedrock", "/model/m/invoke"), ("s3vectors", "/GetIndex")])
def test_valid_signature_passes(settings, service, path):
    r = _call(settings, path, service=service)
    assert r.status_code == 200, r.text


def test_wrong_secret_rejected(settings):
    r = _call(settings, "/model/m/invoke", secret="not-the-secret")
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "InvalidSignatureException"


def test_unknown_access_key_rejected(settings):
    r = _call(settings, "/model/m/invoke", access_key="SOMEONEELSE")
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "InvalidSignatureException"


def test_tampered_body_rejected(settings):
    h = signed_headers(
        "POST", "http://testserver/model/m/invoke", BODY, headers={"Content-Type": "application/json"}
    )
    r = TestClient(_app(settings, "bedrock")).post(
        "/model/m/invoke", content=BODY.replace(b"5", b"9"), headers=h
    )
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "InvalidSignatureException"


def test_tampered_content_sha256_header_rejected(settings):
    # A signed x-amz-content-sha256 must also match the body actually received.
    h = signed_headers(
        "POST",
        "http://testserver/model/m/invoke",
        BODY,
        headers={"Content-Type": "application/json", "X-Amz-Content-SHA256": "UNSIGNED-PAYLOAD"},
    )
    r = TestClient(_app(settings, "bedrock")).post("/model/m/invoke", content=BODY, headers=h)
    assert r.status_code == 403


def test_missing_authorization_rejected(settings):
    r = TestClient(_app(settings, "bedrock")).post(
        "/model/m/invoke", content=BODY, headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "MissingAuthenticationTokenException"


def test_malformed_authorization_rejected(settings):
    r = TestClient(_app(settings, "bedrock")).post(
        "/model/m/invoke", content=BODY, headers={"Authorization": "Bearer abc"}
    )
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "MissingAuthenticationTokenException"


def test_wrong_service_scope_rejected(settings):
    r = _call(settings, "/model/m/invoke", service="bedrock", sign_service="s3vectors")
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "InvalidSignatureException"


def test_stale_date_rejected(settings):
    assert _call(settings, "/model/m/invoke", now_offset=901).status_code == 403
    assert _call(settings, "/model/m/invoke", now_offset=-901).status_code == 403
    assert _call(settings, "/model/m/invoke", now_offset=899).status_code == 200


def test_text_plain_rejected(settings):
    r = _call(settings, "/model/m/invoke", extra_headers={"Content-Type": "text/plain"})
    assert r.status_code == 400
    assert r.headers["x-amzn-errortype"] == "ValidationException"


def test_absent_content_type_allowed(settings):
    # CodeKB's startup probe calls invoke_model without contentType: botocore then sends no header.
    url = "http://testserver/model/m/invoke"
    h = signed_headers("POST", url, BODY)
    assert "Content-Type" not in h
    r = TestClient(_app(settings, "bedrock")).post("/model/m/invoke", content=BODY, headers=h)
    assert r.status_code == 200, r.text


def test_amz_json_content_type_allowed(settings):
    r = _call(settings, "/model/m/invoke", extra_headers={"Content-Type": "application/x-amz-json-1.1"})
    assert r.status_code == 200, r.text


def test_unknown_host_rejected(base_env):
    s = load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": "bridge:8787"})
    r = _call(s, "/model/m/invoke")
    assert r.status_code == 403
    assert r.headers["x-amzn-errortype"] == "AccessDeniedException"


# --- real boto3 against a real server: guards against "signs and verifies wrong the same way" ---


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(base_env):
    port = _free_port()
    s = load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}"})
    seen = {}
    app = FastAPI()

    @app.exception_handler(AwsError)
    async def _h(request, exc):
        return aws_error_response(exc.code, exc.message, exc.status)

    @app.post("/model/{model_id:path}/invoke")
    async def _invoke(request: Request, model_id: str):
        await verify_request(request, await request.body(), s, "bedrock", time.time())
        seen["model_id"] = model_id
        return {"content": [], "usage": {}}

    @app.post("/GetIndex")
    async def _get_index(request: Request):
        await verify_request(request, await request.body(), s, "s3vectors", time.time())
        return {"index": {"indexName": "codekb-index"}}

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", seen
    server.should_exit = True
    t.join(5)


def _client(service, endpoint, secret="test-secret-access-key"):
    return boto3.client(
        service,
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="BRIDGETESTKEY",
        aws_secret_access_key=secret,
        config=Config(retries={"max_attempts": 1}),
    )


def test_real_boto3_request_passes(live):
    endpoint, _ = live
    r = _client("s3vectors", endpoint).get_index(vectorBucketName="codekb-vectors", indexName="codekb-index")
    assert r["ResponseMetadata"]["HTTPStatusCode"] == 200


def test_real_boto3_wrong_secret_fails(live):
    endpoint, _ = live
    c = _client("s3vectors", endpoint, secret="wrong")
    with pytest.raises(c.exceptions.ClientError) as e:
        c.get_index(vectorBucketName="codekb-vectors", indexName="codekb-index")
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403


def test_real_boto3_arn_model_id_passes(live):
    endpoint, seen = live
    arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-opus-4-6-v1"
    r = _client("bedrock-runtime", endpoint).invoke_model(modelId=arn, body=b'{"max_tokens":1}')
    assert r["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert seen["model_id"] == arn


def test_x_amz_date_parsing_is_utc():
    # Guard against local-time parsing: the bridge host runs in Asia/Taipei.
    from bridge.auth import parse_amz_date

    assert (
        parse_amz_date("20261218T000000Z") == datetime.datetime(2026, 12, 18, tzinfo=datetime.UTC).timestamp()
    )
