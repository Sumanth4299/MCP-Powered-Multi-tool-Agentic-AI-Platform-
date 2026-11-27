"""Hybrid PostgreSQL/SQLite wiring, title-similarity rules and the streaming chat endpoint."""
import json
import uuid

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend import database as dbm
from backend.models import (
    Conversation,
    InAppNotification,
    IntegrationSettings,
    Reminder,
    Task,
    User,
)
from backend.services.task_service import normalize_title, titles_are_similar


# --- which database holds what -------------------------------------------------------------

def test_each_model_is_routed_to_the_right_database() -> None:
    assert dbm.SESSION_BINDS[User] is dbm.user_engine
    for model in (Task, Reminder, Conversation, InAppNotification, IntegrationSettings):
        assert dbm.SESSION_BINDS[model] is dbm.task_engine

    assert {t.name for t in dbm.USER_TABLES} == {"users"}
    assert {t.name for t in dbm.TASK_TABLES} == {
        "tasks", "reminders", "conversations", "in_app_notifications", "integration_settings",
    }


def test_no_foreign_key_crosses_the_database_boundary() -> None:
    for table in dbm.TASK_TABLES:
        for fk in table.foreign_keys:
            assert fk.column.table.name != "users", f"{table.name}.{fk.parent.name} points at users"


@pytest.mark.asyncio
async def test_one_session_really_writes_to_two_separate_databases() -> None:
    # A fresh factory over the REAL engines (other test modules replace backend.database's factory).
    factory = async_sessionmaker(binds=dbm.SESSION_BINDS, class_=AsyncSession, expire_on_commit=False)
    await dbm.init_databases()
    try:
        async with factory() as session:
            user = User(id=uuid.uuid4(), name="Hybrid", email="hybrid@example.com", password_hash="x", timezone="UTC")
            session.add(user)
            await session.commit()
            session.add(Task(user_id=user.id, title="Routed task"))
            await session.commit()

            assert (await session.execute(select(User.email))).scalars().all() == ["hybrid@example.com"]
            assert (await session.execute(select(Task.title))).scalars().all() == ["Routed task"]

        async def tables(engine) -> set[str]:
            async with engine.connect() as conn:
                rows = await conn.execute(text("select name from sqlite_master where type='table'"))
                return {r[0] for r in rows}

        users_db, tasks_db = await tables(dbm.user_engine), await tables(dbm.task_engine)
        assert "users" in users_db and "tasks" not in users_db and "reminders" not in users_db
        assert "tasks" in tasks_db and "reminders" in tasks_db and "users" not in tasks_db
    finally:
        async with dbm.user_engine.begin() as conn:
            await conn.run_sync(lambda c: dbm.Base.metadata.drop_all(c, tables=dbm.USER_TABLES))
        async with dbm.task_engine.begin() as conn:
            await conn.run_sync(lambda c: dbm.Base.metadata.drop_all(c, tables=dbm.TASK_TABLES))


# --- "highly similar title" -----------------------------------------------------------------

def test_normalize_title_ignores_case_punctuation_and_spacing() -> None:
    assert normalize_title("  Buy   MILK!! ") == "buy milk"
    assert normalize_title("Call mom, 6pm.") == "call mom 6pm"


@pytest.mark.parametrize(
    "a, b",
    [
        ("Buy milk", "buy  MILK!"),
        ("Submit the report", "Submit the reports"),
        ("Call mom", "Call Mom."),
    ],
)
def test_near_identical_titles_are_duplicates(a: str, b: str) -> None:
    assert titles_are_similar(a, b)


@pytest.mark.parametrize(
    "a, b",
    [
        ("Buy milk", "Submit tax return"),
        ("Call mom", "Call dentist"),
        ("Team sync", "Team sync (weekly review with finance)"),
        ("", "Anything"),
    ],
)
def test_different_titles_are_not_duplicates(a: str, b: str) -> None:
    assert not titles_are_similar(a, b)


# --- streaming chat endpoint ---------------------------------------------------------------------

class FakeGraph:
    """Stands in for the compiled LangGraph: yields `stream_mode="updates"` chunks."""

    def __init__(self, updates=(), error: Exception | None = None) -> None:
        self.updates, self.error = list(updates), error

    async def astream(self, state, config=None, stream_mode=None):
        assert stream_mode == "updates"
        assert state["messages"][0].content  # the user's message was passed through
        for update in self.updates:
            yield update
        if self.error:
            raise self.error


