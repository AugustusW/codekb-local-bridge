"""Amazon Bedrock backend: re-sign CodeKB's InvokeModel or Converse request and forward it
unchanged.

The body goes out byte for byte as the route hands it over, which is as CodeKB sent it
(anthropic_version, guardrail fields and all) unless BRIDGE_BEDROCK_CONVERSE_CACHE added cache
points; only an allowlist of Bedrock request headers is copied. Requests are signed with SigV4
(service "bedrock") or sent with a Bedrock API key as a bearer token. No retries: CodeKB
retries, and two retry layers would multiply attempts.
"""

from collections.abc import Mapping
from urllib.parse import quote

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from .base import ForwardError, ForwardResult, ForwardStream

# botocore 1.43.106 InvokeModel input headers (plan F10), lower-cased.
FORWARDED_REQUEST_HEADERS = (
    "content-type",
    "accept",
    "x-amzn-bedrock-trace",
    "x-amzn-bedrock-guardrailidentifier",
    "x-amzn-bedrock-guardrailversion",
    "x-amzn-bedrock-performanceconfig-latency",
    "x-amzn-bedrock-service-tier",
    "x-amzn-bedrock-request-metadata",
)
RETURNED_RESPONSE_HEADERS = (
    "content-type",
    "x-amzn-errortype",
    "x-amzn-bedrock-performanceconfig-latency",
    "x-amzn-bedrock-service-tier",
    "x-amzn-bedrock-input-token-count",
    "x-amzn-bedrock-output-token-count",
)
CONNECT_TIMEOUT_S = 10.0


def make_client(read_timeout: float) -> httpx.AsyncClient:
    # No redirects (the Authorization header must not follow one), and no proxy or CA
    # settings from the environment: the endpoint setting is the only way out.
    return httpx.AsyncClient(
        timeout=httpx.Timeout(read_timeout, connect=CONNECT_TIMEOUT_S),
        follow_redirects=False,
        trust_env=False,
    )


class BedrockBackend:
    name = "bedrock"
    passthrough = True

    def __init__(
        self,
        *,
        region: str,
        endpoint_url: str,
        client: httpx.AsyncClient,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        session_token: str | None = None,
        bearer_token: str | None = None,
    ):
        self.region = region
        self.endpoint_url = endpoint_url.rstrip("/")
        self.client = client
        self._credentials = (
            Credentials(access_key_id, secret_access_key, session_token)
            if access_key_id and secret_access_key
            else None
        )
        self._bearer = bearer_token

    async def check(self) -> None:
        if self._credentials is None and not self._bearer:
            raise ValueError("bedrock backend has no credentials")

    def url_for(self, model_id: str, operation: str = "invoke") -> str:
        # Same encoding as botocore's uri parameter: ARNs keep no raw ':' or '/'.
        return f"{self.endpoint_url}/model/{quote(model_id, safe='')}/{operation}"

    def build_request(
        self, model_id: str, raw: bytes, headers: Mapping[str, str], operation: str = "invoke"
    ) -> tuple[str, dict[str, str]]:
        url = self.url_for(model_id, operation)
        lowered = {k.lower(): v for k, v in headers.items()}
        out = {name: lowered[name] for name in FORWARDED_REQUEST_HEADERS if name in lowered}
        if self._bearer:
            out["Authorization"] = f"Bearer {self._bearer}"
            return url, out
        req = AWSRequest(method="POST", url=url, data=raw, headers=out)
        SigV4Auth(self._credentials, "bedrock", self.region).add_auth(req)
        signed = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in req.headers.items()}
        return url, signed

    async def forward(
        self, model_id: str, raw: bytes, headers: Mapping[str, str], operation: str = "invoke"
    ) -> ForwardResult:
        return _result(await self._send(model_id, raw, headers, operation, stream=False))

    async def open_forward(
        self, model_id: str, raw: bytes, headers: Mapping[str, str], operation: str
    ) -> ForwardResult | ForwardStream:
        """A 2xx answer comes back as soon as its headers arrive; any other is read to the end."""
        resp = await self._send(model_id, raw, headers, operation, stream=True)
        if resp.is_success:
            return ForwardStream(resp.status_code, resp.aiter_bytes(), resp.aclose)
        return _result(resp)

    async def _send(
        self, model_id: str, raw: bytes, headers: Mapping[str, str], operation: str, *, stream: bool
    ) -> httpx.Response:
        try:
            url, out = self.build_request(model_id, raw, headers, operation)
            request = self.client.build_request("POST", url, content=raw, headers=out)
        except (ValueError, httpx.InvalidURL) as e:
            # e.g. a non-ASCII header value (UnicodeEncodeError is a ValueError): nothing sent.
            raise ForwardError(
                "validation", f"Request cannot be forwarded ({type(e).__name__})", sent=False
            ) from None
        try:
            resp = await self.client.send(request, stream=stream)
            if stream and not resp.is_success:
                try:
                    await resp.aread()
                finally:
                    await resp.aclose()
            return resp
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise ForwardError("server", "Could not reach Amazon Bedrock", sent=False) from None
        except httpx.TimeoutException:
            raise ForwardError("timeout", "Amazon Bedrock did not answer in time", sent=True) from None
        except httpx.HTTPError as e:
            raise ForwardError(
                "server", f"Amazon Bedrock connection failed ({type(e).__name__})", sent=True
            ) from None


def _result(resp: httpx.Response) -> ForwardResult:
    kept = {k: resp.headers[k] for k in RETURNED_RESPONSE_HEADERS if k in resp.headers}
    return ForwardResult(status=resp.status_code, headers=kept, body=resp.content)
