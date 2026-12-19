"""BRIDGE_BEDROCK_REQUESTS_PER_MINUTE through the real routes: analysis and chat share one pace,
and a request waiting for its turn holds no token budget."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.contract.test_converse_passthrough import MODEL, bridge, until, wire  # noqa: F401
from tests.fake_bedrock import FakeBedrock, anthropic_reply
from tests.sigv4 import signed_headers

INVOKE = json.dumps(
    {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "q"}],
    }
).encode()


class TimedBedrock(FakeBedrock):
    def _handle(self, request):
        self.times = [*getattr(self, "times", []), time.monotonic()]
        return super()._handle(request)


def fake():
    return TimedBedrock(body=json.dumps(anthropic_reply()).encode())


def send(b, op, timeout=20.0):
    body = INVOKE if op == "invoke" else wire()
    url = f"{b.endpoint}/model/{MODEL}/{op}"
    return httpx.post(url, content=body, headers=signed_headers("POST", url, body), timeout=timeout)


def test_analysis_and_chat_share_the_pace(bridge):  # noqa: F811
    b = bridge(fake(), BRIDGE_BEDROCK_REQUESTS_PER_MINUTE="120")  # one every 0.5 s
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda op: send(b, op), ["invoke", "converse", "invoke", "converse"]))
    assert [r.status_code for r in done] == [200] * 4
    # The whole span, not each gap: one late arrival on a slow machine shortens the gap after it.
    assert len(b.fake.times) == 4
    assert b.fake.times[-1] - b.fake.times[0] > 1.3, b.fake.times
    assert b.counters["bedrock.rate_waits"] == 3


def test_without_the_setting_nothing_waits(bridge):  # noqa: F811
    b = bridge(fake())
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda op: send(b, op), ["invoke", "converse"] * 2))
    assert b.counters["bedrock.rate_waits"] == 0
    assert len(b.fake.times) == 4


def test_a_waiting_analysis_holds_no_budget(bridge):  # noqa: F811
    b = bridge(fake(), BRIDGE_BEDROCK_REQUESTS_PER_MINUTE="12")  # one every 5 s
    assert send(b, "invoke").status_code == 200
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(send, b, "invoke")
        assert until(lambda: b.counters["bedrock.rate_waits"] == 1)
        assert b.reserved == 0 and len(b.fake.received) == 1
        assert waiting.result().status_code == 200
    assert len(b.fake.received) == 2


@pytest.mark.parametrize("op", ["converse", "converse-stream"])
def test_a_chat_that_leaves_while_waiting_is_never_sent(bridge, op):  # noqa: F811
    b = bridge(fake(), BRIDGE_BEDROCK_REQUESTS_PER_MINUTE="1")
    assert send(b, "invoke").status_code == 200
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(send, b, op, 1.0)
        assert until(lambda: b.counters["bedrock.rate_waits"] == 1)
        assert b.reserved == 0
        with pytest.raises(httpx.ReadTimeout):
            waiting.result()
    assert until(lambda: not b.app.state.converse_active)
    assert b.app.state.converse_slots._value == b.app.state.settings.converse_concurrency
    assert b.reserved == 0 and len(b.fake.received) == 1
