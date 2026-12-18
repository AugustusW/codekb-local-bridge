"""Real boto3 s3vectors client against the bridge (spec acceptance 2, 4, 5)."""

import json

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from bridge.app import create_app
from bridge.config import load_settings
from bridge.vectors.store import VectorStore
from tests.live import client, free_port, serve

pytestmark = pytest.mark.db
DIM = 4
B, IX = "codekb-vectors", "codekb-index"


def vec(*xs):
    return list(map(float, xs)) + [0.0] * (DIM - len(xs))


@pytest.fixture
def s3v(base_env, db_url):
    port = free_port()
    settings = load_settings(
        {**base_env, "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}", "BRIDGE_EMBED_DIMENSION": str(DIM)}
    )
    app = create_app(settings, store=VectorStore(db_url, DIM, settings.embed_model, pool_max=5))
    with serve(app, port) as endpoint:
        c = client("s3vectors", endpoint)
        c.app = app
        yield c


def put(c, *items):
    c.put_vectors(
        vectorBucketName=B,
        indexName=IX,
        vectors=[{"key": k, "data": {"float32": v}, "metadata": md} for k, v, md in items],
    )


def assert_query_shape(resp):
    """The fields CodeKB reads from QueryVectors (spec V6)."""
    assert isinstance(resp["vectors"], list) and resp["vectors"]
    for v in resp["vectors"]:
        assert isinstance(v["key"], str)
        assert isinstance(v["distance"], float)
        assert isinstance(v["metadata"], dict)


def test_put_and_query(s3v):
    put(
        s3v,
        ("near", vec(1, 0.1), {"space_id": "A", "description": "中文說明"}),
        ("far", vec(-1), {"space_id": "A"}),
    )
    r = s3v.query_vectors(
        vectorBucketName=B,
        indexName=IX,
        queryVector={"float32": vec(1)},
        topK=5,
        returnDistance=True,
        returnMetadata=True,
    )
    assert_query_shape(r)
    assert [v["key"] for v in r["vectors"]] == ["near", "far"]
    assert r["vectors"][0]["metadata"]["description"] == "中文說明"
    assert r["vectors"][1]["distance"] == pytest.approx(2.0, abs=1e-5)
    assert r["distanceMetric"] == "cosine"
    assert s3v.app.state.counters["s3vectors.QueryVectors"] == 1
    assert s3v.app.state.counters["s3vectors.PutVectors"] == 1


def test_query_without_return_flags_omits_fields(s3v):
    put(s3v, ("k", vec(1), {"a": 1}))
    r = s3v.query_vectors(vectorBucketName=B, indexName=IX, queryVector={"float32": vec(1)}, topK=1)
    assert r["vectors"] == [{"key": "k"}]


@pytest.mark.parametrize(
    "flt,expected",
    [
        ({"space_id": "A"}, {"a"}),
        ({"space_id": {"$in": ["A", "B"]}}, {"a", "b"}),
        ({"space_id": {"$exists": True}}, {"a", "b"}),
        ({"space_id": {"$in": []}}, set()),
    ],
)
def test_query_filters(s3v, flt, expected):
    put(s3v, ("a", vec(1), {"space_id": "A"}), ("b", vec(1), {"space_id": "B"}), ("n", vec(1), {"x": 1}))
    r = s3v.query_vectors(
        vectorBucketName=B,
        indexName=IX,
        queryVector={"float32": vec(1)},
        topK=10,
        filter=flt,
        returnMetadata=True,
    )
    assert {v["key"] for v in r["vectors"]} == expected


def test_get_vectors(s3v):
    put(s3v, ("k1", vec(1), {"description": "d1"}), ("k2", vec(0, 1), {}))
    r = s3v.get_vectors(vectorBucketName=B, indexName=IX, keys=["k1", "missing"], returnMetadata=True)
    assert r["vectors"] == [{"key": "k1", "metadata": {"description": "d1"}}]
    r = s3v.get_vectors(vectorBucketName=B, indexName=IX, keys=["k2"], returnData=True)
    assert r["vectors"][0]["data"]["float32"] == pytest.approx(vec(0, 1))
    assert "metadata" not in r["vectors"][0]


def test_list_vectors_pages_and_segments(s3v):
    put(s3v, *[(f"k{i}", vec(1), {"i": i}) for i in range(7)])
    keys, token = [], None
    while True:
        kw = {"nextToken": token} if token else {}
        r = s3v.list_vectors(vectorBucketName=B, indexName=IX, maxResults=3, returnMetadata=True, **kw)
        keys += [v["key"] for v in r["vectors"]]
        assert all("metadata" in v for v in r["vectors"])
        token = r.get("nextToken")
        if not token:
            break
    assert sorted(keys) == [f"k{i}" for i in range(7)]
    total = 0
    for seg in range(4):
        r = s3v.list_vectors(
            vectorBucketName=B,
            indexName=IX,
            maxResults=1000,
            segmentCount=4,
            segmentIndex=seg,
            returnData=False,
            returnMetadata=False,
        )
        assert all(set(v) == {"key"} for v in r["vectors"])
        total += len(r["vectors"])
    assert total == 7


