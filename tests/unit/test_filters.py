import pytest

from bridge.errors import AwsError
from bridge.vectors.filters import compile_filter


def test_none_is_true():
    assert compile_filter(None) == ("TRUE", [])


def test_equality_uses_parameters_not_interpolation():
    sql, params = compile_filter({"space_id": "sp'; DROP TABLE vectors; --"})
    assert "DROP" not in sql
    assert params[0] == "space_id"


def test_in_and_exists_compile():
    sql, params = compile_filter({"space_id": {"$in": ["a", "b"]}})
    assert "ANY" in sql and params[0] == "space_id"
    assert compile_filter({"space_id": {"$exists": True}})[0].startswith("(metadata ?")
    assert compile_filter({"space_id": {"$exists": False}})[0].startswith("NOT")


def test_empty_in_is_false():
    assert compile_filter({"space_id": {"$in": []}}) == ("FALSE", [])


@pytest.mark.parametrize(
    "flt",
    [
        {"a": 1, "b": 2},
        {"k": {"$eq": 1}},
        {"$and": [{"a": 1}]},
        {"k": {"$in": "notalist"}},
        {"k": {"$exists": "yes"}},
        {"k": {"$in": [1], "$exists": True}},
        {"k": {"nested": {"x": 1}}},
        {"k": [1, 2]},
        "not a dict",
    ],
)
def test_unsupported_filters_raise_validation(flt):
    with pytest.raises(AwsError) as e:
        compile_filter(flt)
    assert e.value.code == "ValidationException"
    assert e.value.status == 400
