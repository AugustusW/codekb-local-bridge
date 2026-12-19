"""Settings, read only from environment variables and key files. Validated at startup."""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .errors import ConfigError

KNOWN_BACKENDS = ("anthropic", "batch", "bedrock")
# Message Batches API limit on requests per batch.
BATCH_API_MAX_REQUESTS = 100_000
# Read by AWS SDKs and visible in `docker inspect`; the bedrock backend takes its credentials
# from files instead, so these are refused when it is selected.
FORBIDDEN_AWS_ENV = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
)
_REGION_RE = re.compile(r"^[a-z]{2,}(-[a-z0-9]+)+-\d+$")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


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
    anthropic_key_file: str | None
    max_tokens_cap: int
    daily_token_limit: int
    total_token_limit: int
    max_concurrency: int
    redaction: bool
    bedrock_region: str | None = None
    bedrock_endpoint_url: str | None = None
    bedrock_access_key_id: str | None = None
    bedrock_secret_access_key: str | None = None
    bedrock_session_token: str | None = None
    bedrock_bearer_token: str | None = None
    bedrock_read_timeout: float = 1800.0
    bedrock_requests_per_minute: int = 0  # 0: no limit
    bedrock_converse_cache: bool = False
    converse_concurrency: int = 4
    converse_cache: bool = True
    batch_window_seconds: float = 5.0
    batch_max_wait_seconds: float = 60.0
    batch_poll_seconds: float = 30.0
    batch_max_requests: int = 10000
    batch_result_ttl_seconds: float = 120.0
    batch_delete_after_read: bool = True
    kms_key: bytes | None = field(default=None, repr=False)
    kms_key_arn: str | None = None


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


def _number(env: Mapping[str, str], name: str, default: float, minimum: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum:g}, got {raw}")
    return value


def _batch_settings(env: Mapping[str, str]) -> dict:
    window = _number(env, "BRIDGE_BATCH_WINDOW_SECONDS", 5.0, 1)
    max_wait = _number(env, "BRIDGE_BATCH_MAX_WAIT_SECONDS", max(60.0, window), 1)
    if max_wait < window:
        raise ConfigError("BRIDGE_BATCH_MAX_WAIT_SECONDS must be >= BRIDGE_BATCH_WINDOW_SECONDS")
    max_requests = _int(env, "BRIDGE_BATCH_MAX_REQUESTS", 10000, minimum=1)
    if max_requests > BATCH_API_MAX_REQUESTS:
        raise ConfigError(
            f"BRIDGE_BATCH_MAX_REQUESTS must be <= {BATCH_API_MAX_REQUESTS}, got {max_requests}"
        )
    delete = env.get("BRIDGE_BATCH_DELETE_AFTER_READ", "").strip().lower() or "true"
    if delete not in ("true", "false"):
        raise ConfigError("BRIDGE_BATCH_DELETE_AFTER_READ must be true or false")
    return {
        "batch_window_seconds": window,
        "batch_max_wait_seconds": max_wait,
        "batch_poll_seconds": _number(env, "BRIDGE_BATCH_POLL_SECONDS", 30.0, 5),
        "batch_max_requests": max_requests,
        "batch_result_ttl_seconds": _number(env, "BRIDGE_BATCH_RESULT_TTL_SECONDS", 120.0, 0),
        "batch_delete_after_read": delete == "true",
    }


