"""Claude Message Batches backend.

Requests that arrive together are collected for a short window and sent as one Message Batch;
each waiting request gets its own answer when the batch ends. CodeKB still sees a synchronous
InvokeModel, only slower.

The budget reservation belongs to the item in the batch, not to the HTTP request that created
it (plan S3, decision 2). An item moves placeholder -> queued -> submitted -> done, and is
finished exactly once by `_finish`, which resolves its future first and then settles, releases
or keeps the reservation. A caller that disconnects only stops waiting; a caller that sends
the same content again while the item is open joins it instead of reserving and sending again.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import anthropic
import httpx2

from ..errors import ConfigError
from ..limits import usage_tokens
from .anthropic_backend import map_sdk_error
from .base import LLMError

logger = logging.getLogger("bridge.batch")

MAX_BATCH_BYTES = 200 * 1024 * 1024  # the API allows 256 MB per batch
POLL_FAILURE_LIMIT = 20  # consecutive failed retrieve calls before giving up on a batch
BATCH_GIVE_UP_SECONDS = 25 * 3600  # the API expires a batch after 24 hours
RESULT_READ_ATTEMPTS = 3
# Transport errors raised before the request left this machine.
NEVER_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)

# Ledger actions when an item finishes.
SETTLE, RELEASE, KEEP = "settle", "release", "keep"
# Refused before a batch was created, so nothing was billed (same rule as the anthropic route).
RELEASED_KINDS = ("validation", "auth", "rate_limit")


def _read_key(path: str) -> str:
    try:
        key = Path(path).read_text().strip()
    except OSError as e:
        raise ConfigError(f"Cannot read BRIDGE_ANTHROPIC_KEY_FILE ({path}): {e.strerror}") from None
    if not key:
        raise ConfigError(f"BRIDGE_ANTHROPIC_KEY_FILE ({path}) is empty")
    return key


def content_key(model: str, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{model}\n{canonical}".encode()).hexdigest()


@dataclass(eq=False)
class Item:
    seq: int
    key: str
    model: str
    body: dict
    size: int
    future: asyncio.Future
    state: str = "placeholder"
    reservation: int | None = None
    estimate: int = 0
    done: bool = False
    outcome: str = ""

    @property
    def custom_id(self) -> str:
        return f"req-{self.seq:x}"


@dataclass
class _Inflight:
    id: str
    items: list
    created: float


@dataclass
class _Cached:
    response: dict
    expires: float


ReserveFn = Callable[[], Awaitable["int | None"]]
LedgerFn = Callable[[int, int | None], Awaitable[None]]


async def _no_ledger(reservation: int, tokens: int | None) -> None:
    return None


@dataclass
class _Ledger:
    settle: Callable = _no_ledger  # (reservation, tokens)
    release: Callable = _no_ledger  # (reservation, None)


class BatchBackend:
    name = "batch"
    passthrough = False
    batched = True

    def __init__(
        self,
        key_file: str,
        *,
        window: float = 5.0,
        max_wait: float = 60.0,
        poll: float = 30.0,
        max_requests: int = 10000,
        result_ttl: float = 120.0,
        delete_after_read: bool = True,
        counters: Counter | None = None,
        submit_client: "anthropic.AsyncAnthropic | None" = None,
        poll_client: "anthropic.AsyncAnthropic | None" = None,
        clock: Callable[[], float] = time.monotonic,
        give_up_after: float = BATCH_GIVE_UP_SECONDS,
    ):
        self.key_file = key_file
        self.window = window
        self.max_wait = max_wait
        self.poll = poll
        self.max_requests = max_requests
        self.result_ttl = result_ttl
        self.delete_after_read = delete_after_read
        self.counters = counters if counters is not None else Counter()
        self._submit_client = submit_client
        self._poll_client = poll_client
        self.clock = clock
        self.give_up_after = give_up_after
        self.ledger = _Ledger()
        self._seq = 0
        self._open: dict[str, Item] = {}  # content key -> item not finished yet
        self._cache: dict[str, _Cached] = {}  # content key -> successful answer, for result_ttl
        self._queue: list[Item] = []
        self._queue_bytes = 0
        self._first_at = 0.0
        self._last_at = 0.0
        self._timer: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._inflight: dict[str, _Inflight] = {}
        self._closed = False

    # -- clients -------------------------------------------------------------------------

    @property
    def submit_client(self) -> "anthropic.AsyncAnthropic":
        # No SDK retries: a retried create after a timeout could create the batch twice.
        if self._submit_client is None:
            self._submit_client = anthropic.AsyncAnthropic(api_key=_read_key(self.key_file), max_retries=0)
        return self._submit_client

    @property
    def poll_client(self) -> "anthropic.AsyncAnthropic":
        # retrieve, results and delete are safe to retry.
        if self._poll_client is None:
            self._poll_client = anthropic.AsyncAnthropic(api_key=_read_key(self.key_file), max_retries=2)
        return self._poll_client

    async def check(self) -> None:
        _read_key(self.key_file)

    def attach_ledger(self, settle: LedgerFn, release: LedgerFn) -> None:
        self.ledger = _Ledger(settle=settle, release=release)

    # -- entry points --------------------------------------------------------------------

    def cached(self, model: str, body: dict) -> dict | None:
        """A successful answer to identical content within result_ttl, or None."""
        key = content_key(model, body)
        hit = self._cache.get(key)
        if hit is None:
            return None
        if hit.expires <= self.clock():
            del self._cache[key]
            return None
        self.counters["batch.ttl_hit"] += 1
        logger.info("batch: identical request answered from a result kept %ss", self.result_ttl)
        return hit.response

    def join_or_create(
        self, model: str, body: dict, size: int, reserve: ReserveFn | None, estimate: int = 0
    ) -> tuple[Item, bool]:
        """Return the open item for this content (joined=True) or a new one (joined=False).

        Synchronous up to the point where the item is in `_open`, so two identical requests
        arriving together cannot both create one. A new item's reservation and queueing run in
        their own task, so cancelling the request that created it does not strand its joiners.
        """
        if self._closed:
            raise LLMError("server", "Bridge is shutting down")
        key = content_key(model, body)
        item = self._open.get(key)
        if item is not None:
            self.counters["batch.dedup_joined"] += 1
            return item, True
        self._seq += 1
        item = Item(
            seq=self._seq,
            key=key,
            model=model,
            body=body,
            size=size,
            estimate=estimate,
            future=asyncio.get_running_loop().create_future(),
        )
        self._open[key] = item
        self._spawn(self._start(item, reserve))
        return item, False

    async def invoke(self, model: str, body: dict) -> dict:
        """Same contract as the other backends; no budget reservation."""
        hit = self.cached(model, body)
        if hit is not None:
            return hit
        item, _ = self.join_or_create(model, body, len(json.dumps(body)), None)
        return await asyncio.shield(item.future)

    # -- lifecycle -----------------------------------------------------------------------

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _start(self, item: Item, reserve: ReserveFn | None) -> None:
        try:
            if reserve is not None:
                reservation = await reserve()
                if reservation is None:
                    self.counters["bedrock.invoke.budget_refused"] += 1
                    await self._finish(
                        item, error=LLMError("rate_limit", "Bridge token limit reached"), action=KEEP
                    )  # nothing reserved, nothing to give back
                    return
                item.reservation = reservation
            if item.done:  # finished by shutdown while reserving
                if item.reservation is not None:
                    await self._ledger_call(self.ledger.release, item, None)
                return
            self._enqueue(item)
        except Exception as e:  # noqa: BLE001 - the item must always finish
            logger.warning("batch: could not queue request %s (%s)", item.seq, type(e).__name__)
            await self._finish(
                item, error=LLMError("server", "Bridge could not queue the request"), action=RELEASE
            )

    def _enqueue(self, item: Item) -> None:
        if self._queue and self._queue_bytes + item.size > MAX_BATCH_BYTES:
            self._flush()
        now = self.clock()
        if not self._queue:
            self._first_at = now
        item.state = "queued"
        self._queue.append(item)
        self._queue_bytes += item.size
        self._last_at = now
        if len(self._queue) >= self.max_requests:
            self._flush()
        elif self._timer is None or self._timer.done():
            self._timer = self._spawn(self._window_timer())

    async def _window_timer(self) -> None:
        while self._queue:
            deadline = min(self._last_at + self.window, self._first_at + self.max_wait)
            delay = deadline - self.clock()
            if delay <= 0:
                self._flush()
                return
            await asyncio.sleep(delay)

    def _flush(self) -> None:
        items, self._queue, self._queue_bytes = self._queue, [], 0
        if items:
            self._spawn(self._run_batch(items))

    async def _run_batch(self, items: list) -> None:
        batch_id = None
        try:
            batch_id = await self._create(items)
            if batch_id is None:
                return
            # Delete only a batch read to its end: one given up on keeps its billed results
            # readable in the Console.
            if (
                await self._wait_until_ended(batch_id, items)
                and await self._read_results(batch_id, items)
                and self.delete_after_read
            ):
                await self._delete(batch_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - every item must finish
            logger.warning("batch %s: unexpected %s; giving up on it", batch_id, type(e).__name__)
            await self._abandon(batch_id, items)
        finally:
            if batch_id is not None:
                self._inflight.pop(batch_id, None)

    async def _create(self, items: list) -> str | None:
        requests = [{"custom_id": i.custom_id, "params": {**i.body, "model": i.model}} for i in items]
        size = sum(i.size for i in items)
        try:
            client = self.submit_client
        except ConfigError:
            # The key file went away after start-up: nothing was sent.
            self.counters["batch.create_rejected.config"] += 1
            logger.warning("batch create not sent: the API key file cannot be read")
            await self._finish_all(
                items, LLMError("server", "The bridge cannot read its API key file"), RELEASE
            )
            return None
        for i in items:
            # From here the request may reach Anthropic: shutdown keeps these reservations.
            i.state = "sending"
        try:
            batch = await client.messages.batches.create(requests=requests)
        except anthropic.APIStatusError as e:
            err = map_sdk_error(e)
            if err.kind in RELEASED_KINDS:
                self.counters[f"batch.create_rejected.{err.kind}"] += 1
                action = RELEASE
            else:
                self.counters["batch.create_unknown"] += 1
                action = KEEP
            logger.warning("batch create refused: HTTP %d, %d requests", e.status_code, len(items))
            await self._finish_all(items, LLMError(err.kind, err.message), action)
            return None
        except anthropic.APIConnectionError as e:  # includes APITimeoutError
            if isinstance(e.__cause__, NEVER_SENT):
                # No connection was made, so no batch exists.
                self.counters["batch.create_rejected.connect"] += 1
                action = RELEASE
            else:
                # Timed out or broke after sending: the batch may exist and be billed.
                self.counters["batch.create_unknown"] += 1
                action = KEEP
            logger.warning(
                "batch create failed (%s); %d requests", type(e.__cause__ or e).__name__, len(items)
            )
            await self._finish_all(items, LLMError("server", "Could not reach the model API"), action)
            return None
        for i in items:
            i.state = "submitted"
        self.counters["batch.submitted"] += 1
        self.counters["batch.requests"] += len(items)
        self._inflight[batch.id] = _Inflight(id=batch.id, items=items, created=self.clock())
        logger.info("batch %s created: %d requests, %d bytes", batch.id, len(items), size)
        return batch.id

    async def _wait_until_ended(self, batch_id: str, items: list) -> bool:
        started = self.clock()
        failures = 0
        while True:
            await asyncio.sleep(self.poll)
            if self.clock() - started > self.give_up_after:
                logger.warning("batch %s: not ended after %.0fs; giving up", batch_id, self.give_up_after)
                await self._abandon(batch_id, items)
                return False
            try:
                batch = await self.poll_client.messages.batches.retrieve(batch_id)
            except anthropic.APIStatusError as e:
                if e.status_code in (401, 403, 404):
                    logger.warning("batch %s: retrieve answered HTTP %d; giving up", batch_id, e.status_code)
                    await self._abandon(batch_id, items)
                    return False
                failures += 1
            except anthropic.APIError:
                failures += 1
            else:
                failures = 0
                if batch.processing_status == "ended":
                    return True
                continue
            self.counters["batch.poll_error"] += 1
            if failures >= POLL_FAILURE_LIMIT:
                logger.warning("batch %s: %d failed checks in a row; giving up", batch_id, failures)
                await self._abandon(batch_id, items)
                return False

    async def _read_results(self, batch_id: str, items: list) -> bool:
        """True once the results were read to their end; False if given up on."""
        by_id = {i.custom_id: i for i in items}
        inflight = self._inflight.get(batch_id)
        sent = inflight.created if inflight is not None else self.clock()
        for attempt in range(1, RESULT_READ_ATTEMPTS + 1):
            try:
                decoder = await self.poll_client.messages.batches.results(batch_id)
                async for entry in decoder:
                    item = by_id.get(entry.custom_id)
                    if item is not None and not item.done:
                        await self._dispatch(item, entry.result)
            except Exception as e:  # noqa: BLE001 - read again; dispatch skips finished items
                self.counters["batch.poll_error"] += 1
                logger.warning(
                    "batch %s: reading results failed (%s), attempt %d", batch_id, type(e).__name__, attempt
                )
                continue
            break
        else:
            await self._abandon(batch_id, items)
            return False
        missing = [i for i in items if not i.done]
        if missing:
            # The file was read to its end without these: billing unknown, keep the budget.
            self.counters["batch.result_missing"] += len(missing)
            await self._finish_all(missing, LLMError("server", "Batch result missing for this request"), KEEP)
        counts = Counter(i.outcome or "missing" for i in items)
        logger.info(
            "batch %s read %.0fs after it was created: %s",
            batch_id,
            self.clock() - sent,
            ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no results",
        )
        # A batch with missing results stays for checking its billing in the Console.
        return not missing

    async def _dispatch(self, item: Item, result) -> None:
        kind = result.type
        item.outcome = kind
        self.counters[f"batch.result.{kind}"] += 1
        if kind == "succeeded":
            response = result.message.model_dump(mode="json")
            await self._finish(item, response=response, action=SETTLE, tokens=usage_tokens(response))
        elif kind == "errored":
            err = result.error.error
            if err.type == "invalid_request_error":
                error = LLMError("validation", err.message)
            else:
                error = LLMError("server", f"Model API error in batch ({err.type})")
            await self._finish(item, error=error, action=RELEASE)
        elif kind == "expired":
            await self._finish(
                item,
                error=LLMError("timeout", "Batch expired before this request was processed"),
                action=RELEASE,
            )
        else:  # canceled
            await self._finish(item, error=LLMError("server", "Batch was canceled"), action=RELEASE)

    async def _delete(self, batch_id: str) -> None:
        try:
            await self.poll_client.messages.batches.delete(batch_id)
            logger.info("batch %s deleted", batch_id)
        except Exception as e:  # noqa: BLE001 - it expires on its own after 29 days
            self.counters["batch.delete_failed"] += 1
            logger.warning("batch %s: delete failed (%s)", batch_id, type(e).__name__)

    async def _abandon(self, batch_id: str | None, items: list) -> None:
        open_items = [i for i in items if not i.done]
        if open_items:
            self.counters["batch.abandoned"] += 1
            await self._finish_all(open_items, LLMError("server", "Batch result could not be read"), KEEP)

    # -- finishing -----------------------------------------------------------------------

    async def _finish_all(self, items: list, error: LLMError, action: str) -> None:
        for i in items:
            await self._finish(i, error=error, action=action)

    async def _finish(
        self,
        item: Item,
        *,
        response: dict | None = None,
        error: LLMError | None = None,
        action: str,
        tokens: int | None = None,
    ) -> None:
        """Finish an item exactly once: answer every waiter first, then the ledger."""
        if item.done:
            return
        item.done = True
        item.state = "done"
        if self._open.get(item.key) is item:
            del self._open[item.key]
        if response is not None and self.result_ttl > 0:
            self._expire_cache()
            self._cache[item.key] = _Cached(response=response, expires=self.clock() + self.result_ttl)
        if not item.future.done():
            if error is not None:
                item.future.set_exception(error)
                item.future.exception()  # mark retrieved: no "never retrieved" warning without waiters
            else:
                item.future.set_result(response)
        if item.reservation is None:
            return
        if action == SETTLE:
            await self._ledger_call(self.ledger.settle, item, tokens)
        elif action == RELEASE:
            await self._ledger_call(self.ledger.release, item, None)
        else:
            logger.warning("batch request %s: reservation kept", item.seq)

    async def _ledger_call(self, fn, item: Item, tokens: int | None) -> None:
        try:
            await fn(item.reservation, tokens)
        except Exception as e:  # noqa: BLE001 - the answer is already out; count and go on
            self.counters["batch.ledger_error"] += 1
            logger.warning("batch request %s: ledger update failed (%s)", item.seq, type(e).__name__)

    def _expire_cache(self) -> None:
        now = self.clock()
        for key in [k for k, v in self._cache.items() if v.expires <= now]:
            del self._cache[key]

    def inflight(self) -> list[dict]:
        self._expire_cache()
        now = self.clock()
        return [
            {
                "id": b.id,
                "requests": len(b.items),
                "age_seconds": int(now - b.created),
                "reserved_tokens": sum(
                    i.estimate for i in b.items if not i.done and i.reservation is not None
                ),
            }
            for b in self._inflight.values()
        ]

    async def aclose(self) -> None:
        """Shutdown: unsent items release their budget, sent ones keep it; waiters get 503."""
        self._closed = True
        queued, self._queue, self._queue_bytes = self._queue, [], 0
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        stop = LLMError("server", "Bridge is shutting down")
        await self._finish_all(queued, stop, RELEASE)
        for item in list(self._open.values()):
            # Only items never handed to the API give their budget back.
            action = RELEASE if item.state in ("placeholder", "queued") else KEEP
            await self._finish(item, error=stop, action=action)
        for client in (self._submit_client, self._poll_client):
            if client is not None:
                await client.close()
