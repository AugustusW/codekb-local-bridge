"""Checks compose.gitea.yaml's nginx with a fake Gitea: what gets through, and what does not.

    python3 tests/gitea_proxy_check.py [REPOSITORY]

Needs Docker. Starts only the proxy and one helper container, in a compose project of its own, and
removes them at the end. ci_stack_check.sh runs this too. Standard library only.
"""

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()

# Runs inside the helper container: the fake Gitea (http 3000, https 3443) and the client.
INSIDE = r'''
import http.server, socket, ssl, sys, threading
MODE, TOKEN = sys.argv[1:3]
seen = []

class H(http.server.BaseHTTPRequestHandler):
    def any(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        seen.append((self.command, self.path, dict(self.headers.items())))
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = any
    def log_message(self, *a): pass

def listen(port, tls):
    s = http.server.ThreadingHTTPServer(("", port), H)
    if tls:
        c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain("/t/up.crt", "/t/up.key")
        s.socket = c.wrap_socket(s.socket, server_side=True)
    threading.Thread(target=s.serve_forever, daemon=True).start()
listen(3000, False); listen(3443, True)

def send(port, method, target, headers=(), body=b""):
    """Raw bytes: an HTTP library would tidy the path up."""
    s = socket.create_connection(("gitea.internal", port), timeout=20)
    if port == 443:
        s = ssl.create_default_context(cafile="/t/proxy.crt").wrap_socket(s, server_hostname="gitea.internal")
    lines = [f"{method} {target} HTTP/1.1", "Host: gitea.internal", "Connection: close", f"Content-Length: {len(body)}"]
    lines += [f"{k}: {v}" for k, v in headers]
    s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
    data = b""
    while chunk := s.recv(65536): data += chunk
    return int(data.split(b" ", 2)[1])

bad = []
def check(name, ok, detail=""):
    if not ok: bad.append(name); print("FAIL", name, detail)

if MODE != "full":
    status = send(80, "GET", "/api/v3/user", [("Authorization", "Bearer " + TOKEN)])
    check(MODE, (status, len(seen)) == ((200, 1) if MODE == "reaches" else (502, 0)), (status, seen))
    sys.exit(bool(bad))

USER, REPO = "/api/v1/user", "/api/v1/repos/me/my.repo-1"
for target, want in [
    ("/api/v3/user", USER), ("/api/v4/user", USER), ("/rest/api/1.0/inbox/pull-requests/count", USER),
    ("/api/v3/repos/me/my.repo-1", REPO), ("/api/v4/projects/me%2Fmy.repo-1", REPO),
    ("/api/v4/projects/me%2fmy.repo-1", REPO), ("/rest/api/1.0/projects/me/repos/my.repo-1", REPO),
]:
    seen.clear(); status = send(80, "GET", target)
    check("allowed " + target, status == 200 and [(m, p) for m, p, _ in seen] == [("GET", want)], (status, seen))

REFS, PACK = "/me/my.repo-1.git/info/refs?service=git-upload-pack", "/me/my.repo-1.git/git-upload-pack"
for method, target, body in [("GET", REFS, b""), ("POST", PACK, b"x" * 3_000_000), ("GET", REFS.replace(".git/", "/"), b"")]:
    seen.clear(); status = send(443, method, target, body=body)
    check("allowed " + target, status == 200 and [(m, p) for m, p, _ in seen] == [(method, target)], (status, seen[:1]))

def auth(*headers):
    seen.clear(); send(80, "GET", "/api/v4/user", headers)
    return {k.lower(): v for k, v in seen[0][2].items()}
check("private token", auth(("PRIVATE-TOKEN", TOKEN)).get("authorization") == "token " + TOKEN)
check("bearer kept", auth(("Authorization", "Bearer " + TOKEN)).get("authorization") == "Bearer " + TOKEN)
check("no token", "authorization" not in auth())
got = auth(("X-WEBAUTH-USER", "admin"), ("X-WEBAUTH-EMAIL", "a@b"), ("X-HTTP-Method-Override", "DELETE"))
check("dangerous headers", not [k for k in got if k.startswith(("x-webauth", "x-http-method"))], got)
seen.clear(); send(443, "GET", REFS, [("Authorization", "Basic abc"), ("X-WEBAUTH-USER", "admin")])
got = {k.lower(): v for k, v in seen[0][2].items()}
check("git headers", got.get("authorization") == "Basic abc" and "x-webauth-user" not in got, got)

refused = [(80, "GET", t) for t in [
    "/", "/api/v1/user", "/api/v3/user/", "/api/v3//user", "//api/v3/user", "/api/v3/user?access_token=" + TOKEN,
    "/api/v3/users", "/api/v3/repos/me", "/api/v3/repos/me/r/contents", "/api/v3/repos/../user", "/api/v3/repos/me/..",
    "/api/v3/repos/%2e%2e/admin", "/api/v3/repos/me/%2e%2e", "/api/v3/repos/me/r%2Fkeys", "/api/v3/repos/me/r;x",
    "/api/v4/projects/me/r", "/api/v4/projects/me%252Fr", "/api/v4/projects/me%2Fr%2Fkeys", "/api/v4/projects/..%2F..",
    "/api/v4/projects/me%2F..", "/api/v4/projects/1", "/api/v3/repos/me/.r", "/api/v3/repos/.me/r",
    "/api/v4/projects/me%2F.r", "/rest/api/1.0/projects/.me/repos/r", "/rest/api/1.0/projects/me/repos/r/browse",
    "/x/../api/v3/user", "/%61pi/v3/user", REFS, PACK]]
refused += [(80, m, "/api/v3/user") for m in ("POST", "PUT", "DELETE", "PATCH", "HEAD")]
refused += [(443, "GET", t) for t in [
    "/", "/api/v3/user", "/api/v4/user", "/me/r/info/refs", "/me/r/info/refs?service=git-receive-pack",
    "/me/r/info/refs?service=git-upload-pack&service=git-receive-pack", "/me/r/info/refs?x=1&service=git-upload-pack",
    "/me/r/info/refs?service=git-receive-pack&service=git-upload-pack", "/me//r/info/refs?service=git-upload-pack",
    "/me%2Fr/info/refs?service=git-upload-pack", "/../r/info/refs?service=git-upload-pack",
    "/me/../info/refs?service=git-upload-pack", "/me/%2e%2e/info/refs?service=git-upload-pack",
    "/me/.r/info/refs?service=git-upload-pack", "/me/r/HEAD", "/me/r/git-upload-pack", "/me/r/raw/branch/main/x"]]
refused += [(443, "POST", "/me/r/git-receive-pack"), (443, "POST", REFS), (443, "PUT", PACK), (443, "POST", PACK + "?a=1"),
            (443, "POST", "/me/r/info/lfs/objects/batch")]
for port, method, target in refused:
    seen.clear(); status = send(port, method, target)
    check(f"refused {port} {method} {target}", status in (400, 404, 405) and not seen, (status, seen))
print(f"{len(refused)} refused requests checked")
sys.exit(bool(bad))
'''

