"""batch backend end to end: the real boto3 client as CodeKB -> bridge -> local fake Batches API."""

import asyncio
import contextlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor

import anthropic
import boto3
import httpx
import httpx2
import pytest
from botocore.config import Config

from bridge.app import create_app
from bridge.config import load_settings
from bridge.limits import utc_day
from bridge.llm.batch_backend import BatchBackend
from bridge.usage import UsageLedger
from tests.fake_batches import API_KEY, MISSING, FakeBatches, succeeded
from tests.fakes import FakeEmbedder
from tests.live import free_port, serve
from tests.sigv4 import signed_headers

MODEL = "us.anthropic.claude-opus-4-6-v1"
TARGET = "claude-haiku-5-5"
GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
FAST = {"window": 0.05, "max_wait": 0.5, "poll": 0.02}


def request(prompt="Summarize this.", max_tokens=1000, **extra):
    return {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        **extra,
    }


def raw(body: dict) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode()


def batch_settings(base_env, host, **env):
    return load_settings(
        {
            **base_env,
            "BRIDGE_ALLOWED_HOSTS": host,
            "BRIDGE_MODEL_MAP": json.dumps({MODEL: TARGET}),
            "BRIDGE_LLM_BACKEND": "batch",
            "BRIDGE_MAX_CONCURRENCY": "40",
            **env,
        }
    )


def make_backend(fake: FakeBatches, **kw) -> BatchBackend:
    def client():
        http = httpx2.AsyncClient(transport=fake.transport())
        return anthropic.AsyncAnthropic(api_key=API_KEY, max_retries=0, http_client=http)

    return BatchBackend("/unused", submit_client=client(), poll_client=client(), **{**FAST, **kw})


def one_shot_client(endpoint: str):
    return boto3.client(
        "bedrock-runtime",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="BRIDGETESTKEY",
        aws_secret_access_key="test-secret-access-key",
        config=Config(retries={"total_max_attempts": 1}, read_timeout=30, max_pool_connections=50),
    )


@pytest.fixture
def bridge(base_env, tmp_path):
    started = []

    def start(fake: FakeBatches | None = None, backend_kw=None, **env):
        port = free_port()
        settings = batch_settings(base_env, f"127.0.0.1:{port}", **env)
        fake = fake or FakeBatches()
        ledger = UsageLedger(str(tmp_path / f"usage-{port}.sqlite3"))
        app = create_app(
            settings, ledger=ledger, llm=make_backend(fake, **(backend_kw or {})), embedder=FakeEmbedder(1024)
        )
        ctx = serve(app, port)
        endpoint = ctx.__enter__()
        started.append(ctx)
        c = one_shot_client(endpoint)
        c.app, c.fake, c.ledger = app, fake, ledger
        return c

    yield start
    for ctx in started:
        ctx.__exit__(None, None, None)


def invoke(c, body, model=MODEL):
    r = c.invoke_model(modelId=model, body=raw(body) if isinstance(body, dict) else body)
    return json.loads(r["body"].read())


def after_settling(ledger, timeout=3.0) -> None:
    """The answer goes out before the ledger is updated (in a thread): wait for open
    reservations to be settled or released. A kept reservation stays open; then this times out."""
    import time

    end = time.monotonic() + timeout
    while ledger.reserved_total() and time.monotonic() < end:
        time.sleep(0.01)


def today(c) -> int:
    after_settling(c.ledger)
    return c.ledger.day_total(utc_day(c.app.state.now()))


def parallel(c, bodies):
    with ThreadPoolExecutor(max_workers=len(bodies)) as ex:
        futures = [ex.submit(invoke, c, b) for b in bodies]
        return [f.result() for f in futures]


def test_batch_end_to_end_same_shape_as_sync(bridge):
    c = bridge()
    out = invoke(c, request("hello"))
    assert out["content"][0]["text"] == "echo: hello"
    assert set(out) >= {"id", "type", "role", "model", "content", "stop_reason", "usage"}
    sent = c.fake.created[0][0]["params"]
    assert sent["model"] == TARGET
    assert "anthropic_version" not in sent
    assert today(c) == 120  # settled to the result's usage
    assert c.app.state.counters["bedrock.invoke.claude"] == 1


