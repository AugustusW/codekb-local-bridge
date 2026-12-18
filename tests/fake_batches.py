"""A local stand-in for the Claude Message Batches API, as an httpx transport.

It answers the four calls the batch backend makes (create, retrieve, results, delete) in the
API's wire format, so the real `anthropic` SDK parses its answers. Like the real API it refuses
a wrong API key, a malformed or repeated `custom_id`, and parameters batches do not support, so
a backend that sends those fails here too. Results come back in reverse order, so a backend that
matches results by position instead of `custom_id` gets the wrong answers.
"""

import json
import re
from dataclasses import dataclass, field

import httpx2

API_KEY = "sk-ant-api03-" + "batches" * 6  # pragma: allowlist secret
BASE = "https://api.anthropic.com"
_CUSTOM_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
UNSUPPORTED = ("stream", "speed", "fallbacks")
MISSING = object()  # a result builder returns this to leave a request out of the results file


def echo_text(params: dict) -> str:
    content = params["messages"][0]["content"]
    return f"echo: {content if isinstance(content, str) else json.dumps(content)}"


def succeeded(params: dict, usage=(100, 20)) -> dict:
    return {
        "type": "succeeded",
        "message": {
            "id": "msg_batch",
            "type": "message",
            "role": "assistant",
            "model": params["model"],
            "content": [{"type": "text", "text": echo_text(params)}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
        },
    }


def errored(error_type: str, message: str = "bad request") -> dict:
    return {
        "type": "errored",
        "error": {"type": "error", "error": {"type": error_type, "message": message}},
    }


def _error(status: int, error_type: str, message: str) -> httpx2.Response:
    return httpx2.Response(status, json={"type": "error", "error": {"type": error_type, "message": message}})


_STATUS_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


class _BrokenStream(httpx2.AsyncByteStream):
    """Sends the first line of the results file, then the connection breaks."""

    def __init__(self, first: bytes):
        self.first = first

    async def __aiter__(self):
        yield self.first
        raise httpx2.ReadError("connection broken while streaming results")

    async def aclose(self) -> None:
        pass


@dataclass
class _Batch:
    id: str
    requests: list
    retrieves: int = 0


@dataclass
class FakeBatches:
    results: object = None  # callable(params) -> result dict or MISSING; default: succeeded
    polls_until_ended: int = 1  # retrieve calls answered in_progress before ended
    create_error: object = None  # HTTP status, "connect" or "timeout"
    retrieve_errors: list = field(default_factory=list)  # one entry per retrieve call: status or "connect"
    results_breaks: int = 0  # how many results downloads break after the first line
    delete_status: int = 200
    batches: list = field(default_factory=list)
    deleted: list = field(default_factory=list)
    creates: int = 0  # create calls received, including refused ones

    @property
    def created(self) -> list[list[dict]]:
        return [b.requests for b in self.batches]

    @property
    def requests(self) -> list[dict]:
        return [r for b in self.batches for r in b.requests]

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def _batch_json(self, b: _Batch, ended: bool) -> dict:
        n = len(b.requests)
        return {
            "id": b.id,
            "type": "message_batch",
            "processing_status": "ended" if ended else "in_progress",
            "request_counts": {
                "processing": 0 if ended else n,
                "succeeded": n if ended else 0,
                "errored": 0,
                "canceled": 0,
                "expired": 0,
            },
            "created_at": "2026-12-18T00:00:00Z",
            "expires_at": "2026-12-19T00:00:00Z",
            "ended_at": "2026-12-18T00:10:00Z" if ended else None,
            "cancel_initiated_at": None,
            "archived_at": None,
            "results_url": f"{BASE}/v1/messages/batches/{b.id}/results" if ended else None,
        }

    def _find(self, batch_id: str) -> _Batch | None:
        return next((b for b in self.batches if b.id == batch_id and b.id not in self.deleted), None)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        # SDK 2.x sends the API key as a bearer token; older clients use x-api-key.
        if API_KEY not in (request.headers.get("x-api-key"), request.headers.get("authorization", "")[7:]):
            return _error(401, "authentication_error", "invalid x-api-key")
        path = request.url.path
        if request.method == "POST" and path == "/v1/messages/batches":
            return self._create(json.loads(request.content))
        m = re.fullmatch(r"/v1/messages/batches/([^/]+)(/results)?", path)
        if not m:
            return _error(404, "not_found_error", f"no route {request.method} {path}")
        b = self._find(m.group(1))
        if b is None:
            return _error(404, "not_found_error", "batch not found")
        if request.method == "DELETE":
            if b.retrieves <= self.polls_until_ended:
                # The real API deletes only ended batches; one in progress must be canceled first.
                return _error(400, "invalid_request_error", "batch is still in progress")
            if self.delete_status != 200:
                return _error(self.delete_status, _STATUS_TYPES[self.delete_status], "cannot delete")
            self.deleted.append(b.id)
            return httpx2.Response(200, json={"id": b.id, "type": "message_batch_deleted"})
        if m.group(2):
            return self._results(b)
        if self.retrieve_errors:
            err = self.retrieve_errors.pop(0)
            if err == "connect":
                raise httpx2.ConnectError("connection refused")
            return _error(err, _STATUS_TYPES[err], "retrieve failed")
        b.retrieves += 1
        return httpx2.Response(200, json=self._batch_json(b, b.retrieves > self.polls_until_ended))

    def _create(self, payload: dict) -> httpx2.Response:
        self.creates += 1
        if self.create_error == "connect":
            raise httpx2.ConnectError("connection refused")
        if self.create_error == "timeout":
            raise httpx2.ReadTimeout("timed out")
        if self.create_error is not None:
            return _error(self.create_error, _STATUS_TYPES[self.create_error], "create failed")
        requests = payload.get("requests") or []
        ids = [r.get("custom_id", "") for r in requests]
        if not requests:
            return _error(400, "invalid_request_error", "requests: at least one request is required")
        if any(not _CUSTOM_ID.match(i) for i in ids):
            return _error(400, "invalid_request_error", "custom_id: invalid format")
        if len(set(ids)) != len(ids):
            return _error(400, "invalid_request_error", "custom_id: must be unique within a batch")
        for r in requests:
            params = r.get("params") or {}
            bad = [k for k in UNSUPPORTED if k in params]
            if bad:
                return _error(400, "invalid_request_error", f"params.{bad[0]}: not supported in batches")
            if not params.get("model") or int(params.get("max_tokens") or 0) < 1:
                return _error(400, "invalid_request_error", "params: model and max_tokens >= 1 required")
        b = _Batch(id=f"msgbatch_{len(self.batches) + 1:04d}", requests=requests)
        self.batches.append(b)
        return httpx2.Response(200, json=self._batch_json(b, False))

    def _results(self, b: _Batch) -> httpx2.Response:
        build = self.results or succeeded
        lines = []
        for r in reversed(b.requests):  # reverse order: results do not follow request order
            result = build(r["params"])
            if result is MISSING:
                continue
            lines.append(json.dumps({"custom_id": r["custom_id"], "result": result}).encode() + b"\n")
        if self.results_breaks > 0 and lines:
            self.results_breaks -= 1
            return httpx2.Response(200, stream=_BrokenStream(lines[0]))
        return httpx2.Response(200, content=b"".join(lines))
