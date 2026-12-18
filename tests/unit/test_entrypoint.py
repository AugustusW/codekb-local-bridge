"""bridge/entrypoint.sh, run in the real image with compose's capability set and tmpfs mode:
started as root it copies the secrets to 0400 files owned by the bridge user and drops to uid
10001 with no capabilities; started as another user it changes nothing."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed"),
]
ROOT = Path(__file__).resolve().parents[2]
IMAGE = "codekb-local-bridge:entrypoint-test"
PROBE = (
    "grep -E '^(Uid|CapPrm|CapEff|NoNewPrivs):' /proc/self/status; "
    "stat -c 'secret %a %U' /run/bridge-secrets/key 2>/dev/null || echo 'secret none'; "
    "cat /run/bridge-secrets/key 2>/dev/null || true"
)


@pytest.fixture(scope="module")
def image():
    r = subprocess.run(["docker", "build", "-q", "-t", IMAGE, str(ROOT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return IMAGE


def _bridge_service() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["bridge"]


def _run(image, tmp_path, *, caps=None, user=None) -> subprocess.CompletedProcess:
    secret = tmp_path / "key"
    secret.write_text("s3cret\n")
    secret.chmod(0o600)
    svc = _bridge_service()
    caps = svc["cap_add"] if caps is None else caps
    args = ["docker", "run", "--rm", "--cap-drop", "ALL"]
    for c in caps:
        args += ["--cap-add", c]
    for opt in svc["security_opt"]:
        args += ["--security-opt", opt]
    for t in svc["tmpfs"]:
        args += ["--tmpfs", t]
    if user:
        args += ["--user", user]
    args += ["-v", f"{secret}:/run/secrets/key:ro", image, "sh", "-c", PROBE]
    return subprocess.run(args, capture_output=True, text=True)


def test_root_start_copies_secrets_and_drops_privileges(image, tmp_path):
    r = _run(image, tmp_path)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.split("\n")
    assert lines[0].split() == ["Uid:", "10001", "10001", "10001", "10001"]
    assert int(lines[1].split()[1], 16) == 0  # CapPrm
    assert int(lines[2].split()[1], 16) == 0  # CapEff
    assert lines[3].split() == ["NoNewPrivs:", "1"]
    assert "secret 400 bridge" in r.stdout
    assert "s3cret" in r.stdout


def test_compose_capability_set_is_needed(image, tmp_path):
    # Without FOWNER, `install -o bridge -m 0400` cannot chmod the file it just gave away.
    caps = [c for c in _bridge_service()["cap_add"] if c != "FOWNER"]
    r = _run(image, tmp_path, caps=caps)
    assert r.returncode != 0
    assert "Operation not permitted" in r.stderr


def test_non_root_start_runs_the_command_unchanged(image, tmp_path):
    r = _run(image, tmp_path, user="10001")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split("\n")[0].split() == ["Uid:", "10001", "10001", "10001", "10001"]
    assert "secret none" in r.stdout


def test_ledger_commands_in_operations_md_work_as_the_bridge_user(image, tmp_path):
    """`docker compose exec` runs as root, and root has no DAC_OVERRIDE here, so it cannot write
    the bridge's ledger. Every documented `exec ... bridge` command must name `-u bridge`."""
    import re

    ops = (ROOT / "docs" / "operations.md").read_text()
    cmds = re.findall(r"^docker compose exec (.*) bridge (python .*|rm .*)$", ops, re.M)
    assert cmds, "no bridge exec commands found in docs/operations.md"
    for flags, _ in cmds:
        assert "-u bridge" in flags, flags
    # And as that user, against a ledger it owns, the release and backup steps succeed.
    (tmp_path / "ledger.py").write_text(
        "import sqlite3\n"
        "c = sqlite3.connect('/tmp/state/usage.sqlite3')\n"
        "c.execute(\"UPDATE usage SET state='released' WHERE state='reserved'\")\n"
        "c.commit()\n"
        "c.backup(sqlite3.connect('/tmp/state/backup.sqlite3'))\n"
        "print('ok')\n"
    )
    # On Linux the bind mount keeps host modes, and pytest's tmp_path is 0700 for the test user:
    # the bridge user (10001) must be able to read the script.
    tmp_path.chmod(0o755)
    (tmp_path / "ledger.py").chmod(0o644)
    setup = (
        'mkdir -p /tmp/state && python -c "import sqlite3; '
        "sqlite3.connect('/tmp/state/usage.sqlite3').execute('create table usage(state text)')\" "
        "&& chown -R bridge:bridge /tmp/state && chmod 0755 /tmp/state "
        "&& setpriv --reuid=bridge --regid=bridge --init-groups -- python /in/ledger.py"
    )
    svc = _bridge_service()
    args = ["docker", "run", "--rm", "--cap-drop", "ALL", "-v", f"{tmp_path}:/in:ro"]
    for c in svc["cap_add"]:
        args += ["--cap-add", c]
    r = subprocess.run([*args, "--entrypoint", "sh", image, "-c", setup], capture_output=True, text=True)
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr
