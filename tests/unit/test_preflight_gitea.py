"""preflight's check of compose.gitea.yaml: every way to get it wrong has its own message."""

import http.server
import importlib.util
import subprocess
import threading
import time
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PATHS = {
    "GITHUB": "/api/v3/user",
    "GITLAB": "/api/v4/user",
    "BITBUCKET": "/rest/api/1.0/inbox/pull-requests/count",
}


@pytest.fixture
def pf(monkeypatch):
    spec = importlib.util.spec_from_file_location("preflight_gitea", ROOT / "scripts" / "preflight.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for k, v in {
        "CODEKB_BITBUCKET_CUSTOM_HOST": "http://gitea.internal",
        "CODEKB_GIT_CREDENTIALS_PROVIDERS": "github,bitbucket",
        "CODEKB_ALLOWED_GIT_HOSTS": "github.com, gitea.internal",
        "CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES": "true",
        "CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN": "arn",
    }.items():
        monkeypatch.setenv(k, v)
    for k in ("CODEKB_GITHUB_CUSTOM_HOST", "CODEKB_GITLAB_CUSTOM_HOST"):
        monkeypatch.delenv(k, raising=False)
    module.asked = []
    monkeypatch.setattr(module, "http_status", lambda url: module.asked.append(url) or 401)
    monkeypatch.setattr(module, "certificate_days", lambda: 3000)
    monkeypatch.setattr(module, "git_ls_remote", lambda: "fatal: could not read Username for 'https://x'")
    return module


def out(pf, capsys) -> str:
    pf.check_gitea()
    return capsys.readouterr().out


def test_silent_when_not_used(pf, monkeypatch, capsys):
    monkeypatch.setenv("CODEKB_BITBUCKET_CUSTOM_HOST", "https://bitbucket.example.com")
    assert out(pf, capsys) == ""


@pytest.mark.parametrize("slot", PATHS)
def test_pass_asks_the_path_of_the_chosen_service(pf, monkeypatch, capsys, slot):
    monkeypatch.delenv("CODEKB_BITBUCKET_CUSTOM_HOST")
    monkeypatch.setenv(f"CODEKB_{slot}_CUSTOM_HOST", "http://gitea.internal/")
    monkeypatch.setenv("CODEKB_GIT_CREDENTIALS_PROVIDERS", slot.lower())
    text = out(pf, capsys)
    assert "PASS  Gitea" in text and "FAIL" not in text and slot.lower() in text.lower()
    assert pf.asked == ["http://gitea.internal" + PATHS[slot]]
    assert "NOTE  Gitea: private addresses are allowed for every host in" in text
    assert "github.com" in text


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"CODEKB_ALLOWED_GIT_HOSTS": "github.com"}, "add gitea.internal to CODEKB_ALLOWED_GIT_HOSTS"),
        ({"CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES": "false"}, "CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES=true"),
        ({"CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES": ""}, "CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES=true"),
        ({"CODEKB_GIT_CREDENTIALS_PROVIDERS": ""}, "add bitbucket to CODEKB_GIT_CREDENTIALS_PROVIDERS"),
        ({"CODEKB_GIT_CREDENTIALS_PROVIDERS": "github"}, "add bitbucket to CODEKB_GIT_CREDENTIALS_PROVIDERS"),
        ({"CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN": ""}, "compose.kms.yaml"),
        ({"CODEKB_BITBUCKET_CUSTOM_HOST": "https://gitea.internal"}, "must be http://gitea.internal"),
        ({"CODEKB_BITBUCKET_CUSTOM_HOST": "http://gitea.internal:3000"}, "must be http://gitea.internal"),
        ({"CODEKB_GITLAB_CUSTOM_HOST": "http://gitea.internal"}, "only one"),
    ],
)
def test_wrong_setting_is_named_before_any_request(pf, monkeypatch, capsys, change, expected):
    for k, v in change.items():
        monkeypatch.setenv(k, v)
    text = out(pf, capsys)
    assert "FAIL" in text and expected in text and pf.asked == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (502, "GITEA_URL"),
        (502, "GITEA_CA_FILE"),  # nginx answers 502 for a certificate it does not trust, too
        (504, "GITEA_URL"),
        (404, "not a Gitea"),
        (200, "HTTP 200"),
        (302, "redirects"),
        (308, "redirects"),
    ],
)
def test_unexpected_answer(pf, monkeypatch, capsys, status, expected):
    monkeypatch.setattr(pf, "http_status", lambda url: status)
    text = out(pf, capsys)
    assert "FAIL" in text and expected in text


