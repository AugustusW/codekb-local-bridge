import asyncio
import json
from collections import Counter

import anthropic
import httpx2
import pytest

from bridge.llm.anthropic_backend import AnthropicBackend
from bridge.llm.base import LLMError
from bridge.llm.batch_backend import BatchBackend
from tests.fake_batches import API_KEY, MISSING, FakeBatches, errored, succeeded

FAST = {"window": 0.02, "max_wait": 0.2, "poll": 0.01}


def make(fake: FakeBatches, key: str = API_KEY, **kw) -> BatchBackend:
    def client(retries):
        http = httpx2.AsyncClient(transport=fake.transport())
        return anthropic.AsyncAnthropic(api_key=key, max_retries=retries, http_client=http)

    return BatchBackend(
        # Poll client without SDK retries here so failures are counted one by one;
        # test_client_retry_settings checks the real settings.
        "/unused",
        submit_client=client(0),
        poll_client=client(0),
        counters=Counter(),
        **{**FAST, **kw},
    )


async def settled(b: BatchBackend) -> None:
    """Wait for the background work after the answers (deleting the batch)."""
    while b._tasks:
        await asyncio.gather(*list(b._tasks), return_exceptions=True)


def body(text="hello", max_tokens=64) -> dict:
    return {"max_tokens": max_tokens, "messages": [{"role": "user", "content": text}]}


async def invoke_all(b: BatchBackend, texts, model="claude-haiku-5-5"):
    return await asyncio.gather(*(b.invoke(model, body(t)) for t in texts), return_exceptions=True)


class Ledger:
    """Records what the backend does with each reservation."""

    def __init__(self, settle_raises=False):
        self.settled, self.released = [], []
        self.settle_raises = settle_raises
        self.next = 0

    async def reserve(self):
        self.next += 1
        return self.next

    async def settle(self, reservation, tokens):
        if self.settle_raises:
            raise RuntimeError("database is locked")
        self.settled.append((reservation, tokens))

    async def release(self, reservation, _):
        self.released.append(reservation)


def with_ledger(b: BatchBackend, ledger: Ledger) -> BatchBackend:
    b.attach_ledger(ledger.settle, ledger.release)
    return b


async def submit(b: BatchBackend, ledger: Ledger, text="hello"):
    item, _ = b.join_or_create("claude-haiku-5-5", body(text), 100, ledger.reserve, estimate=164)
    return await asyncio.shield(item.future)


# --- fake self-tests: the stand-in refuses what the real API refuses ---------------------


async def test_fake_refuses_wrong_key():
    with pytest.raises(LLMError) as ei:
        await make(FakeBatches(), key="sk-wrong").invoke("claude-haiku-5-5", body())
    assert ei.value.kind == "auth"


async def test_fake_refuses_unsupported_params():
    fake = FakeBatches()
    with pytest.raises(LLMError) as ei:
        await make(fake).invoke("claude-haiku-5-5", {**body(), "stream": True})
    assert ei.value.kind == "validation"
    assert fake.batches == []


async def test_fake_refuses_bad_and_repeated_custom_ids():
    fake = FakeBatches()
    client = anthropic.AsyncAnthropic(
        api_key=API_KEY, max_retries=0, http_client=httpx2.AsyncClient(transport=fake.transport())
    )
    params = {"model": "m", **body()}
    for requests in (
        [{"custom_id": "has space", "params": params}],
        [{"custom_id": "a", "params": params}, {"custom_id": "a", "params": params}],
    ):
        with pytest.raises(anthropic.BadRequestError):
            await client.messages.batches.create(requests=requests)
    assert fake.batches == []


# --- walking skeleton and collecting ------------------------------------------------------


async def test_one_request_end_to_end():
    fake = FakeBatches()
    b = make(fake)
    out = await b.invoke("claude-haiku-5-5", body("one"))
    assert out["content"][0]["text"] == "echo: one"
    assert len(fake.batches) == 1
    assert fake.created[0][0]["params"] == {"model": "claude-haiku-5-5", **body("one")}
    await settled(b)
    assert fake.deleted == [fake.batches[0].id]
    await b.aclose()


async def test_concurrent_requests_become_one_batch_and_match_by_custom_id():
    fake = FakeBatches()  # answers in reverse order
    b = make(fake)
    texts = [f"t{i}" for i in range(40)]
    out = await invoke_all(b, texts)
    assert [o["content"][0]["text"] for o in out] == [f"echo: {t}" for t in texts]
    assert len(fake.batches) == 1 and len(fake.created[0]) == 40
    assert b.counters["batch.submitted"] == 1 and b.counters["batch.requests"] == 40
    await b.aclose()


