"""bedrock-runtime Converse and ConverseStream: CodeKB's chat and overview generation.

Order of checks, as for InvokeModel: signature, model allowlist, translation, max_tokens,
redaction, a free slot, token budget, then the model. Logs carry IDs, sizes, statuses and
counts only.

A streaming answer outlives its route handler, so one ConverseRun owns the slot, the budget
reservation and the upstream connection, and gives all three back in finish(), exactly once.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .auth import verify_request
from .bedrock_routes import (
    FORWARD_RELEASE_STATUSES,
    LLM_ERRORS,
    build_payload,
    forward_refusal,
    parse_body,
    reserve_or_undo,
)
from .converse import (
    StreamTranslator,
    add_auto_cache,
    add_cache_points,
    converse_max_tokens,
    converse_usage_tokens,
    to_converse_response,
    to_messages_request,
)
from .errors import AwsError
from .eventstream import encode_event, encode_exception, metadata_usage, split_frames
from .limits import check_max_tokens, estimate_tokens, resolve_model, usage_tokens, utc_day
from .llm.base import ForwardError, ForwardResult, ForwardStream, LLMError
from .rate import wait_for_turn

logger = logging.getLogger("bridge.converse")

EVENT_STREAM = "application/vnd.amazon.eventstream"
# Errors after the first byte travel inside the stream.
STREAM_EXCEPTIONS = {
    "rate_limit": "throttlingException",
    "overloaded": "serviceUnavailableException",
    "validation": "validationException",
}
UPSTREAM_CLOSE_TIMEOUT_S = 5.0
# Counter name -> field in a Claude usage object, and in a Converse one.
TOKEN_KINDS = {
    "input": ("input_tokens", "inputTokens"),
    "output": ("output_tokens", "outputTokens"),
    "cache_read": ("cache_read_input_tokens", "cacheReadInputTokens"),
    "cache_write": ("cache_creation_input_tokens", "cacheWriteInputTokens"),
}


class ClientGone(Exception):
    """The client closed the connection before the answer began."""


async def _watch(receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def _while_connected(request: Request, work):
    """Run `work`, cancelling it if the client leaves: nothing else would notice until the
    first byte is sent, and a request nobody waits for must not reach the model."""
    task = asyncio.ensure_future(work)
    watch = asyncio.ensure_future(_watch(request.receive))
    try:
        await asyncio.wait({task, watch}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise ClientGone
    finally:
        task.cancel()
        watch.cancel()
        await asyncio.gather(task, watch, return_exceptions=True)


class ConverseRun:
    def __init__(self, state, model_id: str, target: str, payload: dict, body_bytes: int):
        self.state, self.model_id, self.target, self.payload = state, model_id, target, payload
        self.max_tokens = payload["max_tokens"]
        self.estimate = estimate_tokens(body_bytes, self.max_tokens)
        self.translator = StreamTranslator()
        self.error_kind: str | None = None
        self.sent = False  # the request was handed to the model backend
        self.ended = False  # the client got the whole answer, or an error event
        self._slot = False
        self._reservation: int | None = None
        self._upstream: AsyncIterator[dict] | None = None
        self._first: list[tuple[str, dict]] = []
        self._finish_task: asyncio.Task | None = None
        self._started = time.monotonic()

    @property
    def usage(self) -> dict:
        return self.translator.usage

    async def begin(self) -> None:
        """Wait for a slot, then reserve the budget: queued requests hold none."""
        state, settings = self.state, self.state.settings
        await state.converse_slots.acquire()
        self._slot = True
        state.converse_active.add(self)
        await wait_for_turn(state)
        day = utc_day(state.now())
        self._reservation = await reserve_or_undo(
            state.ledger, day, self.estimate, settings.daily_token_limit, settings.total_token_limit
        )
        if self._reservation is None:
            state.counters["bedrock.converse.budget_refused"] += 1
            logger.warning(
                "converse model=%s refused: token limit (estimate=%d)", self.model_id, self.estimate
            )
            # Not ThrottlingException: Strands retries that for minutes, and waiting does not help.
            raise AwsError("ServiceQuotaExceededException", "Bridge token limit reached", 400)

    async def invoke(self) -> Response:
        """The same stream, collected: a cut or an error is recognised and charged alike."""
        self.sent = True
        self._upstream = self.state.converse_llm.open_stream(self.target, self.payload)
        out: list[tuple[str, dict]] = []
        try:
            async for event in self._upstream:
                out += self.translator.feed(event)
                if self.translator.stopped:
                    break
            else:
                raise LLMError("server", "The model API ended the answer early")
            answer = to_converse_response(out + self.translator.finish(self._elapsed_ms()))
        except Exception as e:
            raise self._refuse(e) from None
        self.state.counters["bedrock.converse.claude"] += 1
        return JSONResponse(answer)

    async def open(self) -> Response | None:
        """Wait for the first upstream event, so a refusal is still an ordinary HTTP error.
        A response returned here is sent instead of the stream."""
        self.sent = True
        self._upstream = self.state.converse_llm.open_stream(self.target, self.payload)
        try:
            event = await anext(self._upstream, None)
            if event is None:
                raise LLMError("server", "The model API sent an empty answer")
        except Exception as e:
            raise self._refuse(e) from None
        self._first = self.translator.feed(event)
        self.state.counters["bedrock.converse.claude"] += 1
        return None

    def _elapsed_ms(self) -> int:
        return int((time.monotonic() - self._started) * 1000)

    def _refuse(self, error: Exception) -> AwsError:
        e = self._failed(error)
        code, status = LLM_ERRORS[e.kind]
        logger.warning("converse model=%s target=%s -> %s %d", self.model_id, self.target, code, status)
        return AwsError(code, e.message, status)

    def _failed(self, error: Exception) -> LLMError:
        if not isinstance(error, LLMError):
            # A dropped connection, or an event the translator could not read.
            logger.warning("converse model=%s: %s", self.model_id, type(error).__name__)
            error = LLMError("server", "The connection to the model API failed")
        self.error_kind = error.kind
        self.state.counters[f"bedrock.converse.error.{error.kind}"] += 1
        return error

    async def frames(self) -> AsyncIterator[bytes]:
        try:
            yield _encode(self._first)
            async for event in self._upstream:
                out = self.translator.feed(event)
                if out:
                    yield _encode(out)
                if self.translator.stopped:
                    break
            else:
                raise LLMError("server", "The model API ended the answer early")
        except Exception as error:
            yield await self._error_event(error)
            return
        # Settled before the client sees the end: it may close the connection at once.
        await self.finish()
        self.ended = True
        yield _encode(self.translator.finish(self._elapsed_ms()))

    async def _error_event(self, error: Exception) -> bytes:
        e = self._failed(error)
        code = STREAM_EXCEPTIONS.get(e.kind, "modelStreamErrorException")
        logger.warning("converse model=%s target=%s -> %s in stream", self.model_id, self.target, code)
        await self.finish()
        self.ended = True
        return encode_exception(code, e.message)

    def _settlement(self) -> tuple[str, int | None]:
        if not self.sent:
            return "release", None
        if self.translator.final:
            return "settle", usage_tokens({"usage": self.translator.usage})
        if self.translator.input_tokens is not None:
            # Cut off mid-answer: the input is known, the output (hidden thinking included) is not.
            return "settle", self.translator.input_tokens + self.max_tokens
        if self.error_kind in ("validation", "auth", "rate_limit"):
            return "release", None
        return "keep", None  # may have been billed

    async def finish(self) -> None:
        """Settle the budget, close the upstream, free the slot. Runs to its end even when the
        caller is cancelled; later calls wait for the first one."""
        if self._finish_task is None:
            self._finish_task = asyncio.ensure_future(self._finish())
        await asyncio.shield(self._finish_task)

    async def _finish(self) -> None:
        try:
            if self._reservation is not None:
                await self._settle(self._reservation)
        except Exception as e:
            # The answer still goes out; the reservation stays and counts against the limits.
            self.state.counters["bedrock.converse.ledger_error"] += 1
            logger.error("converse: the ledger write failed (%s), reservation kept", type(e).__name__)
        finally:
            try:
                if self._upstream is not None:
                    await asyncio.wait_for(self._upstream.aclose(), UPSTREAM_CLOSE_TIMEOUT_S)
            except Exception as e:
                logger.warning("converse: closing the upstream failed (%s)", type(e).__name__)
            finally:
                if self._slot:
                    self.state.converse_slots.release()
                self.state.converse_active.discard(self)

    async def _settle(self, reservation: int) -> None:
        action, tokens = self._settlement()
        ledger = self.state.ledger
        if action == "settle":
            await asyncio.to_thread(ledger.settle, reservation, tokens)
        elif action == "release":
            await asyncio.to_thread(ledger.release, reservation)
        if self.translator.final:
            for kind, fields in TOKEN_KINDS.items():
                n = next((self.usage[f] for f in fields if self.usage.get(f)), 0)
                self.state.counters[f"bedrock.converse.tokens.{kind}"] += n
        for name, n in self.translator.unknown.items():
            self.state.counters[f"bedrock.converse.unknown.{name}"] += n
        logger.info(
            "converse model=%s target=%s complete=%s budget=%s tokens=%s estimate=%d",
            self.model_id,
            self.target,
            self.translator.final,
            action,
            tokens,
            self.estimate,
        )


async def wait_for_runs(state, timeout: float) -> None:
    """At shutdown: let the runs the server has just cancelled settle before the ledger closes.
    It waits for runs, not for settlements, since a cancelled run may not have started its own."""
    deadline = time.monotonic() + timeout
    while state.converse_active and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


class ForwardRun(ConverseRun):
    """The same life cycle for the bedrock backend: the request (but for cache points, if they are
    switched on) and the answer pass unchanged, and only the token usage is read along the way."""

    def __init__(self, state, model_id: str, target: str, max_tokens: int, raw: bytes, headers):
        super().__init__(state, model_id, target, {"max_tokens": max_tokens}, len(raw))
        self.raw, self.headers = raw, headers
        self.status: int | None = None
        self.tokens: int | None = None

    async def invoke(self) -> Response:
        result = await self._forward(self.state.converse_llm.forward, "converse")
        if not 200 <= result.status < 300:
            return self._refusal(result)
        try:
            body = parse_body(result.body)
        except AwsError:
            body = {}
        self._read(body.get("usage"))
        self._count_missing_usage()
        self.state.counters["bedrock.converse.forward"] += 1
        return Response(
            content=result.body,
            status_code=result.status,
            media_type=result.headers.get("content-type", "application/json"),
        )

    async def open(self) -> Response | None:
        """None when the answer streams, else the refusal to pass on."""
        result = await self._forward(self.state.converse_llm.open_forward, "converse-stream")
        if isinstance(result, ForwardStream):
            self._upstream = result
            self.state.counters["bedrock.converse.forward"] += 1
            return None
        return self._refusal(result)

    async def _forward(self, send, operation: str) -> ForwardResult | ForwardStream:
        self.sent = True
        try:
            result = await send(self.target, self.raw, self.headers, operation)
        except ForwardError as e:
            self.sent = e.sent
            raise self._refuse(LLMError(e.kind, e.message)) from None
        self.status = result.status
        return result

    def _refusal(self, result: ForwardResult) -> Response:
        self.state.counters[f"bedrock.converse.error.{result.status}"] += 1
        return forward_refusal(result, self.model_id, self.target)

    async def frames(self) -> AsyncIterator[bytes]:
        held = bytearray()  # from the usage on: sent only once it is in the ledger
        try:
            async for frame in split_frames(self._upstream.chunks):
                if not held:
                    self._read_frame(frame)
                if held or self.tokens is not None:
                    held += frame
                else:
                    yield frame
        except Exception as error:
            if not held:
                yield await self._error_event(error)
                return
        self._count_missing_usage()
        await self.finish()
        self.ended = True
        yield bytes(held)

    def _read_frame(self, frame: bytes) -> None:
        try:
            usage = metadata_usage(frame)
        except Exception:  # forwarded all the same; the client decides what to make of it
            self.state.counters["bedrock.converse.forward_unreadable"] += 1
            return
        if usage is not None:
            self._read(usage)

    def _read(self, usage: object) -> None:
        self.tokens = converse_usage_tokens(usage)
        self.translator.final = self.tokens is not None
        if self.translator.final:
            self.translator.usage = usage

    def _count_missing_usage(self) -> None:
        if self.tokens is None:
            self.state.counters["bedrock.converse.forward_no_usage"] += 1
            logger.warning("converse model=%s: no token usage in the answer, reservation kept", self.model_id)

    def _settlement(self) -> tuple[str, int | None]:
        if self.tokens is not None:
            return "settle", self.tokens
        if not self.sent or self.status in FORWARD_RELEASE_STATUSES:
            return "release", None
        return "keep", None


def _encode(events: list[tuple[str, dict]]) -> bytes:
    return b"".join(encode_event(name, payload) for name, payload in events)


class EventStreamResponse(Response):
    """Sends the frames of a run and stops it as soon as the client leaves. Starlette's
    StreamingResponse does not promise to close its generator, and a write to a closed
    connection fails silently, so a model thinking quietly would keep running (and billing)."""

    media_type = EVENT_STREAM

    def __init__(self, run: ConverseRun):
        super().__init__()
        del self.headers["content-length"]
        self.run = run

    async def __call__(self, scope, receive, send) -> None:
        pump = asyncio.ensure_future(self._pump(send))
        watch = asyncio.ensure_future(_watch(receive))
        try:
            await asyncio.wait({pump, watch}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            try:
                # The pump must be out of the upstream generator before finish() closes it.
                pump.cancel()
                watch.cancel()
                await asyncio.gather(pump, watch, return_exceptions=True)
            finally:
                if not self.run.ended:
                    self.run.state.counters["bedrock.converse.disconnected"] += 1
                await self.run.finish()
        if not pump.cancelled() and pump.exception() is not None:
            raise pump.exception()

    async def _pump(self, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
        frames = self.run.frames()
        try:
            async for chunk in frames:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
        finally:
            await frames.aclose()
        await send({"type": "http.response.body", "body": b"", "more_body": False})


def register_converse_routes(app: FastAPI) -> None:
    app.state.converse_slots = asyncio.Semaphore(app.state.settings.converse_concurrency)
    app.state.converse_active = set()  # runs between begin() and the end of finish()

    async def prepare(request: Request, model_id: str) -> ConverseRun:
        state, settings = app.state, app.state.settings
        raw = await request.body()
        await verify_request(request, raw, settings, "bedrock", state.now())
        kind, target = resolve_model(model_id, settings)
        if kind != "claude":
            raise AwsError("ValidationException", f"Model {model_id} does not support Converse", 400)
        if state.converse_llm is None:
            raise AwsError("UnsupportedOperation", "Converse is not available with this backend", 501)
        if getattr(state.converse_llm, "passthrough", False):
            # As for InvokeModel: the limits must check what Amazon Bedrock will read.
            body = parse_body(raw, strict_keys=True)
            extra = body.get("additionalModelRequestFields")
            if isinstance(extra, dict) and "max_tokens" in extra:
                raise AwsError("ValidationException", "max_tokens belongs in inferenceConfig.maxTokens", 400)
            max_tokens = converse_max_tokens(body)
            check_max_tokens({"max_tokens": max_tokens}, settings)
            if not body.get("guardrailConfig"):
                state.counters["bedrock.converse.forward_no_guardrail"] += 1
            run = ForwardRun(state, model_id, target, max_tokens, raw, request.headers)
            if settings.bedrock_converse_cache and (cached := add_cache_points(body)) is not None:
                try:
                    run.raw = json.dumps(cached, allow_nan=False).encode()
                    state.counters["bedrock.converse.cache_points"] += 1
                except ValueError:
                    pass  # a number too large for a float (1e400): send the original bytes
            return run
        body = parse_body(raw)
        translated = to_messages_request(body)
        check_max_tokens({"max_tokens": converse_max_tokens(body)}, settings)
        payload = build_payload(state, translated)
        if settings.converse_cache:
            payload = add_auto_cache(payload)
        return ConverseRun(state, model_id, target, payload, len(raw))

    def gone() -> AwsError:
        app.state.counters["bedrock.converse.disconnected"] += 1
        return AwsError("ServiceUnavailableException", "The client left", 503)  # nobody reads this

    @app.post("/model/{model_id:path}/converse", include_in_schema=False)
    async def converse(request: Request, model_id: str) -> Response:
        run = await prepare(request, model_id)

        async def work() -> Response:
            await run.begin()
            return await run.invoke()

        try:
            return await _while_connected(request, work())
        except ClientGone:
            raise gone() from None
        finally:
            await run.finish()

    @app.post("/model/{model_id:path}/converse-stream", include_in_schema=False)
    async def converse_stream(request: Request, model_id: str) -> Response:
        run = await prepare(request, model_id)

        async def work() -> Response | None:
            await run.begin()
            return await run.open()

        try:
            refusal = await _while_connected(request, work())
        except ClientGone:
            await run.finish()
            raise gone() from None
        except BaseException:
            await run.finish()
            raise
        if refusal is not None:
            await run.finish()
            return refusal
        return EventStreamResponse(run)
