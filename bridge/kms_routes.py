"""The three KMS operations CodeKB uses to store Git tokens, as AWS JSON 1.1 on `POST /`.

KMS clients read the error code from `__type` in the body, not from x-amzn-ErrorType, so this
route builds its own error answers instead of using the app's handlers.
"""

import base64
import binascii
import json
import logging
import os
from collections.abc import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .auth import verify_request
from .errors import AwsError
from .kms import KeyWrapper

logger = logging.getLogger("bridge.kms")

TARGET = "TrentService."
MEDIA_TYPE = "application/x-amz-json-1.1"


def _invalid(message: str) -> AwsError:
    return AwsError("ValidationException", message, 400)


def _key_id(body: dict) -> str | None:
    value = body.get("KeyId")
    if value is not None and not isinstance(value, str):
        raise _invalid("KeyId must be a string")
    return value


def _require_key(body: dict, arn: str) -> None:
    key_id = _key_id(body)
    if key_id is None:
        raise _invalid("KeyId is required")
    if key_id != arn:
        raise AwsError(
            "NotFoundException", "The key does not exist; BRIDGE_KMS_KEY_ARN names another one", 400
        )


def _context(body: dict) -> dict[str, str]:
    context = body.get("EncryptionContext")
    if context is None:
        return {}
    if not isinstance(context, dict) or not all(isinstance(v, str) for v in context.values()):
        raise _invalid("EncryptionContext must map strings to strings")
    return context


def _generate_data_key(body: dict, arn: str, wrapper: KeyWrapper) -> dict:
    _require_key(body, arn)
    if body.get("KeySpec") != "AES_256":
        raise _invalid("Only KeySpec AES_256 is supported")
    data_key = os.urandom(32)
    blob = wrapper.wrap(data_key, _context(body))
    return {
        "KeyId": arn,
        "Plaintext": base64.b64encode(data_key).decode(),
        "CiphertextBlob": base64.b64encode(blob).decode(),
    }


def _decrypt(body: dict, arn: str, wrapper: KeyWrapper) -> dict:
    if _key_id(body) not in (None, arn):
        raise AwsError("IncorrectKeyException", "The ciphertext belongs to another key", 400)
    try:
        blob = base64.b64decode(body.get("CiphertextBlob"), validate=True)
    except (TypeError, ValueError, binascii.Error):
        raise _invalid("CiphertextBlob must be base64") from None
    plaintext = wrapper.unwrap(blob, _context(body))
    return {
        "KeyId": arn,
        "Plaintext": base64.b64encode(plaintext).decode(),
        "EncryptionAlgorithm": "SYMMETRIC_DEFAULT",
    }


def _describe_key(body: dict, arn: str, wrapper: KeyWrapper) -> dict:
    _require_key(body, arn)
    return {
        "KeyMetadata": {
            "KeyId": arn.rsplit("/", 1)[-1],
            "Arn": arn,
            "AWSAccountId": arn.split(":")[4],
            "Enabled": True,
            "KeyState": "Enabled",
            "KeyUsage": "ENCRYPT_DECRYPT",
            "KeySpec": "SYMMETRIC_DEFAULT",
            "Description": "Local key of codekb-local-bridge, not an AWS KMS key",
        }
    }


OPERATIONS = {"GenerateDataKey": _generate_data_key, "Decrypt": _decrypt, "DescribeKey": _describe_key}


def register_kms_routes(app: FastAPI, unknown: Callable[[Request], Response]) -> None:
    settings = app.state.settings
    wrapper = KeyWrapper(settings.kms_key, settings.kms_key_arn) if settings.kms_key else None

    async def answer(request: Request, operation: str) -> dict:
        raw = await request.body()
        await verify_request(request, raw, settings, "kms", app.state.now())
        handler = OPERATIONS.get(operation)
        if handler is None:
            name = f"KMS {operation[:64]}"
            app.state.unknown_ops.append(name)
            logger.warning("unsupported operation: %s", name)
            raise AwsError("UnsupportedOperationException", "Operation not supported by the bridge", 400)
        if wrapper is None:
            message = "The bridge has no KMS key; start it with compose.kms.yaml"
            raise AwsError("UnsupportedOperationException", message, 400)
        try:
            body = json.loads(raw)
        except ValueError:
            raise _invalid("The body is not JSON") from None
        if not isinstance(body, dict):
            raise _invalid("The body must be a JSON object")
        return handler(body, settings.kms_key_arn, wrapper)

    @app.post("/", include_in_schema=False)
    async def kms(request: Request) -> Response:
        target = request.headers.get("x-amz-target", "")
        if not target.startswith(TARGET):
            return unknown(request)  # STS, Secrets Manager and others use this path too
        operation = target.removeprefix(TARGET)
        try:
            content, status, outcome = await answer(request, operation), 200, "ok"
        except AwsError as e:
            content, status, outcome = {"__type": e.code, "message": e.message}, e.status, e.code
        except Exception as e:  # noqa: BLE001 - type only: the text could hold request content
            logger.error("internal error in KMS: %s", type(e).__name__)
            outcome, status = "KMSInternalException", 500
            content = {"__type": outcome, "message": "Internal error in the bridge"}
        name = operation if operation in OPERATIONS else "other"
        app.state.counters[f"kms.{name}.{outcome}"] += 1
        return JSONResponse(content, status_code=status, media_type=MEDIA_TYPE)
