"""BRIDGE_BEDROCK_CONVERSE_CACHE through the real routes."""

import json

import pytest

from tests.contract.test_converse_passthrough import FRAMES, REPLY, bridge, wire  # noqa: F401
from tests.fake_bedrock import FakeBedrock

TOOLS = {"tools": [{"toolSpec": {"name": "find", "inputSchema": {"json": {"type": "object"}}}}]}
POINT = {"cachePoint": {"type": "default"}}


def fake(op):
    return (
        FakeBedrock(chunks=FRAMES)
        if op == "converse-stream"
        else FakeBedrock(body=json.dumps(REPLY).encode())
    )


@pytest.mark.parametrize("op", ["converse", "converse-stream"])
def test_on_adds_the_point_and_nothing_else(bridge, op):  # noqa: F811
    b = bridge(fake(op), BRIDGE_BEDROCK_CONVERSE_CACHE="on")
    guard = {"guardrailIdentifier": "gr-1", "guardrailVersion": "3"}
    body = wire(toolConfig=TOOLS, guardrailConfig=guard, system=[{"text": "你好 \ud800"}])
    assert b.post(op, body).status_code == 200
    sent, asked = json.loads(b.fake.received[0].body), json.loads(body)
    assert sent["messages"][0]["content"].pop() == POINT
    assert sent == asked
    assert b.counters["bedrock.converse.cache_points"] == 1
    assert b.charged == 424 and b.reserved == 0


@pytest.mark.parametrize("env", [{}, {"BRIDGE_BEDROCK_CONVERSE_CACHE": "off"}])
def test_off_forwards_the_same_bytes(bridge, env):  # noqa: F811
    b = bridge(fake("converse"), **env)
    body = wire(toolConfig=TOOLS)
    b.post("converse", body)
    assert b.fake.received[0].body == body
    assert b.counters["bedrock.converse.cache_points"] == 0


def test_on_without_tools_forwards_the_same_bytes(bridge):  # noqa: F811
    b = bridge(fake("converse"), BRIDGE_BEDROCK_CONVERSE_CACHE="on")
    body = wire()
    b.post("converse", body)
    assert b.fake.received[0].body == body


def test_a_number_json_cannot_write_back_keeps_the_original_bytes(bridge):  # noqa: F811
    b = bridge(fake("converse"), BRIDGE_BEDROCK_CONVERSE_CACHE="on")
    body = wire(toolConfig=TOOLS)[:-1] + b', "additionalModelRequestFields": {"x": 1e400}}'
    assert b.post("converse", body).status_code == 200
    assert b.fake.received[0].body == body
    assert b.counters["bedrock.converse.cache_points"] == 0
