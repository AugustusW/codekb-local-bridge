"""CodeKB's zip-upload API, called directly (used by scripts/analyze_zip.sh).

    zip_upload.py make-env TEMPLATE SECRET_FILE OUT [--concurrency N]
    zip_upload.py upload API ZIP NAME [--no-start]     prints the space id on stdout
    zip_upload.py start API SPACE_ID NAME              starts analysis of an uploaded zip

`upload` asks CodeKB for a presigned PUT URL, uploads the zip and, unless --no-start,
starts the analysis. The presigned URL names the bucket's virtual host
(codekb-files.storage.localhost, codekb-files.storage or codekb-files.host.docker.internal), which
may resolve only inside containers, so the PUT connects to 127.0.0.1 and sends the signed Host
header unchanged. The port is CODEKB_UPLOAD_PORT (the published storage port;
analyze_zip.sh sets it), else the URL's port.

Standard library only: it runs from the bridge's virtualenv or any Python 3.10+.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

# send(method, url, headers, body) -> (status, response body)
Send = Callable[[str, str, dict, bytes | None], tuple[int, bytes]]


class UploadError(Exception):
    pass


def _send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise UploadError(f"refusing non-HTTP URL: {url[:80]}")
    req = urllib.request.Request(url, data=body, method=method, headers=headers)  # noqa: S310
    # No proxies: every request goes to 127.0.0.1, and HTTP_PROXY would divert it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=300) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _detail(body: bytes) -> str:
    try:
        parsed = json.loads(body)
    except ValueError:
        return body[:300].decode("utf-8", "replace")
    if isinstance(parsed, dict) and "detail" in parsed:
        return str(parsed["detail"])
    return json.dumps(parsed)[:300]


def _post_json(send: Send, url: str, payload: dict) -> dict:
    status, body = send("POST", url, {"Content-Type": "application/json"}, json.dumps(payload).encode())
    if not 200 <= status < 300:
        raise UploadError(f"POST {url}: HTTP {status}: {_detail(body)}")
    return json.loads(body)


def request_upload_url(send: Send, api: str, name: str) -> tuple[str, str]:
    got = _post_json(send, f"{api}/spaces/upload-url", {"space_name": name, "summarize": True})
    return got["space_id"], got["upload_url"]


def put_zip(send: Send, upload_url: str, data: bytes) -> None:
    u = urllib.parse.urlsplit(upload_url)
    port = os.environ.get("CODEKB_UPLOAD_PORT") or u.port or (443 if u.scheme == "https" else 80)
    local = urllib.parse.urlunsplit((u.scheme, f"127.0.0.1:{port}", u.path, u.query, ""))
    headers = {"Host": u.netloc, "Content-Type": "application/zip"}
    status, body = send("PUT", local, headers, data)
    if status != 200:
        raise UploadError(f"upload: HTTP {status}: {_detail(body)}")


def start_analysis(send: Send, api: str, space_id: str, name: str) -> dict:
    return _post_json(
        send,
        f"{api}/spaces/upload",
        {"space_id": space_id, "space_name": name, "summarize": True},
    )


def make_env(template: str, secret_file: str, out: str, concurrency: str | None) -> None:
    if concurrency is not None and not re.fullmatch(r"[1-9][0-9]*", concurrency):
        raise UploadError(f"concurrency must be a positive integer, got {concurrency!r}")
    with open(secret_file, encoding="utf-8") as f:
        secret = f.read().strip()
    lines = []
    with open(template, encoding="utf-8") as f:
        for line in f.read().splitlines():
            if line.startswith("AWS_SECRET_ACCESS_KEY="):
                line = f"AWS_SECRET_ACCESS_KEY={secret}"
            elif concurrency is not None and line.startswith("CODEKB_SUMMARIZATION_CONCURRENCY="):
                line = f"CODEKB_SUMMARIZATION_CONCURRENCY={concurrency}"
            lines.append(line)
    if not any(x.startswith("AWS_SECRET_ACCESS_KEY=") for x in lines):
        raise UploadError(f"{template} has no AWS_SECRET_ACCESS_KEY= line to fill in")
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(out, 0o600)


def main(argv: list[str], send: Send = _send) -> int:
    try:
        if argv[:1] == ["make-env"] and len(argv) in (4, 6):
            conc = None
            if len(argv) == 6:
                if argv[4] != "--concurrency":
                    raise UploadError("expected --concurrency N")
                conc = argv[5]
            make_env(argv[1], argv[2], argv[3], conc)
            return 0
        if argv[:1] == ["upload"] and len(argv) in (4, 5):
            api, zip_path, name = argv[1:4]
            no_start = len(argv) == 5
            if no_start and argv[4] != "--no-start":
                raise UploadError(f"unknown option {argv[4]!r}")
            if not name:
                raise UploadError("space name must not be empty")
            with open(zip_path, "rb") as f:
                data = f.read()
            space_id, url = request_upload_url(send, api, name)
            print(space_id)
            sys.stdout.flush()
            try:
                put_zip(send, url, data)
            except UploadError as e:
                raise UploadError(
                    f"{e}; space {space_id} stays PENDING_UPLOAD in CodeKB and has no data"
                ) from e
            if no_start:
                cmd = " ".join(
                    shlex.quote(x)
                    for x in (sys.executable, os.path.abspath(__file__), "start", api, space_id, name)
                )
                print(f"uploaded; start it with: {cmd}", file=sys.stderr)
                return 0
            print(json.dumps(start_analysis(send, api, space_id, name)), file=sys.stderr)
            return 0
        if argv[:1] == ["start"] and len(argv) == 4:
            print(json.dumps(start_analysis(send, *argv[1:4])))
            return 0
    except UploadError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
