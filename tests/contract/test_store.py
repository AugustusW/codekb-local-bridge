import pytest

from bridge.errors import AwsError, ConfigError
from bridge.vectors.store import VectorStore

pytestmark = pytest.mark.db
DIM = 4
B, IDX = "codekb-vectors", "codekb-index"


def vec(*xs):
    return {"float32": list(xs) + [0.0] * (DIM - len(xs))}


@pytest.fixture
async def store(db_url):
    s = VectorStore(db_url, DIM, "bge-m3", pool_max=5)
    await s.open()
    yield s
    await s.close()


async def test_distance_semantics(store):
    await store.put(B, IDX, [{"key": "a", "data": vec(1, 0), "metadata": {}}])
    same = await store.query(B, IDX, [1, 0, 0, 0], 3, None)
    orth = await store.query(B, IDX, [0, 1, 0, 0], 3, None)
    opp = await store.query(B, IDX, [-1, 0, 0, 0], 3, None)
    assert same[0]["distance"] == pytest.approx(0, abs=1e-6)
    assert orth[0]["distance"] == pytest.approx(1, abs=1e-6)
    assert opp[0]["distance"] == pytest.approx(2, abs=1e-6)


async def test_results_in_increasing_distance(store):
    await store.put(
        B,
        IDX,
        [
            {"key": "far", "data": vec(-1, 0), "metadata": {}},
            {"key": "near", "data": vec(1, 0.1), "metadata": {}},
            {"key": "mid", "data": vec(0, 1), "metadata": {}},
        ],
    )
    r = await store.query(B, IDX, [1, 0, 0, 0], 3, None)
    assert [x["key"] for x in r] == ["near", "mid", "far"]


async def test_filter_excludes(store):
    await store.put(
        B,
        IDX,
        [
            {"key": "a1", "data": vec(1, 0), "metadata": {"space_id": "A"}},
            {"key": "b1", "data": vec(1, 0), "metadata": {"space_id": "B"}},
            {"key": "n1", "data": vec(1, 0), "metadata": {"other": 1}},
        ],
    )
    q = [1, 0, 0, 0]
    assert {x["key"] for x in await store.query(B, IDX, q, 10, {"space_id": "A"})} == {"a1"}
    assert {x["key"] for x in await store.query(B, IDX, q, 10, {"space_id": {"$in": ["A", "B"]}})} == {
        "a1",
        "b1",
    }
    assert {x["key"] for x in await store.query(B, IDX, q, 10, {"space_id": {"$exists": True}})} == {
        "a1",
        "b1",
    }
    assert {x["key"] for x in await store.query(B, IDX, q, 10, {"space_id": {"$exists": False}})} == {"n1"}
    assert await store.query(B, IDX, q, 10, {"space_id": {"$in": []}}) == []


async def test_filter_then_topk(store):
    await store.put(
        B,
        IDX,
        [
            {"key": "other-close", "data": vec(1, 0), "metadata": {"space_id": "B"}},
            {"key": "mine-far", "data": vec(0, 1), "metadata": {"space_id": "A"}},
        ],
    )
    r = await store.query(B, IDX, [1, 0, 0, 0], 1, {"space_id": "A"})
    assert [x["key"] for x in r] == ["mine-far"]


async def test_numeric_and_bool_equality(store):
    await store.put(
        B,
        IDX,
        [
            {"key": "n", "data": vec(1), "metadata": {"depth": 2, "flag": True}},
            {"key": "s", "data": vec(1), "metadata": {"depth": "2", "flag": "true"}},
        ],
    )
    assert [x["key"] for x in await store.query(B, IDX, [1, 0, 0, 0], 5, {"depth": 2})] == ["n"]
    assert [x["key"] for x in await store.query(B, IDX, [1, 0, 0, 0], 5, {"flag": True})] == ["n"]
    assert [x["key"] for x in await store.query(B, IDX, [1, 0, 0, 0], 5, {"depth": "2"})] == ["s"]


