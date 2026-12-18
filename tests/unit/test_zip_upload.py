"""scripts/zip_upload.py against a fake CodeKB (no network)."""

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "zip_upload.py"
_spec = importlib.util.spec_from_file_location("zip_upload", _PATH)
zu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(zu)

API = "http://127.0.0.1:8000/api"
PRESIGNED = (
    "http://codekb-files.host.docker.internal:8333/uploads/s1/source.zip"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=abc"
)


class FakeCodeKB:
    def __init__(self, put_status=200, url_status=200, start_status=201):
        self.calls = []
        self.put_status, self.url_status, self.start_status = put_status, url_status, start_status

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), body))
        if url == f"{API}/spaces/upload-url":
            if self.url_status != 200:
                return self.url_status, b'{"detail": "Zip upload is disabled on this instance."}'
            return 200, json.dumps({"space_id": "s1", "upload_url": PRESIGNED}).encode()
        if method == "PUT":
            return self.put_status, b"<Error><Code>SignatureDoesNotMatch</Code></Error>"
        if url == f"{API}/spaces/upload":
            if self.start_status != 201:
                return self.start_status, b'{"detail": "Upload not found"}'
            return 201, b'{"space_id": "s1", "status": "SUBMITTED"}'
        return 404, b"{}"


@pytest.fixture
def zipfile(tmp_path):
    z = tmp_path / "src.zip"
    z.write_bytes(b"PK\x03\x04zip-bytes")
    return z


def test_upload_runs_three_steps_in_order(zipfile, capsys):
    fake = FakeCodeKB()
    assert zu.main(["upload", API, str(zipfile), "my app ✓"], send=fake) == 0
    (m1, u1, h1, b1), (m2, u2, h2, b2), (m3, u3, h3, b3) = fake.calls
    assert (m1, u1) == ("POST", f"{API}/spaces/upload-url")
    assert json.loads(b1) == {"space_name": "my app ✓", "summarize": True}
    assert m2 == "PUT"
    assert u2.startswith("http://127.0.0.1:8333/uploads/s1/source.zip?")
    assert "X-Amz-Signature=abc" in u2
    assert h2["Host"] == "codekb-files.host.docker.internal:8333"
    assert h2["Content-Type"] == "application/zip"
    assert b2 == zipfile.read_bytes()
    assert (m3, u3) == ("POST", f"{API}/spaces/upload")
    assert json.loads(b3) == {"space_id": "s1", "space_name": "my app ✓", "summarize": True}
    assert capsys.readouterr().out.strip() == "s1"


def test_no_start_stops_after_upload_and_says_how_to_continue(zipfile, capsys):
    fake = FakeCodeKB()
    assert zu.main(["upload", API, str(zipfile), "app", "--no-start"], send=fake) == 0
    assert [c[0] for c in fake.calls] == ["POST", "PUT"]
    out = capsys.readouterr()
    assert out.out.strip() == "s1"
    assert "zip_upload.py start" in out.err and "s1" in out.err


def test_start_subcommand_continues_an_uploaded_space(capsys):
    fake = FakeCodeKB()
    assert zu.main(["start", API, "s1", "app"], send=fake) == 0
    assert fake.calls[0][1] == f"{API}/spaces/upload"
    assert json.loads(fake.calls[0][3])["space_id"] == "s1"


def test_codekb_error_detail_is_shown(zipfile, capsys):
    fake = FakeCodeKB(url_status=403)
    assert zu.main(["upload", API, str(zipfile), "app"], send=fake) == 1
    err = capsys.readouterr().err
    assert "HTTP 403" in err and "Zip upload is disabled" in err
    assert len(fake.calls) == 1


def test_failed_put_names_the_orphan_space_and_does_not_start(zipfile, capsys):
    fake = FakeCodeKB(put_status=403)
    assert zu.main(["upload", API, str(zipfile), "app"], send=fake) == 1
    assert [c[0] for c in fake.calls] == ["POST", "PUT"]
    out = capsys.readouterr()
    assert out.out.strip() == "s1"
    assert "s1 stays PENDING_UPLOAD" in out.err and "SignatureDoesNotMatch" in out.err


def test_failed_start_is_an_error(zipfile, capsys):
    fake = FakeCodeKB(start_status=404)
    assert zu.main(["upload", API, str(zipfile), "app"], send=fake) == 1
    assert "Upload not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["upload", API, "z", ""], 1),
        (["upload", API, "z", "n", "--start"], 1),
        (["start", API], 2),
        ([], 2),
    ],
)
def test_bad_arguments(argv, code, tmp_path, capsys):
    z = tmp_path / "z"
    z.write_bytes(b"PK")
    argv = [str(z) if a == "z" else a for a in argv]
    fake = FakeCodeKB()
    assert zu.main(argv, send=fake) == code
    assert fake.calls == []


