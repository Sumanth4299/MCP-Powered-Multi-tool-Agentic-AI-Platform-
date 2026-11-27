"""
End-to-end integration tests for the FastMCP Task Server.
Verifies safety confirmation flags, input validation, and user context isolation.
"""

from collections.abc import AsyncGenerator
from datetime import datetime, timezone
import json
import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Set up test environment
os.environ["SECRET_KEY"] = "test-secret-key-32-characters-long-minimum-abc123"
os.environ["USER_DB_URL"] = "sqlite+aiosqlite:///:memory:"   # tests never need a PostgreSQL server
os.environ["TASK_DB_URL"] = "sqlite+aiosqlite:///:memory:"

from datetime import timedelta

from sqlalchemy import select

from backend.models.base import Base
from backend.models.reminder import Reminder, ReminderStatus
from backend.models.user import User
from mcp_servers.task_server import (
    complete_task,
    create_task,
    current_user_id_ctx,
    delete_task,
    get_task,
    list_tasks,
    search_tasks,
    update_task,
)

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
)
TestSession = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def init_db():
    import backend.database
    import mcp_servers.task_server

    # Patch session factories that actually instantiate connections
    backend.database.async_session_factory = TestSession
    mcp_servers.task_server.async_session_factory = TestSession

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def sample_user() -> User:
    async with TestSession() as session:
        user = User(
            id=uuid.uuid4(),
            name="MCP Tester",
            email="tester@example.com",
            password_hash="mock_hash",
            timezone="UTC",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest.fixture
async def other_user() -> User:
    async with TestSession() as session:
        user = User(
            id=uuid.uuid4(),
            name="Other Tenant",
            email="other@example.com",
            password_hash="mock_hash",
            timezone="UTC",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest.mark.asyncio
async def test_mcp_create_and_list_tasks(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        # 1. Create task via tool
        raw_res = await create_task(
            title="Deploy FastMCP Server",
            description="Expose tool schemas for Agent Phase 3",
            due_at="2026-10-25T15:00:00Z",
            priority="high",
        )
        data = json.loads(raw_res)
        assert data["title"] == "Deploy FastMCP Server"
        assert data["priority"] == "high"
        assert data["source"] == "mcp_agent"
        task_id = data["id"]

        # 2. List tasks via tool
        list_raw = await list_tasks(priority="high")
        tasks = json.loads(list_raw)
        assert len(tasks) == 1
        assert tasks[0]["id"] == task_id

        # 3. Search tasks via tool
        search_raw = await search_tasks(query="FastMCP")
        results = json.loads(search_raw)
        assert len(results) == 1
        assert results[0]["id"] == task_id
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_mcp_update_and_complete_task(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        raw = await create_task(title="Incomplete Task", priority="low")
        task_id = json.loads(raw)["id"]

        # Update
        update_raw = await update_task(
            task_id=task_id,
            new_title="Updated Title",
            new_priority="medium",
        )
        updated_data = json.loads(update_raw)
        assert updated_data["title"] == "Updated Title"
        assert updated_data["priority"] == "medium"

        # Complete
        comp_raw = await complete_task(task_id=task_id)
        comp_data = json.loads(comp_raw)
        assert comp_data["status"] == "completed"
        assert comp_data["completed_at"] is not None
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_mcp_delete_safety_guardrail(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        raw = await create_task(title="Task to delete")
        task_id = json.loads(raw)["id"]

        # 1. Attempt delete without confirmation
        blocked_raw = await delete_task(task_id=task_id, confirm=False)
        blocked_data = json.loads(blocked_raw)
        assert blocked_data["status"] == "confirmation_required"

        # Verify task still exists
        verify_raw = await get_task(task_id=task_id)
        assert "error" not in json.loads(verify_raw)

        # 2. Delete with explicit confirmation
        success_raw = await delete_task(task_id=task_id, confirm=True)
        assert json.loads(success_raw)["status"] == "success"

        # Verify task is soft-deleted
        deleted_raw = await get_task(task_id=task_id)
        assert "error" in json.loads(deleted_raw)
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_mcp_unauthenticated_fails():
    # Attempting to call tools without setting user context raises PermissionError
    current_user_id_ctx.set(None)
    with pytest.raises(PermissionError, match="Unauthenticated MCP tool execution context"):
        await list_tasks()


@pytest.mark.asyncio
async def test_mcp_cross_tenant_isolation(sample_user: User, other_user: User):
    # User A creates a task
    token_a = current_user_id_ctx.set(sample_user.id)
    raw = await create_task(title="User A Secret Task")
    task_a_id = json.loads(raw)["id"]
    current_user_id_ctx.reset(token_a)

    # User B attempts to access and modify User A's task
    token_b = current_user_id_ctx.set(other_user.id)
    try:
        # Get should fail
        get_res = json.loads(await get_task(task_id=task_a_id))
        assert "error" in get_res

        # Complete should fail
        comp_res = json.loads(await complete_task(task_id=task_a_id))
        assert "error" in comp_res

        # Delete should fail
        del_res = json.loads(await delete_task(task_id=task_a_id, confirm=True))
        assert "error" in del_res

        # Search should return empty
        search_res = json.loads(await search_tasks(query="Secret"))
        assert len(search_res) == 0
    finally:
        current_user_id_ctx.reset(token_b)

@pytest.mark.asyncio
async def test_mcp_update_only_due_at_keeps_title_and_priority(sample_user: User):
    """Regression: an explicit None used to overwrite NOT NULL columns."""
    token = current_user_id_ctx.set(sample_user.id)
    try:
        raw = await create_task(title="Keep my title", priority="high")
        task_id = json.loads(raw)["id"]

        updated = json.loads(
            await update_task(task_id=task_id, new_due_at="2026-11-07T10:00:00+05:30")
        )

        assert "error" not in updated
        assert updated["title"] == "Keep my title"
        assert updated["priority"] == "high"
        assert updated["due_at"].startswith("2026-11-07T04:30:00")
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_mcp_tools_survive_context_object_without_a_request(sample_user: User):
    """Regression: ctx.session raises ValueError outside an MCP request."""

    class OutsideRequestContext:
        @property
        def session(self):
            raise ValueError("Context is not available outside of a request")

    token = current_user_id_ctx.set(sample_user.id)
    try:
        assert json.loads(await list_tasks(ctx=OutsideRequestContext())) == []
    finally:
        current_user_id_ctx.reset(token)


# --- duplicate prevention ---------------------------------------------------------------

FUTURE_DUE = "2030-05-01T10:00:00+05:30"  # 04:30 UTC, far enough away that reminders are "15 min before"


@pytest.mark.asyncio
async def test_create_task_refuses_a_second_task_at_the_same_time(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        first = json.loads(await create_task(title="Dentist", due_at=FUTURE_DUE))
        assert "id" in first

        second = json.loads(await create_task(title="Gym", due_at=FUTURE_DUE))
        assert second["status"] == "conflict"
        assert second["created"] is False
        assert second["existing_task"]["id"] == first["id"]
        assert second["reason"] == "same_time"
        assert "update" in second["message"].lower()  # tells the agent to offer an update

        assert len(json.loads(await list_tasks())) == 1  # nothing was written
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_undated_tasks_never_conflict(sample_user: User):
    """Regression guard: `due_at IS NULL` must not be treated as 'same time'."""
    token = current_user_id_ctx.set(sample_user.id)
    try:
        await create_task(title="Read a book")
        second = json.loads(await create_task(title="Water plants"))
        assert "id" in second
        assert len(json.loads(await list_tasks())) == 2
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_deleted_tasks_do_not_block_the_time_slot(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        first = json.loads(await create_task(title="Old plan", due_at=FUTURE_DUE))
        await delete_task(task_id=first["id"], confirm=True)

        again = json.loads(await create_task(title="New plan", due_at=FUTURE_DUE))
        assert "id" in again and again.get("status") != "conflict"
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_conflicts_are_checked_per_user(sample_user: User, other_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        await create_task(title="Mine", due_at=FUTURE_DUE)
    finally:
        current_user_id_ctx.reset(token)

    token = current_user_id_ctx.set(other_user.id)
    try:
        theirs = json.loads(await create_task(title="Theirs", due_at=FUTURE_DUE))
        assert "id" in theirs and theirs.get("status") != "conflict"
    finally:
        current_user_id_ctx.reset(token)


# --- update_task with new_* parameters and reminder rescheduling ------------------------------

async def _reminders_for(task_id: str) -> list[Reminder]:
    async with TestSession() as session:
        result = await session.execute(select(Reminder).where(Reminder.task_id == uuid.UUID(task_id)))
        return list(result.scalars().all())


@pytest.mark.asyncio
async def test_update_task_new_due_at_moves_the_reminder(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        created = json.loads(await create_task(title="Report", due_at=FUTURE_DUE))
        before = await _reminders_for(created["id"])
        assert len(before) == 1
        assert before[0].scheduled_at == datetime(2030, 5, 1, 4, 15, tzinfo=timezone.utc)  # 04:30 - 15 min

        updated = json.loads(
            await update_task(task_id=created["id"], new_due_at="2030-05-02T10:00:00+05:30")
        )
        assert "error" not in updated
        assert updated["title"] == "Report"  # untouched fields stay untouched

        after = await _reminders_for(created["id"])
        assert len(after) == 1  # moved, not duplicated
        assert after[0].status == ReminderStatus.SCHEDULED
        assert after[0].scheduled_at == datetime(2030, 5, 2, 4, 15, tzinfo=timezone.utc)
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_update_task_can_add_a_deadline_to_an_undated_task(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        created = json.loads(await create_task(title="Someday"))
        assert await _reminders_for(created["id"]) == []

        await update_task(task_id=created["id"], new_due_at=FUTURE_DUE)
        reminders = await _reminders_for(created["id"])
        assert len(reminders) == 1 and reminders[0].status == ReminderStatus.SCHEDULED
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_update_task_rejects_bad_input_without_touching_data(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        created = json.loads(await create_task(title="Stay the same", priority="low"))

        assert "error" in json.loads(await update_task(task_id=created["id"]))  # nothing to change
        assert "error" in json.loads(await update_task(task_id=created["id"], new_priority="urgent"))
        assert "error" in json.loads(await update_task(task_id="not-a-uuid", new_title="x"))

        unchanged = json.loads(await get_task(task_id=created["id"]))
        assert unchanged["title"] == "Stay the same" and unchanged["priority"] == "low"
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_create_task_refuses_a_similar_title_even_at_another_time(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        first = json.loads(await create_task(title="Buy milk", due_at=FUTURE_DUE))
        assert "id" in first

        again = json.loads(await create_task(title="  buy MILK!! ", due_at="2030-06-01T10:00:00+05:30"))
        assert again["status"] == "conflict"
        assert again["reason"] == "similar_title"
        assert again["existing_task"]["id"] == first["id"]
        for choice in ("overwrite", "edit", "cancel"):  # the three options the agent must offer
            assert choice in again["message"].lower()
        assert len(json.loads(await list_tasks())) == 1
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_different_titles_at_different_times_are_both_created(sample_user: User):
    token = current_user_id_ctx.set(sample_user.id)
    try:
        await create_task(title="Buy milk", due_at=FUTURE_DUE)
        other = json.loads(await create_task(title="Submit tax return", due_at="2030-06-01T10:00:00+05:30"))
        assert "id" in other and other.get("status") != "conflict"
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_completed_tasks_do_not_block_a_new_one(sample_user: User):
    """Finishing 'Dentist' must not stop you scheduling 'Dentist' again."""
    token = current_user_id_ctx.set(sample_user.id)
    try:
        first = json.loads(await create_task(title="Dentist", due_at=FUTURE_DUE))
        await complete_task(task_id=first["id"])

        again = json.loads(await create_task(title="Dentist", due_at=FUTURE_DUE))
        assert "id" in again and again.get("status") != "conflict"
    finally:
        current_user_id_ctx.reset(token)


@pytest.mark.asyncio
async def test_overwrite_flow_updates_the_existing_task(sample_user: User):
    """The path the agent takes after the user answers 'overwrite'."""
    token = current_user_id_ctx.set(sample_user.id)
    try:
        first = json.loads(await create_task(title="Team sync", due_at=FUTURE_DUE, priority="low"))
        conflict = json.loads(await create_task(title="Team sync (weekly)", due_at=FUTURE_DUE))
        assert conflict["status"] == "conflict"

        updated = json.loads(
            await update_task(
                task_id=conflict["existing_task"]["id"],
                new_title="Team sync (weekly)",
                new_due_at="2030-05-03T11:00:00+05:30",
                new_priority="high",
            )
        )
        assert updated["id"] == first["id"]
        assert updated["title"] == "Team sync (weekly)" and updated["priority"] == "high"
        assert len(json.loads(await list_tasks())) == 1
    finally:
        current_user_id_ctx.reset(token)
