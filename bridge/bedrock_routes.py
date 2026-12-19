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
from fastapi.responses import JSONResponse, Response

from .auth import verify_request
from .embedding import EmbeddingError
from .errors import AwsError
from .limits import check_max_tokens, estimate_tokens, resolve_model, usage_tokens, utc_day
from .llm.base import ForwardError, LLMError
from .rate import wait_for_turn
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


# Message Batches refuses these (2026-12 docs); max_tokens >= 1 is already enforced.
BATCH_UNSUPPORTED = ("stream", "speed", "fallbacks")


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


class _DuplicateKey(ValueError):
    pass


def _no_duplicate_keys(pairs):
    seen = set()
    for k, _ in pairs:
        if k in seen:
            raise _DuplicateKey(k)
        seen.add(k)
    return dict(pairs)


# Upstream statuses where AWS refused the request before any model work: nothing billed.
FORWARD_RELEASE_STATUSES = frozenset({400, 401, 403, 404, 413, 422, 429})


def _forward_usage(result) -> int | None:
    """Tokens to settle a 2xx forward with: body usage, then Bedrock's token-count headers."""
    try:
        body = json.loads(result.body)
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("usage"), dict):
        try:
            return usage_tokens(body)
        except (TypeError, ValueError):
            pass
    counts = [result.headers.get(f"x-amzn-bedrock-{k}-token-count", "") for k in ("input", "output")]
    if all(c.isdigit() for c in counts):
        return int(counts[0]) + int(counts[1])
    return None


def parse_body(raw: bytes, *, strict_keys: bool = False) -> dict:
    try:
        body = json.loads(
            raw,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_duplicate_keys if strict_keys else None,
        )
    except _DuplicateKey as e:
        # The key is named so a duplicated max_tokens reads as a settings error to CodeKB.
        raise AwsError("ValidationException", f"Request body repeats the key {e.args[0]!r}", 400) from None
    except ValueError:
        raise AwsError("ValidationException", "Request body is not valid JSON", 400) from None
    if not isinstance(body, dict):
        raise AwsError("ValidationException", "Request body must be a JSON object", 400)
    return body