async def _signed_in_headers(client) -> dict[str, str]:
    payload = {"name": "Stream User", "email": f"{uuid.uuid4().hex[:8]}@example.com",
               "password": "StrongPassword123!", "timezone": "Asia/Kolkata"}
    assert (await client.post("/auth/register", json=payload)).status_code == 201
    login = await client.post("/auth/login", json={"email": payload["email"], "password": payload["password"]})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _new_thread(client, headers) -> str:
    created = await client.post("/conversations", json={"title": "New Session"}, headers=headers)
    assert created.status_code == 201
    return created.json()["thread_id"]


def _events(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


@pytest.fixture
def stub_conversation_touch(monkeypatch):
    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr("backend.api.conversations._touch_conversation", _noop)


@pytest.mark.asyncio
async def test_stream_reports_thinking_then_tool_then_final_answer(client, monkeypatch, stub_conversation_touch) -> None:
    graph = FakeGraph(
        [
            {"agent": {"messages": [AIMessage(content="", tool_calls=[{"name": "list_tasks", "args": {}, "id": "c1"}])]}},
            {
                "tools": {
                    "messages": [ToolMessage(content="[]", tool_call_id="c1")],
                    "tool_call_history": [
                        {"tool_name": "list_tasks", "tool_args": {}, "output": "[]", "timestamp": "t"}
                    ],
                }
            },
            {"agent": {"messages": [AIMessage(content="You have no tasks.")]}},
        ]
    )
    monkeypatch.setattr("backend.api.conversations.create_agent_graph", lambda checkpointer=None: graph)

    headers = await _signed_in_headers(client)
    thread = await _new_thread(client, headers)
    response = await client.post(f"/conversations/{thread}/messages/stream", json={"message": "what's on my list?"}, headers=headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = _events(response)
    assert [e["type"] for e in events] == ["thinking", "tool_start", "tool_done", "thinking", "final"]
    assert events[1]["name"] == "list_tasks"
    assert events[2] == {"type": "tool_done", "name": "list_tasks", "outcome": "ok"}
    assert events[-1]["response"] == "You have no tasks."
    assert events[-1]["tool_calls"][0]["tool_name"] == "list_tasks"


@pytest.mark.asyncio
async def test_stream_flags_a_duplicate_conflict_outcome(client, monkeypatch, stub_conversation_touch) -> None:
    conflict = json.dumps({"status": "conflict", "created": False})
    graph = FakeGraph(
        [
            {"agent": {"messages": [AIMessage(content="", tool_calls=[{"name": "create_task", "args": {"title": "x"}, "id": "c1"}])]}},
            {
                "tools": {
                    "messages": [ToolMessage(content=conflict, tool_call_id="c1")],
                    "tool_call_history": [{"tool_name": "create_task", "tool_args": {}, "output": conflict, "timestamp": "t"}],
                }
            },
            {"agent": {"messages": [AIMessage(content="That clashes with an existing task.")]}},
        ]
    )
    monkeypatch.setattr("backend.api.conversations.create_agent_graph", lambda checkpointer=None: graph)

    headers = await _signed_in_headers(client)
    thread = await _new_thread(client, headers)
    response = await client.post(f"/conversations/{thread}/messages/stream", json={"message": "add x"}, headers=headers)

    done = [e for e in _events(response) if e["type"] == "tool_done"]
    assert done == [{"type": "tool_done", "name": "create_task", "outcome": "conflict"}]


@pytest.mark.asyncio
async def test_stream_turns_google_overload_into_a_friendly_error_event(client, monkeypatch, stub_conversation_touch) -> None:
    graph = FakeGraph(error=RuntimeError("503 UNAVAILABLE. The model is overloaded."))
    monkeypatch.setattr("backend.api.conversations.create_agent_graph", lambda checkpointer=None: graph)

    headers = await _signed_in_headers(client)
    thread = await _new_thread(client, headers)
    response = await client.post(f"/conversations/{thread}/messages/stream", json={"message": "hello"}, headers=headers)

    events = _events(response)
    assert events[-1]["type"] == "error" and events[-1]["status"] == 503
    assert "overloaded" in events[-1]["detail"].lower()
    assert not any(e["type"] == "final" for e in events)


@pytest.mark.asyncio
async def test_stream_rejects_someone_elses_or_unknown_thread(client) -> None:
    headers = await _signed_in_headers(client)
    response = await client.post(f"/conversations/{uuid.uuid4()}/messages/stream", json={"message": "hi"}, headers=headers)
    assert response.status_code == 404

    anonymous = await client.post("/conversations/anything/messages/stream", json={"message": "hi"})
    assert anonymous.status_code in (401, 403)
