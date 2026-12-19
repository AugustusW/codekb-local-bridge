import logging
import os

import pytest

from bridge.errors import AwsError
from bridge.kms import KeyWrapper

ARN = "arn:aws:kms:us-east-1:000000000000:key/codekb-git-credentials"
CTX = {"user_sub": "local-dev", "provider": "github", "purpose": "git-pat"}
DATA_KEY = bytes(range(32))


@pytest.fixture
def wrapper():
    return KeyWrapper(os.urandom(32), ARN)


def refused(wrapper, blob, context=CTX):
    with pytest.raises(AwsError) as e:
        wrapper.unwrap(blob, context)
    assert e.value.code == "InvalidCiphertextException"
    assert e.value.status == 400
    return e.value.message


def test_roundtrip_whatever_the_order_of_the_context(wrapper):
    blob = wrapper.wrap(DATA_KEY, CTX)
    assert DATA_KEY not in blob
    assert wrapper.unwrap(blob, dict(reversed(CTX.items()))) == DATA_KEY


def test_wrapping_twice_gives_different_blobs(wrapper):
    assert wrapper.wrap(DATA_KEY, CTX) != wrapper.wrap(DATA_KEY, CTX)


@pytest.mark.parametrize(
    "context",
    [{**CTX, "user_sub": "someone-else"}, {**CTX, "extra": "1"}, {"user_sub": "local-dev"}, {}],
)
def test_another_context_is_refused(wrapper, context):
    refused(wrapper, wrapper.wrap(DATA_KEY, CTX), context)


def test_another_arn_is_refused():
    key = os.urandom(32)
    refused(KeyWrapper(key, ARN + "2"), KeyWrapper(key, ARN).wrap(DATA_KEY, CTX))


def test_every_changed_byte_and_every_length_is_refused_with_one_message(wrapper):
    blob = wrapper.wrap(DATA_KEY, CTX)
    messages = {refused(wrapper, blob[:i] + bytes([blob[i] ^ 1]) + blob[i + 1 :]) for i in range(len(blob))}
    messages |= {refused(wrapper, blob[:n]) for n in range(len(blob))}
    messages.add(refused(wrapper, blob + b"\0"))
    assert len(messages) == 1  # the caller is not told which check failed


def test_changed_master_key_is_refused_and_logged_by_fingerprint(wrapper, caplog):
    new_key = os.urandom(32)
    other = KeyWrapper(new_key, ARN)
    with caplog.at_level(logging.INFO):
        refused(other, wrapper.wrap(DATA_KEY, CTX))
    assert wrapper.fingerprint.hex() in caplog.text and other.fingerprint.hex() in caplog.text
    assert new_key.hex() not in caplog.text and "local-dev" not in caplog.text