project = f"codekb-gtcheck-{os.getpid()}"
helper = f"{project}-helper"
work = Path(tempfile.mkdtemp(prefix="codekb-gtcheck."))
repo, certs = work / "repo", work / "secrets"
env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "GITEA_", "BRIDGE_"))}
env |= {
    "COMPOSE_PROJECT_NAME": project,
    "COMPOSE_FILE": os.pathsep.join(("compose.yaml", "compose.gitea.yaml")),
    "BRIDGE_SECRETS_DIR": str(certs),
}
failures = []


def sh(*cmd: str, check: bool = True, **extra: str) -> subprocess.CompletedProcess:
    r = subprocess.run(
        cmd, cwd=repo, env={**env, **extra}, text=True, stdin=-3, stdout=-1, stderr=-2, timeout=300
    )
    if check and r.returncode:
        raise SystemExit(f"{' '.join(cmd)[:200]} failed:\n{r.stdout[-3000:]}")
    return r


def report(name: str, ok: bool, detail: str = "") -> None:
    print("PASS" if ok else "FAIL", name, "" if ok else detail[-1500:], flush=True)
    if not ok:
        failures.append(name)


def start_proxy(**extra: str) -> None:
    up = ("docker", "compose", "up", "-d", "--wait", "--force-recreate", "gitea-proxy")
    r = sh(*up, check=False, **extra)
    if r.returncode:
        logs = sh("docker", "compose", "logs", "--no-color", "gitea-proxy", check=False, **extra).stdout
        raise SystemExit(f"the proxy did not start:\n{r.stdout[-800:]}\n{logs[-2000:]}")


