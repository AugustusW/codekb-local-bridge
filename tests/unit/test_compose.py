import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


def test_compose_ports_are_loopback_only(compose):
    for name, svc in compose["services"].items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)
        assert svc.get("restart") == "no", name
    assert "ports" not in compose["services"]["pgvector"]
    assert compose["networks"]["backend"]["internal"] is True
    assert compose["services"]["pgvector"]["networks"] == ["backend"]


def test_secrets_come_from_files_outside_repo(compose):
    for name, secret in compose["secrets"].items():
        assert secret["file"].startswith("${"), name  # resolved from BRIDGE_SECRETS_DIR / key path
    env = compose["services"]["bridge"]["environment"]
    assert "ANTHROPIC_API_KEY" not in env
    assert all(not str(v).startswith(("sk-", "AKIA")) for v in env.values())


def test_usage_volume_is_separate_from_vectors(compose):
    bridge_vols = {v.split(":")[0] for v in compose["services"]["bridge"]["volumes"]}
    pg_vols = {v.split(":")[0] for v in compose["services"]["pgvector"]["volumes"]}
    assert "bridge_state" in bridge_vols
    assert bridge_vols.isdisjoint(pg_vols)


@pytest.mark.parametrize("name", ["codekb.env.example", "bridge.env.example"])
def test_env_example_has_no_angle_brackets(name):
    for line in (ROOT / "examples" / name).read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            assert "<" not in line and ">" not in line, line


def test_codekb_env_example_has_required_keys():
    text = (ROOT / "examples" / "codekb.env.example").read_text()
    keys = {ln.split("=", 1)[0] for ln in text.splitlines() if "=" in ln and not ln.startswith("#")}
    required = {
        "AWS_ENDPOINT_URL_BEDROCK_RUNTIME",
        "AWS_ENDPOINT_URL_S3VECTORS",
        "AWS_ENDPOINT_URL_S3",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_REGION",
        "CODEKB_REQUIRE_AUTHENTICATION",
        "CODEKB_REQUIRE_AUTHORIZATION",
        "CODEKB_BEDROCK_GUARDRAIL_ENABLED",
        "CODEKB_AGENT_HOPPER_ENABLED",
        "CODEKB_OVERVIEW_GENERATION_ENABLED",
        "CODEKB_LLM_STARTUP_CHECK",
        "OTEL_LOGS_EXPORTER",
        "CODEKB_ALLOWED_GIT_HOSTS",
        "CODEKB_SUMMARIZATION_CONCURRENCY",
        "CODEKB_BEDROCK_READ_TIMEOUT",
    }
    assert required <= keys, required - keys


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_example_compose_is_valid(tmp_path):
    for f in ("compose.yaml", "Dockerfile"):
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / "examples").mkdir()
    shutil.copy(ROOT / "examples" / "compose.with-codekb.yaml", tmp_path / "examples")
    shutil.copy(ROOT / "examples" / "bridge.env.example", tmp_path / ".env.bridge")
    shutil.copy(
        ROOT / "examples" / "codekb.env.example", tmp_path / "codekb.env"
    )  # paths resolve from the project dir
    # Real HOME: docker finds its compose plugin there. Secret paths point into tmp_path.
    env = {
        **os.environ,
        "BRIDGE_SECRETS_DIR": str(tmp_path / "secrets"),
        "BRIDGE_ANTHROPIC_KEY_PATH": str(tmp_path / "secrets" / "anthropic_api_key"),
    }
    for args in (["-f", "compose.yaml"], ["-f", "compose.yaml", "-f", "examples/compose.with-codekb.yaml"]):
        r = subprocess.run(
            ["docker", "compose", *args, "config", "-q"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr


def test_storage_accepts_virtual_hosted_bucket_names(compose):
    # CodeKB forces virtual-hosted S3 addressing: {bucket}.host.docker.internal / {bucket}.storage.
    storage = compose["services"]["storage"]
    domain = next(a for a in storage["command"] if a.startswith("-s3.domainName="))
    assert set(domain.split("=", 1)[1].split(",")) == {"host.docker.internal", "storage"}
    assert "codekb-files.storage" in storage["networks"]["front"]["aliases"]


def _bedrock_config(tmp_path, credential_var: str | None = None) -> dict:
    for f in ("compose.yaml", "compose.bedrock.yaml", "Dockerfile"):
        shutil.copy(ROOT / f, tmp_path / f)
    shutil.copy(ROOT / "examples" / "bridge.env.example", tmp_path / ".env.bridge")
    env = {
        **os.environ,
        "BRIDGE_SECRETS_DIR": str(tmp_path / "secrets"),
        # No Anthropic key file anywhere: the bedrock stack must not need one.
        "BRIDGE_ANTHROPIC_KEY_PATH": str(tmp_path / "missing" / "anthropic_api_key"),
        "BRIDGE_BEDROCK_SECRET_PATH": str(tmp_path / "secrets" / "bedrock_credential"),
    }
    env.pop("BRIDGE_BEDROCK_CREDENTIAL", None)
    if credential_var:
        env["BRIDGE_BEDROCK_CREDENTIAL"] = credential_var
    r = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "compose.yaml",
            "-f",
            "compose.bedrock.yaml",
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_bedrock_override_mounts_bedrock_secret_only(tmp_path):
    cfg = _bedrock_config(tmp_path)
    bridge = cfg["services"]["bridge"]
    mounted = {s["source"] for s in bridge["secrets"]}
    base = set(yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["bridge"]["secrets"])
    assert mounted == (base - {"anthropic_api_key"}) | {"bedrock_credential"}
    assert "anthropic_api_key" not in cfg["secrets"]
    env = bridge["environment"]
    assert env["BRIDGE_LLM_BACKEND"] == "bedrock"
    assert env["BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE"] == "/run/secrets/bedrock_credential"
    assert "BRIDGE_BEDROCK_BEARER_TOKEN_FILE" not in env
    assert cfg["secrets"]["bedrock_credential"]["file"].endswith("/secrets/bedrock_credential")


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_bedrock_override_bearer_mode(tmp_path):
    env = _bedrock_config(tmp_path, "BRIDGE_BEDROCK_BEARER_TOKEN_FILE")["services"]["bridge"]["environment"]
    assert env["BRIDGE_BEDROCK_BEARER_TOKEN_FILE"] == "/run/secrets/bedrock_credential"
    assert "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE" not in env


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_bedrock_override_keeps_loopback_ports_and_no_restart(tmp_path):
    cfg = _bedrock_config(tmp_path)
    for name, svc in cfg["services"].items():
        for port in svc.get("ports", []):
            assert port.get("host_ip") == "127.0.0.1", (name, port)
        assert svc.get("restart") == "no", name
