"""The emulated KMS through a real boto3 client, the way CodeKB's gitcreds module calls it.

botocore reads a KMS error code only from `__type` in the body, so every case checks the code
the client ends up with.
"""

import base64
import logging
import os

import httpx
import pytest
from botocore.exceptions import ClientError
from botocore.parsers import ResponseParserError

from bridge.app import create_app
from bridge.config import load_settings
from tests.live import client, free_port, serve
from tests.sigv4 import signed_headers

ARN = "arn:aws:kms:us-east-1:000000000000:key/codekb-git-credentials"
OTHER_ARN = "arn:aws:kms:us-east-1:000000000000:key/other"
CTX = {"user_sub": "context-value-sub", "provider": "github", "purpose": "git-pat"}


def kms_env(base_env, tmp_path, port):
    key = tmp_path / f"kms-{os.urandom(4).hex()}"
    key.write_text(os.urandom(32).hex() + "\n")
    return {
        **base_env,
        "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}",
        "BRIDGE_KMS_KEY_FILE": str(key),
        "BRIDGE_KMS_KEY_ARN": ARN,
    }


@pytest.fixture
def served(base_env, tmp_path):
    port = free_port()
    app = create_app(load_settings(kms_env(base_env, tmp_path, port)))
    with serve(app, port) as endpoint:
        yield app, endpoint


@pytest.fixture
def kms(served):
    return client("kms", served[1])


def new_key(kms, **kw):
    return kms.generate_data_key(**{"KeyId": ARN, "KeySpec": "AES_256", "EncryptionContext": CTX, **kw})


def code(call, *args, **kw):
    with pytest.raises(ClientError) as e:
        call(*args, **kw)
    return e.value.response["Error"]["Code"]


def test_data_key_roundtrip(served, kms):
    a, b = new_key(kms), new_key(kms)
    assert len(a["Plaintext"]) == 32 and a["Plaintext"] != b["Plaintext"]
    assert a["KeyId"] == ARN
    reordered = dict(reversed(CTX.items()))
    got = kms.decrypt(CiphertextBlob=a["CiphertextBlob"], EncryptionContext=reordered, KeyId=ARN)
    assert got["Plaintext"] == a["Plaintext"]
    assert (
        kms.decrypt(CiphertextBlob=a["CiphertextBlob"], EncryptionContext=CTX)["Plaintext"] == a["Plaintext"]
    )
    assert served[0].state.counters["kms.GenerateDataKey.ok"] == 2
    assert served[0].state.counters["kms.Decrypt.ok"] == 2


def test_no_context_means_an_empty_one(kms):
    blob = kms.generate_data_key(KeyId=ARN, KeySpec="AES_256")["CiphertextBlob"]
    assert kms.decrypt(CiphertextBlob=blob, EncryptionContext={})["KeyId"] == ARN
    assert code(kms.decrypt, CiphertextBlob=blob, EncryptionContext=CTX) == "InvalidCiphertextException"


def test_describe_key(kms):
    meta = kms.describe_key(KeyId=ARN)["KeyMetadata"]
    assert (meta["Arn"], meta["KeyState"], meta["Enabled"]) == (ARN, "Enabled", True)


def test_another_key_id_is_refused(kms):
    blob = new_key(kms)["CiphertextBlob"]
    assert code(new_key, kms, KeyId=OTHER_ARN) == "NotFoundException"
    assert code(kms.describe_key, KeyId=OTHER_ARN) == "NotFoundException"
    assert (
        code(kms.decrypt, CiphertextBlob=blob, EncryptionContext=CTX, KeyId=OTHER_ARN)
        == "IncorrectKeyException"
    )


def test_bad_ciphertext_is_refused(served, kms):
    blob = new_key(kms)["CiphertextBlob"]
    flipped = blob[:-1] + bytes([blob[-1] ^ 1])
    for bad in (flipped, blob[:-1], blob[:5], b"\x02" + blob[1:]):
        assert code(kms.decrypt, CiphertextBlob=bad, EncryptionContext=CTX) == "InvalidCiphertextException"
    wrong = {**CTX, "user_sub": "someone-else"}
    assert code(kms.decrypt, CiphertextBlob=blob, EncryptionContext=wrong) == "InvalidCiphertextException"
    assert served[0].state.counters["kms.Decrypt.InvalidCiphertextException"] == 5


def test_blob_from_another_master_key_is_refused(kms, base_env, tmp_path):
    blob = new_key(kms)["CiphertextBlob"]
    port = free_port()
    with serve(create_app(load_settings(kms_env(base_env, tmp_path, port))), port) as endpoint:
        other = client("kms", endpoint)
        assert code(other.decrypt, CiphertextBlob=blob, EncryptionContext=CTX) == "InvalidCiphertextException"


def test_unsupported_requests(served, kms, caplog):
    assert code(new_key, kms, KeySpec="AES_128") == "ValidationException"
    assert code(kms.generate_data_key, KeyId=ARN, NumberOfBytes=32) == "ValidationException"
    assert code(kms.encrypt, KeyId=ARN, Plaintext=b"x") == "UnsupportedOperationException"
    app = served[0]
    assert list(app.state.unknown_ops) == ["KMS Encrypt"]
    assert "unsupported operation: KMS Encrypt" in caplog.text
    assert app.state.counters["kms.other.UnsupportedOperationException"] == 1