def inside(mode: str, token: str = "-") -> subprocess.CompletedProcess:
    return sh("docker", "exec", helper, "python3", "/t/inside.py", mode, token, check=False)


try:
    repo.mkdir()
    for f in ("compose.yaml", "compose.gitea.yaml", "Dockerfile"):
        shutil.copy(ROOT / f, repo / f)
    shutil.copytree(ROOT / "gitea", repo / "gitea")
    shutil.copy(ROOT / "examples" / "bridge.env.example", repo / ".env.bridge")
    shutil.copy(ROOT / "examples" / "codekb.env.example", repo / "codekb.env")
    certs.mkdir()
    sh("bash", str(ROOT / "scripts" / "gitea_cert.sh"), str(certs))
    t = work / "t"
    t.mkdir()
    (t / "inside.py").write_text(INSIDE)
    shutil.copy(certs / "gitea_proxy.crt", t / "proxy.crt")
    (t / "c").write_text(
        "[req]\ndistinguished_name=n\nprompt=no\n[n]\nCN=fake-gitea\n[e]\nsubjectAltName=DNS:fake-gitea\n"
    )
    new = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "9", "-config", str(t / "c")]
    sh(*new, "-extensions", "e", "-keyout", str(t / "up.key"), "-out", str(t / "up.crt"))
    (t / "up.key").chmod(0o644)

    plain = {"GITEA_URL": "http://fake-gitea:3000"}
    sh("docker", "compose", "create", "gitea-proxy", **plain)
    image = next(
        ln.split()[1] for ln in (ROOT / "Dockerfile").read_text().splitlines() if ln.startswith("FROM ")
    )
    where = ["--network", f"{project}_front", "--network-alias", "fake-gitea", "-v", f"{t}:/t:ro"]
    sh("docker", "run", "-d", "--name", helper, *where, "--entrypoint", "sleep", image, "3600")

    start_proxy(**plain)
    token = "made-up-" + secrets.token_hex(12)
    r = inside("full", token)
    report("requests", r.returncode == 0, r.stdout)
    logs = sh("docker", "compose", "logs", "--no-color", "gitea-proxy", **plain).stdout
    report(
        "log has requests but no token or query",
        "/api/v3/user" in logs
        and token not in logs
        and "service=" not in logs
        and "access_token" not in logs,
        logs,
    )

    start_proxy(GITEA_URL="http://fake-gitea:3000/")
    report("one trailing slash is accepted", inside("reaches").returncode == 0)
    secure = {"GITEA_URL": "https://fake-gitea:3443"}
    start_proxy(**secure)
    r = inside("unverified")
    report("https Gitea with an unknown certificate is refused", r.returncode == 0, r.stdout)
    start_proxy(**secure, GITEA_CA_FILE=str(t / "up.crt"))
    r = inside("reaches")
    report("https Gitea with GITEA_CA_FILE works", r.returncode == 0, r.stdout)

    start_proxy(GITEA_URL="http://fake-gitea:3999")
    r = inside("down", token)
    report("a stopped Gitea gives 502 and does not stop the proxy", r.returncode == 0, r.stdout)
    logs = sh("docker", "compose", "logs", "--no-color", "gitea-proxy", **plain).stdout
    report("the error log names the request but no token", "refused" in logs and token not in logs, logs)

    for url in (
        "",
        "fake-gitea:3000",
        "http://fake-gitea:3000/sub",
        "http://u:p@fake-gitea:3000",
        "http://no-such-host.invalid:3000",
        "https://192.0.2.1:3443",
        "http://fake-gitea:3000; return 200",
    ):
        # `-e` sets it in the container: compose replaces an empty GITEA_URL with the default.
        began = time.monotonic()
        r = sh(
            "docker",
            "compose",
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "-e",
            f"GITEA_URL={url}",
            "gitea-proxy",
            "nginx",
            "-t",
            check=False,
        )
        ok = r.returncode != 0 and "GITEA_URL" in r.stdout and time.monotonic() - began < 60
        report(f"GITEA_URL={url!r} is refused by name", ok, r.stdout)
finally:
    if repo.exists():
        subprocess.run(["docker", "rm", "-f", helper], capture_output=True)
        sh("docker", "compose", "down", "-v", "--remove-orphans", check=False)
    shutil.rmtree(work, ignore_errors=True)

sys.exit(f"{len(failures)} failed: {failures}" if failures else 0)
