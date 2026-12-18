import json

import httpx
import pytest

from bridge.embedding import Embedder, EmbeddingError

DIM = 1024
PRIMARY, FALLBACK = "http://primary:11434", "http://fallback:11434"


def make(handler, fallback=None):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Embedder(PRIMARY, fallback, "bge-m3", DIM, 15.0, client)


def ok_handler(dim=DIM, digest="d-primary", seen=None):
    def handler(req: httpx.Request):
        if req.url.path == "/api/embed":
            if seen is not None:
                seen.append(json.loads(req.content))
            return httpx.Response(200, json={"model": "bge-m3", "embeddings": [[0.1] * dim]})
        if req.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": "bge-m3:latest", "model": "bge-m3:latest", "digest": digest}]}
            )
        return httpx.Response(404)

    return handler


async def test_reads_plural_embeddings_key():
    e = make(ok_handler())
    assert len(await e.embed("hello")) == DIM
    assert e.last_backend == "primary"


async def test_singular_embedding_key_is_unavailable():
    e = make(lambda req: httpx.Response(200, json={"embedding": [0.1] * DIM}))
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("hello")
    assert exc.value.kind == "unavailable"


async def test_sends_truncate_false():
    seen = []
    await make(ok_handler(seen=seen)).embed("hello")
    assert seen == [{"model": "bge-m3", "input": "hello", "truncate": False}]


async def test_wrong_dimension_is_error():
    with pytest.raises(EmbeddingError) as exc:
        await make(ok_handler(dim=768)).embed("hello")
    assert exc.value.kind == "dimension"


async def test_too_long_maps_to_too_long():
    # Text recorded in S0 Step 7 (Ollama with truncate=false).
    e = make(lambda req: httpx.Response(400, json={"error": "the input length exceeds the context length"}))
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("x" * 100_000)
    assert exc.value.kind == "too_long"


async def test_other_http_error_is_unavailable():
    e = make(lambda req: httpx.Response(500, json={"error": "model runner crashed"}))
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("hello")
    assert exc.value.kind == "unavailable"


async def test_connection_error_is_unavailable():
    def boom(req):
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(EmbeddingError) as exc:
        await make(boom).embed("hello")
    assert exc.value.kind == "unavailable"


@pytest.mark.parametrize("payload", [{"embeddings": [[]]}, {"embeddings": []}, {"embeddings": [["a"] * DIM]}])
async def test_never_returns_empty_or_non_numeric_vector(payload):
    with pytest.raises(EmbeddingError):
        await make(lambda req: httpx.Response(200, json=payload)).embed("hello")


def routed(primary, fallback=None, calls=None):
    """Dispatch by host; record the host of each /api/embed call."""

    def handler(req: httpx.Request):
        if calls is not None and req.url.path == "/api/embed":
            calls.append(req.url.host)
        target = primary if req.url.host == "primary" else fallback
        return target(req)

    return handler


def fallback_vector_handler(dim=DIM):
    def handler(req):
        if req.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[0.2] * dim]})
        return httpx.Response(404)

    return handler


def raising(exc):
    def handler(req):
        raise exc

    return handler


@pytest.mark.parametrize(
    "primary",
    [
        raising(httpx.ConnectError("refused")),
        lambda req: httpx.Response(500, json={"error": "boom"}),
        lambda req: httpx.Response(503, text="overloaded"),
    ],
    ids=["connect_error", "http_500", "http_503"],
)
async def test_falls_back_on_unavailable_primary(primary):
    e = make(routed(primary, fallback_vector_handler()), fallback=FALLBACK)
    assert await e.embed("hello") == [0.2] * DIM
    assert e.last_backend == "fallback"


