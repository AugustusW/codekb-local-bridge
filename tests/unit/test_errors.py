import json

from bridge.errors import aws_error_response


def test_aws_error_shape():
    r = aws_error_response("ValidationException", "x", 400)
    assert r.status_code == 400
    assert r.headers["x-amzn-errortype"] == "ValidationException"
    assert r.headers["content-type"].startswith("application/json")
    assert json.loads(r.body) == {"message": "x"}
