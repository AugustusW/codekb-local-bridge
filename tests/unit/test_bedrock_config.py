import pytest

from bridge.config import load_settings
from bridge.errors import ConfigError


@pytest.fixture
def bedrock_env(base_env, tmp_path):
    secret = tmp_path / "bedrock.secret"
    secret.write_text("aws-secret-for-tests\n")
    env = {k: v for k, v in base_env.items() if k != "BRIDGE_ANTHROPIC_KEY_FILE"}
    env.update(
        {
            "BRIDGE_LLM_BACKEND": "bedrock",
            "BRIDGE_BEDROCK_REGION": "us-west-2",
            "BRIDGE_BEDROCK_ACCESS_KEY_ID": "AKIDBEDROCKTEST",
            "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE": str(secret),
        }
    )
    return env


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_bedrock_iam_keys_loaded(bedrock_env):
    s = load_settings(bedrock_env)
    assert s.llm_backend == "bedrock"
    assert s.bedrock_region == "us-west-2"
    assert s.bedrock_access_key_id == "AKIDBEDROCKTEST"
    assert s.bedrock_secret_access_key == "aws-secret-for-tests"
    assert s.bedrock_session_token is None
    assert s.bedrock_bearer_token is None
    assert s.bedrock_endpoint_url == "https://bedrock-runtime.us-west-2.amazonaws.com"
    assert s.bedrock_read_timeout == 1800.0
    assert s.anthropic_key_file is None


def test_bedrock_session_token_loaded(bedrock_env, tmp_path):
    env = {**bedrock_env, "BRIDGE_BEDROCK_SESSION_TOKEN_FILE": _write(tmp_path, "tok", "sess-token\n")}
    assert load_settings(env).bedrock_session_token == "sess-token"


def test_bedrock_bearer_token_loaded(bedrock_env, tmp_path):
    env = {
        k: v
        for k, v in bedrock_env.items()
        if k not in ("BRIDGE_BEDROCK_ACCESS_KEY_ID", "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE")
    }
    env["BRIDGE_BEDROCK_BEARER_TOKEN_FILE"] = _write(tmp_path, "bearer", "bedrock-api-key\n")
    s = load_settings(env)
    assert s.bedrock_bearer_token == "bedrock-api-key"
    assert s.bedrock_access_key_id is None
    assert s.bedrock_secret_access_key is None


def test_bedrock_both_auth_rejected(bedrock_env, tmp_path):
    env = {**bedrock_env, "BRIDGE_BEDROCK_BEARER_TOKEN_FILE": _write(tmp_path, "bearer", "k\n")}
    with pytest.raises(ConfigError, match="not both"):
        load_settings(env)


def test_bedrock_bearer_with_session_token_rejected(bedrock_env, tmp_path):
    env = {
        k: v
        for k, v in bedrock_env.items()
        if k not in ("BRIDGE_BEDROCK_ACCESS_KEY_ID", "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE")
    }
    env["BRIDGE_BEDROCK_BEARER_TOKEN_FILE"] = _write(tmp_path, "bearer", "k\n")
    env["BRIDGE_BEDROCK_SESSION_TOKEN_FILE"] = _write(tmp_path, "tok", "t\n")
    with pytest.raises(ConfigError, match="not both"):
        load_settings(env)


def test_bedrock_neither_auth_rejected(bedrock_env):
    env = {
        k: v
        for k, v in bedrock_env.items()
        if k not in ("BRIDGE_BEDROCK_ACCESS_KEY_ID", "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE")
    }
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_BEARER_TOKEN_FILE"):
        load_settings(env)


def test_bedrock_key_id_without_secret_rejected(bedrock_env):
    env = {k: v for k, v in bedrock_env.items() if k != "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE"}
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE"):
        load_settings(env)


def test_bedrock_region_required(bedrock_env):
    env = {k: v for k, v in bedrock_env.items() if k != "BRIDGE_BEDROCK_REGION"}
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_REGION"):
        load_settings(env)


@pytest.mark.parametrize("region", ["us-west-2", "ap-southeast-2", "us-gov-west-1", "eu-central-1"])
def test_bedrock_region_format_accepted(bedrock_env, region):
    assert load_settings({**bedrock_env, "BRIDGE_BEDROCK_REGION": region}).bedrock_region == region


