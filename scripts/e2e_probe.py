"""Read-only probes for the end-to-end run (no model calls).

  e2e_probe.py stats             signed GET /_bridge/stats, printed as JSON
  e2e_probe.py objects BUCKET    number of objects in the bundled S3 store
  e2e_probe.py empty BUCKET      delete every object in that bucket (reset only)

Credentials: BRIDGE_ACCESS_KEY_ID from .env.bridge, the secret from BRIDGE_SECRETS_DIR.
"""

import json
import os
import sys
from pathlib import Path

import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = os.environ.get("E2E_BRIDGE_URL", "http://127.0.0.1:8787")
STORAGE = os.environ.get("E2E_STORAGE_URL", "http://127.0.0.1:8333")


def _creds() -> Credentials:
    key_id = ""
    for line in (ROOT / ".env.bridge").read_text().splitlines():
        if line.startswith("BRIDGE_ACCESS_KEY_ID="):
            key_id = line.split("=", 1)[1].strip()
    secrets = Path(os.environ.get("BRIDGE_SECRETS_DIR", "~/.config/codekb-bridge")).expanduser()
    secret = (secrets / "bridge_secret_access_key").read_text().strip()
    return Credentials(key_id, secret)


def stats() -> dict:
    url = f"{BRIDGE}/_bridge/stats"
    req = AWSRequest(method="GET", url=url, headers={"Host": BRIDGE.split("://", 1)[1]})
    SigV4Auth(_creds(), "bedrock", "us-east-1").add_auth(req)
    r = httpx.get(url, headers=dict(req.headers.items()), timeout=30)
    r.raise_for_status()
    return r.json()


def _s3():
    c = _creds()
    return boto3.client(
        "s3",
        endpoint_url=STORAGE,
        region_name="us-east-1",
        aws_access_key_id=c.access_key,
        aws_secret_access_key=c.secret_key,
        config=Config(s3={"addressing_style": "path"}),
    )


def objects(bucket: str) -> int:
    pages = _s3().get_paginator("list_objects_v2").paginate(Bucket=bucket)
    return sum(page.get("KeyCount", 0) for page in pages)


def empty(bucket: str) -> int:
    s3 = _s3()
    removed = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})
            removed += len(keys)
    return removed


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "stats":
        print(json.dumps(stats()))
    elif cmd == "objects":
        print(objects(sys.argv[2]))
    elif cmd == "empty":
        print(empty(sys.argv[2]))
    else:
        sys.exit(f"unknown command {cmd}")