def test_delete_vectors(s3v):
    put(s3v, ("k1", vec(1), {}), ("k2", vec(1), {}))
    s3v.delete_vectors(vectorBucketName=B, indexName=IX, keys=["k1"])
    r = s3v.get_vectors(vectorBucketName=B, indexName=IX, keys=["k1", "k2"])
    assert [v["key"] for v in r["vectors"]] == ["k2"]


def test_get_vector_bucket_and_index(s3v):
    b = s3v.get_vector_bucket(vectorBucketName=B)["vectorBucket"]
    assert b["vectorBucketName"] == B and b["vectorBucketArn"].endswith(f"bucket/{B}")
    i = s3v.get_index(vectorBucketName=B, indexName=IX)["index"]
    assert i["indexName"] == IX and i["dimension"] == DIM and i["distanceMetric"] == "cosine"
    assert i["dataType"] == "float32"


def test_index_arn_addressing(s3v):
    arn = s3v.get_index(vectorBucketName=B, indexName=IX)["index"]["indexArn"]
    put(s3v, ("k", vec(1), {}))
    r = s3v.get_vectors(indexArn=arn, keys=["k"])
    assert [v["key"] for v in r["vectors"]] == ["k"]


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.get_index(vectorBucketName="other-bucket", indexName=IX),
        lambda c: c.get_index(vectorBucketName=B, indexName="other-index"),
        lambda c: c.get_vector_bucket(vectorBucketName="other-bucket"),
        lambda c: c.query_vectors(
            vectorBucketName=B, indexName="other-index", queryVector={"float32": vec(1)}, topK=1
        ),
    ],
)
def test_unknown_bucket_is_not_found(s3v, call):
    with pytest.raises(s3v.exceptions.NotFoundException):
        call(s3v)


def test_unsupported_filter_is_validation_exception(s3v):
    with pytest.raises(s3v.exceptions.ClientError) as e:
        s3v.query_vectors(
            vectorBucketName=B,
            indexName=IX,
            queryVector={"float32": vec(1)},
            topK=1,
            filter={"$or": [{"a": 1}, {"b": 2}]},
        )
    assert e.value.response["Error"]["Code"] == "ValidationException"


def test_wrong_dimension_is_validation_exception(s3v):
    with pytest.raises(s3v.exceptions.ClientError) as e:
        put(s3v, ("k", [1.0, 0.0], {}))
    assert e.value.response["Error"]["Code"] == "ValidationException"


def test_bad_signature_rejected(s3v):
    bad = client("s3vectors", s3v.meta.endpoint_url, secret="wrong")
    with pytest.raises(bad.exceptions.ClientError) as e:
        bad.get_index(vectorBucketName=B, indexName=IX)
    assert e.value.response["Error"]["Code"] == "InvalidSignatureException"


def test_missing_field_fixture_turns_red():
    """Acceptance 3 negative control: the shape assertion must fail on a response without distance."""
    fake = FastAPI()

    @fake.post("/QueryVectors")
    async def _q():
        return JSONResponse({"vectors": [{"key": "k", "metadata": {}}], "distanceMetric": "cosine"})

    port = free_port()
    with serve(fake, port) as endpoint:
        r = client("s3vectors", endpoint).query_vectors(
            vectorBucketName=B,
            indexName=IX,
            queryVector={"float32": vec(1)},
            topK=1,
            returnDistance=True,
            returnMetadata=True,
        )
    with pytest.raises((AssertionError, KeyError)):
        assert_query_shape(r)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_are_a_validation_error(s3v, constant):
    """JSON constants NaN/Infinity are not JSON; pgvector would reject them later as a 500."""
    import httpx

    from tests.sigv4 import signed_headers

    url = f"{s3v.meta.endpoint_url}/PutVectors"
    data = '{"float32":[%CONST%,0,0,0]}'.replace("%CONST%", constant)
    body = json.dumps({"vectorBucketName": B, "indexName": IX, "vectors": [{"key": "k", "data": "@@"}]})
    body = body.replace('"@@"', data).encode()
    headers = signed_headers(
        "POST", url, body, service="s3vectors", headers={"Content-Type": "application/json"}
    )
    r = httpx.post(url, content=body, headers=headers)
    assert r.status_code == 400, r.text
    assert r.headers["x-amzn-errortype"] == "ValidationException"
    assert s3v.app.state.counters["s3vectors.PutVectors"] == 0
