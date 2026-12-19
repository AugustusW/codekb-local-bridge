import base64
import json

import botocore.session
import pytest
from botocore.parsers import create_parser

from bridge.converse import (
    StreamTranslator,
    converse_stop_reason,
    converse_usage,
    to_converse_response,
    to_messages_request,
)
from bridge.limits import usage_tokens

REDACTED = "Eo+/=資料"


def start(**usage):
    return {"type": "message_start", "message": {"role": "assistant", "content": [], "usage": usage}}


def block(index, content_block):
    return {"type": "content_block_start", "index": index, "content_block": content_block}


def delta(index, **d):
    return {"type": "content_block_delta", "index": index, "delta": d}


def stop(index):
    return {"type": "content_block_stop", "index": index}


def message_delta(reason, **usage):
    return {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": usage}


END = {"type": "message_stop"}


def run(*events):
    t = StreamTranslator()
    return t, [out for e in events for out in t.feed(e)]


def test_stream_sequence_text_thinking_tool():
    t, out = run(
        start(input_tokens=10, output_tokens=1),
        block(0, {"type": "thinking", "thinking": "", "signature": ""}),
        delta(0, type="thinking_delta", thinking=""),
        delta(0, type="thinking_delta", thinking="hmm"),
        delta(0, type="signature_delta", signature="SIG=="),
        stop(0),
        block(1, {"type": "redacted_thinking", "data": REDACTED}),
        stop(1),
        block(2, {"type": "text", "text": ""}),
        delta(2, type="text_delta", text="Let me look."),
        stop(2),
        block(3, {"type": "tool_use", "id": "t1", "name": "search", "input": {}}),
        delta(3, type="input_json_delta", partial_json=""),
        delta(3, type="input_json_delta", partial_json='{"q": '),
        delta(3, type="input_json_delta", partial_json='"a"}'),
        stop(3),
        message_delta("tool_use", output_tokens=40),
        END,
    )
    redacted = base64.b64encode(REDACTED.encode()).decode()

    def d(i, value):
        return ("contentBlockDelta", {"contentBlockIndex": i, "delta": value})

    def s(i):
        return ("contentBlockStop", {"contentBlockIndex": i})

    assert out == [
        ("messageStart", {"role": "assistant"}),
        d(0, {"reasoningContent": {"text": "hmm"}}),
        d(0, {"reasoningContent": {"signature": "SIG=="}}),
        s(0),
        d(1, {"reasoningContent": {"redactedContent": redacted}}),
        s(1),
        d(2, {"text": "Let me look."}),
        s(2),
        (
            "contentBlockStart",
            {"contentBlockIndex": 3, "start": {"toolUse": {"toolUseId": "t1", "name": "search"}}},
        ),
        d(3, {"toolUse": {"input": ""}}),
        d(3, {"toolUse": {"input": '{"q": '}}),
        d(3, {"toolUse": {"input": '"a"}'}}),
        s(3),
    ]
    # The end is held back so the caller can settle the ledger before the client sees it.
    assert t.final and t.stopped and not t.unknown
    assert t.finish(12) == [
        ("messageStop", {"stopReason": "tool_use"}),
        (
            "metadata",
            {
                "usage": {
                    "inputTokens": 10,
                    "outputTokens": 40,
                    "cacheReadInputTokens": 0,
                    "cacheWriteInputTokens": 0,
                    "totalTokens": 50,
                },
                "metrics": {"latencyMs": 12},
            },
        ),
    ]


def test_redacted_round_trip():
    _, out = run(start(), block(0, {"type": "redacted_thinking", "data": REDACTED}))
    content = out[1][1]["delta"]["reasoningContent"]
    body = {"messages": [{"role": "assistant", "content": [{"reasoningContent": content}]}]}
    assert to_messages_request(body)["messages"][0]["content"] == [
        {"type": "redacted_thinking", "data": REDACTED}
    ]


def test_initial_content_of_a_block_is_not_lost():
    _, out = run(
        start(),
        block(0, {"type": "text", "text": "Hi"}),
        block(1, {"type": "thinking", "thinking": "a", "signature": "S"}),
    )
    assert [o[1]["delta"] for o in out[1:]] == [
        {"text": "Hi"},
        {"reasoningContent": {"text": "a"}},
        {"reasoningContent": {"signature": "S"}},
    ]


def test_usage_is_cumulative_not_summed():
    t, _ = run(
        start(input_tokens=10, cache_read_input_tokens=5, cache_creation_input_tokens=3, output_tokens=1)
    )
    assert t.input_tokens == 18 and not t.final
    t.feed(message_delta("end_turn", output_tokens=40, input_tokens=None))
    assert t.final and not t.stopped
    assert converse_usage(t.usage)["totalTokens"] == 58 == usage_tokens({"usage": t.usage})


def test_input_tokens_unknown_before_message_start():
    assert StreamTranslator().input_tokens is None


def test_truncated_tool_input_is_passed_as_is():
    t, out = run(
        start(),
        block(0, {"type": "tool_use", "id": "t", "name": "n", "input": {}}),
        delta(0, type="input_json_delta", partial_json='{"q": "a'),
        stop(0),
        message_delta("max_tokens", output_tokens=9),
        END,
    )
    assert ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"q": "a'}}}) in out
    assert t.finish(1)[0] == ("messageStop", {"stopReason": "max_tokens"})


@pytest.mark.parametrize(
    "claude,converse,known",
    [
        ("end_turn", "end_turn", True),
        ("tool_use", "tool_use", True),
        ("max_tokens", "max_tokens", True),
        ("stop_sequence", "stop_sequence", True),
        ("model_context_window_exceeded", "model_context_window_exceeded", True),
        ("refusal", "content_filtered", True),
        ("pause_turn", "end_turn", False),
        (None, "end_turn", False),
    ],
)
def test_stop_reasons(claude, converse, known):
    assert converse_stop_reason(claude) == (converse, not known)


def test_unknown_types_are_counted_by_name_only():
    t, out = run(
        start(),
        block(0, {"type": "server_tool_use", "input": {"secret": "x"}}),
        delta(0, type="citations_delta", citation={"cited_text": "secret"}),
        stop(0),
        message_delta("pause_turn", output_tokens=1),
        {"type": "ping"},
        END,
    )
    t.finish(0)
    assert dict(t.unknown) == {"server_tool_use": 1, "citations_delta": 1, "pause_turn": 1}
    assert "secret" not in json.dumps(out)


def test_non_stream_response_parses_with_botocore():
    t, out = run(
        start(input_tokens=7, output_tokens=1, cache_read_input_tokens=None),
        block(0, {"type": "thinking", "thinking": "", "signature": ""}),
        delta(0, type="signature_delta", signature="S"),
        stop(0),
        block(1, {"type": "redacted_thinking", "data": REDACTED}),
        stop(1),
        block(2, {"type": "server_tool_use", "input": {}}),
        stop(2),
        block(3, {"type": "text", "text": ""}),
        delta(3, type="text_delta", text="H"),
        delta(3, type="text_delta", text="i"),
        stop(3),
        block(4, {"type": "tool_use", "id": "t1", "name": "search", "input": {}}),
        delta(4, type="input_json_delta", partial_json='{"q"'),
        delta(4, type="input_json_delta", partial_json=": 1}"),
        stop(4),
        message_delta("refusal", output_tokens=3),
        END,
    )
    body = to_converse_response(out + t.finish(5))
    shape = (
        botocore.session.get_session()
        .get_service_model("bedrock-runtime")
        .operation_model("Converse")
        .output_shape
    )
    parsed = create_parser("rest-json").parse(
        {"status_code": 200, "headers": {}, "body": json.dumps(body).encode()}, shape
    )
    assert parsed["output"]["message"] == {
        "role": "assistant",
        "content": [
            {"reasoningContent": {"reasoningText": {"text": "", "signature": "S"}}},
            {"reasoningContent": {"redactedContent": REDACTED.encode()}},
            {"text": "Hi"},
            {"toolUse": {"toolUseId": "t1", "name": "search", "input": {"q": 1}}},
        ],
    }
    assert parsed["stopReason"] == "content_filtered"
    assert parsed["usage"]["totalTokens"] == 10 and parsed["metrics"]["latencyMs"] == 5


def test_an_end_without_final_usage_is_not_complete():
    t, _ = run(start(input_tokens=7, output_tokens=1), END)
    assert not t.stopped and not t.final
