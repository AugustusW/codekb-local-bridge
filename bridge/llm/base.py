from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

LLM_ERROR_KINDS = ("validation", "auth", "rate_limit", "overloaded", "timeout", "server")


class LLMError(Exception):
    """`started`: the answer had begun, so the input was processed and may have been billed."""

    def __init__(self, kind: str, message: str, *, started: bool = False):
        if kind not in LLM_ERROR_KINDS:
            raise ValueError(f"unknown LLMError kind: {kind}")
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message
        self.started = started


class LLMBackend(Protocol):
    name: str

    async def invoke(self, model: str, body: dict) -> dict:
        """`body` has no anthropic_version; returns an Anthropic Messages response as a dict."""

    async def check(self) -> None:
        """Credentials present and non-empty; sends no request."""


@dataclass(frozen=True)
class ForwardResult:
    """An upstream answer passed back unchanged: status, a few headers, body bytes."""

    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ForwardStream:
    """A streamed 2xx answer. The caller must await aclose()."""

    status: int
    chunks: AsyncIterator[bytes]
    aclose: Callable[[], Awaitable[None]]


class ForwardError(Exception):
    """The forward failed without an HTTP answer. `sent` says whether the request may have
    reached the upstream (and so may have been billed)."""

    def __init__(self, kind: str, message: str, *, sent: bool):
        if kind not in LLM_ERROR_KINDS:
            raise ValueError(f"unknown ForwardError kind: {kind}")
        super().__init__(f"{kind}: {message}")
        self.kind, self.message, self.sent = kind, message, sent


class PassthroughBackend(Protocol):
    """A backend that forwards the raw request (bedrock). Selected by `passthrough = True`."""

    name: str
    passthrough: bool

    async def forward(
        self, model_id: str, raw: bytes, headers: Mapping[str, str], operation: str = "invoke"
    ) -> ForwardResult: ...

    async def open_forward(
        self, model_id: str, raw: bytes, headers: Mapping[str, str], operation: str
    ) -> ForwardResult | ForwardStream: ...

    async def check(self) -> None: ...