def test_redaction_and_strip_fields_apply(bridge):
    c = bridge(BRIDGE_STRIP_FIELDS="output_config")
    invoke(c, request(f"token = '{GH_TOKEN}'", output_config={"effort": "low"}))
    sent = c.fake.created[0][0]["params"]
    assert GH_TOKEN not in json.dumps(sent)
    assert "output_config" not in sent


def test_limits_still_apply_and_nothing_is_sent(bridge):
    c = bridge(BRIDGE_DAILY_TOKEN_LIMIT="500")
    for body, code in (
        (request(max_tokens=200000), "ValidationException"),  # over the max_tokens cap
        (request(max_tokens=1000), "ThrottlingException"),  # over the daily limit
    ):
        with pytest.raises(c.exceptions.ClientError) as ei:
            invoke(c, body)
        assert ei.value.response["Error"]["Code"] == code
    with pytest.raises(c.exceptions.ClientError) as ei:
        invoke(c, request(), model="anthropic.some-other-model")
    assert ei.value.response["Error"]["Code"] == "ValidationException"
    assert c.fake.batches == []
    assert today(c) == 0


@pytest.mark.parametrize("field", ["stream", "speed", "fallbacks"])
def test_unsupported_parameter_refused_alone(bridge, field):
    c = bridge()
    bodies = [request("good"), request("bad", **{field: True})]
    with ThreadPoolExecutor(2) as ex:
        good = ex.submit(invoke, c, bodies[0])
        bad = ex.submit(invoke, c, bodies[1])
        assert good.result()["content"][0]["text"] == "echo: good"
        with pytest.raises(c.exceptions.ClientError) as ei:
            bad.result()
    assert ei.value.response["Error"]["Code"] == "ValidationException"
    assert len(c.fake.requests) == 1


def test_one_depth_of_forty_becomes_one_batch(bridge):
    c = bridge()
    out = parallel(c, [request(f"fn{i}") for i in range(40)])
    assert [o["content"][0]["text"] for o in out] == [f"echo: fn{i}" for i in range(40)]
    assert [len(r) for r in c.fake.created] == [40]
    assert today(c) == 40 * 120


def test_identical_requests_sent_once_reserved_once(bridge):
    c = bridge(fake=FakeBatches(polls_until_ended=3))
    out = parallel(c, [request("same")] * 5)
    assert all(o["content"][0]["text"] == "echo: same" for o in out)
    assert len(c.fake.requests) == 1
    assert today(c) == 120
    assert c.app.state.counters["batch.dedup_joined"] == 4


def test_different_content_is_a_new_item(bridge):
    c = bridge()
    parallel(c, [request("half one"), request("half two")])
    assert len(c.fake.requests) == 2


@pytest.mark.parametrize(
    ("result", "kept"),
    [
        ({"type": "expired"}, False),
        (
            {"type": "errored", "error": {"type": "error", "error": {"type": "api_error", "message": "x"}}},
            False,
        ),
        (MISSING, True),
    ],
)
def test_failed_results_release_or_keep(bridge, result, kept):
    c = bridge(fake=FakeBatches(results=lambda p: result))
    with pytest.raises(c.exceptions.ClientError):
        invoke(c, request(max_tokens=1000))
    assert (today(c) > 0) is kept


def test_failure_is_not_cached_retry_sends_again(bridge):
    calls = []

    def results(params):
        calls.append(1)
        return {"type": "expired"} if len(calls) == 1 else succeeded(params)

    c = bridge(fake=FakeBatches(results=results))
    with pytest.raises(c.exceptions.ClientError) as ei:
        invoke(c, request("retry me"))
    assert ei.value.response["Error"]["Code"] == "ModelTimeoutException"
    assert invoke(c, request("retry me"))["content"][0]["text"] == "echo: retry me"
    assert len(c.fake.batches) == 2  # a second create, not the old error
    assert today(c) == 120


def test_success_within_ttl_is_answered_without_sending_or_reserving(bridge):
    c = bridge()
    invoke(c, request("twice"))
    assert invoke(c, request("twice"))["content"][0]["text"] == "echo: twice"
    assert len(c.fake.requests) == 1
    assert today(c) == 120
    assert c.app.state.counters["batch.ttl_hit"] == 1


def test_ttl_zero_sends_again(bridge):
    c = bridge(backend_kw={"result_ttl": 0})
    invoke(c, request("twice"))
    invoke(c, request("twice"))
    assert len(c.fake.requests) == 2
    assert today(c) == 240


