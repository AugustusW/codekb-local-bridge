"""Inbound request checks: Host, Content-Type and AWS Signature Version 4.

The bridge and CodeKB share one made-up access key pair. Binding to 127.0.0.1 is not
enough on its own, because any web page in a local browser can send requests to it;
a valid signature cannot be produced without the secret.
"""

import calendar
import hashlib
import hmac
import re
import time

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from fastapi import Request

from .config import Settings
from .errors import AwsError

MAX_CLOCK_SKEW_S = 900
JSON_CONTENT_TYPES = frozenset(
    {"application/json", "application/x-amz-json-1.0", "application/x-amz-json-1.1"}
)

_AUTH_RE = re.compile(
    r"^AWS4-HMAC-SHA256\s+"
    r"Credential=(?P<akid>[^/\s]+)/(?P<date>\d{8})/(?P<region>[^/\s]+)/(?P<service>[^/\s]+)/aws4_request,\s*"
    r"SignedHeaders=(?P<signed>[a-z0-9\-;]+),\s*"
    r"Signature=(?P<sig>[0-9a-f]{64})$"
)


def parse_amz_date(value: str) -> float:
    """X-Amz-Date (YYYYMMDDTHHMMSSZ, always UTC) to a POSIX timestamp."""
    return float(calendar.timegm(time.strptime(value, "%Y%m%dT%H%M%SZ")))


def _deny(message: str) -> AwsError:
    return AwsError("InvalidSignatureException", message, 403)


async def verify_request(request: Request, body: bytes, settings: Settings, service: str, now: float) -> None:
    host = request.headers.get("host", "")
    if host not in settings.allowed_hosts:
        raise AwsError("AccessDeniedException", f"Host {host!r} is not allowed", 403)

    content_type = request.headers.get("content-type")
    # botocore sends no Content-Type when invoke_model is called without contentType
    # (CodeKB's startup probe does this), so only a present, non-JSON type is refused.
    if body and content_type is not None:
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type not in JSON_CONTENT_TYPES:
            raise AwsError("ValidationException", f"Unsupported Content-Type: {media_type}", 400)

    m = _AUTH_RE.match(request.headers.get("authorization", "").strip())
    if not m:
        raise AwsError(
            "MissingAuthenticationTokenException", "Missing or malformed Authorization header", 403
        )

    if not hmac.compare_digest(m["akid"], settings.access_key_id):
        raise _deny("The access key is not recognized")
    if m["service"] != service:
        raise _deny("Credential scope names the wrong service")

    amz_date = request.headers.get("x-amz-date", "")
    try:
        signed_at = parse_amz_date(amz_date)
    except ValueError:
        raise _deny("Missing or malformed X-Amz-Date") from None
    if m["date"] != amz_date[:8]:
        raise _deny("Credential scope date does not match X-Amz-Date")
    if abs(now - signed_at) > MAX_CLOCK_SKEW_S:
        raise _deny("Signature expired or not yet valid")

    signed_names = m["signed"].split(";")
    if "host" not in signed_names or "x-amz-date" not in signed_names:
        raise _deny("host and x-amz-date must be signed")
    headers = {}
    for name in signed_names:
        values = request.headers.getlist(name)
        if not values:
            raise _deny(f"Signed header {name} is missing")
        headers[name] = ",".join(values)

    body_hash = hashlib.sha256(body).hexdigest()
    declared = headers.get("x-amz-content-sha256")
    if declared is not None and declared != body_hash:
        # Covers UNSIGNED-PAYLOAD too: without this, the body would not be covered by the signature.
        raise _deny("x-amz-content-sha256 does not match the body")

    # Re-sign exactly what was received: the raw, still-encoded path (a modelId ARN arrives
    # as %3A/%2F and botocore signs that encoded form), the raw query and the signed headers.
    raw_path = request.scope.get("raw_path") or request.url.path.encode()
    query = request.scope.get("query_string", b"").decode("latin-1")
    url = f"http://{host}{raw_path.decode('latin-1')}" + (f"?{query}" if query else "")
    aws_req = AWSRequest(method=request.method, url=url, data=body, headers=headers)
    aws_req.context["timestamp"] = amz_date
    signer = SigV4Auth(Credentials(settings.access_key_id, settings.secret_access_key), service, m["region"])
    canonical = signer.canonical_request(aws_req)
    expected = signer.signature(signer.string_to_sign(aws_req, canonical), aws_req)
    if not hmac.compare_digest(expected, m["sig"]):
        raise _deny("The request signature does not match")
