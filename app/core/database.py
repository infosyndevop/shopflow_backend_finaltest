"""
app/core/database.py
====================
Cloudflare Python Workers-compatible PostgreSQL database layer using direct `asyncpg`
and Cloudflare Hyperdrive.

Why this replaces `sqlalchemy.ext.asyncio.AsyncSession`:
- `sqlalchemy.ext.asyncio` requires `greenlet` (a C/assembly stack-switching extension),
  which is not supported in Cloudflare Python Workers (Pyodide/WebAssembly).
- Cloudflare Workers isolates forbid sharing TCP sockets/connection pools across requests;
  Hyperdrive provides edge-side connection pooling via `env.HYPERDRIVE`.

Design guarantees:
1. Request-scoped `asyncpg.Connection` acquired from `env.HYPERDRIVE` (or `DATABASE_URL`
   in local CPython dev/test) and reliably closed at the end of every request.
2. No silent fallback to localhost PostgreSQL in production.
3. Explicit transaction boundaries (`begin()`, `commit()`, `rollback()`, `transaction()`),
   with automatic rollback on unhandled exceptions.
4. Parameterized SQL exclusively (`$1, $2, ...`) to prevent SQL injection.
5. `RowModel` wrapper providing attribute access (`row.id`) for Pydantic `from_attributes=True`
   and clean compatibility across repositories, services, and API schemas.
"""

from contextlib import asynccontextmanager
import logging
import os
from typing import Any, AsyncIterator, Iterable, Optional, Sequence

import asyncpg
from fastapi import HTTPException, Request, status

from app.core.bindings import (
    get_env_from_request,
    get_hyperdrive_binding,
    get_runtime_setting,
    is_production_env,
    validate_runtime_configuration,
)

logger = logging.getLogger("shopflow.database")


class RowModel:
    """
    Lightweight attribute-accessible wrapper around an `asyncpg.Record` or dict.
    Compatible with Pydantic `from_attributes=True` and JSON serialization.
    """

    __slots__ = ("_data",)

    def __init__(self, data: Any):
        if isinstance(data, RowModel):
            object.__setattr__(self, "_data", dict(data._data))
        elif isinstance(data, dict):
            object.__setattr__(self, "_data", dict(data))
        else:
            object.__setattr__(self, "_data", dict(data))

    def __getattr__(self, name: str) -> Any:
        data = object.__getattribute__(self, "_data")
        if name in data:
            return data[name]
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __setattr__(self, name: str, value: Any) -> None:
        data = object.__getattribute__(self, "_data")
        data[name] = value

    def __getitem__(self, key: str) -> Any:
        return object.__getattribute__(self, "_data")[key]

    def __setitem__(self, key: str, value: Any) -> None:
        object.__getattribute__(self, "_data")[key] = value

    def __contains__(self, key: str) -> bool:
        return key in object.__getattribute__(self, "_data")

    def get(self, key: str, default: Any = None) -> Any:
        return object.__getattribute__(self, "_data").get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return dict(object.__getattribute__(self, "_data"))

    def keys(self):
        return object.__getattribute__(self, "_data").keys()

    def __repr__(self) -> str:
        return f"RowModel({object.__getattribute__(self, '_data')!r})"


def to_row_model(record: Optional[Any]) -> Optional[RowModel]:
    """Convert an `asyncpg.Record` (or dict) to `RowModel`, preserving None."""
    if record is None:
        return None
    return RowModel(record)


def to_row_models(records: Iterable[Any]) -> list[RowModel]:
    """Convert an iterable of `asyncpg.Record` objects to a list of `RowModel`."""
    return [RowModel(r) for r in records]


def normalize_asyncpg_dsn(database_url: str) -> str:
    """Normalize SQLAlchemy/Heroku-style PostgreSQL URLs to `postgresql://` for asyncpg."""
    url = (database_url or "").strip()
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    if url.startswith("postgresql://"):
        return url
    raise ValueError("DATABASE_URL must use a PostgreSQL connection URL")


