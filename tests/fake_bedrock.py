"""A local stand-in for Amazon Bedrock's InvokeModel and Converse, as an httpx transport.

It records what it receives (raw path, headers, body bytes) and checks the SigV4 signature by
re-signing with the same credentials. That catches a wrong secret, a wrong service or region,
and a body changed after signing. It uses the same botocore as the code under test, so it is
not an independent oracle for how the request is built: tests/unit/test_bedrock_backend.py
compares the bridge's requests with those of the real boto3 client for that.
"""

import asyncio
import json
from dataclasses import dataclass, field

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

ACCESS_KEY = "AKIDBEDROCKTEST"
SECRET = "aws-secret-for-tests"
REGION = "us-west-2"
ENDPOINT = "https://bedrock-runtime.us-west-2.amazonaws.com"


def anthropic_reply(text="bedrock text", usage=(100, 20)) -> dict:
    return {
        "id": "msg_bdrk",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
    }


class _Chunks(httpx.AsyncByteStream):
    """A streamed body. Pauses (until the reader gives up) or fails after n chunks."""

    def __init__(self, fake: "FakeBedrock"):
        self.fake = fake

    async def __aiter__(self):
        for n, chunk in enumerate([*self.fake.chunks, None]):
            if n == self.fake.pause_after:
                await asyncio.sleep(30)
            if n == self.fake.drop_after:
                raise httpx.ReadError("connection lost")
            if chunk is not None:
                yield chunk

    async def aclose(self):
        self.fake.closed += 1


@dataclass
class Received:
    raw_path: str
    host: str
    headers: dict[str, str]
    body: bytes


@dataclass
class FakeBedrock:
    secret: str = SECRET
    access_key: str = ACCESS_KEY
    region: str = REGION
    session_token: str | None = None
    bearer_token: str | None = None
    status: int = 200
    body: bytes | None = None
    response_headers: dict[str, str] = field(default_factory=dict)
    raise_exc: Exception | None = None
    chunks: list[bytes] | None = None  # a streamed answer instead of `body`
    pause_after: int | None = None
    drop_after: int | None = None
    closed: int = 0
    received: list[Received] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport(), follow_redirects=False)

    def _signature_ok(self, request: httpx.Request, body: bytes) -> bool:
        auth = request.headers.get("authorization", "")
        if self.bearer_token is not None:
            return auth == f"Bearer {self.bearer_token}"
        if not auth.startswith("AWS4-HMAC-SHA256 "):
            return False
        amz_date = request.headers.get("x-amz-date", "")
        scope = f"Credential={self.access_key}/{amz_date[:8]}/{self.region}/bedrock/aws4_request,"
        if not auth.startswith(f"AWS4-HMAC-SHA256 {scope}"):
            return False
        signed_names = auth.split("SignedHeaders=", 1)[1].split(",", 1)[0].split(";")
        headers = {n: request.headers[n] for n in signed_names if n in request.headers and n != "host"}
        url = f"{request.url.scheme}://{request.url.netloc.decode()}{request.url.raw_path.decode()}"
        req = AWSRequest(method=request.method, url=url, data=body, headers=headers)
        signer = SigV4Auth(
            Credentials(self.access_key, self.secret, self.session_token), "bedrock", self.region
        )
        # Re-sign at the request's own timestamp.
        req.context["timestamp"] = amz_date
        canonical = signer.canonical_request(req)
        string_to_sign = signer.string_to_sign(req, canonical)
        expected = signer.signature(string_to_sign, req)
        return auth.endswith(f"Signature={expected}")

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        self.received.append(
            Received(
                raw_path=request.url.raw_path.decode(),
                host=request.url.host,
                headers={k.lower(): v for k, v in request.headers.items()},
                body=body,
            )
        )
        if self.raise_exc is not None:
            raise self.raise_exc
        if not self._signature_ok(request, body):
            return httpx.Response(
                403,
                headers={"x-amzn-ErrorType": "InvalidSignatureException"},
                json={"message": "The request signature we calculated does not match"},
            )
        if self.chunks is not None:
            stream_type = {"content-type": "application/vnd.amazon.eventstream"}
            return httpx.Response(self.status, headers=stream_type, stream=_Chunks(self))
        content = self.body if self.body is not None else json.dumps(anthropic_reply()).encode()
        headers = {"content-type": "application/json", **self.response_headers}
        return httpx.Response(self.status, headers=headers, content=content)
