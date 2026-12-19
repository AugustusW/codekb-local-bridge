"""scripts/init_storage.sh creates missing secrets and never replaces one. Docker is a stub."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _run(tmp_path, in_dotenv: str | None = None) -> Path:
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "bin").mkdir(exist_ok=True)
    for f in ("init_storage.sh", "gitea_cert.sh", "compose_network.sh"):
        shutil.copy(ROOT / "scripts" / f, tmp_path / "scripts")
    shutil.copy(ROOT / "examples" / "bridge.env.example", tmp_path / ".env.bridge")
    docker = tmp_path / "bin" / "docker"
    docker.write_text("#!/bin/sh\necho codekb-files\n")
    docker.chmod(0o755)
    secrets = tmp_path / "secrets"
    env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    if in_dotenv is None:
        env["BRIDGE_SECRETS_DIR"] = str(secrets)
    else:
        (tmp_path / ".env").write_text(f"OTHER=1\nBRIDGE_SECRETS_DIR={in_dotenv}\n")
    r = subprocess.run(
        ["bash", str(tmp_path / "scripts" / "init_storage.sh")], env=env, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    return secrets


def test_kms_key_is_created_once_with_the_right_shape_and_mode(tmp_path):
    key = _run(tmp_path) / "bridge_kms_key"
    first = key.read_text()
    assert len(bytes.fromhex(first.strip())) == 32
    assert key.stat().st_mode & 0o777 == 0o600
    _run(tmp_path)
    assert key.read_text() == first


def test_upgrade_adds_only_the_missing_secret(tmp_path):
    secrets = _run(tmp_path)
    (secrets / "bridge_kms_key").unlink()
    before = {f.name: f.read_text() for f in secrets.iterdir()}
    _run(tmp_path)
    assert (secrets / "bridge_kms_key").exists()
    assert {n: (secrets / n).read_text() for n in before} == before


@pytest.mark.parametrize("form", ["{0}/secrets", '"{0}/secrets"', "~/secrets"])
def test_secrets_dir_from_dotenv_is_where_compose_looks(tmp_path, form):
    assert (_run(tmp_path, form.format(tmp_path)) / "bridge_kms_key").exists()
    assert not (tmp_path / ".config").exists()


def test_gitea_certificate_stays_readable_after_every_run(tmp_path):
    """The script sets 0600 on the whole directory; CodeKB's user must still read these on Linux."""
    for _ in range(2):
        secrets = _run(tmp_path)
        modes = {f.suffix: f.stat().st_mode & 0o777 for f in secrets.glob("gitea_proxy.*")}
        assert modes == {".key": 0o600, ".crt": 0o644, ".gitconfig": 0o644}


def test_failing_certificate_does_not_stop_the_setup(tmp_path):
    """Most users do not use compose.gitea.yaml."""
    (tmp_path / "bin").mkdir()
    fake = f'#!/bin/sh\n[ "$1" = req ] && exit 1\nexec {shutil.which("openssl")} "$@"\n'
    (tmp_path / "bin" / "openssl").write_text(fake)
    (tmp_path / "bin" / "openssl").chmod(0o755)
    secrets = _run(tmp_path)
    assert (secrets / "seaweedfs_s3.json").exists() and not (secrets / "gitea_proxy.crt").exists()
