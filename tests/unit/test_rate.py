"""Spacing of requests to Amazon Bedrock (BRIDGE_BEDROCK_REQUESTS_PER_MINUTE)."""

import asyncio
import collections
from types import SimpleNamespace

from bridge.rate import RequestRate, wait_for_turn


class Clock:
    """Time that moves only when the code under test sleeps."""

    def __init__(self):
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


def rate(per_minute, clock):
    return RequestRate(per_minute, clock=clock, sleep=clock.sleep)


async def test_requests_are_spaced_evenly_in_arrival_order():
    clock = Clock()
    r = rate(10, clock)
    passed = []

    async def one(n):
        await r.wait()
        passed.append((n, clock.now - 100.0))

    await asyncio.gather(*(one(n) for n in range(4)))
    assert passed == [(0, 0.0), (1, 6.0), (2, 12.0), (3, 18.0)]


async def test_idle_time_is_not_saved_up_for_a_burst():
    clock = Clock()
    r = rate(10, clock)
    await r.wait()
    clock.now += 300
    start = clock.now
    await r.wait()
    assert clock.now == start  # free at once after a pause
    await r.wait()
    assert clock.now == start + 6.0


async def test_a_cancelled_wait_uses_no_turn_and_blocks_nobody():
    clock = Clock()

    async def stuck(_seconds):
        await asyncio.Event().wait()

    r = RequestRate(10, clock=clock, sleep=stuck)
    await r.wait()
    waiting = asyncio.create_task(r.wait())
    await asyncio.sleep(0)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert waiting.cancelled()
    clock.now += 6.0
    await asyncio.wait_for(r.wait(), 1)


async def test_a_request_cancelled_in_the_queue_leaves_no_gap():
    clock = Clock()
    gate = asyncio.Event()

    async def sleep(seconds):
        await gate.wait()
        clock.now += seconds

    r = RequestRate(10, clock=clock, sleep=sleep)
    await r.wait()
    passed = []

    async def one(n):
        await r.wait()
        passed.append((n, clock.now - 100.0))

    tasks = [asyncio.create_task(one(n)) for n in range(3)]
    await asyncio.sleep(0)
    tasks[1].cancel()
    gate.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert passed == [(0, 6.0), (2, 12.0)]


async def test_only_requests_that_wait_are_counted():
    clock = Clock()
    state = SimpleNamespace(request_rate=rate(10, clock), counters=collections.Counter())
    await wait_for_turn(state)
    assert state.counters["bedrock.rate_waits"] == 0
    await wait_for_turn(state)
    assert state.counters["bedrock.rate_waits"] == 1
    state.request_rate = None
    await wait_for_turn(state)
    assert state.counters["bedrock.rate_waits"] == 1