def test_make_env_replaces_secret_and_concurrency_with_mode_600(tmp_path):
    tpl = tmp_path / "t.env"
    tpl.write_text("AWS_SECRET_ACCESS_KEY=placeholder\nCODEKB_SUMMARIZATION_CONCURRENCY=2\nX=1\n")
    sec = tmp_path / "s"
    sec.write_text("a|b&c\\d\n")
    out = tmp_path / "o.env"
    assert zu.main(["make-env", str(tpl), str(sec), str(out), "--concurrency", "8"]) == 0
    assert out.read_text().splitlines() == [
        "AWS_SECRET_ACCESS_KEY=a|b&c\\d",
        "CODEKB_SUMMARIZATION_CONCURRENCY=8",
        "X=1",
    ]
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


@pytest.mark.parametrize("bad", ["", "abc", "4; rm -rf /", "0", "-1", "\u00b2", "08x"])
def test_make_env_rejects_bad_concurrency(tmp_path, bad, capsys):
    tpl = tmp_path / "t.env"
    tpl.write_text("CODEKB_SUMMARIZATION_CONCURRENCY=2\n")
    sec = tmp_path / "s"
    sec.write_text("x")
    out = tmp_path / "o.env"
    assert zu.main(["make-env", str(tpl), str(sec), str(out), "--concurrency", bad]) == 1
    assert not out.exists()


def test_real_send_keeps_the_signed_host_header():
    """urllib must send the presigned URL's Host, not 127.0.0.1, or SigV4 fails."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_PUT(self):
            seen["host"] = self.headers["Host"]
            seen["ctype"] = self.headers["Content-Type"]
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            seen["path"] = self.path
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.handle_request)
    t.start()
    try:
        url = f"http://codekb-files.host.docker.internal:{port}/uploads/s1/source.zip?X-Amz-Signature=abc"
        zu.put_zip(zu._send, url, b"PKdata")
    finally:
        t.join(5)
        srv.server_close()
    assert seen["host"] == f"codekb-files.host.docker.internal:{port}"
    assert seen["ctype"] == "application/zip"
    assert seen["body"] == b"PKdata"
    assert seen["path"] == "/uploads/s1/source.zip?X-Amz-Signature=abc"


def test_make_env_without_concurrency_keeps_template_value(tmp_path):
    tpl = tmp_path / "t.env"
    tpl.write_text("AWS_SECRET_ACCESS_KEY=p\nCODEKB_SUMMARIZATION_CONCURRENCY=2\n")
    sec = tmp_path / "s"
    sec.write_text("k")
    out = tmp_path / "o.env"
    assert zu.main(["make-env", str(tpl), str(sec), str(out)]) == 0
    assert out.read_text() == "AWS_SECRET_ACCESS_KEY=k\nCODEKB_SUMMARIZATION_CONCURRENCY=2\n"


def test_make_env_without_secret_line_fails(tmp_path, capsys):
    tpl = tmp_path / "t.env"
    tpl.write_text("X=1\n")
    sec = tmp_path / "s"
    sec.write_text("k")
    out = tmp_path / "o.env"
    assert zu.main(["make-env", str(tpl), str(sec), str(out)]) == 1
    assert "AWS_SECRET_ACCESS_KEY" in capsys.readouterr().err
    assert not out.exists()


def test_no_start_hint_is_a_runnable_quoted_command(zipfile, capsys):
    import shlex

    assert zu.main(["upload", API, str(zipfile), "it's mine", "--no-start"], send=FakeCodeKB()) == 0
    hint = capsys.readouterr().err.split("start it with: ", 1)[1].strip()
    argv = shlex.split(hint)
    assert argv[1].endswith("zip_upload.py")
    assert argv[2:] == ["start", API, "s1", "it's mine"]


def test_put_goes_to_the_published_storage_port(monkeypatch):
    """With service names the presigned URL carries the container port (8333); the host side
    must use the published STORAGE_PORT, which analyze_zip.sh passes as CODEKB_UPLOAD_PORT."""
    calls = []

    def send(method, url, headers, data):
        calls.append((url, headers["Host"]))
        return 200, b""

    monkeypatch.setenv("CODEKB_UPLOAD_PORT", "18333")
    zu.put_zip(send, "http://codekb-files.storage:8333/uploads/s1/source.zip?X=1", b"PK")
    assert calls == [("http://127.0.0.1:18333/uploads/s1/source.zip?X=1", "codekb-files.storage:8333")]


def test_put_uses_the_url_port_without_override(monkeypatch):
    calls = []
    monkeypatch.delenv("CODEKB_UPLOAD_PORT", raising=False)
    zu.put_zip(lambda m, u, h, d: (calls.append(u), (200, b""))[1], "http://b.storage:8333/k?X=1", b"PK")
    assert calls == ["http://127.0.0.1:8333/k?X=1"]
