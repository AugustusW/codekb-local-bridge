import base64
import copy

import pytest

from bridge.converse import add_auto_cache, converse_max_tokens, to_messages_request
from bridge.errors import AwsError


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def user(*blocks) -> dict:
    return {"role": "user", "content": list(blocks)}


def ask(*blocks, **extra) -> dict:
    return {"messages": [user(*(blocks or ({"text": "q"},)))], "inferenceConfig": {"maxTokens": 100}, **extra}


def refused(body) -> str:
    with pytest.raises(AwsError) as e:
        to_messages_request(body)
    assert (e.value.code, e.value.status) == ("ValidationException", 400)
    return e.value.message


TOOL = {"toolSpec": {"name": "search", "description": "d", "inputSchema": {"json": {"type": "object"}}}}
TOOL_TURN = {
    "system": [{"text": "sys"}],
    "messages": [
        user({"text": "q"}),
        {
            "role": "assistant",
            "content": [
                {"reasoningContent": {"reasoningText": {"text": "", "signature": "SIG=="}}},
                {"reasoningContent": {"redactedContent": b64("opaque+/=")}},
                {"toolUse": {"toolUseId": "t1", "name": "search", "input": {"q": "a"}}},
                {"toolUse": {"toolUseId": "t2", "name": "search", "input": {}}},
            ],
        },
        user(
            {"toolResult": {"toolUseId": "t1", "content": [{"json": {"k": "值"}}], "status": "success"}},
            {"toolResult": {"toolUseId": "t2", "content": [{"text": ""}], "status": "error"}},
        ),
    ],
    "toolConfig": {"tools": [TOOL], "toolChoice": {"auto": {}}},
    "inferenceConfig": {"maxTokens": 16000},
    "additionalModelRequestFields": {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "low"},
    },
}


def test_tool_turn_maps_exactly():
    before = copy.deepcopy(TOOL_TURN)
    assert to_messages_request(TOOL_TURN) == {
        "system": [{"type": "text", "text": "sys"}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "q"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "SIG=="},
                    {"type": "redacted_thinking", "data": "opaque+/="},
                    {"type": "tool_use", "id": "t1", "name": "search", "input": {"q": "a"}},
                    {"type": "tool_use", "id": "t2", "name": "search", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": '{"k": "值"}'}],
                    },
                    {"type": "tool_result", "tool_use_id": "t2", "is_error": True},
                ],
            },
        ],
        "tools": [{"name": "search", "description": "d", "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "auto"},
        "max_tokens": 16000,
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "low"},
    }
    assert TOOL_TURN == before  # input not mutated


def test_additional_fields_are_not_shared_with_the_input():
    body = ask(additionalModelRequestFields={"thinking": {"type": "adaptive"}})
    to_messages_request(body)["thinking"]["type"] = "changed"
    assert body["additionalModelRequestFields"]["thinking"]["type"] == "adaptive"


@pytest.mark.parametrize(
    "choice,expected",
    [
        ({"auto": {}}, {"type": "auto"}),
        ({"any": {}}, {"type": "any"}),
        ({"tool": {"name": "search"}}, {"type": "tool", "name": "search"}),
    ],
)
def test_tool_choice(choice, expected):
    out = to_messages_request(ask(toolConfig={"tools": [TOOL], "toolChoice": choice}))
    assert out["tool_choice"] == expected


def test_inference_config():
    out = to_messages_request(
        {
            **ask(),
            "inferenceConfig": {"maxTokens": 5, "temperature": 0.5, "topP": 0.9, "stopSequences": ["x"]},
        }
    )
    assert {k: out[k] for k in ("max_tokens", "temperature", "top_p", "stop_sequences")} == {
        "max_tokens": 5,
        "temperature": 0.5,
        "top_p": 0.9,
        "stop_sequences": ["x"],
    }
    assert converse_max_tokens({"inferenceConfig": {"maxTokens": 5}}) == 5
    assert converse_max_tokens({}) is None and converse_max_tokens({"inferenceConfig": None}) is None


@pytest.mark.parametrize(
    "name,body",
    [
        ("image", ask({"image": {"format": "png", "source": {"bytes": "AA=="}}})),
        ("document", ask({"document": {"name": "d", "source": {"bytes": "AA=="}}})),
        ("guardContent", ask({"guardContent": {"text": {"text": "x"}}})),
        ("guardContent", ask(system=[{"guardContent": {"text": {"text": "x"}}}])),
        ("image", ask({"toolResult": {"toolUseId": "t", "content": [{"image": {}}]}})),
        ("systemTool", ask(toolConfig={"tools": [{"systemTool": {"name": "x"}}]})),
        ("guardrailConfig", ask(guardrailConfig={"guardrailIdentifier": "g"})),
        ("promptVariables", ask(promptVariables={"a": {"text": "b"}})),
        ("additionalModelResponseFieldPaths", ask(additionalModelResponseFieldPaths=["/x"])),
        ("serviceTier", ask(serviceTier={"type": "priority"})),
        ("outputConfig", ask(outputConfig={"effort": "low"})),
        ("topK", {**ask(), "inferenceConfig": {"maxTokens": 5, "topK": 3}}),
    ],
)
def test_unsupported_is_refused_by_name(name, body):
    assert name in refused(body)


