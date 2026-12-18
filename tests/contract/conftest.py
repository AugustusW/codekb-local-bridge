"""PostgreSQL + pgvector for `db` tests.

Uses BRIDGE_TEST_DATABASE_URL when set (CI service container); otherwise starts
pgvector/pgvector on a random local port for the session and removes it afterwards.
Each test gets its own fresh database.
"""

import os
import subprocess
import time
import uuid

import psycopg
import pytest

IMAGE = "pgvector/pgvector:0.8.2-pg17"


@pytest.fixture(scope="session")
def pg_server_url():
    url = os.environ.get("BRIDGE_TEST_DATABASE_URL")
    if url:
        yield url
        return
    name = f"bridge-test-pg-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_PASSWORD=test",
            "-e",
            "POSTGRES_USER=bridge",
            "-e",
            "POSTGRES_DB=bridge",
            "-p",
            "127.0.0.1::5432",
            IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    try:
        port = (
            subprocess.run(["docker", "port", name, "5432/tcp"], check=True, capture_output=True, text=True)
            .stdout.strip()
            .rsplit(":", 1)[-1]
        )
        url = f"postgresql://bridge:test@127.0.0.1:{port}/bridge"
        deadline = time.time() + 60
        while True:
            try:
                psycopg.connect(url, connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(0.5)
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture
def db_url(pg_server_url):
    """A brand-new database for one test."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(pg_server_url, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    base, _, _ = pg_server_url.rpartition("/")
    yield f"{base}/{name}"
    with psycopg.connect(pg_server_url, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
