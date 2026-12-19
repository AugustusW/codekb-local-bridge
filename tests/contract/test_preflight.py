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


KMS_ARN = "arn:aws:kms:us-east-1:000000000000:key/codekb-git-credentials"


@pytest.fixture
def bridge_kms():
    return True


@pytest.fixture
def preflight(base_env, tmp_path, monkeypatch, bridge_kms):
    port = free_port()
    if bridge_kms:
        (tmp_path / "kms").write_text("5a" * 32)
        base_env |= {"BRIDGE_KMS_KEY_FILE": str(tmp_path / "kms"), "BRIDGE_KMS_KEY_ARN": KMS_ARN}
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


@pytest.mark.parametrize("workload", ["SUMMARIZATION", "BUSINESS_CONTEXT", "CHAT", "OVERVIEW"])
def test_model_of_one_feature_is_checked_too(preflight, monkeypatch, capsys, workload):
    monkeypatch.setenv(f"CODEKB_{workload}_MODEL_ID", "us.anthropic.claude-haiku-5-5")
    preflight.check_model_map()
    assert preflight.failures == ["model ID allowed (BRIDGE_MODEL_MAP)"]
    assert "us.anthropic.claude-haiku-5-5 is not a key" in capsys.readouterr().out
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


LOCAL = "http://storage.localhost:8333"


@pytest.mark.parametrize(
    ("endpoint", "csp", "expected"),
    [
        (LOCAL, "connect-src 'self' http://codekb-files.storage.localhost:8333; base-uri 'self'", "PASS"),
        (LOCAL, "", "NOTE"),
        (LOCAL, "connect-src 'self' http://codekb-files.storage.localhost:9999", "NOTE"),
        (LOCAL, "connect-src 'self'; img-src http://codekb-files.storage.localhost:8333", "NOTE"),
        ("http://storage:8333", "connect-src 'self' http://codekb-files.storage:8333", "NOTE"),
        ("http://host.docker.internal:8333", "", "NOTE"),
        ("http://localhost:8333", "connect-src http://codekb-files.localhost:8333", "NOTE"),
        (LOCAL, "connect-src http://CODEKB-files.storage.localhost:8333/", "PASS"),
    ],
)
def test_web_upload_line_says_if_the_page_can_upload(preflight, monkeypatch, capsys, endpoint, csp, expected):
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", endpoint)
    monkeypatch.setenv("CODEKB_S3_BUCKET", "codekb-files")
    monkeypatch.setenv("CODEKB_SECURITY_CSP", csp)
    preflight.check_web_upload()
    out = capsys.readouterr().out
    assert out.startswith(f"{expected}  zip upload on the web page")
    assert preflight.failures == []  # analyze_zip.sh works without it


def test_web_upload_line_without_an_endpoint(preflight, monkeypatch, capsys):
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)
    preflight.check_web_upload()
    out = capsys.readouterr().out
    assert out.startswith("NOTE") and "now: not set" in out and "None" not in out


def _git_tokens(preflight, monkeypatch, capsys, arn=KMS_ARN, endpoint=True) -> str:
    monkeypatch.setenv("CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN", arn)
    monkeypatch.delenv("AWS_ENDPOINT_URL_KMS", raising=False)
    if endpoint:
        monkeypatch.setenv("AWS_ENDPOINT_URL_KMS", preflight.env("AWS_ENDPOINT_URL_S3VECTORS"))
    preflight.check_git_tokens()
    return capsys.readouterr().out


def test_git_tokens_pass(preflight, monkeypatch, capsys):
    assert _git_tokens(preflight, monkeypatch, capsys).startswith("PASS  Git tokens (KMS)")
    assert preflight.failures == []


def test_git_tokens_off_is_only_a_note(preflight, monkeypatch, capsys):
    assert _git_tokens(preflight, monkeypatch, capsys, arn="").startswith("NOTE  Git tokens (KMS): off")
    assert preflight.failures == []


def test_git_tokens_without_an_endpoint_would_reach_aws(preflight, monkeypatch, capsys):
    out = _git_tokens(preflight, monkeypatch, capsys, endpoint=False)
    assert out.startswith("FAIL") and "real AWS" in out


def test_git_tokens_with_another_arn(preflight, monkeypatch, capsys):
    out = _git_tokens(preflight, monkeypatch, capsys, arn=KMS_ARN + "-other")
    assert out.startswith("FAIL") and "differs from the bridge's BRIDGE_KMS_KEY_ARN" in out


@pytest.mark.parametrize("bridge_kms", [False])
def test_git_tokens_when_the_bridge_has_no_key(preflight, monkeypatch, capsys):
    out = _git_tokens(preflight, monkeypatch, capsys)
    assert out.startswith("FAIL") and "without compose.kms.yaml" in out
