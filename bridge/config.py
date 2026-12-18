"""Settings, read only from environment variables and key files. Validated at startup."""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

from .errors import ConfigError

IMPLEMENTED_BACKENDS = ("anthropic",)
KNOWN_BACKENDS = ("anthropic", "batch", "bedrock")


@dataclass(frozen=True)
class Settings:
    access_key_id: str
    secret_access_key: str
    allowed_hosts: tuple[str, ...]
    database_url: str
    usage_db_path: str
    vector_bucket: str
    vector_index: str
    embed_dimension: int
    embed_model: str
    embed_primary_url: str
    embed_fallback_url: str | None
    embed_primary_timeout: float
    embed_model_ids: tuple[str, ...]
    llm_backend: str
    model_map: dict[str, str]
    strip_fields: tuple[str, ...]
    anthropic_key_file: str
    max_tokens_cap: int
    daily_token_limit: int
    total_token_limit: int
    max_concurrency: int
    redaction: bool


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required")
    return value


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value <= 0:
        raise ConfigError(f"{name} must be > 0, got {value}")
    return value


def _list(env: Mapping[str, str], name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = env.get(name, "")
    if not raw.strip():
        return default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _read_secret_file(env: Mapping[str, str], name: str) -> str:
    path = os.path.expanduser(_required(env, name))
    try:
        with open(path, encoding="utf-8") as f:
            value = f.read().strip()
    except OSError as e:
        raise ConfigError(f"{name}: cannot read {path} ({e.strerror})") from None
    if not value:
        raise ConfigError(f"{name}: {path} is empty")
    return value


def _model_map(env: Mapping[str, str]) -> dict[str, str]:
    raw = _required(env, "BRIDGE_MODEL_MAP")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise ConfigError("BRIDGE_MODEL_MAP must be a JSON object of {modelId: backend model}") from None
    if (
        not isinstance(value, dict)
        or not value
        or not all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in value.items())
    ):
        raise ConfigError("BRIDGE_MODEL_MAP must be a non-empty JSON object of strings")
    return value


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    if "ANTHROPIC_API_KEY" in env:
        # Keeps the key out of `docker inspect` and process listings; it must come from a file.
        raise ConfigError(
            "ANTHROPIC_API_KEY must not be set for the bridge; put the key in a file and point "
            "BRIDGE_ANTHROPIC_KEY_FILE at it"
        )
    backend = env.get("BRIDGE_LLM_BACKEND", "").strip() or "anthropic"
    if backend not in KNOWN_BACKENDS:
        raise ConfigError(f"BRIDGE_LLM_BACKEND must be one of {', '.join(KNOWN_BACKENDS)}, got {backend!r}")
    if backend not in IMPLEMENTED_BACKENDS:
        raise ConfigError(f"BRIDGE_LLM_BACKEND={backend} is not implemented in this release")

    return Settings(
        access_key_id=_required(env, "BRIDGE_ACCESS_KEY_ID"),
        secret_access_key=_read_secret_file(env, "BRIDGE_SECRET_ACCESS_KEY_FILE"),
        allowed_hosts=_list(env, "BRIDGE_ALLOWED_HOSTS") or (_required(env, "BRIDGE_ALLOWED_HOSTS"),),
        database_url=_required(env, "BRIDGE_DATABASE_URL"),
        usage_db_path=env.get("BRIDGE_USAGE_DB", "").strip() or "/state/usage.sqlite3",
        vector_bucket=_required(env, "BRIDGE_VECTOR_BUCKET"),
        vector_index=_required(env, "BRIDGE_VECTOR_INDEX"),
        embed_dimension=_int(env, "BRIDGE_EMBED_DIMENSION", 1024, minimum=1),
        embed_model=env.get("BRIDGE_EMBED_MODEL", "").strip() or "bge-m3",
        embed_primary_url=_required(env, "BRIDGE_EMBED_PRIMARY_URL").rstrip("/"),
        embed_fallback_url=(env.get("BRIDGE_EMBED_FALLBACK_URL", "").strip().rstrip("/") or None),
        embed_primary_timeout=_float(env, "BRIDGE_EMBED_PRIMARY_TIMEOUT", 15.0),
        embed_model_ids=_list(env, "BRIDGE_EMBED_MODEL_IDS", ("amazon.titan-embed-text-v2:0",)),
        llm_backend=backend,
        model_map=_model_map(env),
        strip_fields=_list(env, "BRIDGE_STRIP_FIELDS"),
        anthropic_key_file=_required(env, "BRIDGE_ANTHROPIC_KEY_FILE"),
        max_tokens_cap=_int(env, "BRIDGE_MAX_TOKENS_CAP", 128000, minimum=1),
        daily_token_limit=_int(env, "BRIDGE_DAILY_TOKEN_LIMIT", 2_000_000, minimum=1),
        total_token_limit=_int(env, "BRIDGE_TOTAL_TOKEN_LIMIT", 0),
        max_concurrency=_int(env, "BRIDGE_MAX_CONCURRENCY", 8, minimum=1),
        redaction=env.get("BRIDGE_REDACTION", "").strip().lower() != "off",
    )
