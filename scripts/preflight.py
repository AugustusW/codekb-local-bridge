"""Runs inside the CodeKB image with CodeKB's own env file, before a space is created.

Checks: the model endpoint (an embedding), that CODEKB_BEDROCK_MODEL_ID is allowed by the
bridge (a request the bridge refuses before any model call), the vector index (and that its
dimension matches the embeddings), and the file store (write, read, 412 on a wrong IfMatch).

Each check uses boto3 the way CodeKB does (endpoint overrides from AWS_ENDPOINT_URL_*, the same
credentials, CodeKB's virtual-hosted S3 addressing), so a pass means CodeKB's own calls will
reach the bridge and the storage. No Claude call is made: the model check is an embedding,
which the bridge serves from Ollama.

Why: CodeKB writes vectors only after it has summarised everything, so a broken vector
endpoint is otherwise found after the model tokens are spent.

  python3 preflight.py          (exit 0 = all pass, 1 = a check failed)
"""

import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError

# CodeKB v1.2.1 hard-codes this (storage.s3_vectors.embedding_model, no env override).
EMBED_MODEL_ID = "amazon.titan-embed-text-v2:0"
RETRY = Config(retries={"max_attempts": 1}, connect_timeout=5, read_timeout=60)
# Credential refusals. The endpoint variable is checked first, so these come from the configured
# endpoint (bridge: InvalidSignatureException; SeaweedFS: SignatureDoesNotMatch/InvalidAccessKeyId).
KEY_REFUSALS = {
    "InvalidSignatureException",
    "SignatureDoesNotMatch",
    "InvalidAccessKeyId",
    "UnrecognizedClientException",
    "InvalidClientTokenId",
}

failures: list[str] = []


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


def region(var: str) -> str:
    """CodeKB passes each client's region from its own setting (botocore in the image does not
    read AWS_REGION), defaulting to us-east-1 like its default.yaml."""
    return env(var) or env("AWS_DEFAULT_REGION") or "us-east-1"