async def test_falls_back_on_timeout():
    seen_timeouts = []

    def slow_primary(req):
        seen_timeouts.append(req.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("slow")

    e = make(routed(slow_primary, fallback_vector_handler()), fallback=FALLBACK)
    assert await e.embed("hello") == [0.2] * DIM
    assert e.last_backend == "fallback"
    assert seen_timeouts == [15.0]  # the primary gets only primary_timeout


async def test_primary_success_does_not_touch_fallback():
    calls = []
    e = make(routed(ok_handler(), fallback_vector_handler(), calls), fallback=FALLBACK)
    await e.embed("hello")
    assert calls == ["primary"]
    assert e.last_backend == "primary"


async def test_does_not_fall_back_on_too_long():
    calls = []

    def too_long(req):
        return httpx.Response(400, json={"error": "the input length exceeds the context length"})

    e = make(routed(too_long, fallback_vector_handler(), calls), fallback=FALLBACK)
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("x" * 10)
    assert exc.value.kind == "too_long"
    assert calls == ["primary"]  # the input is the problem; another host would refuse it too


async def test_both_down_is_unavailable():
    e = make(
        routed(
            lambda req: httpx.Response(500, json={"error": "primary broke"}),
            raising(httpx.ConnectError("fallback refused")),
        ),
        fallback=FALLBACK,
    )
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("hello")
    assert exc.value.kind == "unavailable"
    assert "primary broke" in exc.value.detail
    assert "fallback refused" in exc.value.detail


async def test_no_fallback_configured_fails_fast():
    calls = []
    e = make(routed(lambda req: httpx.Response(500), None, calls), fallback=None)
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("hello")
    assert exc.value.kind == "unavailable"
    assert calls == ["primary"]


async def test_fallback_wrong_dimension_is_error():
    e = make(routed(lambda req: httpx.Response(500), fallback_vector_handler(dim=768)), fallback=FALLBACK)
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("hello")
    assert exc.value.kind == "dimension"


@pytest.mark.parametrize("payload", [{"embeddings": [[]]}, {"embeddings": []}, {"embeddings": [["a"]]}])
async def test_never_returns_empty_vector_from_fallback(payload):
    def bad_fallback(req):
        return httpx.Response(200, json=payload)

    e = make(routed(lambda req: httpx.Response(500), bad_fallback), fallback=FALLBACK)
    with pytest.raises(EmbeddingError) as exc:
        await e.embed("hello")
    assert exc.value.kind == "unavailable"


async def test_check_reports_dimension_and_digest():
    def handler(req):
        digest = "d-primary" if req.url.host == "primary" else "d-fallback"
        return ok_handler(digest=digest)(req)

    r = await make(handler, fallback=FALLBACK).check()
    assert r["primary"] == {"ok": True, "dimension": DIM, "digest": "d-primary", "error": None}
    assert r["fallback"] == {"ok": True, "dimension": DIM, "digest": "d-fallback", "error": None}


async def test_check_without_fallback():
    r = await make(ok_handler()).check()
    assert r["fallback"] is None


async def test_check_unreachable_endpoint():
    def handler(req):
        if req.url.host == "fallback":
            raise httpx.ConnectError("refused", request=req)
        return ok_handler()(req)

    r = await make(handler, fallback=FALLBACK).check()
    assert r["primary"]["ok"] is True
    assert r["fallback"]["ok"] is False and r["fallback"]["error"]
    assert r["fallback"]["dimension"] is None


async def test_check_non_ollama_endpoint_has_no_digest():
    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(404)
        return ok_handler()(req)

    r = await make(handler).check()
    assert r["primary"]["ok"] is True and r["primary"]["digest"] is None


async def test_check_reports_wrong_dimension_as_not_ok():
    r = await make(ok_handler(dim=768)).check()
    assert r["primary"]["ok"] is False
    assert r["primary"]["dimension"] == 768


@pytest.mark.parametrize(
    "primary",
    [
        lambda req: httpx.Response(502, json=["bad gateway"]),
        lambda req: httpx.Response(502, json="bad gateway"),
        lambda req: httpx.Response(404, json={"error": "model 'bge-m3' not found"}),
    ],
    ids=["json_list_body", "json_string_body", "model_missing_404"],
)
async def test_falls_back_on_any_unusable_error_body(primary):
    e = make(routed(primary, fallback_vector_handler()), fallback=FALLBACK)
    assert await e.embed("hello") == [0.2] * DIM
    assert e.last_backend == "fallback"


async def test_fallback_gets_its_own_finite_timeout():
    from bridge.embedding import FALLBACK_TIMEOUT

    seen = {}

    def record(host, inner):
        def handler(req):
            seen[host] = req.extensions["timeout"]["read"]
            return inner(req)

        return handler

    e = make(
        routed(
            record("primary", lambda req: httpx.Response(500)), record("fallback", fallback_vector_handler())
        ),
        fallback=FALLBACK,
    )
    await e.embed("hello")
    assert seen == {"primary": 15.0, "fallback": FALLBACK_TIMEOUT}
    assert FALLBACK_TIMEOUT is not None and FALLBACK_TIMEOUT > 15.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
async def test_non_finite_vector_is_unavailable_and_falls_back(bad):
    def nan_primary(req):
        return httpx.Response(200, content=json.dumps({"embeddings": [[bad] + [0.1] * (DIM - 1)]}).encode())

    e = make(routed(nan_primary, fallback_vector_handler()), fallback=FALLBACK)
    assert await e.embed("hello") == [0.2] * DIM


async def test_huge_integer_in_vector_is_unavailable():
    def huge(req):
        return httpx.Response(200, content=b'{"embeddings": [[' + b"1" * 400 + b"]]}")

    e = make(routed(huge, fallback_vector_handler()), fallback=FALLBACK)
    assert await e.embed("hello") == [0.2] * DIM
