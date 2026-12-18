"""S3 Vectors operations (rest-json, camelCase) backed by VectorStore.

Only the configured bucket and index exist; any other name is NotFoundException, the
same error CodeKB handles when the real index is missing.
"""

import json
import logging
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..auth import verify_request
from ..errors import AwsError

logger = logging.getLogger("bridge.vectors")

REGION = "us-east-1"
ACCOUNT = "000000000000"
# Fixed so GetVectorBucket/GetIndex return a stable creationTime across restarts.
CREATION_TIME = 1766016000  # 2025-12-18T00:00:00Z
_INDEX_ARN = re.compile(r"^arn:aws:s3vectors:[^:]*:[^:]*:bucket/([^/]+)/index/([^/]+)$")
_BUCKET_ARN = re.compile(r"^arn:aws:s3vectors:[^:]*:[^:]*:bucket/([^/]+)$")
MAX_TOP_K = 100
MAX_LIST_RESULTS = 1000


def bucket_arn(bucket: str) -> str:
    return f"arn:aws:s3vectors:{REGION}:{ACCOUNT}:bucket/{bucket}"


def index_arn(bucket: str, index: str) -> str:
    return f"{bucket_arn(bucket)}/index/{index}"


def _invalid(message: str) -> AwsError:
    return AwsError("ValidationException", message, 400)


def _require(body: dict, name: str, kind: type | tuple):
    value = body.get(name)
    if value is None:
        raise _invalid(f"Missing required field: {name}")
    if not isinstance(value, kind) or isinstance(value, bool) and kind is int:
        raise _invalid(f"Invalid type for field: {name}")
    return value


def _flag(body: dict, name: str) -> bool:
    value = body.get(name, False)
    if not isinstance(value, bool):
        raise _invalid(f"Invalid type for field: {name}")
    return value


def _int(body: dict, name: str, default: int | None, lo: int, hi: int) -> int | None:
    value = body.get(name, default)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise _invalid(f"{name} must be an integer between {lo} and {hi}")
    return value


def _keys(body: dict) -> list[str]:
    keys = _require(body, "keys", list)
    if not keys or not all(isinstance(k, str) and k for k in keys):
        raise _invalid("keys must be a non-empty list of strings")
    return keys


def _float32(container, name: str) -> list:
    if not isinstance(container, dict) or not isinstance(container.get("float32"), list):
        raise _invalid(f"{name}.float32 is required")
    return container["float32"]


class _Ctx:
    def __init__(self, app: FastAPI):
        self.app = app

    def target(self, body: dict) -> tuple[str, str]:
        s = self.app.state.settings
        arn = body.get("indexArn")
        if arn is not None:
            m = _INDEX_ARN.match(arn) if isinstance(arn, str) else None
            if not m:
                raise _invalid("Invalid indexArn")
            bucket, index = m.groups()
        else:
            bucket = _require(body, "vectorBucketName", str)
            index = _require(body, "indexName", str)
        if bucket != s.vector_bucket:
            raise AwsError("NotFoundException", f"Vector bucket not found: {bucket}", 404)
        if index != s.vector_index:
            raise AwsError("NotFoundException", f"Index not found: {index}", 404)
        return bucket, index


def _reject_constant(name: str):
    # NaN / Infinity / -Infinity are not JSON; pgvector would refuse them later as a 500.
    raise ValueError(f"{name} is not valid JSON")


