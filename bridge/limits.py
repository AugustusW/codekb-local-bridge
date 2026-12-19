"""Model allowlist, max_tokens cap and the pre-request token estimate."""

import re
import time

from .config import Settings
from .errors import AwsError


def utc_day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def resolve_model(model_id: str, settings: Settings) -> tuple[str, str]:
    if model_id in settings.embed_model_ids:
        return "embed", settings.embed_model
    if model_id in settings.model_map:
        return "claude", settings.model_map[model_id]
    raise AwsError("ValidationException", f"Model not allowed: {model_id}", 400)


def check_max_tokens(body: dict, settings: Settings) -> None:
    # CodeKB treats a ValidationException mentioning max_tokens as a settings error,
    # so the word must appear in every message raised here.
    value = body.get("max_tokens")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise AwsError("ValidationException", "max_tokens must be a positive integer", 400)
    if value > settings.max_tokens_cap:
        raise AwsError(
            "ValidationException",
            f"max_tokens {value} exceeds the bridge limit of {settings.max_tokens_cap}",
            400,
        )


def estimate_tokens(body_bytes: int, max_tokens: int) -> int:
    # Roughly 3 bytes per input token, plus the full output allowance. Usually high, but not an
    # upper bound: long prompts full of code have come out about 20% above it.
    return body_bytes // 3 + max_tokens


def usage_tokens(response: dict) -> int:
    """Tokens billed for one Messages response: input, output and both cache counts."""
    usage = response.get("usage") or {}
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return sum(int(usage.get(k) or 0) for k in keys)


def _model_name(model_id: str) -> str | None:
    """The Claude model an ID stands for, without region prefix, version and date; None when the ID
    does not say (an ARN of an application inference profile)."""
    name = model_id.rsplit("/", 1)[-1]
    name = re.sub(r"^(?:[a-z-]+\.)?anthropic\.", "", name)
    name = re.sub(r":\d+$", "", name)
    name = re.sub(r"-v\d+$", "", name)
    name = re.sub(r"-(?:\d{8}|latest)$", "", name)
    return name if name.startswith("claude-") else None


def renamed_models(model_map: dict[str, str]) -> list[tuple[str, str]]:
    """Entries that answer with another model than the one CodeKB asked for. An entry where either ID
    does not name a Claude model cannot be compared and is left out."""
    pairs = [(k, v) for k, v in model_map.items() if _model_name(k) and _model_name(v)]
    return [(k, v) for k, v in pairs if _model_name(k) != _model_name(v)]
