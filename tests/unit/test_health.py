import logging

import pytest
from fastapi.testclient import TestClient

from bridge.app import create_app
from bridge.config import load_settings
from bridge.errors import ConfigError
from bridge.health import startup_checks
from bridge.usage import UsageLedger
from tests.fakes import FakeLLM
from tests.sigv4 import signed_headers


def entry(ok=True, dim=1024, digest="d1", error=None):
    return {"ok": ok, "dimension": dim, "digest": digest, "error": error if not ok else None}


class ReportEmbedder:
    def __init__(self, primary, fallback=None):
        self.report = {"primary": primary, "fallback": fallback}
        self.last_backend = "primary"

    async def check(self):
        return self.report


class FakeStore:
    def __init__(self, ok=True, open_error=None):
        self.ok, self.open_error, self.opened = ok, open_error, False

    async def open(self):
        if self.open_error:
            raise self.open_error
        self.opened = True

    async def close(self):
        pass

    async def ping(self):
        return self.ok

    async def count(self):
        return 7


@pytest.fixture
def settings(base_env):
    return load_settings({**base_env, "BRIDGE_ALLOWED_HOSTS": "testserver"})


async def run_checks(settings, tmp_path, embedder, store=None, llm=None):
    await startup_checks(
        settings, store or FakeStore(), UsageLedger(str(tmp_path / "u.db")), embedder, llm or FakeLLM()
    )


async def test_startup_passes_with_matching_endpoints(settings, tmp_path):
    await run_checks(settings, tmp_path, ReportEmbedder(entry(), entry()))


async def test_startup_refuses_when_fallback_dimension_differs(settings, tmp_path):
    with pytest.raises(ConfigError, match="768"):
        await run_checks(settings, tmp_path, ReportEmbedder(entry(), entry(dim=768)))


async def test_startup_refuses_when_fallback_digest_differs(settings, tmp_path):
    with pytest.raises(ConfigError, match="different build of bge-m3"):
        await run_checks(settings, tmp_path, ReportEmbedder(entry(digest="a"), entry(digest="b")))


async def test_startup_warns_but_starts_when_digest_unavailable(settings, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    await run_checks(settings, tmp_path, ReportEmbedder(entry(digest="a"), entry(digest=None)))
    assert "digest unavailable" in caplog.text


async def test_startup_refuses_when_primary_down(settings, tmp_path):
    with pytest.raises(ConfigError, match="startup check failed at embedding: .*primary"):
        await run_checks(settings, tmp_path, ReportEmbedder(entry(ok=False, error="unavailable: refused")))


async def test_startup_refuses_when_fallback_down(settings, tmp_path):
    with pytest.raises(ConfigError, match="fallback"):
        await run_checks(settings, tmp_path, ReportEmbedder(entry(), entry(ok=False, error="unavailable: x")))


async def test_startup_names_failing_step(settings, tmp_path):
    with pytest.raises(ConfigError, match="startup check failed at vector database: .*dimension"):
        await run_checks(
            settings,
            tmp_path,
            ReportEmbedder(entry()),
            store=FakeStore(open_error=ConfigError("dimension 8")),
        )

    class NoKey(FakeLLM):
        async def check(self):
            raise ConfigError("BRIDGE_ANTHROPIC_KEY_FILE is empty")

    with pytest.raises(ConfigError, match="startup check failed at model backend credentials"):
        await run_checks(settings, tmp_path, ReportEmbedder(entry()), llm=NoKey())


def app_with(settings, tmp_path, store=None, embedder=None):
    ledger = UsageLedger(str(tmp_path / "u.db"))
    return create_app(
        settings,
        store=store or FakeStore(),
        ledger=ledger,
        embedder=embedder or ReportEmbedder(entry()),
        llm=FakeLLM(),
    )


def test_healthz_ok(settings, tmp_path):
    with TestClient(app_with(settings, tmp_path)) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {
        "database": "ok",
        "usage_ledger": "ok",
        "embed_primary": "ok",
        "embed_fallback": "unset",
        "llm_backend": "anthropic",
    }


def test_healthz_503_when_db_down(settings, tmp_path):
    with TestClient(app_with(settings, tmp_path, store=FakeStore(ok=False))) as c:
        r = c.get("/healthz")
    assert r.status_code == 503 and r.json()["database"] == "error"


def test_healthz_503_when_embedding_down(settings, tmp_path):
    emb = ReportEmbedder(entry(), entry(ok=False, error="unavailable: x"))
    with TestClient(app_with(settings, tmp_path, embedder=emb)) as c:
        r = c.get("/healthz")
    assert r.status_code == 503 and r.json()["embed_fallback"] == "error"


def test_healthz_exposes_no_usage_or_urls(settings, tmp_path):
    with TestClient(app_with(settings, tmp_path)) as c:
        text = c.get("/healthz").text
    for needle in ("10.0.0.247", "11434", "postgresql", "total", "sk-", "test-secret"):
        assert needle not in text


def test_stats_requires_signature(settings, tmp_path):
    with TestClient(app_with(settings, tmp_path)) as c:
        assert c.get("/_bridge/stats").status_code == 403
        r = c.get("/_bridge/stats", headers=signed_headers("GET", "http://testserver/_bridge/stats"))
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"counters", "unknown_ops", "usage", "vector_rows", "started_at"}
    assert body["vector_rows"] == 7 and body["usage"]["grand_total"] == 0
    assert body["started_at"].endswith("Z")


def test_stats_not_recorded_as_unknown(settings, tmp_path):
    app = app_with(settings, tmp_path)
    with TestClient(app) as c:
        c.get("/_bridge/stats", headers=signed_headers("GET", "http://testserver/_bridge/stats"))
        c.get("/healthz")
    assert list(app.state.unknown_ops) == []
