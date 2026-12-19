"""scripts/gitea_cert.sh: the key pair and git config for the optional Gitea proxy."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAMES = ("gitea_proxy.key", "gitea_proxy.crt", "gitea_proxy.gitconfig")


def _openssl(*args: str) -> str:
    return subprocess.run(["openssl", *args], check=True, capture_output=True, text=True).stdout


def _run(d: Path, path: str | None = None) -> dict[str, bytes]:
    env = {**os.environ, **({"PATH": path} if path else {})}
    cmd = ["bash", str(ROOT / "scripts" / "gitea_cert.sh"), str(d)]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return {n: (d / n).read_bytes() for n in NAMES}


def _assert_good(d: Path) -> None:
    modes = [(d / n).stat().st_mode & 0o777 for n in NAMES]
    assert modes == [0o600, 0o644, 0o644]  # CodeKB's user must read the last two on Linux
    crt, key = str(d / NAMES[1]), str(d / NAMES[0])
    assert _openssl("x509", "-in", crt, "-noout", "-pubkey") == _openssl("pkey", "-in", key, "-pubout")
    assert "DNS:gitea.internal" in _openssl("x509", "-in", crt, "-noout", "-text")
    _openssl("x509", "-in", crt, "-noout", "-checkend", str(3600 * 86400))
    assert b'[http "https://gitea.internal/"]' in (d / NAMES[2]).read_bytes()


def test_creates_once_and_keeps(tmp_path):
    first = _run(tmp_path)
    _assert_good(tmp_path)
    for n in NAMES:
        (tmp_path / n).chmod(0o600)  # what init_storage.sh does to the whole directory
    assert _run(tmp_path) == first
    _assert_good(tmp_path)


def _make(d: Path, days: int, name: str) -> None:
    conf = d / "c"
    conf.write_text(
        f"[req]\ndistinguished_name=n\nprompt=no\n[n]\nCN={name}\n[e]\nsubjectAltName=DNS:{name}\n"
    )
    out = ["-keyout", str(d / NAMES[0]), "-out", str(d / NAMES[1])]
    new = ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days)]
    _openssl(*new, "-config", str(conf), "-extensions", "e", *out)


def _no_key(d):
    (d / NAMES[0]).unlink()


def _no_crt(d):
    (d / NAMES[1]).unlink()


def _other_key(d):
    (d / NAMES[0]).write_text(_openssl("genrsa", "2048"))


def _expiring(d):
    _make(d, 20, "gitea.internal")


def _other_name(d):
    _make(d, 3650, "other.internal")


@pytest.mark.parametrize("damage", [_no_key, _no_crt, _other_key, _expiring, _other_name])
def test_unusable_pair_is_replaced_as_a_whole(tmp_path, damage):
    _run(tmp_path)
    damage(tmp_path)
    before = {n: (tmp_path / n).read_bytes() for n in NAMES if (tmp_path / n).exists()}
    after = _run(tmp_path)
    assert all(after[n] != before.get(n) for n in NAMES[:2])
    _assert_good(tmp_path)


def test_failed_renewal_leaves_the_public_files_readable(tmp_path):
    """init_storage.sh has just set 0600 on the whole directory."""
    _run(tmp_path)
    _no_key(tmp_path)
    for n in NAMES[1:]:
        (tmp_path / n).chmod(0o600)
    (tmp_path / "bin").mkdir()
    fake = f'#!/bin/sh\n[ "$1" = req ] && exit 1\nexec {shutil.which("openssl")} "$@"\n'
    (tmp_path / "bin" / "openssl").write_text(fake)
    (tmp_path / "bin" / "openssl").chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    cmd = ["bash", str(ROOT / "scripts" / "gitea_cert.sh"), str(tmp_path)]
    assert subprocess.run(cmd, env=env, capture_output=True).returncode != 0
    assert [(tmp_path / n).stat().st_mode & 0o777 for n in NAMES[1:]] == [0o644, 0o644]


@pytest.mark.skipif(not Path("/usr/bin/openssl").exists(), reason="no system openssl")
def test_works_with_the_system_openssl(tmp_path):
    """LibreSSL on macOS."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "openssl").symlink_to("/usr/bin/openssl")
    _run(tmp_path, f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    _assert_good(tmp_path)
