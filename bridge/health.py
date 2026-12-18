"""Startup checks, /healthz and /_bridge/stats."""

import asyncio
import datetime
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .auth import verify_request
from .errors import ConfigError
from .limits import utc_day

logger = logging.getLogger("bridge.health")


def check_embedding_report(report: dict, model: str) -> None:
    """Decide on Embedder.check() output: refuse anything that would mix vector spaces."""
    primary, fallback = report["primary"], report.get("fallback")
    if not primary["ok"]:
        raise ConfigError(f"embedding primary endpoint not usable: {primary['error']}")
    if fallback is None:
        return
    if not fallback["ok"]:
        raise ConfigError(f"embedding fallback endpoint not usable: {fallback['error']}")
    if primary["dimension"] != fallback["dimension"]:
        raise ConfigError(
            f"embedding fallback returns {fallback['dimension']} dimensions, primary {primary['dimension']}"
        )
    if primary["digest"] and fallback["digest"]:
        if primary["digest"] != fallback["digest"]:
            raise ConfigError(f"embedding fallback serves a different build of {model}")
    else:
        logger.warning(
            "embedding model digest unavailable on one endpoint; cannot confirm both serve the same build"
        )


async def startup_checks(settings, store, ledger, embedder, llm) -> None:
    async def step(name: str, coro_or_fn):
        try:
            result = coro_or_fn()
            if asyncio.iscoroutine(result):
                result = await result
            return result
        except ConfigError as e:
            raise ConfigError(f"startup check failed at {name}: {e}") from None
        except Exception as e:  # noqa: BLE001 - name the step, keep details out of logs
            raise ConfigError(f"startup check failed at {name}: {type(e).__name__}: {e}") from None

    await step("usage ledger", ledger.open)
    await step("vector database", store.open)
    report = await step("embedding", embedder.check)
    await step("embedding", lambda: check_embedding_report(report, settings.embed_model))
    await step("model backend credentials", llm.check)
    if settings.llm_backend == "bedrock":
        logger.warning(
            "bedrock backend sends request bodies unchanged: bridge redaction and BRIDGE_STRIP_FIELDS "
            "do not apply; enable CodeKB's Bedrock guardrail"
        )
    if settings.llm_backend == "batch":
        logger.warning(
            "batch backend: answers take minutes to hours. In codekb.env set "
            "CODEKB_BEDROCK_READ_TIMEOUT=86400 and CODEKB_LLM_STARTUP_CHECK=false, and keep "
            "CODEKB_SUMMARIZATION_CONCURRENCY at or below BRIDGE_MAX_CONCURRENCY (%d)",
            settings.max_concurrency,
        )
    logger.info("startup checks passed (llm backend: %s)", settings.llm_backend)


def register_health_routes(app: FastAPI) -> None:
    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        state = app.state
        result = {}
        result["database"] = "ok" if state.store is not None and await state.store.ping() else "error"
        try:
            await asyncio.to_thread(state.ledger.grand_total)
            result["usage_ledger"] = "ok"
        except Exception:  # noqa: BLE001
            result["usage_ledger"] = "error"
        report = await state.embedder.check() if state.embedder is not None else None
        if report is None:
            result["embed_primary"] = "error"
            result["embed_fallback"] = "unset"
        else:
            result["embed_primary"] = "ok" if report["primary"]["ok"] else "error"
            fb = report.get("fallback")
            result["embed_fallback"] = "unset" if fb is None else ("ok" if fb["ok"] else "error")
        result["llm_backend"] = state.settings.llm_backend
        healthy = all(v in ("ok", "unset") for k, v in result.items() if k != "llm_backend")
        return JSONResponse(result, status_code=200 if healthy else 503)

    @app.get("/_bridge/stats", include_in_schema=False)
    async def stats(request: Request) -> JSONResponse:
        state = app.state
        await verify_request(request, await request.body(), state.settings, "bedrock", state.now())
        day = utc_day(state.now())
        ledger = state.ledger
        return JSONResponse(
            {
                "counters": dict(state.counters),
                "unknown_ops": list(state.unknown_ops),
                "usage": {
                    "day": day,
                    "day_total": await asyncio.to_thread(ledger.day_total, day),
                    "grand_total": await asyncio.to_thread(ledger.grand_total),
                    "reserved": await asyncio.to_thread(ledger.reserved_total),
                },
                **({"batch_inflight": state.llm.inflight()} if getattr(state.llm, "batched", False) else {}),
                "vector_rows": await state.store.count() if state.store is not None else 0,
                "started_at": state.started_at,
            }
        )


def now_iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.UTC).isoformat().replace("+00:00", "Z")