@pytest.mark.parametrize("region", ["us-west-2.evil.com", "US-WEST-2", "uswest2", "us-west-2/x", "us_west_2"])
def test_bedrock_region_format_rejected(bedrock_env, region):
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_REGION"):
        load_settings({**bedrock_env, "BRIDGE_BEDROCK_REGION": region})


@pytest.mark.parametrize(
    "name", ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK"]
)
def test_bedrock_forbidden_env_vars(bedrock_env, name):
    with pytest.raises(ConfigError, match=name):
        load_settings({**bedrock_env, name: "x"})


def test_anthropic_ignores_aws_env_vars(base_env):
    s = load_settings({**base_env, "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "y"})
    assert s.llm_backend == "anthropic"


@pytest.mark.parametrize(
    "name", ["BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE", "BRIDGE_BEDROCK_SESSION_TOKEN_FILE"]
)
def test_bedrock_empty_credential_files_rejected(bedrock_env, tmp_path, name):
    with pytest.raises(ConfigError, match=name):
        load_settings({**bedrock_env, name: _write(tmp_path, "empty", "  \n")})


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9000",
        "http://localhost:9000",
        "http://[::1]:9000",
        "https://vpce-0abc.bedrock-runtime.us-west-2.vpce.amazonaws.com",
        "https://bedrock-runtime-fips.us-west-2.amazonaws.com/",
    ],
)
def test_bedrock_endpoint_accepted(bedrock_env, url):
    s = load_settings({**bedrock_env, "BRIDGE_BEDROCK_ENDPOINT_URL": url})
    assert s.bedrock_endpoint_url == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5",
        "http://127.0.0.1.evil.com",
        "http://localhost.evil.com",
        "http://127.0.0.1@evil.com",
        "https://u:p@vpce-x.amazonaws.com",
        "https://bedrock.example.com/?x=1",
        "https://bedrock.example.com/#frag",
        "ftp://bedrock.example.com",
        "bedrock.example.com",
    ],
)
def test_bedrock_endpoint_rejected(bedrock_env, url):
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_ENDPOINT_URL"):
        load_settings({**bedrock_env, "BRIDGE_BEDROCK_ENDPOINT_URL": url})


def test_bedrock_read_timeout(bedrock_env):
    assert load_settings({**bedrock_env, "BRIDGE_BEDROCK_READ_TIMEOUT": "60"}).bedrock_read_timeout == 60.0


def test_bedrock_does_not_require_anthropic_key(bedrock_env):
    assert "BRIDGE_ANTHROPIC_KEY_FILE" not in bedrock_env
    load_settings(bedrock_env)


def test_anthropic_still_requires_anthropic_key(base_env):
    env = {k: v for k, v in base_env.items() if k != "BRIDGE_ANTHROPIC_KEY_FILE"}
    with pytest.raises(ConfigError, match="BRIDGE_ANTHROPIC_KEY_FILE"):
        load_settings(env)


def test_anthropic_backend_has_no_bedrock_settings(base_env):
    s = load_settings(base_env)
    assert s.bedrock_region is None and s.bedrock_endpoint_url is None


def test_batch_backend_is_implemented(base_env):
    assert load_settings({**base_env, "BRIDGE_LLM_BACKEND": "batch"}).llm_backend == "batch"


def test_requests_per_minute_is_off_by_default_and_read(bedrock_env):
    assert load_settings(bedrock_env).bedrock_requests_per_minute == 0
    bedrock_env["BRIDGE_BEDROCK_REQUESTS_PER_MINUTE"] = "9"
    assert load_settings(bedrock_env).bedrock_requests_per_minute == 9


@pytest.mark.parametrize("value", ["-1", "1.5", "ten"])
def test_bad_requests_per_minute_rejected(bedrock_env, value):
    bedrock_env["BRIDGE_BEDROCK_REQUESTS_PER_MINUTE"] = value
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_REQUESTS_PER_MINUTE"):
        load_settings(bedrock_env)


def test_converse_cache_is_off_by_default_and_read(bedrock_env):
    assert load_settings(bedrock_env).bedrock_converse_cache is False
    bedrock_env["BRIDGE_BEDROCK_CONVERSE_CACHE"] = "on"
    assert load_settings(bedrock_env).bedrock_converse_cache is True
    bedrock_env["BRIDGE_BEDROCK_CONVERSE_CACHE"] = "maybe"
    with pytest.raises(ConfigError, match="BRIDGE_BEDROCK_CONVERSE_CACHE"):
        load_settings(bedrock_env)
