"""application/vnd.amazon.eventstream, the framing of Bedrock's streaming answers.

botocore ships only a decoder, so the encoder is here. One frame is: total length, headers length,
CRC32 of those eight bytes, headers, payload, CRC32 of everything before it; all integers big-endian.
"""

import json
import struct
import zlib
from collections.abc import AsyncIterator

from botocore.eventstream import EventStreamBuffer

_STRING = 7  # header value type


def _header(name: str, value: str) -> bytes:
    n, v = name.encode(), value.encode()
    return struct.pack("!B", len(n)) + n + struct.pack("!BH", _STRING, len(v)) + v


def _frame(headers: dict[str, str], payload: dict) -> bytes:
    head = b"".join(_header(k, v) for k, v in headers.items())
    # ASCII-only JSON: a lone surrogate in model text stays an escape instead of failing to encode.
    body = json.dumps(payload, separators=(",", ":")).encode()
    prelude = struct.pack("!II", 4 + 4 + 4 + len(head) + len(body) + 4, len(head))
    message = prelude + struct.pack("!I", zlib.crc32(prelude)) + head + body
    return message + struct.pack("!I", zlib.crc32(message))


def encode_event(event_type: str, payload: dict) -> bytes:
    return _frame(
        {":event-type": event_type, ":content-type": "application/json", ":message-type": "event"}, payload
    )


def encode_exception(exception_type: str, message: str) -> bytes:
    return _frame(
        {
            ":exception-type": exception_type,
            ":content-type": "application/json",
            ":message-type": "exception",
        },
        {"message": message},
    )


MAX_FRAME_BYTES = 24 * 1024 * 1024  # botocore accepts payloads of up to 24 MB


async def split_frames(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Regroup a byte stream into whole messages, so that whatever follows one starts on a
    message boundary. Bytes that cannot be messages are passed on as they come."""
    buffer = bytearray()
    framed = True
    async for chunk in chunks:
        buffer += chunk
        while framed and len(buffer) >= 4:
            length = int.from_bytes(buffer[:4], "big")
            if not 16 <= length <= MAX_FRAME_BYTES:
                framed = False
            elif len(buffer) < length:
                break
            else:
                yield bytes(buffer[:length])
                del buffer[:length]
        if not framed and buffer:
            yield bytes(buffer)
            buffer.clear()
    if buffer:
        raise EOFError("the stream ended inside a message")


def metadata_usage(frame: bytes) -> dict | None:
    """The usage in a Converse `metadata` message; None for any other message. Raises
    botocore's ParserError or ValueError when the message cannot be read."""
    decoder = EventStreamBuffer()
    decoder.add_data(frame)
    message = next(decoder, None)
    if message is None or message.headers.get(":event-type") != "metadata":
        return None
    usage = json.loads(message.payload).get("usage")
    return usage if isinstance(usage, dict) else {}