async def test_window_sends_when_requests_stop_arriving():
    fake = FakeBatches()
    b = make(fake, window=0.05, max_wait=5)
    first = asyncio.ensure_future(b.invoke("m", body("a")))
    await asyncio.sleep(0.2)  # longer than the window: sent alone
    second = asyncio.ensure_future(b.invoke("m", body("b")))
    await asyncio.gather(first, second)
    assert [len(r) for r in fake.created] == [1, 1]
    await b.aclose()


async def test_max_wait_sends_while_requests_keep_arriving():
    fake = FakeBatches(polls_until_ended=0)
    b = make(fake, window=0.05, max_wait=0.15)
    tasks = []
    for i in range(12):  # one every 30 ms for 360 ms: the window never closes
        tasks.append(asyncio.ensure_future(b.invoke("m", body(f"r{i}"))))
        await asyncio.sleep(0.03)
    await asyncio.gather(*tasks)
    assert len(fake.batches) >= 2
    assert sum(len(r) for r in fake.created) == 12
    await b.aclose()


async def test_max_requests_sends_at_once():
    fake = FakeBatches()
    b = make(fake, window=5, max_wait=5, max_requests=3)
    out = await asyncio.wait_for(invoke_all(b, ["a", "b", "c"]), 2)
    assert all(isinstance(o, dict) for o in out)
    assert [len(r) for r in fake.created] == [3]
    await b.aclose()


async def test_response_has_the_same_keys_as_the_sync_backend():
    fake = FakeBatches()
    b = make(fake)
    batched = await b.invoke("claude-haiku-5-5", body("same"))
    message = succeeded({"model": "claude-haiku-5-5", **body("same")})["message"]

    def handler(request):
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(message),
        )

    sync = AnthropicBackend(
        "/unused",
        4,
        client=anthropic.AsyncAnthropic(
            api_key="sk-test",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        ),
    )
    streamed = await sync.invoke("claude-haiku-5-5", body("same"))
    assert set(batched) == set(streamed)
    assert batched["content"] == streamed["content"]
    await b.aclose()


def _sse(message: dict) -> bytes:
    start = {
        **message,
        "content": [],
        "stop_reason": None,
        "usage": {"input_tokens": 100, "output_tokens": 0},
    }
    events = [
        ("message_start", {"type": "message_start", "message": start}),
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
                "usage": {"output_tokens": 20},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode()


# --- results ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "kind", "ledger_action"),
    [
        (errored("invalid_request_error", "max_tokens: too large"), "validation", "released"),
        (errored("api_error", "boom"), "server", "released"),
        ({"type": "expired"}, "timeout", "released"),
        ({"type": "canceled"}, "server", "released"),
        (MISSING, "server", "kept"),
    ],
)
async def test_result_types(result, kind, ledger_action):
    ledger = Ledger()
    fake = FakeBatches(results=lambda params: result)
    b = with_ledger(make(fake), ledger)
    with pytest.raises(LLMError) as ei:
        await submit(b, ledger)
    assert ei.value.kind == kind
    if kind == "validation":
        assert ei.value.message == "max_tokens: too large"  # CodeKB reads settings errors from it
    assert ledger.settled == []
    assert ledger.released == ([1] if ledger_action == "released" else [])
    await b.aclose()


async def test_succeeded_settles_actual_usage():
    ledger = Ledger()
    b = with_ledger(make(FakeBatches(results=lambda p: succeeded(p, usage=(300, 45)))), ledger)
    await submit(b, ledger)
    assert ledger.settled == [(1, 345)] and ledger.released == []
    await b.aclose()


# --- create failures --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "kind", "released", "counter"),
    [
        (400, "validation", True, "batch.create_rejected.validation"),
        (401, "auth", True, "batch.create_rejected.auth"),
        (429, "rate_limit", True, "batch.create_rejected.rate_limit"),
        ("connect", "server", True, "batch.create_rejected.connect"),
        ("timeout", "server", False, "batch.create_unknown"),
        (500, "server", False, "batch.create_unknown"),
    ],
)
async def test_create_failures(error, kind, released, counter):
    ledger = Ledger()
    fake = FakeBatches(create_error=error)
    b = with_ledger(make(fake), ledger)
    with pytest.raises(LLMError) as ei:
        await submit(b, ledger)
    assert ei.value.kind == kind
    assert ledger.released == ([1] if released else [])
    assert b.counters[counter] == 1
    assert fake.creates == 1  # never retried: a retry could create the batch twice
    await b.aclose()


# --- every caller gets an answer ----------------------------------------------------------


