"""pgvector storage for the S3 Vectors emulation.

Exact (sequential) cosine search; no ANN index in this release. Vectors are derived
data: losing them means re-running analysis, not losing source material.
"""

from __future__ import annotations  # the `list` method would shadow the builtin in annotations

import base64
import binascii

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from ..errors import AwsError, ConfigError
from .filters import compile_filter

SCHEMA_VERSION = "1"


def _encode_token(key: str) -> str:
    return base64.urlsafe_b64encode(key.encode()).decode()


def _decode_token(token: str) -> str:
    try:
        return base64.urlsafe_b64decode(token.encode()).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise AwsError("ValidationException", "Invalid nextToken", 400) from None


class VectorStore:
    def __init__(self, database_url: str, dimension: int, embed_model: str, pool_max: int = 20):
        self.database_url = database_url
        self.dimension = dimension
        self.embed_model = embed_model
        self.pool_max = pool_max
        self._pool: AsyncConnectionPool | None = None

    async def open(self) -> None:
        # The extension must exist before the pool registers the vector type on each connection.
        async with await psycopg.AsyncConnection.connect(self.database_url, autocommit=True) as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            await conn.execute(
                f"""CREATE TABLE IF NOT EXISTS vectors (
                    bucket text NOT NULL,
                    idx text NOT NULL,
                    key text NOT NULL,
                    embedding vector({int(self.dimension)}) NOT NULL,
                    metadata jsonb NOT NULL DEFAULT '{{}}'::jsonb,
                    PRIMARY KEY (bucket, idx, key))"""
            )
            await conn.execute("CREATE TABLE IF NOT EXISTS meta (k text PRIMARY KEY, v text NOT NULL)")
            await conn.execute(
                "INSERT INTO meta (k, v) VALUES ('schema_version', %s), ('dimension', %s), "
                "('embed_model', %s) ON CONFLICT (k) DO NOTHING",
                (SCHEMA_VERSION, str(self.dimension), self.embed_model),
            )
            rows = dict(await (await conn.execute("SELECT k, v FROM meta")).fetchall())
        if rows.get("dimension") != str(self.dimension):
            raise ConfigError(
                f"Vector store was created with dimension {rows.get('dimension')}, "
                f"but BRIDGE_EMBED_DIMENSION is {self.dimension}"
            )
        if rows.get("embed_model") != self.embed_model:
            raise ConfigError(
                f"Vector store was created with embedding model {rows.get('embed_model')!r}, "
                f"but BRIDGE_EMBED_MODEL is {self.embed_model!r}; vectors from different models "
                "cannot be compared"
            )
        self._pool = AsyncConnectionPool(
            self.database_url,
            min_size=1,
            max_size=self.pool_max,
            configure=register_vector_async,
            open=False,
        )
        await self._pool.open(wait=True)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _vector(self, values) -> Vector:
        if not isinstance(values, list) or not all(isinstance(v, int | float) for v in values):
            raise AwsError("ValidationException", "Vector data must be a list of numbers", 400)
        if len(values) != self.dimension:
            raise AwsError(
                "ValidationException",
                f"Vector has {len(values)} dimensions, index expects {self.dimension}",
                400,
            )
        return Vector([float(v) for v in values])

    async def ping(self) -> bool:
        try:
            async with self._pool.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:  # noqa: BLE001 - health check reports, never raises
            return False

    async def put(self, bucket: str, index: str, items: list[dict]) -> None:
        # Later items win when one batch repeats a key (ON CONFLICT cannot touch a row twice).
        rows = {}
        for item in items:
            data = (item.get("data") or {}).get("float32")
            rows[item["key"]] = (
                bucket,
                index,
                item["key"],
                self._vector(data),
                Jsonb(item.get("metadata") or {}),
            )
        if not rows:
            return
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO vectors (bucket, idx, key, embedding, metadata) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (bucket, idx, key) DO UPDATE "
                    "SET embedding = EXCLUDED.embedding, metadata = EXCLUDED.metadata",
                    list(rows.values()),
                )

    async def query(self, bucket, index, vector, top_k: int, flt: dict | None) -> list[dict]:
        q = self._vector(vector)
        where, params = compile_filter(flt)
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            # `where` comes from compile_filter: fixed SQL fragments; keys and values are parameters.
            sql = "SELECT key, (embedding <=> %s) AS distance, metadata FROM vectors "  # noqa: S608
            sql += f"WHERE bucket = %s AND idx = %s AND {where} ORDER BY distance, key LIMIT %s"
            await cur.execute(sql, [q, bucket, index, *params, int(top_k)])
            return [
                {"key": r["key"], "distance": float(r["distance"]), "metadata": r["metadata"]}
                for r in await cur.fetchall()
            ]

    async def get(self, bucket, index, keys: list[str]) -> list[dict]:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT key, embedding, metadata FROM vectors "
                "WHERE bucket = %s AND idx = %s AND key = ANY(%s)",
                [bucket, index, list(keys)],
            )
            by_key = {r["key"]: r for r in await cur.fetchall()}
        return [
            {
                "key": k,
                "data": {"float32": by_key[k]["embedding"].to_list()},
                "metadata": by_key[k]["metadata"],
            }
            for k in dict.fromkeys(keys)
            if k in by_key
        ]

    async def list(
        self,
        bucket,
        index,
        max_results: int,
        next_token: str | None,
        segment_count: int | None,
        segment_index: int | None,
        return_metadata: bool,
    ) -> tuple[list[dict], str | None]:
        conds, params = ["bucket = %s", "idx = %s"], [bucket, index]
        if next_token:
            conds.append("key > %s")
            params.append(_decode_token(next_token))
        if segment_count:
            if segment_index is None or not 0 <= segment_index < segment_count:
                raise AwsError("ValidationException", "segmentIndex must be in [0, segmentCount)", 400)
            conds.append("mod(abs(hashtext(key)::bigint), %s) = %s")
            params += [int(segment_count), int(segment_index)]
        limit = int(max_results)
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            # `conds` holds fixed SQL fragments only; every value is a parameter.
            sql = f"SELECT key, metadata FROM vectors WHERE {' AND '.join(conds)} ORDER BY key LIMIT %s"  # noqa: S608
            await cur.execute(sql, [*params, limit + 1])
            rows = await cur.fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        items = [{"key": r["key"], **({"metadata": r["metadata"]} if return_metadata else {})} for r in rows]
        return items, (_encode_token(rows[-1]["key"]) if more and rows else None)

    async def delete(self, bucket, index, keys: list[str]) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "DELETE FROM vectors WHERE bucket = %s AND idx = %s AND key = ANY(%s)",
                [bucket, index, list(keys)],
            )

    async def count(self) -> int:
        async with self._pool.connection() as conn:
            row = await (await conn.execute("SELECT count(*) FROM vectors")).fetchone()
        return int(row[0])
