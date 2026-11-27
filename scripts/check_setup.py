"""
Pre-flight check. Run BEFORE starting the app:   uv run python scripts/check_setup.py

Verifies .env, PostgreSQL (accounts), SQLite (tasks), Gemini, and that the MCP tools load correctly, and tells you
exactly what to fix for anything that fails. It never prints your secrets.
"""
import asyncio
import socket
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PASS, FAIL, WARN = "[ OK ]", "[FAIL]", "[WARN]"
failures = 0


def report(ok: bool, label: str, hint: str = "") -> None:
    global failures
    print(f"{PASS if ok else FAIL} {label}")
    if not ok:
        failures += 1
        if hint:
            for line in hint.strip().splitlines():
                print(f"       -> {line}")


def warn(label: str, hint: str = "") -> None:
    print(f"{WARN} {label}")
    for line in hint.strip().splitlines():
        print(f"       -> {line}")


print("=" * 60)
print(" Productivity Agent - setup check")
print("=" * 60)

# 1. .env -----------------------------------------------------------------------------
env_file = ROOT / ".env"
report(
    env_file.exists(),
    ".env file found",
    "Copy your existing .env into this folder (or copy .env.example to .env and fill it in).",
)

try:
    from backend.config import get_settings

    settings = get_settings()
    report(True, "Settings load without errors")
except Exception as exc:  # noqa: BLE001
    report(False, "Settings load without errors", str(exc))
    print("\nCannot continue until the settings are valid.")
    sys.exit(1)

report(len(settings.SECRET_KEY) >= 32, "SECRET_KEY is set (32+ characters)",
       "Run:  uv run python scripts/generate_keys.py   and paste SECRET_KEY into .env")

try:
    from cryptography.fernet import Fernet

    Fernet(settings.ENCRYPTION_KEY.encode())
    report(True, "ENCRYPTION_KEY is a valid Fernet key")
except Exception:  # noqa: BLE001
    report(False, "ENCRYPTION_KEY is a valid Fernet key",
           "Run:  uv run python scripts/generate_keys.py   and paste ENCRYPTION_KEY into .env")

report(bool(settings.GEMINI_API_KEY), "GEMINI_API_KEY is set",
       "Create a key at https://aistudio.google.com/apikey and put it in .env")
print(f"       model: {settings.GEMINI_MODEL}   retries: {settings.GEMINI_MAX_RETRIES}   default timezone: {settings.DEFAULT_TIMEZONE}   env: {settings.ENVIRONMENT}")

# 2. Databases: PostgreSQL (accounts) + SQLite (tasks, reminders, chats) -------------------
from backend.config import resolve_database_url, resolve_local_path
from sqlalchemy.engine import make_url

# 2a. PostgreSQL - user accounts
try:
    import psycopg

    user_url = make_url(resolve_database_url(settings.USER_DB_URL))
    if user_url.get_backend_name() != "postgresql":
        raise RuntimeError(
            f"USER_DB_URL is {user_url.get_backend_name()}, but accounts must live in PostgreSQL.\n"
            "Set  USER_DB_URL=postgresql+psycopg://USER:PASSWORD@localhost:5432/productivity_agent"
        )
    plain = settings.USER_DB_URL.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(plain, connect_timeout=5) as conn:
        version = conn.execute("select version()").fetchone()[0].split(",")[0]
    report(True, f"PostgreSQL (user accounts) reachable: {version}  [{user_url.host}:{user_url.port or 5432}/{user_url.database}]")
except Exception as exc:  # noqa: BLE001
    msg = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
    hint = msg + "\n"
    if "does not exist" in msg and "database" in msg:
        hint += "Create it:  createdb productivity_agent   (or pgAdmin: right-click Databases > Create)"
    elif "password authentication" in msg:
        hint += "The password in USER_DB_URL is wrong (postgresql+psycopg://USER:PASSWORD@localhost:5432/DB)."
    elif "USER_DB_URL is" in msg:
        hint = msg
    else:
        hint += "Is PostgreSQL running?  (Windows: Services > postgresql-x64-NN > Start)"
    report(False, "PostgreSQL (user accounts) reachable", hint)

