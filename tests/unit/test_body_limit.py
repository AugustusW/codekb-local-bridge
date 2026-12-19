"""Bodies are read before the signature can be checked, so their size is limited first."""

import json

import pytest
from fastapi.testclient import TestClient

from bridge.app import create_app
from bridge.body_limit import MAX_BODY_BYTES
from bridge.config import load_settings

ROUTES = [
    ("POST", "/model/us.anthropic.claude-haiku-5-5/invoke"),
    ("POST", "/model/us.anthropic.claude-haiku-5-5/converse"),
    ("POST", "/model/us.anthropic.claude-haiku-5-5/converse-stream"),
    ("POST", "/PutVectors"),
    ("POST", "/"),  # KMS
    ("GET", "/_bridge/stats"),
]


@pytest.fixture
def app(base_env):
    return create_app(load_settings(base_env))


async def _send(app, method, path, headers, chunks):
    """Drive the app as the server does; returns the status, error code and chunks it took."""
    taken, sent = 0, []

    async def receive():
        nonlocal taken
        if taken >= len(chunks):
            return {"type": "http.disconnect"}
        taken += 1
        return {"type": "http.request", "body": chunks[taken - 1], "more_body": taken < len(chunks)}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"bridge:8787"), (b"x-amz-target", b"TrentService.Decrypt"), *headers],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 8787),
    }
    await app(scope, receive, send)
    start = sent[0]
    # KMS names its errors in the body, the other services in a header.
    code = dict(start["headers"]).get(b"x-amzn-errortype") or json.loads(sent[1]["body"])["__type"].encode()
    return start["status"], code, taken


@pytest.mark.parametrize("method,path", ROUTES)
async def test_declared_oversize_is_refused_without_reading(app, method, path):
    length = str(MAX_BODY_BYTES + 1).encode()
    result = await _send(app, method, path, [(b"content-length", length)], [b"x"])
    assert result == (413, b"RequestEntityTooLargeException", 0)


@pytest.mark.parametrize("method,path", ROUTES)
async def test_undeclared_oversize_stops_at_the_limit(app, method, path):
    chunk = bytes(MAX_BODY_BYTES // 4)
    headers = [(b"transfer-encoding", b"chunked")]
    result = await _send(app, method, path, headers, [chunk] * 12)
    assert result == (413, b"RequestEntityTooLargeException", 5)


async def test_a_body_of_exactly_the_limit_reaches_the_signature_check(app):
    headers = [(b"content-length", str(MAX_BODY_BYTES).encode())]
    status, code, _ = await _send(app, "POST", "/PutVectors", headers, [bytes(MAX_BODY_BYTES)])
    assert (status, code) == (403, b"MissingAuthenticationTokenException")


def test_refusals_are_counted(app):
    TestClient(app).post("/PutVectors", headers={"content-length": str(MAX_BODY_BYTES + 1)}, content=b"x")
    assert app.state.counters["body_too_large"] == 1
