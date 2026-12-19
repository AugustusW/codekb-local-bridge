"""Wraps data keys with one local master key, in place of an AWS KMS key.

CodeKB seals each saved Git token with a data key and stores that data key wrapped. The wrapped
form here is: version (1 byte), fingerprint of the master key (8), nonce (12), AES-256-GCM
ciphertext. The key ARN and the caller's encryption context are authenticated with it, so a
wrapped key is useless under another context, as with KMS.
"""

import hashlib
import json
import logging
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import AwsError

logger = logging.getLogger("bridge.kms")

VERSION = b"\x01"
_FINGERPRINT = 8
_NONCE = 12
_HEADER = len(VERSION) + _FINGERPRINT + _NONCE


def _refused() -> AwsError:
    # One message for every cause: the caller is not told which check failed.
    return AwsError("InvalidCiphertextException", "The ciphertext cannot be decrypted", 400)


class KeyWrapper:
    def __init__(self, master_key: bytes, arn: str):
        self._aead = AESGCM(master_key)
        self._arn = arn
        self.fingerprint = hashlib.sha256(master_key).digest()[:_FINGERPRINT]

    def _aad(self, context: dict[str, str]) -> bytes:
        return json.dumps({"arn": self._arn, "ctx": context}, sort_keys=True, separators=(",", ":")).encode()

    def wrap(self, data_key: bytes, context: dict[str, str]) -> bytes:
        nonce = os.urandom(_NONCE)
        return VERSION + self.fingerprint + nonce + self._aead.encrypt(nonce, data_key, self._aad(context))

    def unwrap(self, blob: bytes, context: dict[str, str]) -> bytes:
        if len(blob) <= _HEADER or blob[:1] != VERSION:
            raise _refused()
        used = blob[1 : 1 + _FINGERPRINT]
        if used != self.fingerprint:
            logger.warning(
                "a data key was wrapped with master key %s, but the bridge has %s: "
                "restore the old bridge_kms_key file and recreate the bridge, or save the Git token again",
                used.hex(),
                self.fingerprint.hex(),
            )
            raise _refused()
        try:
            return self._aead.decrypt(blob[_HEADER - _NONCE : _HEADER], blob[_HEADER:], self._aad(context))
        except InvalidTag:
            raise _refused() from None
