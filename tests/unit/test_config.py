import pytest

from bridge.config import load_settings
from bridge.errors import ConfigError


def test_valid_env_loads(base_env):
    s = load_settings(base_env)
    assert s.secret_access_key == "test-secret-access-key"
    assert s.allowed_hosts == ("host.docker.internal:8787", "bridge:8787")
    assert s.model_map == {"us.anthropic.claude-opus-4-6-v1": "claude-haiku-5-5"}
    assert s.embed_dimension == 1024
    assert s.embed_model == "bge-m3"
    assert s.embed_model_ids == ("amazon.titan-embed-text-v2:0",)
    assert s.llm_backend == "anthropic"
    assert s.strip_fields == ()
    assert s.max_tokens_cap == 128000
    assert s.daily_token_limit == 2_000_000
    assert s.total_token_limit == 0
    assert s.max_concurrency == 8
    assert s.redaction is True
    assert s.usage_db_path == "/state/usage.sqlite3"


def test_load_settings_rejects_anthropic_api_key_env(base_env):
    with pytest.raises(ConfigError, match="BRIDGE_ANTHROPIC_KEY_FILE"):
        load_settings({**base_env, "ANTHROPIC_API_KEY": "sk-should-not-be-here"})


def test_load_settings_names_missing_variable(base_env):
    env = dict(base_env)
    del env["BRIDGE_DATABASE_URL"]
    with pytest.raises(ConfigError, match="BRIDGE_DATABASE_URL"):
        load_settings(env)


def test_fallback_url_empty_is_none(base_env):
    assert load_settings({**base_env, "BRIDGE_EMBED_FALLBACK_URL": ""}).embed_fallback_url is None
    s = load_settings({**base_env, "BRIDGE_EMBED_FALLBACK_URL": "http://host.docker.internal:11434"})
    assert s.embed_fallback_url == "http://host.docker.internal:11434"


def test_only_anthropic_backend_accepted(base_env):
    with pytest.raises(ConfigError, match="not implemented in this release"):
        load_settings({**base_env, "BRIDGE_LLM_BACKEND": "batch"})


def test_bad_integer_names_variable(base_env):
    with pytest.raises(ConfigError, match="BRIDGE_DAILY_TOKEN_LIMIT"):
        load_settings({**base_env, "BRIDGE_DAILY_TOKEN_LIMIT": "lots"})


def test_bad_model_map_names_variable(base_env):
    with pytest.raises(ConfigError, match="BRIDGE_MODEL_MAP"):
        load_settings({**base_env, "BRIDGE_MODEL_MAP": "not json"})
    with pytest.raises(ConfigError, match="BRIDGE_MODEL_MAP"):
        load_settings({**base_env, "BRIDGE_MODEL_MAP": '["a"]'})


def test_missing_or_empty_secret_file(base_env, tmp_path):
    with pytest.raises(ConfigError, match="BRIDGE_SECRET_ACCESS_KEY_FILE"):
        load_settings({**base_env, "BRIDGE_SECRET_ACCESS_KEY_FILE": str(tmp_path / "nope")})
    empty = tmp_path / "empty"
    empty.write_text("  \n")
    with pytest.raises(ConfigError, match="BRIDGE_SECRET_ACCESS_KEY_FILE"):
        load_settings({**base_env, "BRIDGE_SECRET_ACCESS_KEY_FILE": str(empty)})


def test_redaction_only_off_disables(base_env):
    assert load_settings({**base_env, "BRIDGE_REDACTION": "off"}).redaction is False
    assert load_settings({**base_env, "BRIDGE_REDACTION": "false"}).redaction is True


def test_strip_fields_parsed(base_env):
    s = load_settings({**base_env, "BRIDGE_STRIP_FIELDS": "output_config, thinking"})
    assert s.strip_fields == ("output_config", "thinking")
