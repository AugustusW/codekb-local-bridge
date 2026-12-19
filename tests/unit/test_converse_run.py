"""ConverseRun and EventStreamResponse driven directly, for timings a socket cannot pin down."""

import asyncio
import collections
import threading
import time
from types import SimpleNamespace

import pytest

from bridge.converse_routes import ConverseRun, EventStreamResponse
from bridge.llm.anthropic_backend import AnthropicBackend
from bridge.usage import UsageLedger
from tests.fake_claude import FakeClaude, Turn

DAY = "2026-12-19"
PAYLOAD = {"max_tokens": 1000, "messages": [{"role": "user", "content": [{"type": "text", "text": "q"}]}]}


class SlowLedger(UsageLedger):
    """Each write waits for `gate`, so a test can act while it is in progress."""

    def __init__(self, path):
        super().__init__(path)
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()

    def _wait(self):
        self.entered.set()
        assert self.gate.wait(5)

    def reserve(self, *a):
        self._wait()
        return super().reserve(*a)

    def settle(self, *a):
        self._wait()
        return super().settle(*a)


@pytest.fixture
def make(tmp_path):
    ledgers = []

    def build(*turns):
        fake = FakeClaude(*turns)
        ledger = SlowLedger(str(tmp_path / "usage.sqlite3"))
        ledger.open()
        ledgers.append(ledger)
        state = SimpleNamespace(
            settings=SimpleNamespace(daily_token_limit=10**6, total_token_limit=0),
            converse_llm=AnthropicBackend("/unused", 1, client=fake.client()),
            converse_slots=asyncio.Semaphore(1),
            converse_active=set(),
            counters=collections.Counter(),
            request_rate=None,
            ledger=ledger,
            now=lambda: 1797638400.0,
        )
        return ConverseRun(state, "model", "claude-haiku-5-5", dict(PAYLOAD), 300), state, fake

    yield build
    for ledger in ledgers:
        ledger.gate.set()
        ledger.close()


async def until(check, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.005)


class Client:
    def __init__(self):
        self.sent: list[dict] = []
        self.left = asyncio.Event()

    async def receive(self):
        await self.left.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        self.sent.append(message)


async def test_cancelled_settlement_still_completes(make):
    run, state, _ = make(Turn())
    await run.begin()
    await run.open()
    state.ledger.gate.clear()
    state.ledger.entered.clear()
    client = Client()
    task = asyncio.ensure_future(EventStreamResponse(run)({}, client.receive, client.send))
    await until(state.ledger.entered.is_set)
    task.cancel()
    await asyncio.sleep(0.02)
    assert state.converse_slots.locked()  # the slot is not free before the ledger is right
    state.ledger.gate.set()
    await until(lambda: not state.converse_slots.locked())
    assert state.ledger.day_total(DAY) == 120 and state.ledger.reserved_total() == 0
    await until(lambda: not state.converse_active)


async def test_second_finish_waits_for_the_first(make):
    run, state, _ = make(Turn())
    await run.begin()
    await run.open()
    state.ledger.gate.clear()
    first = asyncio.ensure_future(run.finish())
    second = asyncio.ensure_future(run.finish())
    await asyncio.sleep(0.05)
    assert not first.done() and not second.done()
    state.ledger.gate.set()
    await asyncio.gather(first, second)
    assert state.converse_slots._value == 1  # released once


async def test_cancelled_while_reserving_gives_everything_back(make):
    run, state, fake = make()
    state.ledger.gate.clear()
    task = asyncio.ensure_future(run.begin())
    await until(state.ledger.entered.is_set)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await run.finish()
    state.ledger.gate.set()
    await until(lambda: state.converse_slots._value == 1)
    await asyncio.sleep(0.05)
    assert state.ledger.day_total(DAY) == 0 and fake.requests == []


async def test_failing_ledger_and_upstream_still_free_the_slot(make):
    run, state, _ = make(Turn())
    await run.begin()
    await run.open()

    def broken(*a):
        raise OSError("disk full")

    class Upstream:
        async def aclose(self):
            raise RuntimeError("already running")

    state.ledger.settle = broken
    run._upstream = Upstream()
    await run.finish()
    assert state.converse_slots._value == 1
    assert state.ledger.reserved_total() > 0  # still counted against the limit


async def test_send_failure_counts_as_a_client_that_left(make):
    run, state, fake = make(Turn())
    await run.begin()
    await run.open()
    client = Client()

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("broken pipe")

    with pytest.raises(OSError):
        await EventStreamResponse(run)({}, client.receive, send)
    assert state.converse_slots._value == 1 and fake.closed == 1
    assert state.ledger.day_total(DAY) == 1100 and state.counters["bedrock.converse.disconnected"] == 1