async def create_asyncpg_connection(env: Any = None) -> asyncpg.Connection:
    """
    Create a single request-scoped `asyncpg.Connection`.

    Precedence:
    1. Cloudflare Hyperdrive binding (`env.HYPERDRIVE`)
    2. `TEST_DATABASE_URL` (for integration tests in CPython)
    3. `DATABASE_URL` (validated against production constraints — never localhost in prod)
    """
    validate_runtime_configuration(env=env)

    hd = get_hyperdrive_binding(env=env)
    if hd is not None:
        host = getattr(hd, "host", None)
        port = getattr(hd, "port", 5432)
        user = getattr(hd, "user", None)
        password = getattr(hd, "password", None)
        database = getattr(hd, "database", None)
        if not host or not user or not database:
            raise RuntimeError("Invalid Cloudflare HYPERDRIVE binding: missing connection fields")
        return await asyncpg.connect(
            host=str(host),
            port=int(port),
            user=str(user),
            password=str(password) if password is not None else None,
            database=str(database),
            statement_cache_size=0,
        )

    test_db_url = os.getenv("TEST_DATABASE_URL")
    if test_db_url and test_db_url.strip():
        dsn = normalize_asyncpg_dsn(test_db_url)
        return await asyncpg.connect(dsn=dsn)

    db_url = str(get_runtime_setting("DATABASE_URL", env=env, default="") or "").strip()
    if not db_url:
        raise RuntimeError(
            "Database configuration missing: neither HYPERDRIVE binding nor DATABASE_URL is set."
        )

    if is_production_env(env=env) and ("localhost" in db_url or "127.0.0.1" in db_url):
        raise RuntimeError(
            "CRITICAL CONFIGURATION ERROR: Production cannot fall back to localhost PostgreSQL."
        )

    dsn = normalize_asyncpg_dsn(db_url)
    return await asyncpg.connect(dsn=dsn)


class AsyncPGSession:
    """
    Request-scoped asyncpg session with explicit transaction management.
    """

    def __init__(self, conn: asyncpg.Connection):
        self._conn = conn
        self._tx: Optional[Any] = None
        self._closed = False

    @property
    def conn(self) -> asyncpg.Connection:
        return self._conn

    @property
    def in_transaction(self) -> bool:
        return self._tx is not None

    async def begin(self) -> None:
        """Start an explicit PostgreSQL transaction if one is not already active."""
        if self._tx is None:
            self._tx = self._conn.transaction()
            await self._tx.start()

    async def commit(self) -> None:
        """Commit the active transaction, if any."""
        if self._tx is not None:
            tx = self._tx
            self._tx = None
            await tx.commit()

    async def rollback(self) -> None:
        """Roll back the active transaction, if any."""
        if self._tx is not None:
            tx = self._tx
            self._tx = None
            await tx.rollback()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """
        Context manager for atomic operations.
        Uses a PostgreSQL savepoint if already inside a transaction, otherwise
        starts and commits/rolls back the top-level transaction.
        """
        if self._tx is not None:
            async with self._conn.transaction():
                yield
        else:
            await self.begin()
            try:
                yield
                await self.commit()
            except Exception:
                await self.rollback()
                raise

    async def fetch(self, query: str, *args: Any) -> list[asyncpg.Record]:
        return await self._conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> Optional[asyncpg.Record]:
        return await self._conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args: Any) -> Any:
        return await self._conn.fetchval(query, *args)

    async def execute(self, query: str, *args: Any) -> str:
        return await self._conn.execute(query, *args)

    async def executemany(self, query: str, args: Iterable[Sequence[Any]]) -> None:
        await self._conn.executemany(query, args)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._tx is not None:
                await self.rollback()
        finally:
            await self._conn.close()


async def get_db(request: Request) -> AsyncIterator[AsyncPGSession]:
    """
    FastAPI dependency providing a request-scoped `AsyncPGSession`.
    Connects via Cloudflare Hyperdrive (`request.scope["env"].HYPERDRIVE`) in Workers,
    rolls back any uncommitted transaction on error, and always closes the connection.
    """
    env = get_env_from_request(request)
    try:
        conn = await create_asyncpg_connection(env=env)
    except RuntimeError as exc:
        logger.error("Database configuration error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database configuration unavailable",
        )
    except Exception as exc:
        logger.error("Failed to connect to PostgreSQL: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        )

    session = AsyncPGSession(conn)
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


@asynccontextmanager
async def open_db_session(env: Any = None) -> AsyncIterator[AsyncPGSession]:
    """
    Async context manager for standalone / scheduled / background jobs
    (e.g. Cloudflare Cron Triggers) that do not have a FastAPI Request.
    """
    conn = await create_asyncpg_connection(env=env)
    session = AsyncPGSession(conn)
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def close_database_connections() -> None:
    """No-op in Cloudflare Workers (connections are request-scoped)."""
    return None
