"""What the published files use must be published too: a missing script breaks users, not our CI."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = ROOT / ".publish-allowlist"  # itself not published
pytestmark = pytest.mark.skipif(not ALLOWLIST.exists(), reason="only in the development repository")
USED = r"(?:scripts|gitea|tests|examples|compat)/[\w./-]*\w|compose[\w.]*\.yaml"


def _published(path: str) -> bool:
    lines = [ln.strip() for ln in ALLOWLIST.read_text().splitlines()]
    entries = [ln for ln in lines if ln and not ln.startswith("#")]
    return any(path.startswith(e) if e.endswith("/") else path == e for e in entries)


def _used() -> set[tuple[str, str]]:
    files = [*ROOT.glob("scripts/*.sh"), *ROOT.glob("scripts/*.py"), *ROOT.glob("compose*.yaml")]
    names = [n for n in (str(f.relative_to(ROOT)) for f in files) if _published(n)]
    return {(n, u) for n in names for u in re.findall(USED, (ROOT / n).read_text()) if (ROOT / u).is_file()}


def test_everything_used_is_in_git():
    """A file that .gitignore hides exists here and passes every other test, but no user gets it."""
    cmd = ["git", "-c", "safe.directory=*", "ls-files"]
    tracked = set(subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True).stdout.split())
    assert "compose.yaml" in tracked
    assert sorted(u for u in _used() if u[1] not in tracked) == []


def test_everything_used_is_published():
    used = _used()
    assert ("scripts/init_storage.sh", "scripts/gitea_cert.sh") in used
    assert any(u.startswith("gitea/") for _, u in used)
    assert sorted(u for u in used if not _published(u[1])) == []
    assert [f.name for f in ROOT.glob("compose*.yaml") if not _published(f.name)] == []
