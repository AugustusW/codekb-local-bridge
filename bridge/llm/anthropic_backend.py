"""Anthropic Messages API backend.

Always streams and collects the final message: CodeKB sends max_tokens=128000 on every
request (including its startup probe), and the SDK refuses such a request without
streaming (S0, A11). SDK retries are off: CodeKB retries, and two retry layers would
multiply attempts (spec NFR).
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import anthropic

from ..errors import ConfigError
from .base import LLMError


def _read_key(path: str) -> str:
    try:
        key = Path(path).read_text().strip()
    except OSError as e:
        raise ConfigError(f"Cannot read BRIDGE_ANTHROPIC_KEY_FILE ({path}): {e.strerror}") from None
    if not key:
        raise ConfigError(f"BRIDGE_ANTHROPIC_KEY_FILE ({path}) is empty")
    return key


def map_sdk_error(e: Exception) -> LLMError:
    # Order matters: APITimeoutError subclasses APIConnectionError, Overloaded and
    # ServiceUnavailable subclass InternalServerError.
    if isinstance(e, anthropic.APITimeoutError):
        return LLMError("timeout", "Request to the model timed out")
    if isinstance(e, anthropic.APIConnectionError):
        return LLMError("server", "Could not reach the model API")
    if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return LLMError("auth", "The model API rejected the bridge's credentials")
    if isinstance(e, anthropic.RateLimitError):
        return LLMError("rate_limit", "Model API rate limit reached")
    if isinstance(e, (anthropic.OverloadedError, anthropic.ServiceUnavailableError)):
        return LLMError("overloaded", "Model API is overloaded")
    if isinstance(e, anthropic.APIStatusError):
        if e.status_code == 529:
            return LLMError("overloaded", "Model API is overloaded")
        if e.status_code in (400, 404, 413, 422):
            # Keep the upstream text: CodeKB decides "settings error" from words like
            # max_tokens / thinking / output_config / effort in it.
            return LLMError("validation", _upstream_message(e))
        return LLMError("server", f"Model API error (HTTP {e.status_code})")
    return LLMError("server", type(e).__name__)


# An error event inside a stream arrives as an APIStatusError with HTTP status 200; what went
# wrong is only in its body.
STREAM_ERROR_KINDS = {
    "overloaded_error": "overloaded",
    "rate_limit_error": "rate_limit",
    "invalid_request_error": "validation",
    "authentication_error": "auth",
    "permission_error": "auth",
    "timeout_error": "timeout",
}


def map_stream_error(e: Exception) -> LLMError:
    if not isinstance(e, anthropic.APIStatusError) or e.status_code >= 400:
        return map_sdk_error(e)
    error = e.body.get("error") if isinstance(e.body, dict) else None
    kind = STREAM_ERROR_KINDS.get(error.get("type") if isinstance(error, dict) else None, "server")
    if kind == "validation":
        return LLMError(kind, _upstream_message(e))
    return LLMError(kind, f"The model API ended the stream with an error ({kind})")


def _upstream_message(e: "anthropic.APIStatusError") -> str:
    body = e.body
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
    return str(e.message)


# The only request fields passed as arguments of the SDK's calls; the rest goes into the body as it
# is. Some arguments are not body fields (extra_body, timeout, workspace_id, ...), and new SDK
# versions add more: a caller's field of that name could replace max_tokens or set a header.
SDK_FIELDS = ("messages", "max_tokens")


class AnthropicBackend:
    name = "anthropic"

    def __init__(self, key_file: str, max_concurrency: int, client: "anthropic.AsyncAnthropic | None" = None):
        self.key_file = key_file
        self._client = client
        self._semaphore = asyncio.Semaphore(max_concurrency)

    @property
    def client(self) -> "anthropic.AsyncAnthropic":
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(api_key=_read_key(self.key_file), max_retries=0)
        return self._client

    async def check(self) -> None:
        _read_key(self.key_file)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()

    @staticmethod
    def _kwargs(model: str, body: dict) -> dict:
        known = {k: body[k] for k in SDK_FIELDS if k in body}
        extra = {k: v for k, v in body.items() if k not in (*SDK_FIELDS, "model", "stream")}
        return {**known, "model": model, "extra_body": extra}

    async def open_stream(self, model: str, body: dict) -> AsyncIterator[dict]:
        """The raw stream events as dicts. The caller limits concurrency and must aclose() this
        generator, which closes the upstream connection."""
        kwargs = self._kwargs(model, body)
        try:
            stream = await self.client.messages.create(**kwargs, stream=True)
            async with stream:
                async for event in stream:
                    # No warnings: for a type the SDK does not know they would quote the content.
                    yield event.model_dump(mode="json", warnings=False)
        except anthropic.APIError as e:
            raise map_stream_error(e) from None

    async def invoke(self, model: str, body: dict) -> dict:
        kwargs = self._kwargs(model, body)
        started = False
        async with self._semaphore:
            try:
                async with self.client.messages.stream(**kwargs) as stream:
                    async for event in stream:
                        started = started or event.type == "message_start"
                    message = await stream.get_final_message()
            except anthropic.APIError as e:
                error = map_stream_error(e)
                raise LLMError(error.kind, error.message, started=started) from None
        if message.stop_reason is None:
            raise LLMError("server", "The model API ended the answer early")
        return message.model_dump(mode="json", warnings=False)
