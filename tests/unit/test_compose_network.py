"""scripts/compose_network.sh: the scripts refuse, before CodeKB starts, an env file whose bridge
endpoint host the running config would answer with 403 (an 0.2.0 .env.bridge without bridge:8787)."""

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
ROOT = Path(__file__).resolve().parents[2]


def _check(tmp_path: Path, allowed: str, endpoint: str) -> subprocess.CompletedProcess:
    shutil.copy(ROOT / "compose.yaml", tmp_path / "compose.yaml")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "compose_network.sh", tmp_path / "scripts")
    bridge_env = (ROOT / "examples" / "bridge.env.example").read_text()
    bridge_env = "\n".join(
        f"BRIDGE_ALLOWED_HOSTS={allowed}" if ln.startswith("BRIDGE_ALLOWED_HOSTS=") else ln
        for ln in bridge_env.splitlines()
    )
    (tmp_path / ".env.bridge").write_text(bridge_env + "\n")
    env_file = tmp_path / "codekb.env"
    env_file.write_text(f"AWS_ENDPOINT_URL_BEDROCK_RUNTIME={endpoint}\nCODEKB_S3_BUCKET=codekb-files\n")
    return subprocess.run(
        ["bash", "-c", f'. scripts/compose_network.sh && compose_check_bridge_host "{env_file}"'],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


def test_refuses_service_name_not_in_allowed_hosts(tmp_path):
    r = _check(tmp_path, "host.docker.internal:8787,127.0.0.1:8787", "http://bridge:8787")
    assert r.returncode == 1
    assert "bridge:8787" in r.stderr and "BRIDGE_ALLOWED_HOSTS" in r.stderr


@pytest.mark.parametrize(
    ("allowed", "endpoint"),
    [
        ("bridge:8787,host.docker.internal:8787", "http://bridge:8787"),
        ("host.docker.internal:8787,127.0.0.1:8787", "http://host.docker.internal:8787"),
    ],
)
def test_accepts_an_allowed_host(tmp_path, allowed, endpoint):
    r = _check(tmp_path, allowed, endpoint)
    assert r.returncode == 0, r.stderr
