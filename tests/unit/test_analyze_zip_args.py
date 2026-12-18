"""scripts/analyze_zip.sh refuses bad arguments before touching Docker or the network."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "analyze_zip.sh"


def run(*args, path_env=None):
    # An empty PATH apart from bash's own builtins: any docker/curl call would fail with 127,
    # so exit code 2 shows the script stopped at argument checking.
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env={"PATH": path_env or "/nonexistent", "HOME": "/nonexistent"},
        timeout=30,
    )


@pytest.mark.parametrize("args", [(), ("only-one",), ("a", "b", "--no-start", "extra")])
def test_wrong_argument_count_is_usage_error(args):
    r = run(*args)
    assert r.returncode == 2
    assert "usage:" in r.stderr


def test_missing_zip_is_reported(tmp_path):
    r = run(str(tmp_path / "missing.zip"), "name")
    assert r.returncode == 2
    assert "no such file" in r.stderr


def test_empty_space_name_is_usage_error(tmp_path):
    z = tmp_path / "src.zip"
    z.write_bytes(b"PK")
    r = run(str(z), "")
    assert r.returncode == 2
    assert "usage:" in r.stderr


def test_unknown_third_argument_is_usage_error(tmp_path):
    z = tmp_path / "src.zip"
    z.write_bytes(b"PK")
    r = run(str(z), "name", "--start")
    assert r.returncode == 2
    assert "usage:" in r.stderr


def test_no_start_is_accepted(tmp_path):
    z = tmp_path / "src.zip"
    z.write_bytes(b"PK")
    r = run(str(z), "name", "--no-start")
    # Gets past argument checking (then fails without docker on PATH), not a usage error.
    assert r.returncode != 2
    assert "usage:" not in r.stderr


def test_scripts_are_executable():
    import os

    for name in ("analyze_zip.sh", "zip_upload.py"):
        assert os.access(SCRIPT.parent / name, os.X_OK), name


def test_script_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