def register_vector_routes(app: FastAPI) -> None:
    ctx = _Ctx(app)

    def op(name: str):
        def decorator(handler):
            async def endpoint(request: Request) -> JSONResponse:
                raw = await request.body()
                await verify_request(request, raw, app.state.settings, "s3vectors", app.state.now())
                try:
                    body = json.loads(raw or b"{}", parse_constant=_reject_constant)
                except ValueError:
                    raise _invalid("Request body is not valid JSON") from None
                if not isinstance(body, dict):
                    raise _invalid("Request body must be a JSON object")
                result = await handler(body)
                app.state.counters[f"s3vectors.{name}"] += 1
                return JSONResponse(result)

            app.add_api_route(f"/{name}", endpoint, methods=["POST"], include_in_schema=False)
            return handler

        return decorator

    @op("PutVectors")
    async def put_vectors(body: dict) -> dict:
        bucket, index = ctx.target(body)
        vectors = _require(body, "vectors", list)
        if not vectors:
            raise _invalid("vectors must not be empty")
        items = []
        for v in vectors:
            if not isinstance(v, dict) or not isinstance(v.get("key"), str) or not v["key"]:
                raise _invalid("Each vector needs a non-empty key")
            md = v.get("metadata") or {}
            if not isinstance(md, dict):
                raise _invalid("metadata must be an object")
            items.append(
                {"key": v["key"], "data": {"float32": _float32(v.get("data"), "data")}, "metadata": md}
            )
        await app.state.store.put(bucket, index, items)
        return {}

    @op("QueryVectors")
    async def query_vectors(body: dict) -> dict:
        bucket, index = ctx.target(body)
        top_k = _int(body, "topK", None, 1, MAX_TOP_K)
        if top_k is None:
            raise _invalid("Missing required field: topK")
        query = _float32(body.get("queryVector"), "queryVector")
        want_distance, want_metadata = _flag(body, "returnDistance"), _flag(body, "returnMetadata")
        rows = await app.state.store.query(bucket, index, query, top_k, body.get("filter"))
        out = []
        for r in rows:
            item = {"key": r["key"]}
            if want_distance:
                item["distance"] = r["distance"]
            if want_metadata:
                item["metadata"] = r["metadata"]
            out.append(item)
        return {"vectors": out, "distanceMetric": "cosine"}

    @op("GetVectors")
    async def get_vectors(body: dict) -> dict:
        bucket, index = ctx.target(body)
        want_data, want_metadata = _flag(body, "returnData"), _flag(body, "returnMetadata")
        rows = await app.state.store.get(bucket, index, _keys(body))
        out = []
        for r in rows:
            item = {"key": r["key"]}
            if want_data:
                item["data"] = r["data"]
            if want_metadata:
                item["metadata"] = r["metadata"]
            out.append(item)
        return {"vectors": out}

    @op("ListVectors")
    async def list_vectors(body: dict) -> dict:
        bucket, index = ctx.target(body)
        max_results = _int(body, "maxResults", 500, 1, MAX_LIST_RESULTS)
        segment_count = _int(body, "segmentCount", None, 1, 16)
        segment_index = _int(body, "segmentIndex", None, 0, 15)
        if (segment_count is None) != (segment_index is None):
            raise _invalid("segmentCount and segmentIndex must be given together")
        token = body.get("nextToken")
        if token is not None and not isinstance(token, str):
            raise _invalid("Invalid type for field: nextToken")
        want_data, want_metadata = _flag(body, "returnData"), _flag(body, "returnMetadata")
        items, next_token = await app.state.store.list(
            bucket, index, max_results, token, segment_count, segment_index, want_metadata
        )
        if want_data and items:
            data = {
                r["key"]: r["data"]
                for r in await app.state.store.get(bucket, index, [i["key"] for i in items])
            }
            for i in items:
                if i["key"] in data:
                    i["data"] = data[i["key"]]
        result = {"vectors": items}
        if next_token:
            result["nextToken"] = next_token
        return result

    @op("DeleteVectors")
    async def delete_vectors(body: dict) -> dict:
        bucket, index = ctx.target(body)
        await app.state.store.delete(bucket, index, _keys(body))
        return {}

    @op("GetVectorBucket")
    async def get_vector_bucket(body: dict) -> dict:
        s = app.state.settings
        arn = body.get("vectorBucketArn")
        if arn is not None:
            m = _BUCKET_ARN.match(arn) if isinstance(arn, str) else None
            if not m:
                raise _invalid("Invalid vectorBucketArn")
            bucket = m.group(1)
        else:
            bucket = _require(body, "vectorBucketName", str)
        if bucket != s.vector_bucket:
            raise AwsError("NotFoundException", f"Vector bucket not found: {bucket}", 404)
        return {
            "vectorBucket": {
                "vectorBucketName": bucket,
                "vectorBucketArn": bucket_arn(bucket),
                "creationTime": CREATION_TIME,
                "encryptionConfiguration": {"sseType": "AES256"},
            }
        }

    @op("GetIndex")
    async def get_index(body: dict) -> dict:
        bucket, index = ctx.target(body)
        return {
            "index": {
                "vectorBucketName": bucket,
                "indexName": index,
                "indexArn": index_arn(bucket, index),
                "creationTime": CREATION_TIME,
                "dataType": "float32",
                "dimension": app.state.settings.embed_dimension,
                "distanceMetric": "cosine",
            }
        }