async def test_settle_failure_still_answers():
    ledger = Ledger(settle_raises=True)
    b = with_ledger(make(FakeBatches()), ledger)
    out = await asyncio.wait_for(submit(b, ledger), 2)
    assert out["content"][0]["text"] == "echo: hello"
    assert b.counters["batch.ledger_error"] == 1
    await b.aclose()


@pytest.mark.parametrize("status", [401, 404])
async def test_retrieve_refused_gives_up(status):
    ledger = Ledger()
    b = with_ledger(make(FakeBatches(retrieve_errors=[status])), ledger)
    with pytest.raises(LLMError) as ei:
        await asyncio.wait_for(submit(b, ledger), 2)
    assert ei.value.kind == "server"
    assert ledger.released == []  # the batch may have run: keep
    assert b.counters["batch.abandoned"] == 1
    await b.aclose()


async def test_retrieve_failing_twenty_times_gives_up():
    ledger = Ledger()
    b = with_ledger(make(FakeBatches(retrieve_errors=[500] * 25)), ledger)
    with pytest.raises(LLMError):
        await asyncio.wait_for(submit(b, ledger), 5)
    assert b.counters["batch.abandoned"] == 1
    await b.aclose()


async def test_retrieve_failing_a_few_times_recovers():
    b = make(FakeBatches(retrieve_errors=[500, "connect", 529]))
    out = await asyncio.wait_for(b.invoke("m", body()), 5)
    assert out["content"][0]["text"] == "echo: hello"
    assert b.counters["batch.poll_error"] >= 1
    await b.aclose()


async def test_results_broken_once_is_read_again_without_double_dispatch():
    ledger = Ledger()
    fake = FakeBatches(results_breaks=1)
    b = with_ledger(make(fake), ledger)
    items = [b.join_or_create("m", body(t), 10, ledger.reserve)[0] for t in ("a", "b", "c")]
    out = await asyncio.wait_for(asyncio.gather(*(asyncio.shield(i.future) for i in items)), 5)
    assert [o["content"][0]["text"] for o in out] == ["echo: a", "echo: b", "echo: c"]
    assert sorted(r for r, _ in ledger.settled) == [1, 2, 3]  # each settled exactly once
    assert b.counters["batch.result.succeeded"] == 3
    await b.aclose()


async def test_results_broken_every_time_gives_up():
    ledger = Ledger()
    b = with_ledger(make(FakeBatches(results_breaks=99)), ledger)
    items = [b.join_or_create("m", body(t), 10, ledger.reserve)[0] for t in ("a", "b")]
    outs = await asyncio.wait_for(
        asyncio.gather(*(asyncio.shield(i.future) for i in items), return_exceptions=True), 5
    )
    # The first line got through each time; the other request is abandoned with its budget kept.
    assert sum(isinstance(o, dict) for o in outs) == 1
    assert sum(isinstance(o, LLMError) for o in outs) == 1
    assert b.counters["batch.abandoned"] == 1
    await b.aclose()


async def test_unexpected_error_in_the_batch_task_answers_everyone(monkeypatch):
    b = make(FakeBatches())

    async def explode(*a, **k):
        raise KeyError("surprise")

    monkeypatch.setattr(b, "_read_results", explode)
    with pytest.raises(LLMError):
        await asyncio.wait_for(b.invoke("m", body()), 2)
    assert b.counters["batch.abandoned"] == 1
    await b.aclose()


async def test_batch_older_than_the_limit_gives_up():
    b = make(FakeBatches(polls_until_ended=10_000), give_up_after=0.05)
    with pytest.raises(LLMError):
        await asyncio.wait_for(b.invoke("m", body()), 2)
    assert b.counters["batch.abandoned"] == 1
    await b.aclose()


async def test_finish_twice_does_nothing():
    ledger = Ledger()
    b = with_ledger(make(FakeBatches(polls_until_ended=10_000)), ledger)
    item, _ = b.join_or_create("m", body("x"), 1, ledger.reserve)
    while item.reservation is None:
        await asyncio.sleep(0.005)
    await b._finish(item, error=LLMError("server", "first"), action="release")
    await b._finish(item, response={"usage": {"input_tokens": 5}}, action="settle", tokens=5)
    with pytest.raises(LLMError, match="first"):
        await item.future
    assert ledger.released == [item.reservation] and ledger.settled == []
    await b.aclose()


async def test_client_retry_settings(tmp_path):
    key = tmp_path / "k"
    key.write_text(API_KEY + "\n")
    b = BatchBackend(str(key))
    assert b.submit_client.max_retries == 0  # a retried create could create the batch twice
    assert b.poll_client.max_retries == 2
    await b.aclose()


# --- delete ------------------------------------------------------------------------------


async def test_delete_after_read_off():
    fake = FakeBatches()
    b = make(fake, delete_after_read=False)
    await b.invoke("m", body())
    assert fake.deleted == []
    await b.aclose()


