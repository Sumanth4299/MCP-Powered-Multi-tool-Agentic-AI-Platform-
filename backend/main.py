import asyncio
import os
import sys

# --- Windows-only workarounds for async PostgreSQL (psycopg) ---------------------------
# They must not be applied on Linux/macOS.
if sys.platform == "win32":
    # Force pure-Python modes and the selector loop required by async psycopg.
    os.environ["DISABLE_SQLALCHEMY_CEXT"] = "1"
    os.environ["PSYCOPG_IMPL"] = "python"
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    # Automatically discover and register a local PostgreSQL libpq.dll
    pg_base = r"C:\Program Files\PostgreSQL"
    if os.path.exists(pg_base):
        versions = [d for d in os.listdir(pg_base) if os.path.isdir(os.path.join(pg_base, d))]
        if versions:
            latest_bin = os.path.join(pg_base, sorted(versions)[-1], "bin")
            if os.path.exists(latest_bin):
                os.add_dll_directory(latest_bin)
                os.environ["PATH"] = latest_bin + os.pathsep + os.environ["PATH"]

# Google may return more scopes than requested (include_granted_scopes); don't treat as error.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

import logging
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, HTTPException, status
from sqlalchemy import text

from backend.api.auth import router as auth_router
from backend.api.conversations import router as conversations_router
from backend.api.integrations import router as integrations_router
from backend.api.notifications import router as notifications_router
from backend.api.tasks import router as tasks_router
from backend.config import get_settings, resolve_local_path
from backend.database import TASK_DB_URL, USER_DB_URL, init_databases, task_engine, user_engine
from backend.scheduler.engine import (
    purge_expired_tasks,
    run_startup_recovery,
    start_scheduler,
    stop_scheduler,
)

settings = get_settings()
logger = logging.getLogger("app")

_IN_MEMORY = ":memory:" in TASK_DB_URL


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.checkpointer = None

    # 1. Schema, each table in its own database (idempotent).
    try:
        await init_databases()
    except Exception as exc:
        logger.error(
            "Could not prepare the databases. Accounts need PostgreSQL (USER_DB_URL = %s); "
            "tasks need SQLite (TASK_DB_URL = %s). Is the PostgreSQL service running, and is the "
            "database created? Cause: %s",
            USER_DB_URL.rsplit("@", 1)[-1], TASK_DB_URL, exc,
        )
        raise

    # 2. Housekeeping: apply the 7-day task retention (catches up after the PC was off),
    #    then deliver reminders that fell due while the server was down.
    try:
        await purge_expired_tasks()
    except Exception:
        logger.exception("Startup retention purge failed (continuing).")
    await run_startup_recovery()

    async with AsyncExitStack() as stack:
        # 3. Conversation memory: LangGraph state in its own SQLite file (agent_memory.db).
        #    The ASYNC saver is required: the graph runs with ainvoke()/astream() inside FastAPI.
        if not _IN_MEMORY:
            memory_path = resolve_local_path(settings.AGENT_MEMORY_DB)
            try:
                from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

                saver = await stack.enter_async_context(
                    AsyncSqliteSaver.from_conn_string(str(memory_path))
                )
                await saver.setup()
                app.state.checkpointer = saver
                logger.info("Conversation memory ON (%s)", memory_path)
            except Exception:
                if settings.is_production:
                    raise
                logger.exception(
                    "Conversation memory could NOT be started. The app will still run, but the "
                    "assistant will forget earlier messages. If the error mentions a missing module, "
                    "run:  uv sync --all-extras"
                )

        # 4. Background workers: reminder polling (30 s) + daily task purge
        start_scheduler()
        try:
            yield
        finally:
            stop_scheduler()
            await user_engine.dispose()
            await task_engine.dispose()


app = FastAPI(
    title="MCP Personal Productivity Agent Backend",
    version="1.0.0",
    lifespan=lifespan,
    # Interactive docs are handy in development; hide them in production.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None,
    openapi_url=None if settings.is_production else "/openapi.json",
)

app.include_router(auth_router)
app.include_router(tasks_router)
app.include_router(conversations_router)
app.include_router(integrations_router)
app.include_router(notifications_router)


@app.get("/health", tags=["Health"])
async def health() -> dict[str, object]:
    """Liveness/readiness probe: both databases must answer."""
    report: dict[str, object] = {}
    for label, engine in (("users_db", user_engine), ("tasks_db", task_engine)):
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            report[label] = engine.dialect.name  # "postgresql" / "sqlite"
        except Exception as exc:  # noqa: BLE001
            logger.error("Health check failed for %s: %s", label, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"{label} unavailable",
            ) from exc
    report["status"] = "ok"
    report["conversation_memory"] = getattr(app.state, "checkpointer", None) is not None
    return report
