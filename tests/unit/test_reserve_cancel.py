"""A client that disconnects while the ledger reservation is being written must not leave
a reservation that nothing will ever settle or release (scoped re-review item 2)."""

import asyncio
import time

from bridge.bedrock_routes import reserve_or_undo


class SlowLedger:
    def __init__(self):
        self.released: list[int] = []

    def reserve(self, day, tokens, daily, total):
        time.sleep(0.2)  # the worker thread keeps going after the coroutine is cancelled
        return 42

    def release(self, rid):
        self.released.append(rid)


async def test_cancel_during_reserve_releases_the_row():
    ledger = SlowLedger()
    task = asyncio.create_task(reserve_or_undo(ledger, "2026-12-18", 100, 1000, 0))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.4)  # let the worker thread finish its INSERT
    assert ledger.released == [42]


async def test_normal_reserve_returns_id():
    assert await reserve_or_undo(SlowLedger(), "2026-12-18", 100, 1000, 0) == 42
