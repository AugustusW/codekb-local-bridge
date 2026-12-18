"""Anthropic Messages API backend.

Always streams and collects the final message: CodeKB sends max_tokens=128000 on every
request (including its startup probe), and the SDK refuses such a request without
streaming (S0, A11). SDK retries are off: CodeKB retries, and two retry layers would
multiply attempts (spec NFR).
"""

import asyncio
import inspect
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


def _upstream_message(e: "anthropic.APIStatusError") -> str:
    body = e.body
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
    return str(e.message)


class AnthropicBackend:
    name = "anthropic"

    def __init__(self, key_file: str, max_concurrency: int, client: "anthropic.AsyncAnthropic | None" = None):
        self.key_file = key_file
        self._client = client
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._stream_params: set[str] | None = None

    @property
    def client(self) -> "anthropic.AsyncAnthropic":
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(api_key=_read_key(self.key_file), max_retries=0)
        return self._client

    async def check(self) -> None:
        _read_key(self.key_file)

    def _split(self, body: dict) -> tuple[dict, dict]:
        if self._stream_params is None:
            self._stream_params = set(inspect.signature(self.client.messages.stream).parameters)
        known = {k: v for k, v in body.items() if k in self._stream_params}
        extra = {k: v for k, v in body.items() if k not in self._stream_params}
        return known, extra

    async def invoke(self, model: str, body: dict) -> dict:
        known, extra = self._split({k: v for k, v in body.items() if k != "model"})
        kwargs = {**known, "model": model}
        if extra:
            kwargs["extra_body"] = extra
        async with self._semaphore:
            try:
                async with self.client.messages.stream(**kwargs) as stream:
                    message = await stream.get_final_message()
            except anthropic.APIError as e:
                raise map_sdk_error(e) from None
        return message.model_dump(mode="json")
