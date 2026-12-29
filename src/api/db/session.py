"""
Database engine and per-request sessions.

Postgres (Supabase / TimescaleDB): psycopg 3 with a small pool and a connect timeout. Statement
timeouts are configured at the database role level (`ALTER ROLE ... SET statement_timeout = '5000ms'`)
rather than via startup `options`, which PgBouncer transaction pooling (`:6543`) rejects.
`prepare_threshold=None` disables server-side prepared statements for transaction pooler compatibility.

Every round trip to Supabase costs ~70 ms, so connections are not pinged before each use (TCP keepalives
and a 5-minute recycle catch dead ones instead), and GET routes use an autocommit session that skips
the BEGIN/ROLLBACK pair.
"""

from __future__ import annotations

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, StaticPool


def create_db_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite"):
        is_memory = database_url.endswith(":memory:") or "mode=memory" in database_url
        if is_memory:
            # One shared connection so an in-memory database survives across sessions (tests).
            engine = create_engine(
                database_url,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
        else:
            # File-backed SQLite: isolate connections per request/thread so concurrent workers never interleave cursors.
            engine = create_engine(
                database_url,
                connect_args={"check_same_thread": False, "timeout": 30.0},
                poolclass=NullPool,
            )

        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_conn, _record) -> None:  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        return engine

    return create_engine(
        database_url,
        pool_size=5,
        max_overflow=5,
        pool_timeout=10,
        pool_recycle=300,
        connect_args={
            "connect_timeout": 10,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 3,
            "prepare_threshold": None,
        },
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def create_read_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Autocommit sessions for read-only routes: each SELECT runs on its own, with no BEGIN/ROLLBACK."""
    return sessionmaker(
        bind=engine.execution_options(isolation_level="AUTOCOMMIT"), autoflush=False, expire_on_commit=False
    )


def get_db(request: Request) -> Iterator[Session]:
    """One session per request; rolled back on any error, closed afterwards."""
    factory: sessionmaker[Session] = request.app.state.session_factory
    session = factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_read_db(request: Request) -> Iterator[Session]:
    """Session for GET routes only. It never writes, so it needs no transaction."""
    factory: sessionmaker[Session] = request.app.state.read_session_factory
    session = factory()
    try:
        yield session
    finally:
        session.close()
