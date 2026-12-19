"""The encoder is checked with botocore's decoder, never with one of our own."""

import json

import pytest
from botocore.eventstream import ChecksumMismatch, EventStreamBuffer

from bridge.eventstream import encode_event, encode_exception


def decode(raw: bytes, step: int | None = None) -> list[dict]:
    buf = EventStreamBuffer()
    out = []
    step = step or len(raw)
    for i in range(0, len(raw), step):
        buf.add_data(raw[i : i + step])
        out += [m.to_response_dict() for m in buf]
    return out


def test_event_round_trip_through_botocore():
    payload = {"delta": {"text": "中文 ✓"}, "contentBlockIndex": 0}
    [m] = decode(encode_event("contentBlockDelta", payload))
    assert m["status_code"] == 200
    assert m["headers"] == {
        ":event-type": "contentBlockDelta",
        ":content-type": "application/json",
        ":message-type": "event",
    }
    assert json.loads(m["body"]) == payload


def test_exception_is_an_error_for_botocore():
    [m] = decode(encode_exception("throttlingException", "slow down"))
    assert m["status_code"] == 400
    assert m["headers"][":exception-type"] == "throttlingException"
    assert json.loads(m["body"]) == {"message": "slow down"}


def test_split_and_joined_frames_decode():
    raw = encode_event("messageStart", {"role": "assistant"}) + encode_event("messageStop", {})
    got = decode(raw, step=1)
    assert [m["headers"][":event-type"] for m in got] == ["messageStart", "messageStop"]


def test_lone_surrogate_does_not_break_the_stream():
    # Model text can be cut inside an emoji; the frame must still encode and decode.
    [m] = decode(encode_event("contentBlockDelta", {"delta": {"text": "\ud83d"}}))
    assert json.loads(m["body"])["delta"]["text"] == "\ud83d"


@pytest.mark.parametrize("offset", [9, -1], ids=["prelude crc", "message crc"])
def test_corrupt_frame_is_rejected(offset):
    raw = bytearray(encode_event("messageStart", {"role": "assistant"}))
    raw[offset] ^= 1
    with pytest.raises(ChecksumMismatch):
        decode(bytes(raw))
