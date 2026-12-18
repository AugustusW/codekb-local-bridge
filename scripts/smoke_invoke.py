"""One real InvokeModel through the full bridge route (signature, allowlist, budget,
redaction, Anthropic backend, ledger). Spends roughly 30 tokens.

    BRIDGE_ANTHROPIC_KEY_FILE=/path/to/anthropic.key .venv/bin/python scripts/smoke_invoke.py

The ledger is BRIDGE_USAGE_DB (default ~/.local/state/codekb-local-bridge/usage.sqlite3),
so this call counts toward the same daily limit as later runs on this machine.
"""

import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.app import create_app  # noqa: E402
from bridge.config import load_settings  # noqa: E402
from bridge.limits import utc_day  # noqa: E402
from bridge.llm.anthropic_backend import AnthropicBackend  # noqa: E402
from bridge.usage import UsageLedger  # noqa: E402
from tests.fakes import FakeEmbedder  # noqa: E402
from tests.live import client, free_port, serve  # noqa: E402

MODEL_ID = "us.anthropic.claude-opus-4-6-v1"


def main() -> int:
    key_file = os.path.expanduser(os.environ["BRIDGE_ANTHROPIC_KEY_FILE"])
    usage_db = os.path.expanduser(
        os.environ.get("BRIDGE_USAGE_DB", "~/.local/state/codekb-local-bridge/usage.sqlite3")
    )
    Path(usage_db).parent.mkdir(parents=True, exist_ok=True)
    port = free_port()
    with tempfile.TemporaryDirectory() as tmp:
        secret_file = Path(tmp) / "secret"
        secret = secrets.token_hex(16)
        secret_file.write_text(secret)
        settings = load_settings(
            {
                "BRIDGE_ACCESS_KEY_ID": "SMOKEKEY",
                "BRIDGE_SECRET_ACCESS_KEY_FILE": str(secret_file),
                "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}",
                "BRIDGE_DATABASE_URL": "postgresql://unused/unused",
                "BRIDGE_VECTOR_BUCKET": "unused",
                "BRIDGE_VECTOR_INDEX": "unused",
                "BRIDGE_EMBED_PRIMARY_URL": "http://unused:11434",
                "BRIDGE_ANTHROPIC_KEY_FILE": key_file,
                "BRIDGE_MODEL_MAP": json.dumps({MODEL_ID: "claude-haiku-5-5"}),
                "BRIDGE_USAGE_DB": usage_db,
                "BRIDGE_DAILY_TOKEN_LIMIT": os.environ.get("BRIDGE_DAILY_TOKEN_LIMIT", "2000000"),
                "BRIDGE_TOTAL_TOKEN_LIMIT": os.environ.get("BRIDGE_TOTAL_TOKEN_LIMIT", "10000000"),
                "BRIDGE_MAX_CONCURRENCY": "2",
            }
        )
        ledger = UsageLedger(usage_db)
        app = create_app(
            settings,
            ledger=ledger,
            llm=AnthropicBackend(key_file, 2),
            embedder=FakeEmbedder(settings.embed_dimension),
        )
        with serve(app, port) as endpoint:
            c = client("bedrock-runtime", endpoint, secret=secret, access_key="SMOKEKEY")
            body = {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 20,
                "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            }
            r = c.invoke_model(modelId=MODEL_ID, body=json.dumps(body))
            out = json.loads(r["body"].read())
            print("stop_reason:", out["stop_reason"])
            print("text:", [b.get("text") for b in out["content"] if b.get("type") == "text"])
            print("usage:", out["usage"])
            print("counters:", dict(app.state.counters))
        ledger.open()
        print("ledger day_total:", ledger.day_total(utc_day(time.time())))
        print("ledger grand_total:", ledger.grand_total())
    return 0


if __name__ == "__main__":
    sys.exit(main())