def _outcomes(c, bodies):
    with ThreadPoolExecutor(len(bodies)) as ex:
        futures = [ex.submit(invoke, c, b) for b in bodies]
    out = []
    for f in futures:
        try:
            out.append(f.result()["content"][0]["text"])
        except c.exceptions.ClientError as e:
            out.append(e.response["Error"]["Code"])
    return out


def test_identical_requests_under_a_tight_limit_share_one_reservation(bridge):
    # One reservation (about 1450) fits under 1500; three separate ones would not.
    c = bridge(BRIDGE_DAILY_TOKEN_LIMIT="1500", fake=FakeBatches(polls_until_ended=3))
    assert _outcomes(c, [request("big", max_tokens=1400)] * 3) == ["echo: big"] * 3
    assert len(c.fake.requests) == 1
    assert today(c) == 120


def test_refused_reservation_refuses_every_joiner(bridge):
    c = bridge(BRIDGE_DAILY_TOKEN_LIMIT="1000")
    assert _outcomes(c, [request("big", max_tokens=1400)] * 3) == ["ThrottlingException"] * 3
    assert c.fake.batches == []
    assert today(c) == 0
    assert c.app.state.counters["bedrock.invoke.budget_refused"] == 1


def test_logs_have_no_content_or_keys(bridge, caplog):
    caplog.set_level(logging.DEBUG)
    c = bridge()
    invoke(c, request(f"secret prompt {GH_TOKEN}"))
    # The bridge's own logs only: the test's boto3 client logs request bodies at DEBUG.
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("bridge"))
    assert "secret prompt" not in text and GH_TOKEN not in text and API_KEY not in text
    assert "batch msgbatch_0001 created" in text


async def _asgi(base_env, tmp_path, fake, **kw):
    settings = batch_settings(base_env, "testserver")
    ledger = UsageLedger(str(tmp_path / "a.sqlite3"))
    ledger.open()
    app = create_app(settings, ledger=ledger, llm=make_backend(fake, **kw), embedder=FakeEmbedder(1024))
    return app, ledger


def _post(http, body):
    data = raw(body)
    headers = signed_headers(
        "POST", f"http://testserver/model/{MODEL}/invoke", data, headers={"Content-Type": "application/json"}
    )
    return http.post(f"/model/{MODEL}/invoke", content=data, headers=headers)


async def test_disconnect_then_retry_joins_and_settles_once(base_env, tmp_path):
    """CodeKB's read timeout: the caller goes away, then sends the same content again."""
    fake = FakeBatches(polls_until_ended=15)  # about 0.3 s at poll 0.02
    app, ledger = await _asgi(base_env, tmp_path, fake)
    day = utc_day(app.state.now())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        first = asyncio.create_task(_post(http, request("slow")))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fake.batches:
                break
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        again = await _post(http, request("slow"))
    assert again.status_code == 200
    assert again.json()["content"][0]["text"] == "echo: slow"
    assert len(fake.requests) == 1
    for _ in range(300):  # settled after the answer, in a thread
        if not ledger.reserved_total():
            break
        await asyncio.sleep(0.01)
    assert ledger.day_total(day) == 120  # settled once, to the actual usage
    assert app.state.counters["batch.dedup_joined"] == 1


async def test_disconnect_without_retry_still_settles(base_env, tmp_path):
    fake = FakeBatches(polls_until_ended=5)
    app, ledger = await _asgi(base_env, tmp_path, fake)
    day = utc_day(app.state.now())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        first = asyncio.create_task(_post(http, request("gone", max_tokens=1000)))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fake.batches:
                break
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    for _ in range(200):
        await asyncio.sleep(0.01)
        if ledger.day_total(day) == 120:
            break
    assert ledger.day_total(day) == 120  # not the 1000+ reservation


