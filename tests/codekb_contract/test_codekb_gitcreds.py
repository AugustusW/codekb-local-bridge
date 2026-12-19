"""CodeKB's own GitCredentialStore against the bridge's emulated KMS.

Runs in CodeKB's environment: bash scripts/run_codekb_contract.sh
Only the object store is a substitute (a dict); sealing, the KMS client and the error handling
are CodeKB's. The token is made up and never sent to GitHub.
"""

import base64
import io
import json
import os
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.codekb
pytest.importorskip(
    "src.gitcreds.store", reason="runs in CodeKB's environment: scripts/run_codekb_contract.sh"
)

TOKEN = "made-up-" + "token-" * 3


class NoSuchKey(Exception):
    pass


class DictS3:
    exceptions = SimpleNamespace(NoSuchKey=NoSuchKey)

    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise NoSuchKey
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body


@pytest.fixture
def s3():
    return DictS3()


@pytest.fixture
def store(s3):
    assert os.environ.get("AWS_ENDPOINT_URL_KMS"), "run through scripts/run_codekb_contract.sh"
    from src.gitcreds.store import GitCredentialStore

    return GitCredentialStore(kb_manager=SimpleNamespace(s3_client=s3, _get_s3_bucket=lambda: "b"))


def test_token_comes_back_and_is_stored_sealed(store, s3):
    store.put("alice", "github", "alice-gh", TOKEN)
    assert store.get_token("alice", "github") == TOKEN
    stored = s3.objects["users/alice/gitcreds.json"]
    assert TOKEN.encode() not in stored
    assert base64.b64encode(TOKEN.encode()).rstrip(b"=")[:-1] not in stored


def _fails(store, sub):
    from src.core.logging_utils import StorageError

    with pytest.raises(StorageError, match="Could not decrypt"):
        store.get_token(sub, "github")


def test_one_users_entry_is_useless_to_another(store, s3):
    store.put("alice", "github", "alice-gh", TOKEN)
    s3.objects["users/bob/gitcreds.json"] = s3.objects["users/alice/gitcreds.json"]
    _fails(store, "bob")


@pytest.mark.parametrize("position", [0, 1, -1])  # version, master key fingerprint, sealed key
def test_changed_wrapped_key_fails_and_saving_again_repairs_it(store, s3, position):
    store.put("alice", "github", "alice-gh", TOKEN)
    path = "users/alice/gitcreds.json"
    entry = json.loads(s3.objects[path])
    blob = bytearray(base64.b64decode(entry["github"]["wrapped_key"]))
    blob[position] ^= 1
    entry["github"]["wrapped_key"] = base64.b64encode(bytes(blob)).decode()
    s3.objects[path] = json.dumps(entry).encode()
    _fails(store, "alice")
    store.put("alice", "github", "alice-gh", TOKEN)
    assert store.get_token("alice", "github") == TOKEN
