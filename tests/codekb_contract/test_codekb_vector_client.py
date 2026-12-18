"""CodeKB's own S3VectorsClient against a running bridge (spec acceptance 3, A5).

Runs inside CodeKB's environment (its pinned boto3), not ours:
    bash scripts/run_codekb_contract.sh
The only substitution is _generate_embedding, replaced with fixed vectors so this test
exercises the vector API, not the embedding model.
"""

import os

import pytest

pytestmark = pytest.mark.codekb
pytest.importorskip(
    "src.vector.s3_vectors_client", reason="runs in CodeKB's environment: scripts/run_codekb_contract.sh"
)

DIM = 1024


def unit(i: int) -> list[float]:
    v = [0.0] * DIM
    v[i] = 1.0
    return v


def mix(a: float, b: float) -> list[float]:
    v = [0.0] * DIM
    v[0], v[1] = a, b
    return v


# Known geometry against the query vector e0: same (0), 60 degrees (0.5), orthogonal (1).
VECTORS = {
    "query": unit(0),
    "doc-same": unit(0),
    "doc-60deg": mix(0.5, 0.8660254),
    "doc-orthogonal": unit(1),
    "doc-other-space": unit(0),
}


@pytest.fixture
def client(monkeypatch):
    assert os.environ.get("AWS_ENDPOINT_URL_S3VECTORS"), "run through scripts/run_codekb_contract.sh"
    from src.vector.s3_vectors_client import S3VectorsClient

    c = S3VectorsClient()
    monkeypatch.setattr(c, "_generate_embedding", lambda text: VECTORS[text.split("|")[0]])
    keys = ["sp1::doc-same", "sp1::doc-60deg", "sp1::doc-orthogonal", "sp2::doc-other-space"]
    c.delete_vectors_by_keys(keys)
    for key in keys:
        space, name = key.split("::")
        c.insert_document(key, f"{name}|content", {"space_id": space, "description": f"desc {name}"})
    yield c
    c.delete_vectors_by_keys(keys)


def test_retrieve_scoped_orders_nearest_first(client):
    results = client.retrieve_scoped("query", ["sp1"], top_k=10)
    assert [r["key"] for r in results] == ["sp1::doc-same", "sp1::doc-60deg", "sp1::doc-orthogonal"]
    assert [round(r["distance"], 4) for r in results] == [0.0, 0.5, 1.0]


def test_metadata_filter_excludes_other_space(client):
    results = client.retrieve_with_metadata_filter("query", {"space_id": "sp2"}, top_k=10)
    assert [r["key"] for r in results] == ["sp2::doc-other-space"]
    assert results[0]["metadata"]["description"] == "desc doc-other-space"


def test_filter_then_top_k(client):
    results = client.retrieve_with_metadata_filter("query", {"space_id": "sp1"}, top_k=1)
    assert [r["key"] for r in results] == ["sp1::doc-same"]


def test_get_descriptions(client):
    d = client.get_descriptions(["sp1::doc-same", "missing::key", "sp1::doc-same"])
    assert d == {"sp1::doc-same": "desc doc-same"}


def test_count_and_delete(client):
    assert client.count_vectors() == 4
    assert client.delete_vectors_by_keys(["sp1::doc-orthogonal"]) == 1
    assert client.count_vectors() == 3
    assert client.get_vector("sp1::doc-orthogonal") is None


def test_list_vectors_returns_metadata(client):
    vectors = client.list_vectors(max_results=100)
    assert {v["key"] for v in vectors} == {
        "sp1::doc-same",
        "sp1::doc-60deg",
        "sp1::doc-orthogonal",
        "sp2::doc-other-space",
    }
    assert all("space_id" in v["metadata"] for v in vectors)
