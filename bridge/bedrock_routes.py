"""bedrock-runtime InvokeModel: Claude models to the configured backend, the embedding
model ID to the local embedder.

Order of checks: signature, model allowlist, max_tokens, token budget, then redaction and
the backend call. A request refused at any step never reaches the backend.
Logs carry IDs, sizes, statuses and counts only, never prompt text or credentials.
"""

import asyncio
import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .auth import verify_request
from .embedding import EmbeddingError
from .errors import AwsError
from .limits import check_max_tokens, estimate_tokens, resolve_model, utc_day
from .llm.base import LLMError
from .redaction import redact_messages

logger = logging.getLogger("bridge.invoke")

LLM_ERRORS = {
    "validation": ("ValidationException", 400),
    "auth": ("AccessDeniedException", 403),
    "rate_limit": ("ThrottlingException", 429),
    "overloaded": ("ServiceUnavailableException", 503),
    "server": ("ServiceUnavailableException", 503),
    "timeout": ("ModelTimeoutException", 408),
}


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def _parse(raw: bytes) -> dict:
    try:
        body = json.loads(raw, parse_constant=_reject_constant)
    except ValueError:
        raise AwsError("ValidationException", "Request body is not valid JSON", 400) from None
    if not isinstance(body, dict):
        raise AwsError("ValidationException", "Request body must be a JSON object", 400)
    return body


def _usage_tokens(response: dict) -> int:
    usage = response.get("usage") or {}
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return sum(int(usage.get(k) or 0) for k in keys)


async def reserve_or_undo(ledger, day: str, tokens: int, daily_limit: int, total_limit: int) -> int | None:
    """ledger.reserve in a worker thread. If the caller is cancelled (client disconnect) while
    the thread is still writing, the row is released once the write lands; otherwise it would
    stay reserved with no one left to settle or release it."""
    task = asyncio.ensure_future(asyncio.to_thread(ledger.reserve, day, tokens, daily_limit, total_limit))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:

        def undo(t: asyncio.Future) -> None:
            if not t.cancelled() and t.exception() is None and t.result() is not None:
                ledger.release(t.result())

        task.add_done_callback(undo)
        raise


def register_bedrock_routes(app: FastAPI) -> None:
    app.state.invoke_slots = asyncio.Semaphore(app.state.settings.max_concurrency)

    @app.post("/model/{model_id:path}/invoke", include_in_schema=False)
    async def invoke(request: Request, model_id: str) -> JSONResponse:
        state = app.state
        settings = state.settings
        raw = await request.body()
        await verify_request(request, raw, settings, "bedrock", state.now())
        kind, target = resolve_model(model_id, settings)
        body = _parse(raw)
        if kind == "embed":
            return await _embed(state, model_id, body)
        return await _claude(state, model_id, target, body, len(raw))

    async def _embed(state, model_id: str, body: dict) -> JSONResponse:
        text = body.get("inputText")
        if not isinstance(text, str) or not text:
            raise AwsError("ValidationException", "inputText must be a non-empty string", 400)
        dims = body.get("dimensions")
        if dims is not None and dims != state.settings.embed_dimension:
            raise AwsError(
                "ValidationException",
                f"dimensions {dims} is not supported; the bridge embeds at {state.settings.embed_dimension}",
                400,
            )
        try:
            vector = await state.embedder.embed(text)
        except EmbeddingError as e:
            logger.warning("embed model=%s chars=%d -> %s", model_id, len(text), e.kind)
            if e.kind == "unavailable":
                raise AwsError("ServiceUnavailableException", "Embedding service unavailable", 503) from None
            if e.kind == "dimension":  # the model answered with another size: a setup fault
                raise AwsError(
                    "ServiceUnavailableException", "Embedding model returned an unexpected size", 503
                ) from None
            raise AwsError("ValidationException", f"Embedding rejected: {e.detail}", 400) from None
        state.counters[f"bedrock.invoke.embed.{state.embedder.last_backend}"] += 1
        logger.info(
            "embed model=%s chars=%d backend=%s -> 200", model_id, len(text), state.embedder.last_backend
        )
        return JSONResponse({"embedding": vector, "inputTextTokenCount": 0})

    async def _claude(state, model_id: str, target: str, body: dict, body_bytes: int) -> JSONResponse:
        settings = state.settings
        check_max_tokens(body, settings)
        estimate = estimate_tokens(body_bytes, body["max_tokens"])
        ledger = state.ledger
        # Reserve only once a model slot is free: queued requests hold no budget, and a
        # request cancelled while queued never reserved any (pre-pr-review M3).
        async with state.invoke_slots:
            day = utc_day(state.now())  # after the queue wait, so a long wait cannot cross midnight
            reservation = await reserve_or_undo(
                ledger, day, estimate, settings.daily_token_limit, settings.total_token_limit
            )
            if reservation is None:
                state.counters["bedrock.invoke.budget_refused"] += 1
                logger.warning("invoke model=%s refused: token limit (estimate=%d)", model_id, estimate)
                raise AwsError("ThrottlingException", "Bridge token limit reached", 429)

            settled = False
            sent = False
            try:
                payload = {
                    k: v
                    for k, v in body.items()
                    if k != "anthropic_version" and k not in settings.strip_fields
                }
                if settings.redaction:
                    payload, counts = redact_messages(payload)
                    if counts:
                        state.counters["redaction.requests"] += 1
                        logger.info("redaction %s", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
                sent = True
                response = await state.llm.invoke(target, payload)
                tokens = _usage_tokens(response)
                await asyncio.to_thread(ledger.settle, reservation, tokens)
                settled = True
            except LLMError as e:
                # Refused before any processing, so nothing was billed: give the budget back.
                # rate_limit: user decision 2026-12-18 (pre-pr-review I1, option A).
                if e.kind in ("validation", "auth", "rate_limit"):
                    await asyncio.to_thread(ledger.release, reservation)
                    settled = True
                code, status = LLM_ERRORS[e.kind]
                state.counters[f"bedrock.invoke.error.{e.kind}"] += 1
                logger.warning("invoke model=%s target=%s -> %s %d", model_id, target, code, status)
                raise AwsError(code, e.message, status) from None
            finally:
                if not settled and not sent:
                    # Failed before the request was handed to the model backend.
                    await asyncio.to_thread(ledger.release, reservation)
                elif not settled:
                    # Timeout, upstream 5xx, cancellation after sending: the upstream may have
                    # billed, so keep the reservation.
                    logger.warning("invoke model=%s reservation kept (estimate=%d)", model_id, estimate)
        state.counters["bedrock.invoke.claude"] += 1
        logger.info(
            "invoke model=%s target=%s bytes=%d tokens=%d -> 200", model_id, target, body_bytes, tokens
        )
        return JSONResponse(response)
