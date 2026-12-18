"""Launch the real bridge app with fake model and embedding backends, for contract tests
run from CodeKB's environment (scripts/run_codekb_contract.sh). Not used in production.

FAKE_LLM_MODE=normal | no_content (a response without `content`, the negative control).
"""

import os

from bridge.app import create_app
from bridge.config import load_settings
from bridge.usage import UsageLedger
from bridge.vectors.store import VectorStore
from tests.fakes import FakeEmbedder, FakeLLM


def app():
    settings = load_settings()
    mode = os.environ.get("FAKE_LLM_MODE", "normal")
    llm = FakeLLM(text="FAKE-SUMMARY-TEXT")
    if mode == "no_content":
        llm.response = {
            "id": "msg_x",
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "usage": {},
        }
    return create_app(
        settings,
        store=VectorStore(settings.database_url, settings.embed_dimension, settings.embed_model),
        ledger=UsageLedger(settings.usage_db_path),
        llm=llm,
        embedder=FakeEmbedder(settings.embed_dimension),
    )
