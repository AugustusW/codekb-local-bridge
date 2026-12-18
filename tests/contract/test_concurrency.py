"""CodeKB defaults to 40 parallel workers: the bridge must not 500 under that load."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from bridge.app import create_app
from bridge.config import load_settings
from bridge.usage import UsageLedger
from bridge.vectors.store import VectorStore
from tests.fakes import FakeEmbedder, FakeLLM
from tests.live import client, free_port, serve

pytestmark = pytest.mark.db
DIM = 4
MODEL = "us.anthropic.claude-opus-4-6-v1"


class SlowLLM(FakeLLM):
    async def invoke(self, model, body):
        await asyncio.sleep(0.2)
        return await super().invoke(model, body)


def test_forty_concurrent_requests(base_env, db_url, tmp_path):
    port = free_port()
    settings = load_settings(
        {
            **base_env,
            "BRIDGE_ALLOWED_HOSTS": f"127.0.0.1:{port}",
            "BRIDGE_EMBED_DIMENSION": str(DIM),
            "BRIDGE_DAILY_TOKEN_LIMIT": "100000000",
            "BRIDGE_MAX_CONCURRENCY": "8",
        }
    )
    llm = SlowLLM()
    app = create_app(
        settings,
        store=VectorStore(db_url, DIM, settings.embed_model, pool_max=20),
        ledger=UsageLedger(str(tmp_path / "u.db")),
        llm=llm,
        embedder=FakeEmbedder(DIM),
    )
    with serve(app, port) as endpoint:
        s3v = client("s3vectors", endpoint)
        s3v.put_vectors(
            vectorBucketName="codekb-vectors",
            indexName="codekb-index",
            vectors=[
                {"key": f"k{i}", "data": {"float32": [1.0, 0, 0, float(i)]}, "metadata": {"i": i}}
                for i in range(50)
            ],
        )
        s3v_many = client("s3vectors", endpoint, max_pool_connections=50)
        br = client("bedrock-runtime", endpoint, max_pool_connections=50)

        def query(_):
            r = s3v_many.query_vectors(
                vectorBucketName="codekb-vectors",
                indexName="codekb-index",
                queryVector={"float32": [1.0, 0, 0, 0]},
                topK=10,
                returnDistance=True,
            )
            return r["ResponseMetadata"]["HTTPStatusCode"]

        def invoke(_):
            body = {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "x"}],
            }
            r = br.invoke_model(modelId=MODEL, body=json.dumps(body))
            return r["ResponseMetadata"]["HTTPStatusCode"]

        with ThreadPoolExecutor(max_workers=80) as pool:
            futures = [pool.submit(query, i) for i in range(40)] + [pool.submit(invoke, i) for i in range(40)]
            statuses = [f.result() for f in futures]
    assert statuses == [200] * 80
    assert len(llm.calls) == 40
    assert app.state.counters["s3vectors.QueryVectors"] == 40