async def test_delete_failure_only_counts():
    fake = FakeBatches(delete_status=500)
    b = make(fake)
    assert (await b.invoke("m", body()))["content"]
    await settled(b)
    assert b.counters["batch.delete_failed"] == 1
    await b.aclose()


# --- shutdown -----------------------------------------------------------------------------


async def test_close_releases_queued_and_keeps_submitted():
    ledger = Ledger()
    fake = FakeBatches(polls_until_ended=10_000)
    b = with_ledger(make(fake, window=0.01), ledger)
    sent, _ = b.join_or_create("m", body("sent"), 1, ledger.reserve)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if sent.state == "submitted":
            break
    b.window = b.max_wait = 60  # the next one stays queued
    queued, _ = b.join_or_create("m", body("queued"), 1, ledger.reserve)
    await asyncio.sleep(0.02)
    assert queued.state == "queued"
    await b.aclose()
    for item in (sent, queued):
        with pytest.raises(LLMError, match="shutting down"):
            await item.future
    assert ledger.released == [queued.reservation]
    assert sent.reservation not in ledger.released


# --- review fixes -------------------------------------------------------------------------


async def test_fake_refuses_to_delete_a_batch_in_progress():
    fake = FakeBatches(polls_until_ended=10_000)
    client = anthropic.AsyncAnthropic(
        api_key=API_KEY, max_retries=0, http_client=httpx2.AsyncClient(transport=fake.transport())
    )
    batch = await client.messages.batches.create(
        requests=[{"custom_id": "a", "params": {"model": "m", **body()}}]
    )
    with pytest.raises(anthropic.BadRequestError):
        await client.messages.batches.delete(batch.id)
    assert fake.deleted == []


async def test_close_while_create_is_in_flight_keeps_the_reservation():
    """The request may already be at Anthropic: the batch may exist and be billed."""
    ledger = Ledger()
    b = with_ledger(make(FakeBatches(), window=0.01), ledger)
    sent = asyncio.Event()

    async def hangs(**_):
        sent.set()
        await asyncio.sleep(60)

    b.submit_client.messages.batches.create = hangs
    item, _ = b.join_or_create("m", body("x"), 1, ledger.reserve)
    await asyncio.wait_for(sent.wait(), 2)
    await b.aclose()
    with pytest.raises(LLMError, match="shutting down"):
        await item.future
    assert ledger.released == []


async def test_batch_given_up_while_reading_is_not_deleted():
    fake = FakeBatches(results_breaks=99)  # the first line gets through each time
    b = make(fake)
    outs = await asyncio.wait_for(invoke_all(b, ["a", "b"]), 5)
    assert sum(isinstance(o, LLMError) for o in outs) == 1
    await settled(b)
    assert fake.deleted == []  # its billed results stay readable in the Console
    await b.aclose()


async def test_batch_given_up_while_waiting_is_not_deleted():
    fake = FakeBatches(polls_until_ended=10_000)
    b = make(fake, give_up_after=0.05)
    with pytest.raises(LLMError):
        await asyncio.wait_for(b.invoke("m", body()), 2)
    await settled(b)
    assert fake.deleted == [] and b.counters["batch.delete_failed"] == 0
    await b.aclose()


async def test_unreadable_key_file_releases_the_reservation(tmp_path):
    """Nothing was sent, so nothing can be billed."""
    ledger = Ledger()
    fake = FakeBatches()
    poll = anthropic.AsyncAnthropic(
        api_key=API_KEY, max_retries=0, http_client=httpx2.AsyncClient(transport=fake.transport())
    )
    b = BatchBackend(str(tmp_path / "gone"), poll_client=poll, counters=Counter(), **FAST)
    with_ledger(b, ledger)
    with pytest.raises(LLMError):
        await submit(b, ledger)
    assert ledger.released == [1]
    assert fake.batches == []
    assert b.counters["batch.create_rejected.config"] == 1
    await b.aclose()


async def test_expired_results_are_dropped_when_a_new_one_is_kept():
    b = make(FakeBatches(), result_ttl=0.02)
    await b.invoke("m", body("first"))
    await asyncio.sleep(0.05)
    await b.invoke("m", body("second"))
    assert len(b._cache) == 1
    await b.aclose()


async def test_batch_with_missing_results_is_not_deleted():
    """Billing for the missing request is unknown: keep the batch to check in the Console."""
    fake = FakeBatches(results=lambda p: MISSING)
    b = make(fake)
    with pytest.raises(LLMError):
        await b.invoke("m", body())
    await settled(b)
    assert fake.deleted == []
    await b.aclose()