# 2b. SQLite - tasks, reminders, conversations, notifications, integrations
try:
    import sqlite3

    task_url = make_url(resolve_database_url(settings.TASK_DB_URL))
    if task_url.get_backend_name() != "sqlite":
        raise RuntimeError(
            f"TASK_DB_URL is {task_url.get_backend_name()}, but tasks must live in SQLite.\n"
            "Set  TASK_DB_URL=sqlite:///./tasks.db"
        )
    db_file = Path(task_url.database)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_file, timeout=5) as conn:
        version = conn.execute("select sqlite_version()").fetchone()[0]
    report(True, f"SQLite (tasks) OK: {db_file}  (SQLite {version})")
    report(True, f"Conversation-memory file will be: {resolve_local_path(settings.AGENT_MEMORY_DB)}")
except Exception as exc:  # noqa: BLE001
    report(False, "SQLite (tasks)", str(exc))

for module, hint in (
    ("aiosqlite", "uv sync --all-extras"),
    ("langgraph.checkpoint.sqlite.aio", "uv sync --all-extras   (installs langgraph-checkpoint-sqlite)"),
):
    try:
        __import__(module)
        report(True, f"Python package available: {module}")
    except Exception as exc:  # noqa: BLE001
        report(False, f"Python package available: {module}", f"{exc}\nRun:  {hint}")

# 3. Gemini ---------------------------------------------------------------------------------
if settings.GEMINI_API_KEY:
    try:
        from langchain_google_genai import ChatGoogleGenerativeAI

        llm = ChatGoogleGenerativeAI(
            model=settings.GEMINI_MODEL, google_api_key=settings.GEMINI_API_KEY, temperature=0
        )
        answer = llm.invoke("Reply with exactly the word: OK")
        text = answer.content if isinstance(answer.content, str) else str(answer.content)
        report(True, f"Gemini answered ({text.strip()[:40]!r})")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).strip().replace("\n", " ")[:300]
        hint = msg + "\n"
        low = msg.lower()
        if "404" in low or "not found" in low:
            hint += f"The model name '{settings.GEMINI_MODEL}' is not available to this key. Change GEMINI_MODEL in .env."
        elif "api key" in low or "403" in low or "401" in low or "permission" in low:
            hint += "The API key was rejected. Create a fresh key at https://aistudio.google.com/apikey"
        elif "429" in low or "quota" in low or "resource_exhausted" in low:
            hint += "Google quota/rate limit reached (429). Wait a minute, or use a different model/key."
        elif "503" in low or "unavailable" in low or "overloaded" in low:
            hint += "Google's model is overloaded (503). This is on Google's side; try again shortly."
        report(False, "Gemini answered", hint)

# 4. MCP tools -> LangChain bridge --------------------------------------------------
try:
    from backend.agent.tools import get_federated_tools

    tools = asyncio.run(get_federated_tools(uuid.uuid4()))
    names = {t.name for t in tools}
    expected = {
        "create_task", "list_tasks", "get_task", "update_task", "complete_task",
        "delete_task", "search_tasks", "get_calendar_events", "check_calendar_availability",
        "check_holidays",
    }
    missing = expected - names
    report(not missing, f"MCP tools loaded ({len(names)} tools)",
           f"Missing tools: {sorted(missing)}")
    leaked = [t.name for t in tools if {"user_id", "ctx"} & set(getattr(t.args_schema, "model_fields", {}))]
    report(not leaked, "No tool exposes user_id/ctx to the LLM", f"Exposed on: {leaked}")
except Exception as exc:  # noqa: BLE001
    report(False, "MCP tools loaded", f"{type(exc).__name__}: {exc}")

# 5. Ports ----------------------------------------------------------------------------------
for port, name in ((8000, "backend"), (8501, "frontend")):
    with socket.socket() as s:
        s.settimeout(0.5)
        in_use = s.connect_ex(("127.0.0.1", port)) == 0
    if in_use:
        warn(f"Port {port} ({name}) is already in use",
             "If the app is already running that is fine; otherwise close the other program.")
    else:
        report(True, f"Port {port} ({name}) is free")

print("=" * 60)
if failures:
    print(f" {failures} problem(s) found - fix the items marked [FAIL] and run this again.")
    sys.exit(1)
print(" All checks passed. Start the app with start_backend.bat and start_frontend.bat.")