def test_without_a_master_key_everything_is_unsupported(base_env):
    port = free_port()
    app = create_app(load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}"}))
    with serve(app, port) as endpoint:
        kms = client("kms", endpoint)
        assert code(new_key, kms) == "UnsupportedOperationException"
        assert code(kms.describe_key, KeyId=ARN) == "UnsupportedOperationException"


def test_without_a_master_key_the_signature_still_comes_first(base_env):
    port = free_port()
    app = create_app(load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}"}))
    with serve(app, port) as endpoint:
        assert code(new_key, client("kms", endpoint, secret="wrong")) == "InvalidSignatureException"


@pytest.mark.parametrize(
    ("service", "call"),
    [
        ("sts", lambda c: c.get_caller_identity()),
        ("secretsmanager", lambda c: c.list_secrets()),
        ("logs", lambda c: c.describe_log_groups()),
    ],
)
def test_other_services_on_the_same_path_stay_unknown_operations(served, caplog, service, call):
    """They also use `POST /`; docs/operations.md finds new CodeKB calls through unknown_ops."""
    # STS expects XML, so its client cannot even parse the 501; the bridge's own record is what counts.
    with pytest.raises((ClientError, ResponseParserError)):
        call(client(service, served[1]))
    assert served[0].state.unknown_ops[0] == "POST /"
    assert served[0].state.counters["unknown"] >= 1
    assert "unsupported operation: POST /" in caplog.text


def test_wrong_secret_is_refused(served):
    bad = client("kms", served[1], secret="wrong")
    assert code(new_key, bad) == "InvalidSignatureException"
    assert code(bad.encrypt, KeyId=ARN, Plaintext=b"x") == "InvalidSignatureException"
    assert not served[0].state.unknown_ops  # recorded only after the signature is checked


@pytest.mark.parametrize(
    ("body", "service", "headers", "status", "expected"),
    [
        (b"not json", "kms", {}, 400, "ValidationException"),
        (b"[]", "kms", {}, 400, "ValidationException"),
        (b'{"KeySpec":"AES_256"}', "kms", {}, 400, "ValidationException"),
        (b'{"KeyId":1,"KeySpec":"AES_256"}', "kms", {}, 400, "ValidationException"),
        (
            b'{"KeyId":"%s","KeySpec":"AES_256","EncryptionContext":{"a":1}}' % ARN.encode(),
            "kms",
            {},
            400,
            "ValidationException",
        ),
        (b"{}", "bedrock", {}, 403, "InvalidSignatureException"),
        (b"{}", "kms", {"Content-Type": "text/plain"}, 400, "ValidationException"),
    ],
)
def test_raw_requests_get_the_code_in_the_body(served, body, service, headers, status, expected):
    url = served[1] + "/"
    sent = {
        "Content-Type": "application/x-amz-json-1.1",
        "X-Amz-Target": "TrentService.GenerateDataKey",
        **headers,
    }
    r = httpx.post(
        url, content=body, headers=signed_headers("POST", url, body, service=service, headers=sent)
    )
    assert (r.status_code, r.json()["__type"]) == (status, expected)


@pytest.mark.parametrize("blob", [b'"%%%"', b"5", b"null"])
def test_decrypt_needs_base64(served, blob):
    url, body = served[1] + "/", b'{"CiphertextBlob":' + blob + b"}"
    sent = {"Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": "TrentService.Decrypt"}
    r = httpx.post(url, content=body, headers=signed_headers("POST", url, body, service="kms", headers=sent))
    assert (r.status_code, r.json()["__type"]) == (400, "ValidationException")


def test_unsigned_and_wrong_host(served):
    sent = {"X-Amz-Target": "TrentService.DescribeKey"}
    r = httpx.post(served[1] + "/", content=b"{}", headers=sent)
    assert (r.status_code, r.json()["__type"]) == (403, "MissingAuthenticationTokenException")
    r = httpx.post(served[1] + "/", content=b"{}", headers={**sent, "Host": "evil.example"})
    assert (r.status_code, r.json()["__type"]) == (403, "AccessDeniedException")


def test_internal_error_keeps_the_kms_shape(served, kms, monkeypatch, caplog):
    def broken(self, data_key, context):
        raise RuntimeError("detail that must stay inside")

    monkeypatch.setattr("bridge.kms.KeyWrapper.wrap", broken)
    with pytest.raises(ClientError) as e:
        new_key(kms)
    assert e.value.response["Error"]["Code"] == "KMSInternalException"
    assert "detail that must stay inside" not in str(e.value) + caplog.text


def test_get_root_is_still_unknown(served):
    assert httpx.get(served[1] + "/").status_code == 501


def test_logs_hold_no_secrets(served, kms, caplog):
    with caplog.at_level(logging.DEBUG, logger="bridge"):
        k = new_key(kms)
        code(kms.decrypt, CiphertextBlob=k["CiphertextBlob"], EncryptionContext={"a": "other-context-value"})
    master = served[0].state.settings.kms_key
    for secret in (k["Plaintext"], k["CiphertextBlob"], master):
        for form in (secret.hex(), repr(secret), base64.b64encode(secret).decode()):
            assert form not in caplog.text
    assert "context-value" not in caplog.text
