import pytest
from fastapi.testclient import TestClient

from bridge.app import create_app
from bridge.config import load_settings


@pytest.fixture
def app(base_env):
    return create_app(load_settings(base_env))


def test_unknown_route_returns_501_and_is_recorded(app):
    r = TestClient(app).post("/SomethingNew", json={})
    assert r.status_code == 501
    assert r.headers["x-amzn-errortype"] == "UnsupportedOperation"
    assert list(app.state.unknown_ops) == ["POST /SomethingNew"]
    assert app.state.counters["unknown"] == 1


def test_unknown_get_with_query_records_path_only(app):
    r = TestClient(app).get("/a/b?token=secret")
    assert r.status_code == 501
    assert list(app.state.unknown_ops) == ["GET /a/b"]


def test_no_cors_headers(app):
    c = TestClient(app)
    r1 = c.post("/SomethingNew", headers={"Origin": "http://evil.example"}, json={})
    r2 = c.options(
        "/model/x/invoke",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    for r in (r1, r2):
        assert not [h for h in r.headers if h.lower().startswith("access-control-")]


def test_unexpected_exception_keeps_aws_error_shape(base_env):
    from fastapi.testclient import TestClient

    from bridge.app import create_app
    from bridge.config import load_settings

    app = create_app(load_settings(base_env))

    @app.get("/boom-for-test")
    async def boom():
        raise RuntimeError("secret detail must not leak")

    # Re-order so the test route precedes the catch-all.
    app.router.routes.insert(0, app.router.routes.pop())
    r = TestClient(app, raise_server_exceptions=False).get("/boom-for-test")
    assert r.status_code == 500
    assert r.headers["x-amzn-errortype"] == "InternalServerException"
    assert "secret detail" not in r.text


def test_unknown_ops_list_is_bounded(app):
    c = TestClient(app)
    for i in range(150):
        c.post(f"/op{i}", json={})
    assert app.state.counters["unknown"] == 150
    assert len(app.state.unknown_ops) == 100
    assert list(app.state.unknown_ops)[0] == "POST /op50"  # newest kept