def build_payload(state, body: dict) -> dict:
    """What the Claude API receives: no anthropic_version, no stripped fields, redacted."""
    settings = state.settings
    payload = {k: v for k, v in body.items() if k != "anthropic_version" and k not in settings.strip_fields}
    if settings.redaction:
        payload, counts = redact_messages(payload)
        if counts:
            state.counters["redaction.requests"] += 1
            logger.info("redaction %s", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return payload


def forward_refusal(result, model_id: str, target: str) -> Response:
    """The answer for a forwarded request that Amazon Bedrock did not accept."""
    error_type = result.headers.get("x-amzn-errortype") or (
        "InternalServerException"
        if result.status >= 500
        else "ThrottlingException"
        if result.status == 429
        else "ValidationException"
    )
    if 300 <= result.status < 400:
        # Redirects are not followed (the signature must not travel); report as unavailable.
        logger.warning("forward model=%s target=%s -> redirect %d", model_id, target, result.status)
        raise AwsError("ServiceUnavailableException", "Amazon Bedrock answered with a redirect", 503)
    logger.warning("forward model=%s target=%s -> %s %d", model_id, target, error_type, result.status)
    return Response(
        content=result.body,
        status_code=result.status,
        media_type=result.headers.get("content-type", "application/json"),
        headers={"x-amzn-ErrorType": error_type},
    )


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
        # Forwarded bodies go out as sent, so what the limits check must be what the upstream
        # reads: a key given twice could pass one value here and another there.
        passthrough = kind == "claude" and getattr(state.llm, "passthrough", False)
        body = parse_body(raw, strict_keys=passthrough)
        if kind == "embed":
            return await _embed(state, model_id, body)
        if passthrough:
            return await _forward(state, model_id, target, body, raw, request.headers)
        if getattr(state.llm, "batched", False):
            return await _batch(state, model_id, target, body, len(raw))
        return await _claude(state, model_id, target, body, len(raw))

    async def _batch(state, model_id: str, target: str, body: dict, body_bytes: int) -> JSONResponse:
        """The reservation belongs to the batch item, which settles it whether or not this caller
        is still waiting (plan S3, decision 2). Identical content joins the open item."""
        settings = state.settings
        check_max_tokens(body, settings)
        unsupported = [k for k in BATCH_UNSUPPORTED if k in body]
        if unsupported:
            # Refused here, so one request cannot make the whole batch fail.
            raise AwsError(
                "ValidationException", f"{unsupported[0]} is not supported by the batch backend", 400
            )
        payload = build_payload(state, body)
        backend = state.llm
        response = backend.cached(target, payload)
        if response is None:
            estimate = estimate_tokens(body_bytes, body["max_tokens"])
            ledger = state.ledger

            async def reserve() -> int | None:
                day = utc_day(state.now())
                return await reserve_or_undo(
                    ledger, day, estimate, settings.daily_token_limit, settings.total_token_limit
                )

            async with state.invoke_slots:
                # Checked again: an identical request may have finished while this one queued.
                response = backend.cached(target, payload)
                item = None
                try:
                    if response is None:
                        item, _ = backend.join_or_create(
                            target, payload, body_bytes, reserve, estimate=estimate
                        )
                        response = await asyncio.shield(item.future)
                except LLMError as e:
                    # A refused reservation arrives as rate_limit: 429 ThrottlingException.
                    code, status = LLM_ERRORS[e.kind]
                    state.counters[f"bedrock.invoke.error.{e.kind}"] += 1
                    logger.warning(
                        "invoke model=%s target=%s batch item %s -> %s %d",
                        model_id,
                        target,
                        item.seq if item is not None else "-",
                        code,
                        status,
                    )
                    raise AwsError(code, e.message, status) from None
        state.counters["bedrock.invoke.claude"] += 1
        logger.info(
            "invoke model=%s target=%s bytes=%d tokens=%d -> 200 (batch)",
            model_id,
            target,
            body_bytes,
            usage_tokens(response),
        )
        return JSONResponse(response)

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

    async def _forward(state, model_id: str, target: str, body: dict, raw: bytes, headers) -> Response:
        """bedrock backend: the same four limits, then the raw request re-signed and forwarded."""
        settings = state.settings
        check_max_tokens(body, settings)
        estimate = estimate_tokens(len(raw), body["max_tokens"])
        ledger = state.ledger
        if not headers.get("x-amzn-bedrock-guardrailidentifier"):
            state.counters["bedrock.invoke.forward_no_guardrail"] += 1
        async with state.invoke_slots:
            await wait_for_turn(state)
            day = utc_day(state.now())
            reservation = await reserve_or_undo(
                ledger, day, estimate, settings.daily_token_limit, settings.total_token_limit
            )
            if reservation is None:
                state.counters["bedrock.invoke.budget_refused"] += 1
                logger.warning("invoke model=%s refused: token limit (estimate=%d)", model_id, estimate)
                raise AwsError("ThrottlingException", "Bridge token limit reached", 429)
            done = False  # settled or released
            sent = False
            try:
                sent = True
                result = await state.llm.forward(target, raw, headers)
            except ForwardError as e:
                if not e.sent:
                    await asyncio.to_thread(ledger.release, reservation)
                    done = True
                code, status = LLM_ERRORS[e.kind]
                state.counters[f"bedrock.invoke.forward_error.{e.kind}"] += 1
                logger.warning("forward model=%s target=%s -> %s %d", model_id, target, code, status)
                raise AwsError(code, e.message, status) from None
            else:
                if 200 <= result.status < 300:
                    tokens = _forward_usage(result)
                    if tokens is None:
                        state.counters["bedrock.invoke.forward_no_usage"] += 1
                        logger.warning(
                            "forward model=%s: no token usage in response, reservation kept (estimate=%d)",
                            model_id,
                            estimate,
                        )
                    else:
                        await asyncio.to_thread(ledger.settle, reservation, tokens)
                        done = True
                elif result.status in FORWARD_RELEASE_STATUSES:
                    await asyncio.to_thread(ledger.release, reservation)
                    done = True
            finally:
                if not done and not sent:
                    await asyncio.to_thread(ledger.release, reservation)
                elif not done:
                    logger.warning("forward model=%s reservation kept (estimate=%d)", model_id, estimate)
        if not 200 <= result.status < 300:
            state.counters[f"bedrock.invoke.forward_error.{result.status}"] += 1
            return forward_refusal(result, model_id, target)
        state.counters["bedrock.invoke.forward"] += 1
        logger.info("forward model=%s target=%s bytes=%d -> %d", model_id, target, len(raw), result.status)
        extra = {
            k: v
            for k, v in result.headers.items()
            if k.startswith("x-amzn-bedrock-") and "token-count" not in k
        }
        return Response(
            content=result.body,
            status_code=result.status,
            media_type=result.headers.get("content-type", "application/json"),
            headers=extra,
        )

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
                payload = build_payload(state, body)
                sent = True
                response = await state.llm.invoke(target, payload)
                tokens = usage_tokens(response)
                await asyncio.to_thread(ledger.settle, reservation, tokens)
                settled = True
            except LLMError as e:
                # Refused before any processing, so nothing was billed: give the budget back.
                # rate_limit: user decision 2026-12-18 (pre-pr-review I1, option A).
                # An error after the answer began is different: the input may have been billed.
                if e.kind in ("validation", "auth", "rate_limit") and not e.started:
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
