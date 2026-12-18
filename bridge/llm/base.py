from typing import Protocol

LLM_ERROR_KINDS = ("validation", "auth", "rate_limit", "overloaded", "timeout", "server")


class LLMError(Exception):
    def __init__(self, kind: str, message: str):
        if kind not in LLM_ERROR_KINDS:
            raise ValueError(f"unknown LLMError kind: {kind}")
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


class LLMBackend(Protocol):
    name: str

    async def invoke(self, model: str, body: dict) -> dict:
        """`body` has no anthropic_version; returns an Anthropic Messages response as a dict."""

    async def check(self) -> None:
        """Credentials present and non-empty; sends no request."""
