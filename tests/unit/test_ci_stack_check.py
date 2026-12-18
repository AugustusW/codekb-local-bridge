"""scripts/ci_stack_check.sh starts and removes containers: it must refuse to run near a
regular stack."""

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci_stack_check.sh"


def _run(tmp_path: Path, volumes: str = "", **env_extra: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    docker = bin_dir / "docker"
    # Lists the given volumes; records any other call (none may happen when refusing).
    docker.write_text(
        f'#!/bin/sh\nif [ "$1 $2" = "volume ls" ]; then printf "%s" "{volumes}"; exit 0; fi\n'
        f'echo "$@" >> "{log}"\nexit 99\n'
    )
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "CI_STACK_ALLOW", "CI_STACK_PROJECT")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env.update(env_extra)
    r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    r.docker_calls = log.read_text() if log.exists() else ""
    return r


def test_refuses_without_ci_or_explicit_allow(tmp_path):
    r = _run(tmp_path)
    assert r.returncode == 2 and "refusing to run" in r.stderr
    assert r.docker_calls == ""


def test_refuses_the_regular_project_name(tmp_path):
    r = _run(tmp_path, CI_STACK_ALLOW="1", CI_STACK_PROJECT="codekb-bridge")
    assert r.returncode == 2 and "regular stack" in r.stderr
    assert r.docker_calls == ""


def test_refuses_when_regular_stack_volumes_exist(tmp_path):
    r = _run(tmp_path, volumes="codekb-bridge_pgvector_data\\n", CI="true")
    assert r.returncode == 2 and "volumes exist" in r.stderr
    assert r.docker_calls == ""