def report(name: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
    if not ok:
        failures.append(name)


def explain(e: Exception) -> str:
    if isinstance(e, EndpointConnectionError):
        return f"cannot connect ({e}); is the stack running and is the endpoint host right?"
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        message = e.response.get("Error", {}).get("Message", "")
        if code in KEY_REFUSALS or "security token" in message.lower():
            return (
                f"credentials refused ({code}); AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY must match "
                "the bridge's key pair (and the storage's identities file)"
            )
        return f"{code}: {message}"
    return f"{type(e).__name__}: {e}"


def check_override(var: str, name: str) -> bool:
    if not env(var):
        report(name, False, f"{var} is not set, so CodeKB would call real AWS")
        return False
    return True


def check_model() -> int | None:
    """Returns the embedding dimension on success."""
    name = "model endpoint (embedding)"
    if not check_override("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", name):
        return None
    client = boto3.client("bedrock-runtime", config=RETRY, region_name=region("CODEKB_BEDROCK_REGION"))
    try:
        r = client.invoke_model(
            modelId=EMBED_MODEL_ID,
            body=json.dumps({"inputText": "preflight"}),
            contentType="application/json",
        )
        vector = json.loads(r["body"].read())["embedding"]
        report(name, True, f"{len(vector)} dimensions from {env('AWS_ENDPOINT_URL_BEDROCK_RUNTIME')}")
        return len(vector)
    except (BotoCoreError, ClientError, KeyError, ValueError) as e:
        report(name, False, explain(e))
        return None


WORKLOAD_MODELS = tuple(
    f"CODEKB_{w}_MODEL_ID" for w in ("SUMMARIZATION", "BUSINESS_CONTEXT", "CHAT", "OVERVIEW")
)


def check_model_map() -> None:
    """Every model CodeKB is set to use must be allowed by the bridge (BRIDGE_MODEL_MAP)."""
    name = "model ID allowed (BRIDGE_MODEL_MAP)"
    if not env("CODEKB_BEDROCK_MODEL_ID"):
        report(name, False, "CODEKB_BEDROCK_MODEL_ID is not set")
        return
    if not env("AWS_ENDPOINT_URL_BEDROCK_RUNTIME"):
        return  # already reported by the model endpoint check
    for model_id in dict.fromkeys(filter(None, map(env, ("CODEKB_BEDROCK_MODEL_ID", *WORKLOAD_MODELS)))):
        probe_model(name, model_id)


def probe_model(name: str, model_id: str) -> None:
    """Sends the model ID with no max_tokens: the bridge checks the allowlist, then refuses the
    missing max_tokens before reserving budget or calling the model, so no tokens are spent."""
    client = boto3.client("bedrock-runtime", config=RETRY, region_name=region("CODEKB_BEDROCK_REGION"))
    try:
        client.invoke_model(
            modelId=model_id,
            body=json.dumps({"anthropic_version": "bedrock-2023-05-31", "messages": []}),
            contentType="application/json",
        )
        report(name, False, "the probe without max_tokens was accepted; is this endpoint the bridge?")
    except ClientError as e:
        message = e.response.get("Error", {}).get("Message", "")
        # "Model not allowed" first: a refused model ID could itself contain "max_tokens".
        if "Model not allowed" in message:
            report(
                name, False, f"{model_id} is not a key in BRIDGE_MODEL_MAP; every call to it would get 400"
            )
        elif "inputText" in message:
            report(name, False, f"{model_id} is an embedding model ID; CodeKB needs a Claude model here")
        elif "max_tokens" in message:
            report(name, True, f"{model_id} is allowed")
        else:
            report(name, False, explain(e))
    except BotoCoreError as e:
        report(name, False, explain(e))


def check_vectors(embed_dim: int | None = None) -> None:
    name = "vector endpoint (S3 Vectors)"
    if not check_override("AWS_ENDPOINT_URL_S3VECTORS", name):
        return
    bucket, index = env("CODEKB_S3_VECTORS_BUCKET"), env("CODEKB_S3_VECTORS_INDEX") or "codekb-index"
    if not bucket:
        report(name, False, "CODEKB_S3_VECTORS_BUCKET is not set")
        return
    client = boto3.client("s3vectors", config=RETRY, region_name=region("CODEKB_S3_VECTORS_REGION"))
    try:
        r = client.get_index(vectorBucketName=bucket, indexName=index)
        dim = r.get("index", {}).get("dimension")
        if embed_dim is not None and dim != embed_dim:
            report(name, False, f"index has {dim} dimensions but embeddings have {embed_dim}")
        else:
            report(name, True, f"index {bucket}/{index} exists, {dim} dimensions")
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "NotFoundException":
            report(
                name,
                False,
                f"{bucket}/{index} not found; CODEKB_S3_VECTORS_BUCKET/_INDEX must equal "
                "BRIDGE_VECTOR_BUCKET/_INDEX",
            )
        else:
            report(name, False, explain(e))
    except BotoCoreError as e:
        report(name, False, explain(e))


def check_files() -> None:
    name = "file storage (S3)"
    if not check_override("AWS_ENDPOINT_URL_S3", name):
        return
    bucket = env("CODEKB_S3_BUCKET")
    if not bucket:
        report(name, False, "CODEKB_S3_BUCKET is not set")
        return
    # The addressing CodeKB's knowledge base manager pins (virtual-hosted: bucket in the host).
    cfg = RETRY.merge(Config(s3={"addressing_style": "virtual"}))
    client = boto3.client("s3", config=cfg, region_name=region("CODEKB_S3_REGION"))
    key = f"_preflight/{uuid.uuid4().hex}"
    try:
        put = client.put_object(Bucket=bucket, Key=key, Body=b"preflight")
        if client.get_object(Bucket=bucket, Key=key)["Body"].read() != b"preflight":
            report(name, False, "read back different bytes")
            return
        try:
            client.put_object(Bucket=bucket, Key=key, Body=b"x", IfMatch='"0000"')
            report(name, False, "a write with a wrong IfMatch was accepted; CodeKB's job locking needs 412")
            return
        except ClientError as e:
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                report(name, False, f"wrong IfMatch gave {explain(e)}, expected 412")
                return
        report(name, True, f"write, read, conditional write (412) on {bucket}; etag {put['ETag']}")
    except (BotoCoreError, ClientError) as e:
        detail = explain(e)
        if isinstance(e, EndpointConnectionError):
            detail += (
                f" CodeKB puts the bucket in the host name ({bucket}.<endpoint host>): with "
                f"http://storage.localhost:8333 the storage service needs the network alias "
                f"{bucket}.storage.localhost in compose.yaml; with host.docker.internal, start CodeKB with "
                f"--add-host {bucket}.host.docker.internal:host-gateway"
            )
        report(name, False, detail)
    finally:
        try:
            client.delete_object(Bucket=bucket, Key=key)
        except (BotoCoreError, ClientError) as e:
            print(f"WARN  could not delete s3://{bucket}/{key}: {explain(e)}")


def check_web_upload() -> None:
    """Says whether zip upload on CodeKB's web page can work. Never a failure: analyze_zip.sh and
    Git URLs do not need it."""
    name = "zip upload on the web page"
    url = urlsplit(env("AWS_ENDPOINT_URL_S3"))
    host = url.hostname or ""
    origin = f"{url.scheme}://{env('CODEKB_S3_BUCKET')}.{url.netloc}".lower()
    directives = [d.split() for d in env("CODEKB_SECURITY_CSP").split(";")]
    sources = next((d[1:] for d in directives if d and d[0].lower() == "connect-src"), [])
    allowed = [s.lower().rstrip("/") for s in sources]
    if not host.endswith(".localhost"):
        why = (
            f"it needs AWS_ENDPOINT_URL_S3=http://storage.localhost:8333, a name both the browser and "
            f"the containers can find (now: {host or 'not set'})"
        )
    elif origin not in allowed:
        why = f"the browser will block it; CODEKB_SECURITY_CSP needs {origin} in connect-src"
    else:
        print(f"PASS  {name}: {origin} is allowed")
        return
    print(f"NOTE  {name}: off, {why} (see examples/codekb.env.example)")


def check_git_tokens() -> None:
    """CodeKB seals saved Git tokens with KMS data keys: wrap and unwrap one the way it does."""
    name = "Git tokens (KMS)"
    arn = env("CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN")
    if not arn:
        print(f"NOTE  {name}: off, only public repositories can be read by URL (see compose.kms.yaml)")
        return
    if not check_override("AWS_ENDPOINT_URL_KMS", name):
        return
    client = boto3.client("kms", config=RETRY, region_name=region("CODEKB_S3_REGION"))
    context = {"purpose": "preflight"}
    try:
        key = client.generate_data_key(KeyId=arn, KeySpec="AES_256", EncryptionContext=context)
        back = client.decrypt(CiphertextBlob=key["CiphertextBlob"], EncryptionContext=context, KeyId=arn)
        ok = back["Plaintext"] == key["Plaintext"]
        report(name, ok, "data key wrapped and unwrapped" if ok else "got a different data key back")
    except (BotoCoreError, ClientError) as e:
        code = e.response.get("Error", {}).get("Code") if isinstance(e, ClientError) else None
        detail = {
            "NotFoundException": "CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN differs from "
            "the bridge's BRIDGE_KMS_KEY_ARN",
            "UnsupportedOperationException": "the bridge runs without compose.kms.yaml",
        }.get(code)
        report(name, False, detail or explain(e))


GITEA = "gitea.internal"  # the proxy of compose.gitea.yaml
GITEA_CRT = "/etc/gitea-proxy/tls.crt"
# The services CodeKB knows, and the request it checks a token with on a server of one's own.
GIT_SERVICES = {
    "github": "/api/v3/user",
    "gitlab": "/api/v4/user",
    "bitbucket": "/rest/api/1.0/inbox/pull-requests/count",
}
RENEW = "run scripts/init_storage.sh, then recreate gitea-proxy and codekb"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect would leave the proxy; CodeKB's request fails there too


def http_status(url: str) -> int:
    try:
        with urllib.request.build_opener(NoRedirect).open(url, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def days_until(not_after: str) -> int:
    return int((ssl.cert_time_to_seconds(not_after) - time.time()) // 86400)


def certificate_days() -> int:
    """Days left; raises OSError (ssl.SSLError is one) when the certificate is not the trusted one."""
    context = ssl.create_default_context(cafile=GITEA_CRT)
    with socket.create_connection((GITEA, 443), timeout=15) as s:
        with context.wrap_socket(s, server_hostname=GITEA) as tls:
            return days_until(tls.getpeercert()["notAfter"])


def git_ls_remote() -> str:
    """git's own answer for a repository that does not exist, with the git config CodeKB gets."""
    r = subprocess.run(  # noqa: S603
        ["git", "ls-remote", f"https://{GITEA}/preflight/preflight"],  # noqa: S607
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return r.stderr


def gitea_setting_problem(service: str, url: str) -> str | None:
    hosts = env("CODEKB_ALLOWED_GIT_HOSTS").lower().replace(",", " ").split()
    enabled = (env("CODEKB_GIT_CREDENTIALS_PROVIDERS") or "github").lower().replace(",", " ").split()
    if url.rstrip("/").lower() != f"http://{GITEA}":
        return f"CODEKB_{service.upper()}_CUSTOM_HOST must be http://{GITEA} (git itself uses https)"
    if GITEA not in hosts:
        return f"add {GITEA} to CODEKB_ALLOWED_GIT_HOSTS"
    if env("CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES").lower() not in ("true", "1", "yes", "on"):
        return "set CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES=true; the proxy has a private address"
    if service not in enabled:
        return f"add {service} to CODEKB_GIT_CREDENTIALS_PROVIDERS"
    if not env("CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN"):
        return "a token cannot be saved without compose.kms.yaml and CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN"
    return None


def check_gitea() -> None:
    """The way to your own Gitea (compose.gitea.yaml), as CodeKB will use it."""
    name = "Gitea"
    urls = {s: env(f"CODEKB_{s.upper()}_CUSTOM_HOST") for s in GIT_SERVICES}
    used = {s: u for s, u in urls.items() if urlsplit(u).hostname == GITEA}
    if not used:
        return
    if len(used) > 1:
        report(name, False, f"set only one CODEKB_*_CUSTOM_HOST to {GITEA} (now: {', '.join(used)})")
        return
    service, url = next(iter(used.items()))
    if problem := gitea_setting_problem(service, url):
        report(name, False, problem)
        return
    try:
        status = http_status(f"http://{GITEA}{GIT_SERVICES[service]}")
    except OSError as e:
        report(name, False, f"cannot reach the proxy ({e}); is the stack running with compose.gitea.yaml?")
        return
    if status not in (401, 403):  # without a token, Gitea must refuse
        detail = {
            502: "the proxy gets no answer from your Gitea; check that it runs, GITEA_URL in .env and, with "
            "https, that its certificate is trusted (GITEA_CA_FILE) and has the name in GITEA_URL. "
            "`docker compose logs gitea-proxy` says which",
            504: "your Gitea does not answer; check that it runs, and GITEA_URL in .env",
            404: "the server at GITEA_URL is not a Gitea",
        }.get(status, f"unexpected answer: HTTP {status}")
        if 300 <= status < 400:
            detail = (
                "your Gitea redirects to another address, often from http to https; set GITEA_URL to that one"
            )
        report(name, False, detail)
        return
    try:
        days = certificate_days()
    except OSError as e:
        report(name, False, f"https://{GITEA} is not trusted ({e}); {RENEW}")
        return
    answer = git_ls_remote()
    if "could not read Username" not in answer and "not found" not in answer:
        last = (answer.strip().splitlines() or ["no answer"])[-1]
        report(name, False, f"git cannot use https://{GITEA} ({last}); {RENEW}")
        return
    report(name, True, f"reached in the place of {service}; repositories are https://{GITEA}/OWNER/NAME")
    if days < 30:
        print(f"NOTE  {name}: the certificate ends in {days} days; {RENEW}")
    allowed = ", ".join(env("CODEKB_ALLOWED_GIT_HOSTS").replace(",", " ").split())
    print(
        f"NOTE  {name}: private addresses are allowed for every host in CODEKB_ALLOWED_GIT_HOSTS: {allowed}"
    )


def main() -> int:
    dim = None

    def model():
        nonlocal dim
        dim = check_model()

    checks = (
        ("model", model),
        ("model map", check_model_map),
        ("vectors", lambda: check_vectors(dim)),
        ("files", check_files),
        ("web upload", check_web_upload),
        ("git tokens", check_git_tokens),
        ("Gitea", check_gitea),
    )
    for name, check in checks:
        try:
            check()
        except Exception as e:  # a crash in one check must still report, not hide the others
            report(name, False, f"unexpected {type(e).__name__}: {e}")
    if failures:
        print(f"\n{len(failures)} check(s) failed; fix them before creating a space.")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
