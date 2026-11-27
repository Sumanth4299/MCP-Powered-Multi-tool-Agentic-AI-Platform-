"""
FastMCP Google Calendar Server.
Provides read-only inspection of Google Calendar events and availability slots.

All Google client calls are blocking (requests/httplib2), so they are pushed to a
worker thread to keep the FastAPI event loop responsive.
"""

import asyncio
from contextvars import ContextVar
from datetime import datetime
import json
from typing import Any
import uuid
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

try:
    from mcp.server.fastmcp import FastMCP, Context  # type: ignore[attr-defined]
except (ImportError, AttributeError):
    from fastmcp import FastMCP, Context  # type: ignore[no-redef]
from sqlalchemy import select

from backend.config import get_settings
from backend.database import async_session_factory
from backend.models.integration import IntegrationSettings
from backend.services.crypto_service import decrypt_token

settings = get_settings()

mcp = FastMCP(
    name="Google Calendar Server",
    instructions="Read-only tools for inspecting scheduled calendar events and identifying free slots.",
)

current_user_id_ctx: ContextVar[uuid.UUID | None] = ContextVar("calendar_user_id", default=None)

_NOT_LINKED = (
    "Google Calendar is not linked. The user must connect it from the app sidebar "
    "(Connect Google Calendar)."
)


def _resolve_user_id(ctx: Any) -> uuid.UUID:
    # ctx.session raises ValueError outside an MCP request; never let that escape.
    try:
        session = getattr(ctx, "session", None)
        meta = getattr(session, "metadata", None) or {}
        uid = meta.get("user-id") or meta.get("x-user-id")
        if uid:
            return uuid.UUID(str(uid))
    except Exception:  # noqa: BLE001
        pass

    bound_id = current_user_id_ctx.get()
    if bound_id:
        return bound_id
    raise PermissionError("Unauthenticated Google Calendar MCP context.")


def _to_rfc3339(value: str) -> str:
    """Google rejects timestamps without an offset; treat naive input as the default zone."""
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(settings.DEFAULT_TIMEZONE))
    return parsed.isoformat()


def _build_service_sync(refresh_token: str, scopes: list[str]):
    creds = Credentials(
        None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        scopes=scopes,
    )
    creds.refresh(Request())
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


async def _get_calendar_service(user_id: uuid.UUID):
    """Decrypts user refresh token and constructs Google Calendar API v3 service."""
    async with async_session_factory() as db:
        stmt = select(IntegrationSettings).where(
            IntegrationSettings.user_id == user_id,
            IntegrationSettings.provider == "google",
        )
        res = await db.execute(stmt)
        record = res.scalar_one_or_none()

    if not record:
        raise ValueError(_NOT_LINKED)

    refresh_token = decrypt_token(record.encrypted_refresh_token)
    return await asyncio.to_thread(_build_service_sync, refresh_token, record.scope.split(" "))


def _bad_range_error() -> str:
    return json.dumps(
        {"error": "start_date/end_date must be ISO 8601, e.g. '2026-11-07T00:00:00+05:30'."}
    )


@mcp.tool(
    name="get_calendar_events",
    description=(
        "List confirmed events on the user's primary Google Calendar between two ISO 8601 "
        "timestamps WITH UTC offset (e.g. '2026-11-07T00:00:00+05:30' to '2026-11-07T23:59:59+05:30')."
    ),
)
async def get_calendar_events(
    start_date: str,
    end_date: str,
    ctx: Any = None,
) -> str:
    """
    Args:
        start_date: ISO 8601 formatted start window.
        end_date: ISO 8601 formatted end window.
    """
    user_id = _resolve_user_id(ctx)
    try:
        t_min = _to_rfc3339(start_date)
        t_max = _to_rfc3339(end_date)
    except ValueError:
        return _bad_range_error()

    try:
        service = await _get_calendar_service(user_id)
        events_result = await asyncio.to_thread(
            lambda: service.events()
            .list(
                calendarId="primary",
                timeMin=t_min,
                timeMax=t_max,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
    except Exception as e:  # noqa: BLE001 - surfaced to the model as data, not a crash
        return json.dumps({"error": str(e)})

    simplified = []
    for item in events_result.get("items", []):
        simplified.append(
            {
                "id": item.get("id"),
                "summary": item.get("summary", "Busy"),
                "start": item.get("start", {}).get("dateTime") or item.get("start", {}).get("date"),
                "end": item.get("end", {}).get("dateTime") or item.get("end", {}).get("date"),
            }
        )

    return json.dumps(simplified, indent=2)


@mcp.tool(
    name="check_calendar_availability",
    description=(
        "Query free/busy intervals between two ISO 8601 timestamps WITH UTC offset "
        "(e.g. '2026-11-07T09:00:00+05:30') to find open scheduling windows."
    ),
)
async def check_calendar_availability(
    start_date: str,
    end_date: str,
    ctx: Any = None,
) -> str:
    """
    Args:
        start_date: ISO 8601 string for beginning of evaluation window.
        end_date: ISO 8601 string for end of evaluation window.
    """
    user_id = _resolve_user_id(ctx)
    try:
        t_min = _to_rfc3339(start_date)
        t_max = _to_rfc3339(end_date)
    except ValueError:
        return _bad_range_error()

    body = {
        "timeMin": t_min,
        "timeMax": t_max,
        "items": [{"id": "primary"}],
    }

    try:
        service = await _get_calendar_service(user_id)
        freebusy = await asyncio.to_thread(lambda: service.freebusy().query(body=body).execute())
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": str(e)})

    busy_slots = freebusy.get("calendars", {}).get("primary", {}).get("busy", [])

    return json.dumps(
        {
            "evaluation_range": {"start": start_date, "end": end_date},
            "busy_intervals": busy_slots,
            "is_completely_free": len(busy_slots) == 0,
        },
        indent=2,
    )


if __name__ == "__main__":
    mcp.run()
