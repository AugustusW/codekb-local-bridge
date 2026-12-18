import pytest


@pytest.fixture
def base_env(tmp_path):
    """A complete, valid environment for load_settings()."""
    secret = tmp_path / "bridge.secret"
    secret.write_text("test-secret-access-key\n")
    key = tmp_path / "anthropic.key"
    key.write_text("sk-test\n")
    return {
        "BRIDGE_ACCESS_KEY_ID": "BRIDGETESTKEY",
        "BRIDGE_SECRET_ACCESS_KEY_FILE": str(secret),
        "BRIDGE_ALLOWED_HOSTS": "host.docker.internal:8787,bridge:8787",
        "BRIDGE_DATABASE_URL": "postgresql://bridge@pgvector/bridge",
        "BRIDGE_VECTOR_BUCKET": "codekb-vectors",
        "BRIDGE_VECTOR_INDEX": "codekb-index",
        "BRIDGE_EMBED_PRIMARY_URL": "http://10.0.0.247:11434",
        "BRIDGE_ANTHROPIC_KEY_FILE": str(key),
        "BRIDGE_MODEL_MAP": '{"us.anthropic.claude-opus-4-6-v1": "claude-haiku-5-5"}',
    }
