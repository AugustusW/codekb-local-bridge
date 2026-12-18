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
import sys
import uuid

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


def check_model_map() -> None:
    """CODEKB_BEDROCK_MODEL_ID must be allowed by the bridge (BRIDGE_MODEL_MAP). Sends that model
    ID with no max_tokens: the bridge checks the allowlist, then refuses the missing max_tokens
    before reserving budget or calling the model, so no tokens are spent either way."""
    name = "model ID allowed (BRIDGE_MODEL_MAP)"
    model_id = env("CODEKB_BEDROCK_MODEL_ID")
    if not model_id:
        report(name, False, "CODEKB_BEDROCK_MODEL_ID is not set")
        return
    if not env("AWS_ENDPOINT_URL_BEDROCK_RUNTIME"):
        return  # already reported by the model endpoint check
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
                name, False, f"{model_id} is not a key in BRIDGE_MODEL_MAP; every model call would get 400"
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
                f"http://storage:8333 the storage service needs the network alias {bucket}.storage "
                f"in compose.yaml; with host.docker.internal, start CodeKB with "
                f"--add-host {bucket}.host.docker.internal:host-gateway"
            )
        report(name, False, detail)
    finally:
        try:
            client.delete_object(Bucket=bucket, Key=key)
        except (BotoCoreError, ClientError) as e:
            print(f"WARN  could not delete s3://{bucket}/{key}: {explain(e)}")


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