def test_redirect_is_reported_not_followed(pf):
    """Followed, it would leave the proxy and blame the wrong thing."""
    spec = importlib.util.spec_from_file_location("preflight_plain", ROOT / "scripts" / "preflight.py")
    plain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plain)
    asked = []

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *a):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Redirect) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        assert plain.http_status(f"http://127.0.0.1:{server.server_port}/user") == 302
        server.shutdown()
    assert asked == ["/user"]


def test_proxy_not_running(pf, monkeypatch, capsys):
    def refuse(url):
        raise urllib.error.URLError("no such host")

    monkeypatch.setattr(pf, "http_status", refuse)
    text = out(pf, capsys)
    assert "FAIL" in text and "compose.gitea.yaml" in text


@pytest.mark.parametrize(
    "answer",
    [
        "fatal: unable to access 'https://gitea.internal/': SSL certificate problem: self-signed certificate",
        "warning: unable to access '/etc/gitea-proxy/gitconfig': Permission denied",
        "fatal: something new",
        "",
    ],
)
def test_git_must_get_as_far_as_gitea(pf, monkeypatch, capsys, answer):
    monkeypatch.setattr(pf, "git_ls_remote", lambda: answer)
    text = out(pf, capsys)
    assert "FAIL" in text and "scripts/init_storage.sh" in text


def test_certificate_problems(pf, monkeypatch, capsys):
    monkeypatch.setattr(pf, "certificate_days", lambda: 12)
    text = out(pf, capsys)
    assert "FAIL" not in text and "12 days" in text and "scripts/init_storage.sh" in text

    def bad():
        raise OSError("certificate verify failed")

    monkeypatch.setattr(pf, "certificate_days", bad)
    text = out(pf, capsys)
    assert "FAIL" in text and "scripts/init_storage.sh" in text


def test_days_left_come_from_the_certificate(pf):
    then = time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(time.time() + 40.5 * 86400))
    assert pf.days_until(then) == 40


def test_preflight_sh_mounts_what_codekb_gets(tmp_path):
    """CodeKB's container gets these from compose.gitea.yaml; preflight starts its own container."""
    (tmp_path / "docker").write_text('#!/bin/sh\ncase "$1" in run) shift; echo "RUN $*";; esac\n')
    (tmp_path / "docker").chmod(0o755)
    base = "CODEKB_S3_BUCKET=b\n"
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for f in ("gitea_proxy.crt", "gitea_proxy.gitconfig"):
        (secrets / f).write_text("x")
    for setting, used in (
        ("CODEKB_GITLAB_CUSTOM_HOST=http://gitea.internal\n", True),
        ("CODEKB_GITLAB_CUSTOM_HOST=https://gitlab.example.com\n", False),
        ("# CODEKB_BITBUCKET_CUSTOM_HOST=http://gitea.internal\n", False),
    ):
        (tmp_path / "e").write_text(base + setting)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "HOME": str(tmp_path)}
        env |= {"BRIDGE_NETWORK": "n", "BRIDGE_SECRETS_DIR": str(secrets)}
        cmd = ["bash", str(ROOT / "scripts" / "preflight.sh"), str(tmp_path / "e")]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert (f"{secrets}/gitea_proxy.crt:/etc/gitea-proxy/tls.crt:ro" in r.stdout) is used
        assert (f"{secrets}/gitea_proxy.gitconfig:/etc/gitea-proxy/gitconfig:ro" in r.stdout) is used
        assert ("GIT_CONFIG_GLOBAL=/etc/gitea-proxy/gitconfig" in r.stdout) is used
        assert "gitea_proxy.key" not in r.stdout
    (secrets / "gitea_proxy.crt").unlink()
    (tmp_path / "e").write_text(base + "CODEKB_GITLAB_CUSTOM_HOST=http://gitea.internal\n")
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "init_storage.sh" in r.stderr and "RUN" not in r.stdout
