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


needs_docker = pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")


def _resolved(tmp_path, *profiles: str, codekb_env: bool = True) -> dict:
    """compose.yaml as docker compose resolves it, in a copy of the project dir."""
    for f in ("compose.yaml", "Dockerfile"):
        shutil.copy(ROOT / f, tmp_path / f)
    shutil.copy(ROOT / "examples" / "bridge.env.example", tmp_path / ".env.bridge")
    if codekb_env:
        shutil.copy(ROOT / "examples" / "codekb.env.example", tmp_path / "codekb.env")
    # Real HOME: docker finds its compose plugin there. Secret paths point into tmp_path.
    env = {
        **os.environ,
        "BRIDGE_SECRETS_DIR": str(tmp_path / "secrets"),
        "BRIDGE_ANTHROPIC_KEY_PATH": str(tmp_path / "secrets" / "anthropic_api_key"),
    }
    env.pop("COMPOSE_PROFILES", None)
    env.pop("COMPOSE_FILE", None)
    args = [a for p in profiles for a in ("--profile", p)]
    r = subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", *args, "config", "--format", "json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_docker
def test_default_stack_is_three_services_and_needs_no_codekb_env(tmp_path):
    cfg = _resolved(tmp_path, codekb_env=False)
    assert set(cfg["services"]) == {"bridge", "pgvector", "storage"}


@needs_docker
def test_codekb_and_ollama_profiles(tmp_path):
    services = _resolved(tmp_path, "codekb", "ollama")["services"]
    codekb, ollama = services["codekb"], services["ollama"]
    assert [(p["host_ip"], p["published"], p["target"]) for p in codekb["ports"]] == [
        ("127.0.0.1", "8000", 8000)
    ]
    assert set(codekb["networks"]) == {"front"}
    assert codekb["depends_on"]["bridge"]["condition"] == "service_healthy"
    assert codekb["pull_policy"] == "never"  # built locally by fetch_codekb.sh; never pulled
    assert "ports" not in ollama
    assert set(ollama["networks"]) == {"front"}
    assert not ollama["image"].endswith(":latest") and ":" in ollama["image"]
    assert any(v["source"] == "ollama_data" for v in ollama["volumes"])
    for svc in (codekb, ollama):
        assert svc["restart"] == "no"


@needs_docker
def test_bridge_reads_secrets_from_its_tmpfs_copy(tmp_path):
    bridge = _resolved(tmp_path)["services"]["bridge"]
    env = bridge["environment"]
    for key in ("BRIDGE_SECRET_ACCESS_KEY_FILE", "BRIDGE_ANTHROPIC_KEY_FILE", "PGPASSFILE"):
        assert env[key].startswith("/run/bridge-secrets/"), key
    assert "/run/bridge-secrets:mode=0711" in bridge["tmpfs"]
    assert bridge["cap_drop"] == ["ALL"]
    assert set(bridge["cap_add"]) == {"CHOWN", "DAC_READ_SEARCH", "FOWNER", "SETUID", "SETGID"}
    assert "no-new-privileges:true" in bridge["security_opt"]
    assert bridge["pull_policy"] == "build"  # an old image has no entrypoint and cannot read these paths


@needs_docker
def test_storage_copies_its_config_then_runs_the_image_entrypoint(tmp_path):
    storage = _resolved(tmp_path)["services"]["storage"]
    shell, flag, script, arg0 = storage["entrypoint"]
    assert (shell, flag, arg0) == ("/bin/sh", "-c", "--")
    assert script.startswith(
        "install -m 0400 -o seaweed -g seaweed /run/secrets/seaweedfs_s3_config /run/storage-secrets/s3.json"
    )
    # `config` prints the escaped form; the container gets "$@". A bare $@ in the file would be
    # interpolated by compose to an empty string, and the storage would start with no arguments.
    assert script.endswith('exec /entrypoint.sh "$$@"')
    assert "-s3.config=/run/storage-secrets/s3.json" in storage["command"]
    assert "/run/storage-secrets:mode=0711" in storage["tmpfs"]


def test_codekb_env_example_uses_service_names():
    text = (ROOT / "examples" / "codekb.env.example").read_text()
    env = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.startswith("#"))
    assert env["AWS_ENDPOINT_URL_BEDROCK_RUNTIME"] == "http://bridge:8787"
    assert env["AWS_ENDPOINT_URL_S3VECTORS"] == "http://bridge:8787"
    assert env["AWS_ENDPOINT_URL_S3"] == "http://storage:8333"


def test_bridge_env_example_allows_both_wirings():
    text = (ROOT / "examples" / "bridge.env.example").read_text()
    hosts = next(ln for ln in text.splitlines() if ln.startswith("BRIDGE_ALLOWED_HOSTS=")).split("=", 1)[1]
    assert {"bridge:8787", "host.docker.internal:8787", "127.0.0.1:8787"} <= set(hosts.split(","))


def test_codekb_image_tag_matches_compat(compose):
    tag = json.loads((ROOT / "compat" / "codekb.json").read_text())["codekb_tag"]
    assert compose["services"]["codekb"]["image"] == f"codekb:{tag}"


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
    assert env["BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE"] == "/run/bridge-secrets/bedrock_credential"
    assert "BRIDGE_BEDROCK_BEARER_TOKEN_FILE" not in env
    assert cfg["secrets"]["bedrock_credential"]["file"].endswith("/secrets/bedrock_credential")


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_bedrock_override_bearer_mode(tmp_path):
    env = _bedrock_config(tmp_path, "BRIDGE_BEDROCK_BEARER_TOKEN_FILE")["services"]["bridge"]["environment"]
    assert env["BRIDGE_BEDROCK_BEARER_TOKEN_FILE"] == "/run/bridge-secrets/bedrock_credential"
    assert "BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE" not in env


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_bedrock_override_keeps_loopback_ports_and_no_restart(tmp_path):
    cfg = _bedrock_config(tmp_path)
    for name, svc in cfg["services"].items():
        for port in svc.get("ports", []):
            assert port.get("host_ip") == "127.0.0.1", (name, port)
        assert svc.get("restart") == "no", name
