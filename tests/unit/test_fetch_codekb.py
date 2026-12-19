"""scripts/fetch_codekb.sh builds the CodeKB image for the host's CPU (its Dockerfile defaults to
linux/amd64, which fails on an arm64 host without emulation) and hashes with sha256sum when
there is one (not every Linux has shasum)."""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMMIT = json.loads((ROOT / "compat" / "codekb.json").read_text())["codekb_commit"]


def _stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


def _run(tmp_path: Path, machine: str, **extra_env: str) -> tuple[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    _stub(bin_dir, "uname", f'[ "$1" = "-m" ] && echo {machine} || exec /usr/bin/uname "$@"')
    _stub(bin_dir, "git", f"echo {COMMIT}")
    _stub(bin_dir, "docker", f'echo "$@" >> "{log}"; echo sha256:fake')
    _stub(bin_dir, "sha256sum", 'echo "stubbed-sha256sum  $1"')
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True, exist_ok=True)
    (clone / "Dockerfile").write_text("FROM scratch\n")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CODEKB_CLONE_DIR": str(clone),
        **extra_env,
    }
    env.pop("CODEKB_PLATFORM", None)
    env.update(extra_env)
    r = subprocess.run(
        ["bash", str(ROOT / "scripts" / "fetch_codekb.sh")], env=env, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    build = next(ln for ln in log.read_text().splitlines() if ln.startswith("build"))
    return build, r.stdout


@pytest.mark.parametrize(
    ("machine", "platform"),
    [("aarch64", "linux/arm64"), ("arm64", "linux/arm64"), ("x86_64", "linux/amd64")],
)
def test_build_targets_the_host_cpu(tmp_path, machine, platform):
    build, _ = _run(tmp_path, machine)
    assert f"--build-arg BASE_PLATFORM={platform}" in build


def test_the_source_is_readable_for_the_image_whatever_the_umask(tmp_path):
    """CodeKB's image copies the clone and runs as another user; a clone under umask 077 broke it."""
    source = tmp_path / "clone" / "src" / "main.py"
    source.parent.mkdir(parents=True)
    source.touch(mode=0o600)
    source.parent.chmod(0o700)
    _run(tmp_path, "aarch64")
    assert source.stat().st_mode & 0o777 == 0o644
    assert source.parent.stat().st_mode & 0o777 == 0o755


def test_platform_can_be_overridden(tmp_path):
    build, _ = _run(tmp_path, "aarch64", CODEKB_PLATFORM="linux/amd64")
    assert "--build-arg BASE_PLATFORM=linux/amd64" in build


def test_prefers_sha256sum(tmp_path):
    _, out = _run(tmp_path, "x86_64")
    assert "dockerfile_sha256: stubbed-sha256sum" in out
