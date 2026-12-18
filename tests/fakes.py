"""Test doubles that behave like the real collaborators where it matters."""

from bridge.embedding import EmbeddingError
from bridge.llm.base import LLMError


class FakeLLM:
    """Records every call; answers like the Anthropic Messages API, or raises a set LLMError."""

    name = "fake"

    def __init__(self, text="summary text", usage=(100, 20), error: LLMError | None = None, response=None):
        self.calls: list[tuple[str, dict]] = []
        self.text, self.usage, self.error, self.response = text, usage, error, response

    async def invoke(self, model: str, body: dict) -> dict:
        self.calls.append((model, body))
        if self.error:
            raise self.error
        if self.response is not None:
            return self.response
        return {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": self.text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": self.usage[0], "output_tokens": self.usage[1]},
        }

    async def check(self) -> None:
        return None


class FakeEmbedder:
    """Deterministic vectors of the configured dimension; can be told to fail."""

    def __init__(self, dimension: int, error: EmbeddingError | None = None):
        self.dimension, self.error = dimension, error
        self.calls: list[str] = []
        self.last_backend = "primary"

    async def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        if self.error:
            raise self.error
        v = [0.0] * self.dimension
        v[hash(text) % self.dimension] = 1.0
        return v

    async def check(self) -> dict:
        return {
            "primary": {"ok": True, "dimension": self.dimension, "digest": None, "error": None},
            "fallback": None,
        }
