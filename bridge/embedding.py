"""Ollama embedding client (`POST /api/embed`).

`truncate: false` makes Ollama refuse an over-long input instead of silently embedding
only its beginning; the refusal surfaces as `EmbeddingError("too_long")`.
"""

import math

import httpx

TOO_LONG_MARKER = "input length exceeds the context length"

# The fallback is the last resort, so it gets a generous but finite timeout (httpx's default
# is 5 s, and None would wait forever on a hung host).
FALLBACK_TIMEOUT = 120.0


def _finite(v: int | float) -> bool:
    try:
        return math.isfinite(v)
    except OverflowError:  # an integer literal too large for a float
        return False


class EmbeddingError(Exception):
    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind  # "too_long" | "dimension" | "unavailable"
        self.detail = detail


class Embedder:
    def __init__(
        self,
        primary_url: str,
        fallback_url: str | None,
        model: str,
        dimension: int,
        primary_timeout: float,
        client: httpx.AsyncClient,
    ):
        self.primary_url = primary_url.rstrip("/")
        self.fallback_url = fallback_url.rstrip("/") if fallback_url else None
        self.model = model
        self.dimension = dimension
        self.primary_timeout = primary_timeout
        self.client = client
        self.last_backend = "primary"

    async def _raw_embed(self, url: str, text: str, timeout: float | None) -> list[float]:
        try:
            r = await self.client.post(
                f"{url}/api/embed",
                json={"model": self.model, "input": text, "truncate": False},
                timeout=timeout,
            )
        except httpx.HTTPError as e:
            raise EmbeddingError("unavailable", f"{type(e).__name__}: {e}") from None
        if r.status_code != 200:
            try:
                body = r.json()
            except ValueError:
                body = None
            # A proxy in front of Ollama may answer with any JSON (a list, a string).
            message = str(body.get("error", "")) if isinstance(body, dict) else r.text[:200]
            if r.status_code == 400 and TOO_LONG_MARKER in message:
                raise EmbeddingError("too_long", message)
            raise EmbeddingError("unavailable", f"HTTP {r.status_code}: {message}")
        try:
            vector = r.json()["embeddings"][0]
        except (ValueError, KeyError, IndexError, TypeError):
            raise EmbeddingError("unavailable", "response has no embeddings[0]") from None
        if (
            not isinstance(vector, list)
            or not vector
            or not all(isinstance(v, int | float) and not isinstance(v, bool) and _finite(v) for v in vector)
        ):
            raise EmbeddingError("unavailable", "embedding is empty, not numeric or not finite")
        return [float(v) for v in vector]

    def _check_dimension(self, vector: list[float]) -> list[float]:
        if len(vector) != self.dimension:
            raise EmbeddingError("dimension", f"got {len(vector)} dimensions, expected {self.dimension}")
        return vector

    async def embed(self, text: str) -> list[float]:
        """Primary first; on an unavailable primary (connect error, timeout, 5xx, bad body) the
        fallback. Not on too_long (the input is the problem, any host refuses it) nor on a
        dimension mismatch (a misconfigured primary must be loud, not silently bypassed)."""
        try:
            vector = self._check_dimension(
                await self._raw_embed(self.primary_url, text, self.primary_timeout)
            )
            self.last_backend = "primary"
            return vector
        except EmbeddingError as e:
            if e.kind != "unavailable" or self.fallback_url is None:
                raise
            primary_error = e
        try:
            vector = self._check_dimension(await self._raw_embed(self.fallback_url, text, FALLBACK_TIMEOUT))
        except EmbeddingError as e:
            if e.kind == "unavailable":
                raise EmbeddingError(
                    "unavailable", f"primary: {primary_error.detail}; fallback: {e.detail}"
                ) from None
            raise
        self.last_backend = "fallback"
        return vector

    async def _digest(self, url: str) -> str | None:
        try:
            r = await self.client.get(f"{url}/api/tags", timeout=self.primary_timeout)
            if r.status_code != 200:
                return None
            for m in r.json().get("models", []):
                names = {m.get("name"), m.get("model")}
                if self.model in names or f"{self.model}:latest" in names:
                    return m.get("digest")
        except (httpx.HTTPError, ValueError, AttributeError):
            return None
        return None

    async def _check_one(self, url: str) -> dict:
        result = {"ok": False, "dimension": None, "digest": None, "error": None}
        try:
            vector = await self._raw_embed(url, "ping", self.primary_timeout)
            result["dimension"] = len(vector)
            self._check_dimension(vector)
            result["ok"] = True
        except EmbeddingError as e:
            result["error"] = str(e)
        result["digest"] = await self._digest(url)
        return result

    async def check(self) -> dict:
        return {
            "primary": await self._check_one(self.primary_url),
            "fallback": await self._check_one(self.fallback_url) if self.fallback_url else None,
        }
