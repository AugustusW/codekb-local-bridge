"""Cache points the bridge adds to a Bedrock Converse request (BRIDGE_BEDROCK_CONVERSE_CACHE)."""

import copy

import pytest

from bridge.converse import add_cache_points

POINT = {"cachePoint": {"type": "default"}}
TOOLS = {"tools": [{"toolSpec": {"name": "find", "inputSchema": {"json": {"type": "object"}}}}]}


def user(*texts):
    return {"role": "user", "content": [{"text": t} for t in texts]}


def result(n):
    return {"role": "user", "content": [{"toolResult": {"toolUseId": f"t{n}", "content": [{"text": "r"}]}}]}


def call(n):
    return {
        "role": "assistant",
        "content": [{"toolUse": {"toolUseId": f"t{n}", "name": "find", "input": {}}}],
    }


def marked(body):
    """Indexes of the messages that end with a cache point."""
    return [i for i, m in enumerate(body["messages"]) if m["content"][-1] == POINT]


def test_first_step_marks_the_question():
    body = {"messages": [user("a", "b")], "toolConfig": TOOLS}
    out = add_cache_points(body)
    assert out["messages"] == [{"role": "user", "content": [{"text": "a"}, {"text": "b"}, POINT]}]


def test_later_steps_mark_the_last_two_user_messages():
    # The earlier one is where the previous step wrote its cache; the last one writes the next.
    body = {"messages": [user("q"), call(1), result(1), call(2), result(2)], "toolConfig": TOOLS}
    out = add_cache_points(body)
    assert marked(out) == [2, 4]
    for m, n in zip(body["messages"], out["messages"], strict=True):
        assert [b for b in n["content"] if b != POINT] == m["content"]


def test_an_answer_at_the_end_gets_no_point():
    body = {"messages": [user("q"), call(1), result(1), call(2)], "toolConfig": TOOLS}
    assert marked(add_cache_points(body)) == [0, 2]


def test_the_request_itself_is_not_changed():
    body = {"messages": [user("q"), call(1), result(1)], "toolConfig": TOOLS, "system": [{"text": "s"}]}
    before = copy.deepcopy(body)
    out = add_cache_points(body)
    assert body == before
    assert {k: v for k, v in out.items() if k != "messages"} == {
        k: v for k, v in body.items() if k != "messages"
    }


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [user("q")]},  # no tools: one call, nobody reads the cache again
        {"messages": [user("q")], "toolConfig": {"tools": []}},
        {"messages": [{"role": "user", "content": [{"text": "q"}, POINT]}], "toolConfig": TOOLS},
        {"messages": [user("q")], "toolConfig": TOOLS, "system": [{"text": "s"}, POINT]},
        {"messages": [user("q")], "toolConfig": {"tools": [*TOOLS["tools"], POINT]}},
        # Malformed: passed on as it is, Bedrock answers.
        {"messages": "q", "toolConfig": TOOLS},
        {"messages": ["q"], "toolConfig": TOOLS},
        {"messages": [{"role": "user", "content": "q"}], "toolConfig": TOOLS},
        {"messages": [{"role": "user", "content": []}], "toolConfig": TOOLS},
        {"messages": [{"content": [{"text": "no role"}]}], "toolConfig": TOOLS},
        # Blocks a cache point may not follow.
        {"messages": [user("q", " ")], "toolConfig": TOOLS},
        {"messages": [{"role": "user", "content": [{"guardContent": {}}]}], "toolConfig": TOOLS},
        {"messages": [{"role": "user", "content": ["q"]}], "toolConfig": TOOLS},
        {"messages": [user("q")], "toolConfig": "x"},
        {"messages": [user("q")], "toolConfig": TOOLS, "system": "s"},
        {"toolConfig": TOOLS},
    ],
)
def test_left_alone(body):
    assert add_cache_points(body) is None
