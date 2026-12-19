"""A size limit on request bodies, enforced before anything else runs.

The signature covers the body's hash, so every route must read the whole body before it can check
who sent it. Without a limit, any web page in a local browser could fill the memory.
"""

import logging

from .errors import AwsError, aws_error_response

logger = logging.getLogger("bridge")

# The Claude API's own limit for a request; CodeKB's largest requests are far below it.
MAX_BODY_BYTES = 32 * 1024 * 1024


def _too_large() -> AwsError:
    return AwsError(
        "RequestEntityTooLargeException", f"The request body is larger than {MAX_BODY_BYTES} bytes", 413
    )


class BodyLimit:
    """ASGI middleware. A declared size over the limit is refused unread; a body without one
    (chunked) is cut off as soon as it passes the limit."""

    def __init__(self, app, counters):
        self.app, self.counters = app, counters

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            self._count(scope)
            e = _too_large()
            await aws_error_response(e.code, e.message, e.status)(scope, receive, send)
            return

        read = 0

        async def limited_receive():
            nonlocal read
            message = await receive()
            if message["type"] == "http.request":
                read += len(message.get("body", b""))
                if read > MAX_BODY_BYTES:
                    self._count(scope)
                    raise _too_large()  # answered by the app's AwsError handler
            return message

        await self.app(scope, limited_receive, send)

    def _count(self, scope) -> None:
        self.counters["body_too_large"] += 1
        logger.warning("%s %r refused: body over %d bytes", scope["method"], scope["path"], MAX_BODY_BYTES)
