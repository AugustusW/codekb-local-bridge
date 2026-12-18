"""Redaction on the prompt text CodeKB's own SummarizationPacker produces (not a hand-made
imitation): source code inside JSON strings. Pure computation, no network, no tokens.
Every secret below is synthetic."""

import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.codekb
packer_mod = pytest.importorskip(
    "src.vector.summarization_packer", reason="runs in CodeKB's environment: run_codekb_contract.sh"
)
# bridge.redaction uses the standard library only, so it imports in CodeKB's environment too.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from bridge.redaction import PLACEHOLDER, redact_messages  # noqa: E402

AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # pragma: allowlist secret
TELEGRAM = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"  # pragma: allowlist secret
SOURCE = f'def connect():\n    aws_secret_access_key = "{AWS_SECRET}"\n{TELEGRAM}\n    return 1\n'


def test_packer_output_is_redacted():
    graph = {"id": "m.connect", "type": "function", "source": SOURCE, "calls": []}
    packer = packer_mod.SummarizationPacker(
        fetch_graph=lambda _id, _depth: graph, description_cache={}, max_depth=2, max_input_words=0
    )
    [call] = packer.build_individual("m.connect")
    assert AWS_SECRET.replace("/", "\\/") in call.text or AWS_SECRET in call.text  # it is in there
    body = {"max_tokens": 10, "messages": [{"role": "user", "content": "Describe.\n\n" + call.text}]}
    new, counts = redact_messages(body)
    text = new["messages"][0]["content"]
    assert counts["aws_secret_access_key"] == 1 and counts["telegram_bot_token"] == 1, counts
    assert AWS_SECRET not in text and TELEGRAM not in text
    assert PLACEHOLDER in text
    # CodeKB's data block still parses after redaction.
    json.loads(text[text.index("[") :])