async def test_put_same_key_overwrites(store):
    await store.put(B, IDX, [{"key": "k", "data": vec(1), "metadata": {"v": 1}}])
    await store.put(B, IDX, [{"key": "k", "data": vec(0, 1), "metadata": {"v": 2}}])
    got = await store.get(B, IDX, ["k"])
    assert len(got) == 1 and got[0]["metadata"] == {"v": 2}
    assert got[0]["data"]["float32"][:2] == pytest.approx([0, 1])
    assert await store.count() == 1


async def test_put_duplicate_key_in_one_batch_keeps_last(store):
    await store.put(
        B,
        IDX,
        [
            {"key": "k", "data": vec(1), "metadata": {"v": 1}},
            {"key": "k", "data": vec(1), "metadata": {"v": 2}},
        ],
    )
    assert (await store.get(B, IDX, ["k"]))[0]["metadata"] == {"v": 2}


async def test_key_with_colons_and_dots(store):
    k = "sp::pkg.mod<abc>.fn"
    await store.put(B, IDX, [{"key": k, "data": vec(1), "metadata": {}}])
    assert [x["key"] for x in await store.get(B, IDX, [k])] == [k]
    await store.delete(B, IDX, [k])
    assert await store.get(B, IDX, [k]) == []


async def test_metadata_roundtrip(store):
    md = {"names": ["a", "中文"], "n": 3, "f": 1.5, "s": "x", "b": False}
    await store.put(B, IDX, [{"key": "k", "data": vec(1), "metadata": md}])
    assert (await store.get(B, IDX, ["k"]))[0]["metadata"] == md
    assert (await store.query(B, IDX, [1, 0, 0, 0], 1, None))[0]["metadata"] == md


async def test_get_skips_missing(store):
    await store.put(B, IDX, [{"key": "k", "data": vec(1), "metadata": {}}])
    assert [x["key"] for x in await store.get(B, IDX, ["k", "nope"])] == ["k"]


async def test_wrong_dimension_rejected(store):
    with pytest.raises(AwsError) as e:
        await store.put(B, IDX, [{"key": "k", "data": {"float32": [1.0, 0.0]}, "metadata": {}}])
    assert e.value.code == "ValidationException"
    with pytest.raises(AwsError):
        await store.query(B, IDX, [1.0], 1, None)


async def test_reopen_with_different_model_refuses(db_url):
    s = VectorStore(db_url, DIM, "bge-m3")
    await s.open()
    await s.close()
    other = VectorStore(db_url, DIM, "nomic-embed-text")
    with pytest.raises(ConfigError, match="bge-m3.*nomic-embed-text|nomic-embed-text.*bge-m3"):
        await other.open()
    await other.close()
    wrong_dim = VectorStore(db_url, 8, "bge-m3")
    with pytest.raises(ConfigError, match="dimension"):
        await wrong_dim.open()
    await wrong_dim.close()


async def test_list_pagination(store):
    await store.put(B, IDX, [{"key": f"k{i}", "data": vec(1), "metadata": {"i": i}} for i in range(5)])
    seen, token, pages = [], None, 0
    while True:
        items, token = await store.list(B, IDX, 2, token, None, None, True)
        seen += [x["key"] for x in items]
        pages += 1
        assert all("metadata" in x for x in items)
        if token is None:
            break
    assert sorted(seen) == [f"k{i}" for i in range(5)] and len(seen) == 5 and pages == 3


async def test_list_segments_partition_keys(store):
    await store.put(B, IDX, [{"key": f"k{i}", "data": vec(1), "metadata": {}} for i in range(20)])
    parts = []
    for seg in range(3):
        items, token = await store.list(B, IDX, 100, None, 3, seg, False)
        assert token is None
        assert all("metadata" not in x for x in items)
        parts.append({x["key"] for x in items})
    assert set().union(*parts) == {f"k{i}" for i in range(20)}
    assert sum(len(p) for p in parts) == 20


async def test_bucket_and_index_isolated(store):
    await store.put(B, IDX, [{"key": "k", "data": vec(1), "metadata": {}}])
    await store.put(B, "other-index", [{"key": "k", "data": vec(0, 1), "metadata": {}}])
    assert len(await store.query(B, IDX, [1, 0, 0, 0], 10, None)) == 1
    await store.delete(B, "other-index", ["k"])
    assert len(await store.get(B, IDX, ["k"])) == 1


async def test_ping(store):
    assert await store.ping() is True
