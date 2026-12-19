"""FastAPI application: AWS-compatible routes, error shape, and traffic counters."""

import asyncio
import collections
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .bedrock_routes import register_bedrock_routes
from .body_limit import BodyLimit
from .config import Settings
from .converse_routes import register_converse_routes, wait_for_runs
from .errors import AwsError, aws_error_response
from .health import now_iso, register_health_routes, startup_checks
from .kms_routes import register_kms_routes
from .limits import renamed_models
from .rate import RequestRate
from .vectors.routes import register_vector_routes

logger = logging.getLogger("bridge")

ALL_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]


def create_app(
    settings: Settings,
    *,
    store=None,
    ledger=None,
    embedder=None,
    llm=None,
    converse_llm=None,
    now: Callable[[], float] = time.time,
    run_startup_checks: bool = False,
    http_clients: tuple = (),
) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        # The connection pool is bound to the event loop that opens it, so it opens here.
        if run_startup_checks:
            await startup_checks(settings, store, ledger, embedder, llm)
        else:
            if store is not None:
                await store.open()
            if ledger is not None:
                ledger.open()
        try:
            yield
        finally:
            await wait_for_runs(app.state, timeout=5)
            # Before the ledger closes: shutdown releases unsent items.
            for backend in (llm, converse_llm if converse_llm is not llm else None):
                if hasattr(backend, "aclose"):
                    await backend.aclose()
            for c in http_clients:
                await c.aclose()
            if store is not None:
                await store.close()
            if ledger is not None:
                ledger.close()

    app = FastAPI(
        title="codekb-local-bridge", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.settings = settings
    for asked, used in renamed_models(settings.model_map):
        logger.warning(
            "BRIDGE_MODEL_MAP answers %s with %s: CodeKB shows and records the first name", asked, used
        )
    app.state.store = store
    app.state.ledger = ledger
    app.state.embedder = embedder
    app.state.llm = llm
    app.state.converse_llm = converse_llm
    app.state.now = now
    app.state.counters = collections.Counter()
    per_minute = settings.bedrock_requests_per_minute
    app.state.request_rate = RequestRate(per_minute) if per_minute else None
    app.add_middleware(BodyLimit, counters=app.state.counters)
    if getattr(llm, "batched", False):
        # Batch items finish after their callers may have gone: the backend settles them.
        llm.counters = app.state.counters
        if ledger is not None:

            async def settle(reservation: int, tokens: int | None) -> None:
                await asyncio.to_thread(ledger.settle, reservation, tokens)

            async def release(reservation: int, _tokens: int | None) -> None:
                await asyncio.to_thread(ledger.release, reservation)

            llm.attach_ledger(settle, release)
    # Bounded: the catch-all is reachable without a signature (the counter keeps the full count).
    app.state.unknown_ops = deque(maxlen=100)
    app.state.started_at = now_iso(now())

    @app.exception_handler(AwsError)
    async def _aws_error(request: Request, exc: AwsError) -> JSONResponse:
        return aws_error_response(exc.code, exc.message, exc.status)

    @app.exception_handler(Exception)
    async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
        # Keep the AWS error shape so boto3 reports a proper code; log type only, not content.
        logger.error("internal error on %s %s: %s", request.method, request.url.path, type(exc).__name__)
        return aws_error_response("InternalServerException", "Internal error in the bridge", 500)

    # Routes for real operations are registered here, before the catch-all.
    register_health_routes(app)
    register_bedrock_routes(app)
    register_converse_routes(app)
    register_vector_routes(app)
    register_kms_routes(app, _unknown_operation)
    _register_catch_all(app)
    return app


def _unknown_operation(request: Request) -> JSONResponse:
    op = f"{request.method} {request.url.path}"
    state = request.app.state
    state.counters["unknown"] += 1
    state.unknown_ops.append(op)
    logger.warning("unsupported operation: %s", op)
    return aws_error_response("UnsupportedOperation", f"Operation not supported by the bridge: {op}", 501)


def _register_catch_all(app: FastAPI) -> None:
    @app.api_route("/{rest:path}", methods=ALL_METHODS, include_in_schema=False)
    async def _unknown(request: Request, rest: str) -> JSONResponse:
        return _unknown_operation(request)


def app_from_env() -> FastAPI:
    """uvicorn factory: `uvicorn --factory bridge.app:app_from_env`."""
    import httpx

    from .config import load_settings
    from .embedding import Embedder
    from .llm.anthropic_backend import AnthropicBackend
    from .usage import UsageLedger
    from .vectors.store import VectorStore

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO (every health check pings Ollama); keep it to warnings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    embed_client = httpx.AsyncClient()
    clients = [embed_client]
    if settings.llm_backend == "bedrock":
        from .llm.bedrock_backend import BedrockBackend, make_client

        bedrock_client = make_client(settings.bedrock_read_timeout)
        clients.append(bedrock_client)
        llm = BedrockBackend(
            region=settings.bedrock_region,
            endpoint_url=settings.bedrock_endpoint_url,
            client=bedrock_client,
            access_key_id=settings.bedrock_access_key_id,
            secret_access_key=settings.bedrock_secret_access_key,
            session_token=settings.bedrock_session_token,
            bearer_token=settings.bedrock_bearer_token,
        )
    elif settings.llm_backend == "batch":
        from .llm.batch_backend import BatchBackend

        llm = BatchBackend(
            settings.anthropic_key_file,
            window=settings.batch_window_seconds,
            max_wait=settings.batch_max_wait_seconds,
            poll=settings.batch_poll_seconds,
            max_requests=settings.batch_max_requests,
            result_ttl=settings.batch_result_ttl_seconds,
            delete_after_read=settings.batch_delete_after_read,
        )
    else:
        llm = AnthropicBackend(settings.anthropic_key_file, settings.max_concurrency)
    # Chat and overviews always use the synchronous API, also when analyses go out in batches,
    # and have their own concurrency limit: a batch can hold every analysis slot for hours.
    converse_llm = llm
    if settings.llm_backend != "bedrock":
        converse_llm = AnthropicBackend(settings.anthropic_key_file, settings.converse_concurrency)
    return create_app(
        settings,
        store=VectorStore(settings.database_url, settings.embed_dimension, settings.embed_model),
        ledger=UsageLedger(settings.usage_db_path),
        embedder=Embedder(
            settings.embed_primary_url,
            settings.embed_fallback_url,
            settings.embed_model,
            settings.embed_dimension,
            settings.embed_primary_timeout,
            embed_client,
        ),
        llm=llm,
        converse_llm=converse_llm,
        run_startup_checks=True,
        http_clients=tuple(clients),
    )
