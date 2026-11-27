"""
Hybrid storage
==============
* PostgreSQL (USER_DB_URL)  -> the `users` table only: permanent accounts / login.
* SQLite     (TASK_DB_URL)  -> tasks, reminders, conversations, in-app notifications and
                               integration settings: transient working data.

Both engines are async. Application code keeps using ONE session object: the session factory is
configured with `binds`, so SQLAlchemy sends every statement about `User` to PostgreSQL and every
statement about the other models to SQLite. (Statements cannot join across the two databases, and
there are no foreign keys between them; ownership is enforced by `WHERE user_id = :uid`.)
"""
from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from backend.config import get_settings, resolve_database_url
from backend.models import (
    Base,
    Conversation,
    InAppNotification,
    IntegrationSettings,
    Reminder,
    Task,
    User,
)

settings = get_settings()

USER_DB_URL = resolve_database_url(settings.USER_DB_URL)
TASK_DB_URL = resolve_database_url(settings.TASK_DB_URL)


def _is_sqlite(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def _make_engine(url: str) -> AsyncEngine:
    kwargs: dict[str, Any] = {"echo": settings.DEBUG, "pool_pre_ping": True}
    if _is_sqlite(url):
        # aiosqlite runs each connection in its own thread, so SQLite's same-thread guard is off.
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs.update(pool_size=10, max_overflow=20, pool_recycle=1800)
    engine = create_async_engine(url, **kwargs)

    if _is_sqlite(url):

        @event.listens_for(engine.sync_engine, "connect")
        def _configure_sqlite(dbapi_connection, _record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")     # enforce reminders.task_id cascade
            cursor.execute("PRAGMA journal_mode=WAL")    # readers don't block the writer
            cursor.execute("PRAGMA busy_timeout=30000")  # wait for a lock instead of failing
            cursor.close()

    return engine


user_engine: AsyncEngine = _make_engine(USER_DB_URL)   # PostgreSQL
task_engine: AsyncEngine = _make_engine(TASK_DB_URL)   # SQLite

USER_TABLES = [User.__table__]
TASK_TABLES = [t for t in Base.metadata.sorted_tables if t not in USER_TABLES]

# Which engine serves which model.
SESSION_BINDS = {
    User: user_engine,
    Task: task_engine,
    Reminder: task_engine,
    Conversation: task_engine,
    InAppNotification: task_engine,
    IntegrationSettings: task_engine,
}

async_session_factory = async_sessionmaker(
    binds=SESSION_BINDS,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def init_databases() -> None:
    """Create any missing tables, each in its own database (idempotent)."""
    async with user_engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=USER_TABLES))
    async with task_engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=TASK_TABLES))


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency yielding an asynchronous database session (routing to both databases)
    with automatic rollback upon unhandled downstream exceptions.
    """
    async with async_session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
