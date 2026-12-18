"""Test helper: sign a request the way botocore does."""

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials


def signed_headers(
    method: str,
    url: str,
    body: bytes = b"",
    *,
    service: str = "bedrock",
    access_key: str = "BRIDGETESTKEY",
    secret: str = "test-secret-access-key",
    region: str = "us-east-1",
    headers: dict | None = None,
) -> dict:
    req = AWSRequest(method=method, url=url, data=body, headers=dict(headers or {}))
    SigV4Auth(Credentials(access_key, secret), service, region).add_auth(req)
    return {k: (v.decode() if isinstance(v, bytes) else v) for k, v in req.headers.items()}
