"""SQLAlchemy 2.0 async engine and session factory."""

from __future__ import annotations

from sqlalchemy import exc
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings

Sessions = async_sessionmaker[AsyncSession]


def make_engine(settings: Settings) -> AsyncEngine:
    """Create the engine. Nothing connects until first use."""
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"timeout": 5},
    )


def make_sessions(engine: AsyncEngine) -> Sessions:
    """Session factory; objects stay readable after commit."""
    return async_sessionmaker(engine, expire_on_commit=False)


def is_unavailable(error: BaseException) -> bool:
    """True when Postgres is down or refusing connections, False for bugs such as bad SQL.

    asyncpg raises plain OSError while connecting, and SQLAlchemy wraps "shutting down" and
    "starting up" as a bare DBAPIError.
    """
    if isinstance(error, exc.DBAPIError):
        bug = (exc.IntegrityError, exc.DataError, exc.ProgrammingError, exc.NotSupportedError)
        return error.connection_invalidated or not isinstance(error, bug)
    if isinstance(error, OSError):
        return not isinstance(error, FileNotFoundError | PermissionError)
    return isinstance(error, exc.TimeoutError)  # connection pool exhausted
