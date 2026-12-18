import pytest

from bridge.config import load_settings
from bridge.errors import ConfigError


@pytest.fixture
def batch_env(base_env):
    return {**base_env, "BRIDGE_LLM_BACKEND": "batch"}


def test_batch_defaults(batch_env):
    s = load_settings(batch_env)
    assert s.llm_backend == "batch"
    assert s.anthropic_key_file == batch_env["BRIDGE_ANTHROPIC_KEY_FILE"]
    assert s.batch_window_seconds == 5.0
    assert s.batch_max_wait_seconds == 60.0
    assert s.batch_poll_seconds == 30.0
    assert s.batch_max_requests == 10000
    assert s.batch_result_ttl_seconds == 120.0
    assert s.batch_delete_after_read is True


def test_batch_needs_the_anthropic_key(batch_env):
    env = {k: v for k, v in batch_env.items() if k != "BRIDGE_ANTHROPIC_KEY_FILE"}
    with pytest.raises(ConfigError, match="BRIDGE_ANTHROPIC_KEY_FILE"):
        load_settings(env)


def test_batch_settings_read(batch_env):
    s = load_settings(
        {
            **batch_env,
            "BRIDGE_BATCH_WINDOW_SECONDS": "2",
            "BRIDGE_BATCH_MAX_WAIT_SECONDS": "10",
            "BRIDGE_BATCH_POLL_SECONDS": "15",
            "BRIDGE_BATCH_MAX_REQUESTS": "500",
            "BRIDGE_BATCH_RESULT_TTL_SECONDS": "0",
            "BRIDGE_BATCH_DELETE_AFTER_READ": "false",
        }
    )
    assert (s.batch_window_seconds, s.batch_max_wait_seconds, s.batch_poll_seconds) == (2.0, 10.0, 15.0)
    assert s.batch_max_requests == 500
    assert s.batch_result_ttl_seconds == 0.0
    assert s.batch_delete_after_read is False


@pytest.mark.parametrize(
    ("name", "value", "match"),
    [
        ("BRIDGE_BATCH_WINDOW_SECONDS", "0.5", "BRIDGE_BATCH_WINDOW_SECONDS must be >= 1"),
        ("BRIDGE_BATCH_WINDOW_SECONDS", "x", "BRIDGE_BATCH_WINDOW_SECONDS must be a number"),
        (
            "BRIDGE_BATCH_MAX_WAIT_SECONDS",
            "3",
            "BRIDGE_BATCH_MAX_WAIT_SECONDS must be >= BRIDGE_BATCH_WINDOW_SECONDS",
        ),
        ("BRIDGE_BATCH_POLL_SECONDS", "4", "BRIDGE_BATCH_POLL_SECONDS must be >= 5"),
        ("BRIDGE_BATCH_MAX_REQUESTS", "0", "BRIDGE_BATCH_MAX_REQUESTS must be >= 1"),
        ("BRIDGE_BATCH_MAX_REQUESTS", "100001", "BRIDGE_BATCH_MAX_REQUESTS must be <= 100000"),
        ("BRIDGE_BATCH_RESULT_TTL_SECONDS", "-1", "BRIDGE_BATCH_RESULT_TTL_SECONDS must be >= 0"),
        ("BRIDGE_BATCH_DELETE_AFTER_READ", "yes", "BRIDGE_BATCH_DELETE_AFTER_READ must be true or false"),
    ],
)
def test_batch_setting_errors_name_the_variable(batch_env, name, value, match):
    with pytest.raises(ConfigError, match=match):
        load_settings({**batch_env, name: value})


@pytest.mark.parametrize("backend", ["anthropic", "bedrock"])
def test_other_backends_ignore_batch_settings(base_env, tmp_path, backend):
    env = {**base_env, "BRIDGE_LLM_BACKEND": backend, "BRIDGE_BATCH_POLL_SECONDS": "1"}
    if backend == "bedrock":
        secret = tmp_path / "s"
        secret.write_text("x\n")
        env.update(
            {
                "BRIDGE_BEDROCK_REGION": "us-west-2",
                "BRIDGE_BEDROCK_ACCESS_KEY_ID": "AKIDBEDROCKTEST",
                "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE": str(secret),
            }
        )
    assert load_settings(env).llm_backend == backend
