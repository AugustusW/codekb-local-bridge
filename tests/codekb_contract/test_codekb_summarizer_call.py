"""CodeKB's own summarizer Bedrock call (`TopDownSummarizer._call_bedrock`) against the bridge.

The bridge runs with a fake model backend (tests/fake_bridge.py), so no tokens are spent.
FAKE_LLM_MODE=no_content is the negative control: CodeKB must then raise.
"""

import os

import pytest

pytestmark = pytest.mark.codekb
pytest.importorskip(
    "src.vector.topdown_summarizer", reason="runs in CodeKB's environment: run_codekb_contract.sh"
)


class _DummyService:
    def get_business_relevance_tier(self, *args, **kwargs):
        return None


@pytest.fixture
def summarizer():
    assert os.environ.get("AWS_ENDPOINT_URL_BEDROCK_RUNTIME"), "run through scripts/run_codekb_contract.sh"
    from src.vector.topdown_summarizer import TopDownSummarizer

    return TopDownSummarizer("/tmp/contract-space", "contract-space", codekb_service=_DummyService())


def test_call_bedrock_returns_parsed_text(summarizer):
    if os.environ.get("FAKE_LLM_MODE", "normal") != "normal":
        pytest.skip("normal mode only")
    text, stop_reason = summarizer._call_bedrock("Describe these functions.", "def f():\n    return 1\n")
    assert text == "FAKE-SUMMARY-TEXT"
    assert stop_reason == "end_turn"
    assert summarizer.token_usage.totals()  # CodeKB recorded usage from the response


def test_call_bedrock_fails_without_content(summarizer):
    if os.environ.get("FAKE_LLM_MODE") != "no_content":
        pytest.skip("negative control mode only")
    with pytest.raises(RuntimeError, match="Bedrock call failed"):
        summarizer._call_bedrock("Describe these functions.", "def f():\n    return 1\n")
