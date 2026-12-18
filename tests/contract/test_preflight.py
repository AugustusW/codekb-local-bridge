"""scripts/preflight.py's bridge-side checks against a real bridge with fake backends.

The S3 check needs SeaweedFS and is covered by the manual runs recorded in
internal/state/phase1.md; here: the model endpoint, the model-map probe (which must never
reach the model or reserve budget) and the vector index.
"""

import importlib.util
from pathlib import Path

import boto3
import pytest

from bridge.app import create_app
from bridge.config import load_settings
from bridge.usage import UsageLedger
from tests.fakes import FakeEmbedder, FakeLLM
from tests.live import free_port, serve

ROOT = Path(__file__).resolve().parents[2]
MODEL = "us.anthropic.claude-opus-4-6-v1"


@pytest.fixture
def preflight(base_env, tmp_path, monkeypatch):
    port = free_port()
    settings = load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}"})
    ledger = UsageLedger(str(tmp_path / "usage.sqlite3"))
    llm = FakeLLM()
    app = create_app(settings, ledger=ledger, llm=llm, embedder=FakeEmbedder(settings.embed_dimension))
    with serve(app, port) as endpoint:
        for k, v in {
            "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": endpoint,
            "AWS_ENDPOINT_URL_S3VECTORS": endpoint,
            "AWS_ACCESS_KEY_ID": "BRIDGETESTKEY",
            "AWS_SECRET_ACCESS_KEY": "test-secret-access-key",
            "CODEKB_BEDROCK_MODEL_ID": MODEL,
            "CODEKB_S3_VECTORS_BUCKET": "codekb-vectors",
            "CODEKB_S3_VECTORS_INDEX": "codekb-index",
        }.items():
            monkeypatch.setenv(k, v)
        # boto3's default session caches credentials; preflight runs in a fresh process each time.
        boto3.DEFAULT_SESSION = None
        spec = importlib.util.spec_from_file_location("preflight", ROOT / "scripts" / "preflight.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.llm, module.ledger = llm, ledger
        try:
            yield module
        finally:
            boto3.DEFAULT_SESSION = None


def test_model_check_passes_and_returns_dimension(preflight):
    assert preflight.check_model() == 1024
    assert preflight.failures == []


def test_model_map_allowed_passes_without_model_call_or_budget(preflight):
    preflight.check_model_map()
    assert preflight.failures == []
    assert preflight.llm.calls == []
    assert preflight.ledger.grand_total() == 0


def test_model_map_not_allowed_fails(preflight, monkeypatch, capsys):
    monkeypatch.setenv("CODEKB_BEDROCK_MODEL_ID", "us.anthropic.some-other-model")
    preflight.check_model_map()
    assert preflight.failures == ["model ID allowed (BRIDGE_MODEL_MAP)"]
    assert "BRIDGE_MODEL_MAP" in capsys.readouterr().out
    assert preflight.llm.calls == []


def test_wrong_secret_is_reported_as_credentials(preflight, monkeypatch, capsys):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wrong")
    boto3.DEFAULT_SESSION = None
    assert preflight.check_model() is None
    assert "credentials refused" in capsys.readouterr().out


def test_missing_override_fails_without_calling(preflight, monkeypatch, capsys):
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3VECTORS")
    preflight.check_vectors(1024)
    assert "would call real AWS" in capsys.readouterr().out


def test_vector_index_dimension_mismatch_fails(preflight, capsys):
    preflight.check_vectors(768)
    out = capsys.readouterr().out
    assert preflight.failures == ["vector endpoint (S3 Vectors)"]
    assert "1024 dimensions but embeddings have 768" in out


def test_vector_index_wrong_name_fails(preflight, monkeypatch, capsys):
    monkeypatch.setenv("CODEKB_S3_VECTORS_BUCKET", "wrong-bucket")
    preflight.check_vectors(1024)
    assert "must equal BRIDGE_VECTOR_BUCKET" in capsys.readouterr().out


def test_main_passes_embedding_dimension_and_sets_exit_code(preflight, monkeypatch):
    seen = []
    real_check_vectors = preflight.check_vectors
    monkeypatch.setattr(preflight, "check_files", lambda: None)
    monkeypatch.setattr(preflight, "check_vectors", lambda dim: (seen.append(dim), real_check_vectors(dim)))
    assert preflight.main() == 0
    assert seen == [1024]  # the dimension measured by the model check, not a constant or None
    monkeypatch.setenv("CODEKB_BEDROCK_MODEL_ID", "not-allowed")
    preflight.failures.clear()
    assert preflight.main() == 1


def test_embedding_model_id_as_claude_model_fails(preflight, monkeypatch, capsys):
    monkeypatch.setenv("CODEKB_BEDROCK_MODEL_ID", "amazon.titan-embed-text-v2:0")
    preflight.check_model_map()
    assert preflight.failures == ["model ID allowed (BRIDGE_MODEL_MAP)"]
    assert "embedding model ID" in capsys.readouterr().out