async def test_creator_cancelled_while_reserving_joiner_still_answered(base_env, tmp_path, monkeypatch):
    fake = FakeBatches()
    app, ledger = await _asgi(base_env, tmp_path, fake)
    real_reserve = ledger.reserve

    def slow_reserve(*a):
        import time

        time.sleep(0.2)
        return real_reserve(*a)

    monkeypatch.setattr(ledger, "reserve", slow_reserve)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        creator = asyncio.create_task(_post(http, request("shared")))
        await asyncio.sleep(0.05)
        joiner = asyncio.create_task(_post(http, request("shared")))
        await asyncio.sleep(0.05)
        creator.cancel()
        r = await asyncio.wait_for(joiner, 5)
    assert r.status_code == 200 and r.json()["content"][0]["text"] == "echo: shared"
    assert len(fake.requests) == 1


def test_stats_show_inflight_and_reserved(bridge):
    import httpx as _httpx

    c = bridge(fake=FakeBatches(polls_until_ended=10_000))
    host = c.meta.endpoint_url
    with ThreadPoolExecutor(1) as ex:
        ex.submit(lambda: _swallow(c))
        for _ in range(200):
            inflight = c.app.state.llm.inflight()
            if inflight:
                break
            import time

            time.sleep(0.01)
        try:
            headers = signed_headers("GET", f"{host}/_bridge/stats")
            body = _httpx.get(f"{host}/_bridge/stats", headers=headers).json()
        finally:
            c.app.state.llm.give_up_after = 0  # let the waiting request finish
    assert body["batch_inflight"][0]["requests"] == 1
    assert body["batch_inflight"][0]["reserved_tokens"] > 0
    assert body["usage"]["reserved"] == body["batch_inflight"][0]["reserved_tokens"]


def _swallow(c):
    with contextlib.suppress(c.exceptions.ClientError):  # abandoned on purpose
        invoke(c, request("waits"))


async def test_startup_tells_how_to_set_codekb(base_env, tmp_path, caplog):
    from bridge.health import startup_checks

    caplog.set_level(logging.WARNING)
    settings = batch_settings(base_env, "testserver", BRIDGE_MAX_CONCURRENCY="8")

    class Store:
        async def open(self):
            return None

    class Embedder:
        async def check(self):
            return {"primary": {"ok": True, "dimension": 1024, "digest": "a"}, "fallback": None}

    backend = make_backend(FakeBatches())
    backend.check = lambda: None
    await startup_checks(settings, Store(), UsageLedger(str(tmp_path / "w.db")), Embedder(), backend)
    text = "\n".join(r.getMessage() for r in caplog.records)
    for setting in ("CODEKB_BEDROCK_READ_TIMEOUT=86400", "CODEKB_LLM_STARTUP_CHECK=false", "(8)"):
        assert setting in text


def test_app_from_env_builds_the_batch_backend(base_env, monkeypatch):
    from bridge.app import app_from_env

    env = {
        **base_env,
        "BRIDGE_LLM_BACKEND": "batch",
        "BRIDGE_BATCH_POLL_SECONDS": "45",
        "BRIDGE_BATCH_DELETE_AFTER_READ": "false",
    }
    for k in list(__import__("os").environ):
        if k.startswith("BRIDGE_"):
            monkeypatch.delenv(k)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    app = app_from_env()
    llm = app.state.llm
    assert isinstance(llm, BatchBackend)
    assert llm.poll == 45 and llm.delete_after_read is False
    assert llm.counters is app.state.counters


async def test_shutdown_releases_queued_reservation(base_env, tmp_path):
    fake = FakeBatches()
    app, ledger = await _asgi(base_env, tmp_path, fake, window=60, max_wait=60)
    day = utc_day(app.state.now())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as http:
            task = asyncio.create_task(_post(http, request("never sent", max_tokens=1000)))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if ledger.day_total(day):
                    break
            assert ledger.day_total(day) > 1000
            task.cancel()
    assert fake.batches == []
    ledger.open()
    assert ledger.day_total(day) == 0


def test_identical_request_waiting_for_a_slot_uses_the_kept_result(bridge):
    c = bridge(BRIDGE_MAX_CONCURRENCY="1", fake=FakeBatches(polls_until_ended=3))
    out = parallel(c, [request("one slot")] * 2)
    assert all(o["content"][0]["text"] == "echo: one slot" for o in out)
    assert len(c.fake.requests) == 1
    assert today(c) == 120


async def test_request_after_shutdown_gets_503(base_env, tmp_path):
    app, _ = await _asgi(base_env, tmp_path, FakeBatches())
    await app.state.llm.aclose()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        r = await _post(http, request("late"))
    assert r.status_code == 503
