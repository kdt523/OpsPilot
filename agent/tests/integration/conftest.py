"""Real Postgres (pgvector) and Redis in containers, migrated once and emptied per test."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

import docker
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from app.config import Settings, get_settings
from app.db.models import Base
from app.db.session import Sessions, make_engine, make_sessions
from app.queue import make_redis


@pytest.fixture(scope="session")
def settings() -> Iterator[Settings]:
    """Settings pointing at fresh containers with the schema applied."""
    try:
        docker.from_env().ping()
    except Exception as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Docker is not running: {type(exc).__name__}")
    with (
        PostgresContainer("pgvector/pgvector:pg16", driver="asyncpg") as postgres,
        RedisContainer("redis:7-alpine") as redis,
    ):
        url = f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(6379)}/0"
        config = Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=postgres.get_connection_url(),
            redis_url=url,
            webhook_token="secret",
        )
        os.environ["OPSPILOT_DATABASE_URL"] = config.database_url
        get_settings.cache_clear()
        try:
            command.upgrade(Config("alembic.ini"), "head")
            yield config
        finally:
            del os.environ["OPSPILOT_DATABASE_URL"]
            get_settings.cache_clear()


@pytest.fixture
async def sessions(settings: Settings) -> AsyncIterator[Sessions]:
    """A session factory on empty tables."""
    engine = make_engine(settings)
    async with engine.begin() as connection:
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        await connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield make_sessions(engine)
    await engine.dispose()


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    """An empty Redis database."""
    client = make_redis(settings)
    await client.flushdb()
    yield client
    await client.aclose()