def _on_off(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in ("on", "off"):
        raise ConfigError(f"{name} must be on or off, got {raw!r}")
    return raw == "on"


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


def _optional_secret_file(env: Mapping[str, str], name: str) -> str | None:
    if not env.get(name, "").strip():
        return None
    return _read_secret_file(env, name)


def _kms_settings(env: Mapping[str, str]) -> dict:
    """The local master key for the emulated KMS; off unless both settings are there."""
    names = ("BRIDGE_KMS_KEY_FILE", "BRIDGE_KMS_KEY_ARN")
    given = [n for n in names if env.get(n, "").strip()]
    if not given:
        return {}
    if len(given) == 1:
        missing = names[1] if given[0] == names[0] else names[0]
        raise ConfigError(f"{given[0]} is set but {missing} is not set; see compose.kms.yaml")
    try:
        text = _read_secret_file(env, "BRIDGE_KMS_KEY_FILE")
    except ConfigError as e:
        raise ConfigError(
            f"{e}. Run scripts/init_storage.sh to create the key; with the bedrock backend, "
            "name compose.kms.yaml after compose.bedrock.yaml"
        ) from None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
        raise ConfigError("BRIDGE_KMS_KEY_FILE must hold exactly 64 hexadecimal digits")
    arn = env["BRIDGE_KMS_KEY_ARN"].strip()
    if not re.fullmatch(r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:key/[A-Za-z0-9-]+", arn):
        raise ConfigError("BRIDGE_KMS_KEY_ARN must look like arn:aws:kms:us-east-1:000000000000:key/<name>")
    return {"kms_key": bytes.fromhex(text), "kms_key_arn": arn}


def _bedrock_endpoint(env: Mapping[str, str], region: str) -> str:
    raw = env.get("BRIDGE_BEDROCK_ENDPOINT_URL", "").strip()
    if not raw:
        return f"https://bedrock-runtime.{region}.amazonaws.com"
    name = "BRIDGE_BEDROCK_ENDPOINT_URL"
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        raise ConfigError(f"{name} is not a valid URL: {raw!r}") from None
    if parts.scheme not in ("http", "https") or not hostname:
        raise ConfigError(f"{name} must be an http(s) URL with a host, got {raw!r}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ConfigError(f"{name} must not contain credentials")
    if parts.query or parts.fragment:
        raise ConfigError(f"{name} must not have a query or fragment")
    if parts.scheme == "http" and hostname not in _LOOPBACK_HOSTS:
        # Signed requests and bearer tokens must not travel in clear text off this machine.
        raise ConfigError(f"{name} must use https unless the host is 127.0.0.1, localhost or ::1")
    return raw.rstrip("/")


def _bedrock_settings(env: Mapping[str, str]) -> dict:
    for name in FORBIDDEN_AWS_ENV:
        if name in env:
            raise ConfigError(
                f"{name} must not be set when BRIDGE_LLM_BACKEND=bedrock; put the credential in a file "
                "and point the matching BRIDGE_BEDROCK_*_FILE setting at it"
            )
    region = _required(env, "BRIDGE_BEDROCK_REGION")
    if not _REGION_RE.match(region):
        raise ConfigError(f"BRIDGE_BEDROCK_REGION is not an AWS region name: {region!r}")
    key_id = env.get("BRIDGE_BEDROCK_ACCESS_KEY_ID", "").strip() or None
    has_secret = bool(env.get("BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE", "").strip())
    bearer = _optional_secret_file(env, "BRIDGE_BEDROCK_BEARER_TOKEN_FILE")
    has_session = bool(env.get("BRIDGE_BEDROCK_SESSION_TOKEN_FILE", "").strip())
    if bearer is not None and (key_id or has_secret or has_session):
        raise ConfigError(
            "Set either BRIDGE_BEDROCK_BEARER_TOKEN_FILE or BRIDGE_BEDROCK_ACCESS_KEY_ID with "
            "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE (and optionally BRIDGE_BEDROCK_SESSION_TOKEN_FILE), "
            "not both"
        )
    secret = token = None
    if bearer is None:
        if not key_id and not has_secret:
            raise ConfigError(
                "BRIDGE_LLM_BACKEND=bedrock needs BRIDGE_BEDROCK_ACCESS_KEY_ID with "
                "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE, or BRIDGE_BEDROCK_BEARER_TOKEN_FILE"
            )
        key_id = _required(env, "BRIDGE_BEDROCK_ACCESS_KEY_ID")
        secret = _read_secret_file(env, "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE")
        token = _optional_secret_file(env, "BRIDGE_BEDROCK_SESSION_TOKEN_FILE")
    return {
        "bedrock_region": region,
        "bedrock_endpoint_url": _bedrock_endpoint(env, region),
        "bedrock_access_key_id": key_id,
        "bedrock_secret_access_key": secret,
        "bedrock_session_token": token,
        "bedrock_bearer_token": bearer,
        "bedrock_read_timeout": _float(env, "BRIDGE_BEDROCK_READ_TIMEOUT", 1800.0),
        "bedrock_requests_per_minute": _int(env, "BRIDGE_BEDROCK_REQUESTS_PER_MINUTE", 0),
        "bedrock_converse_cache": _on_off(env, "BRIDGE_BEDROCK_CONVERSE_CACHE", False),
    }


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
    extra = _bedrock_settings(env) if backend == "bedrock" else {}
    if backend == "batch":
        extra = _batch_settings(env)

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
        anthropic_key_file=(
            _required(env, "BRIDGE_ANTHROPIC_KEY_FILE") if backend in ("anthropic", "batch") else None
        ),
        max_tokens_cap=_int(env, "BRIDGE_MAX_TOKENS_CAP", 128000, minimum=1),
        daily_token_limit=_int(env, "BRIDGE_DAILY_TOKEN_LIMIT", 2_000_000, minimum=1),
        total_token_limit=_int(env, "BRIDGE_TOTAL_TOKEN_LIMIT", 0),
        max_concurrency=_int(env, "BRIDGE_MAX_CONCURRENCY", 8, minimum=1),
        converse_concurrency=_int(env, "BRIDGE_CONVERSE_CONCURRENCY", 4, minimum=1),
        converse_cache=_on_off(env, "BRIDGE_CONVERSE_CACHE", True),
        redaction=env.get("BRIDGE_REDACTION", "").strip().lower() != "off",
        **_kms_settings(env),
        **extra,
    )
