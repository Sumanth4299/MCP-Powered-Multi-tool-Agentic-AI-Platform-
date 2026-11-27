"""Regression tests for the deployment-hardening pass."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import jwt
import pytest

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pathlib import Path

from backend.agent.graph import _current_datetime_instruction, _drop_unanswered_tool_calls
from backend.config import PROJECT_ROOT, resolve_database_url
from backend.models.base import UTCDateTime
from backend.services.auth_service import (
    create_oauth_state,
    decode_access_token,
    decode_oauth_state,
)
from frontend.utils.api_client import _error_message
from mcp_servers.task_server import USER_TZ, _parse_iso_datetime


# --- due_at parsing: never read as server-local time ------------------------------

def test_offset_is_honoured_and_converted_to_utc() -> None:
    parsed = _parse_iso_datetime("2026-11-07T10:00:00+05:30")
    assert parsed is not None
    assert parsed.isoformat() == "2026-11-07T04:30:00+00:00"


def test_z_suffix_is_utc() -> None:
    parsed = _parse_iso_datetime("2026-11-07T10:00:00Z")
    assert parsed is not None
    assert parsed.isoformat() == "2026-11-07T10:00:00+00:00"


def test_naive_datetime_is_read_in_the_default_timezone() -> None:
    expected = datetime(2026, 11, 7, 10, 0, tzinfo=USER_TZ).astimezone(timezone.utc)
    assert _parse_iso_datetime("2026-11-07T10:00:00") == expected


def test_naive_datetime_uses_authenticated_users_timezone_context() -> None:
    from mcp_servers.task_server import current_user_timezone_ctx

    token = current_user_timezone_ctx.set("America/New_York")
    try:
        expected = datetime(2026, 11, 7, 10, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
        assert _parse_iso_datetime("2026-11-07T10:00:00") == expected
    finally:
        current_user_timezone_ctx.reset(token)


def test_date_only_means_nine_am_local() -> None:
    expected = datetime(2026, 11, 7, 9, 0, tzinfo=USER_TZ).astimezone(timezone.utc)
    assert _parse_iso_datetime("2026-11-07") == expected


def test_empty_and_invalid_values() -> None:
    assert _parse_iso_datetime("") is None
    assert _parse_iso_datetime(None) is None
    with pytest.raises(ValueError):
        _parse_iso_datetime("tomorrow")


# --- relative-date table given to the model ---------------------------------------

def test_date_block_resolves_relative_days() -> None:
    now = datetime(2026, 11, 6, 15, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    text = _current_datetime_instruction(now, "Asia/Kolkata")
    assert "(Asia/Kolkata, Hyderabad, Telangana)." in text
    assert "Yesterday: Thursday, 2026-11-05" in text
    assert "Today: Friday, 2026-11-06" in text
    assert "Tomorrow: Saturday, 2026-11-07" in text
    assert "UTC offset: +05:30" in text
    assert "2026-11-06T10:00:00+05:30" in text


def test_date_block_uses_the_users_timezone_not_the_server_clock() -> None:
    # 12:00 UTC is 07:00 in New York (EST, UTC-5, after DST ended on 1 Nov 2026)
    now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    text = _current_datetime_instruction(now, "America/New_York")
    assert "Today: Friday, 2026-11-06" in text
    assert "UTC offset: -05:00" in text


# --- Google OAuth state ----------------------------------------------------------

def test_oauth_state_round_trip_and_not_usable_as_login_token() -> None:
    import uuid

    user_id = uuid.uuid4()
    state = create_oauth_state(user_id)

    assert decode_oauth_state(state) == user_id
    with pytest.raises(jwt.PyJWTError):
        decode_access_token(state)  # a leaked state must never authenticate API calls


def test_forged_oauth_state_is_rejected() -> None:
    import uuid

    forged = jwt.encode({"sub": str(uuid.uuid4()), "purpose": "google_oauth", "exp": 4102444800},
                        "attacker-key", algorithm="HS256")
    with pytest.raises(jwt.PyJWTError):
        decode_oauth_state(forged)
    with pytest.raises((jwt.PyJWTError, ValueError)):
        decode_oauth_state("not-a-token")


# --- frontend error handling -------------------------------------------------------

def test_error_message_uses_fastapi_detail() -> None:
    response = httpx.Response(401, json={"detail": "Invalid email or password."})
    assert _error_message(response) == "Invalid email or password."


def test_error_message_flattens_validation_errors() -> None:
    response = httpx.Response(
        422,
        json={"detail": [{"loc": ["body", "password"], "msg": "String should have at least 8 characters"}]},
    )
    message = _error_message(response)
    assert "password" in message and "at least 8" in message


def test_error_message_falls_back_for_non_json_bodies() -> None:
    assert "500" in _error_message(httpx.Response(500, text="boom"))


# --- health probe ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_endpoint(client) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# --- timezone setting (existing accounts were created with the old "UTC" default) -----

@pytest.mark.asyncio
async def test_user_can_change_timezone(client) -> None:
    payload = {
        "name": "Tz User",
        "email": "tz.user@example.com",
        "password": "StrongPassword123!",
        "timezone": "UTC",
    }
    assert (await client.post("/auth/register", json=payload)).status_code == 201
    login = await client.post(
        "/auth/login", json={"email": payload["email"], "password": payload["password"]}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    response = await client.patch("/auth/me", json={"timezone": "Asia/Kolkata"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["timezone"] == "Asia/Kolkata"

    bad = await client.patch("/auth/me", json={"timezone": "Not/AZone"}, headers=headers)
    assert bad.status_code == 422


# --- SQLite migration helpers -------------------------------------------------------------

def test_plain_sqlite_url_becomes_async_and_is_anchored_to_the_project_folder() -> None:
    url = resolve_database_url("sqlite:///./productivity.db")
    assert url.startswith("sqlite+aiosqlite:///")
    assert url.endswith("/productivity.db")
    assert (PROJECT_ROOT / "productivity.db").as_posix() in url


def test_other_database_urls_are_left_alone(tmp_path) -> None:
    assert resolve_database_url("sqlite+aiosqlite:///:memory:") == "sqlite+aiosqlite:///:memory:"
    assert resolve_database_url("postgresql+psycopg://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    absolute = (tmp_path / "x.db").resolve().as_posix()
    assert resolve_database_url(f"sqlite:///{absolute}") == f"sqlite+aiosqlite:///{absolute}"


def test_utc_column_type_stores_utc_and_returns_aware_values() -> None:
    column = UTCDateTime()
    ist = datetime(2026, 11, 7, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    stored = column.process_bind_param(ist, None)
    assert stored == datetime(2026, 11, 7, 4, 30, tzinfo=timezone.utc)
    assert stored.utcoffset().total_seconds() == 0

    # SQLite hands back naive values: they must come back as UTC, not as "PC local time".
    restored = column.process_result_value(datetime(2026, 11, 7, 4, 30), None)
    assert restored == datetime(2026, 11, 7, 4, 30, tzinfo=timezone.utc)
    assert column.process_bind_param(None, None) is None
    assert column.process_result_value(None, None) is None


# --- interrupted turns must not poison a saved conversation ----------------------------------

def test_tool_call_without_a_result_is_dropped_from_history() -> None:
    answered = AIMessage(content="", tool_calls=[{"name": "list_tasks", "args": {}, "id": "a"}])
    dangling = AIMessage(content="", tool_calls=[{"name": "create_task", "args": {"title": "x"}, "id": "b"}])
    history = [
        HumanMessage(content="hi"),
        answered,
        ToolMessage(content="[]", tool_call_id="a"),
        AIMessage(content="done"),
        HumanMessage(content="add x"),
        dangling,  # the turn was cut off here (timeout / Gemini 503)
    ]
    cleaned = _drop_unanswered_tool_calls(history)
    assert [type(m).__name__ for m in cleaned] == [
        "HumanMessage", "AIMessage", "ToolMessage", "AIMessage", "HumanMessage",
    ]
    assert dangling not in cleaned


def test_complete_history_is_left_untouched() -> None:
    history = [
        HumanMessage(content="hi"),
        AIMessage(content="", tool_calls=[{"name": "list_tasks", "args": {}, "id": "a"}]),
        ToolMessage(content="[]", tool_call_id="a"),
        AIMessage(content="You have no tasks."),
    ]
    assert _drop_unanswered_tool_calls(history) == history