def test_empty_optional_fields_count_as_absent():
    out = to_messages_request(
        ask(system=[], guardrailConfig=None, promptVariables={}, additionalModelRequestFields={})
    )
    assert set(out) == {"messages", "max_tokens"}


@pytest.mark.parametrize(
    "field",
    "model messages system tools tool_choice max_tokens stream temperature top_p stop_sequences "
    "anthropic_beta".split(),
)
def test_additional_fields_cannot_override(field):
    assert field in refused(ask(additionalModelRequestFields={field: "x"}))


def test_anthropic_version_is_dropped():
    out = to_messages_request(ask(additionalModelRequestFields={"anthropic_version": "bedrock-2023-05-31"}))
    assert set(out) == {"messages", "max_tokens"}


def test_unsigned_reasoning_is_refused():
    body = ask()
    body["messages"].append(
        {"role": "assistant", "content": [{"reasoningContent": {"reasoningText": {"text": "x"}}}]}
    )
    assert "signature" in refused(body)


def test_cache_point_goes_on_the_previous_block():
    point = {"cachePoint": {"type": "default"}}
    hour = {"cachePoint": {"type": "default", "ttl": "1h"}}
    out = to_messages_request(
        ask(
            {"text": "a"},
            point,
            {"text": "b"},
            system=[{"text": "s"}, hour],
            toolConfig={"tools": [TOOL, point]},
        )
    )
    mark = {"type": "ephemeral"}
    assert out["messages"][0]["content"] == [
        {"type": "text", "text": "a", "cache_control": mark},
        {"type": "text", "text": "b"},
    ]
    assert out["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert out["tools"][0]["cache_control"] == mark


def test_cache_point_needs_a_cacheable_block_before_it():
    point = {"cachePoint": {"type": "default"}}
    assert "cachePoint" in refused(ask(point))
    body = ask()
    reasoning = {"reasoningContent": {"reasoningText": {"text": "x", "signature": "s"}}}
    body["messages"].append({"role": "assistant", "content": [reasoning, point]})
    assert "cachePoint" in refused(body)


@pytest.mark.parametrize(
    "body",
    [
        {"inferenceConfig": {"maxTokens": 5}},
        {"messages": "x"},
        {"messages": ["x"]},
        {"messages": [{"role": "user", "content": "x"}]},
        {"messages": [{"content": [{"text": "x"}]}]},
        ask("x"),
        ask({}),
        ask({"text": 3}),
        ask({"text": "a", "toolUse": {}}),
        ask({"toolUse": {"name": "n", "input": {}}}),
        ask({"toolResult": {"content": []}}),
        ask({"toolResult": {"toolUseId": "t", "content": "x"}}),
        ask({"reasoningContent": {"redactedContent": "not base64!"}}),
        ask({"reasoningContent": {"redactedContent": base64.b64encode(b"\xff\xfe").decode()}}),
        ask({"reasoningContent": "x"}),
        ask(system="x"),
        ask(toolConfig={"tools": "x"}),
        ask(toolConfig={"tools": [{"toolSpec": {"name": "n"}}]}),
        ask(toolConfig={"tools": [TOOL], "toolChoice": {"other": {}}}),
        ask(additionalModelRequestFields="x"),
        {**ask(), "inferenceConfig": "x"},
    ],
)
def test_malformed_shapes_are_400(body):
    refused(body)


def test_auto_cache():
    tools = to_messages_request(ask(toolConfig={"tools": [TOOL]}))
    assert add_auto_cache(tools) == {**tools, "cache_control": {"type": "ephemeral"}}
    assert "cache_control" not in tools
    plain = to_messages_request(ask())
    assert add_auto_cache(plain) == plain
    marked = to_messages_request(
        ask({"text": "a"}, {"cachePoint": {"type": "default"}}, toolConfig={"tools": [TOOL]})
    )
    assert add_auto_cache(marked) == marked


def test_auto_cache_ignores_the_word_inside_content():
    # A tool input that happens to contain the key is not a cache breakpoint.
    body = ask(toolConfig={"tools": [TOOL]})
    body["messages"].append(
        {
            "role": "assistant",
            "content": [{"toolUse": {"toolUseId": "t", "name": "n", "input": {"cache_control": 1}}}],
        }
    )
    assert "cache_control" in add_auto_cache(to_messages_request(body))
