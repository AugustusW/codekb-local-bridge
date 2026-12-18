"""Error types and the AWS rest-json error shape the bridge answers with."""

from fastapi.responses import JSONResponse


class ConfigError(Exception):
    """Invalid or missing configuration; the message names the setting."""


class AwsError(Exception):
    """An error returned to the caller in AWS rest-json form."""

    def __init__(self, code: str, message: str, status: int):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status


def aws_error_response(code: str, message: str, status: int) -> JSONResponse:
    # botocore reads the error code from x-amzn-ErrorType and the text from "message".
    return JSONResponse(status_code=status, content={"message": message}, headers={"x-amzn-ErrorType": code})
