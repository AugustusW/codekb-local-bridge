"""Even spacing of requests to Amazon Bedrock, whose quotas count requests per minute."""

import asyncio
import time
from collections.abc import Awaitable, Callable


class RequestRate:
    """Lets one request through every 60 / per_minute seconds, in arrival order. Spaced rather than
    sent as a burst and a pause, so it holds wherever AWS starts its minute."""

    def __init__(
        self,
        per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._interval = 60 / per_minute
        self._clock, self._sleep = clock, sleep
        self._next = clock()
        self._turn = asyncio.Lock()

    def busy(self) -> bool:
        """Whether a request arriving now would have to wait."""
        return self._turn.locked() or self._next > self._clock()

    async def wait(self) -> None:
        """Returns at this request's turn. A caller cancelled meanwhile uses no turn."""
        async with self._turn:
            delay = self._next - self._clock()
            if delay > 0:
                await self._sleep(delay)
            self._next = max(self._next, self._clock()) + self._interval


async def wait_for_turn(state) -> None:
    """Call it after a concurrency slot is free and before the budget is reserved."""
    rate = state.request_rate
    if rate is None:
        return
    if rate.busy():
        state.counters["bedrock.rate_waits"] += 1
    await rate.wait()
