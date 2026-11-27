"""
MCP Task Server: Exposes personal task management primitives to MCP agent clients.

Security Model:
- `user_id` is NEVER accepted as an LLM argument. It is extracted strictly from the
  underlying MCP server context headers/metadata set during connection handshake.
- Destructive actions enforce safety guardrails (confirmation flags).
- Reuses `TaskService` directly, maintaining uniform business logic with the REST API.
"""

from contextvars import ContextVar
from hmac import compare_digest
from datetime import datetime, time, timezone
import json
from typing import Any
import uuid
from zoneinfo import ZoneInfo

# Resilient FastMCP imports satisfying Pylance type stubs
try:
    from mcp.server.fastmcp import FastMCP, Context  # type: ignore[attr-defined]
except (ImportError, AttributeError):
    from fastmcp import FastMCP, Context  # type: ignore[no-redef]
from pydantic import BaseModel, Field, field_validator

from backend.config import get_settings
from backend.database import async_session_factory
from backend.models.task import TaskPriority, TaskStatus
from backend.schemas.task import TaskCreate, TaskResponse, TaskUpdate
from backend.services.task_service import TaskService

# Server instance
mcp = FastMCP(
    name="Personal Task Management Server",
    instructions=(
        "Manage the user's personal task list. Always use ISO 8601 formatting "
        "(e.g., '2026-10-15T14:30:00Z') for due dates. Destructive actions require "
        "explicit user confirmation."
    ),
)

# ContextVar fallback for stdio runner environments
current_user_id_ctx: ContextVar[uuid.UUID | None] = ContextVar("current_user_id_ctx", default=None)
current_user_timezone_ctx: ContextVar[str | None] = ContextVar("current_user_timezone_ctx", default=None)


def _resolve_authenticated_user_id(ctx: Any) -> uuid.UUID:
    """
    Extract the authenticated user_id securely from the MCP session context.
    Checks HTTP/SSE metadata headers first, then falls back to contextual execution scope.
    """
    # 1. Remote transports must prove possession of a shared secret; user IDs alone are not auth.
    #    Accessing ctx.session raises ValueError when the tool runs outside an MCP request
    #    (e.g. the in-process call path used by the agent), so this must never propagate.
    try:
        session = getattr(ctx, "session", None)
        meta = getattr(session, "metadata", None) or {}
        request_context = getattr(ctx, "request_context", None)
        request = getattr(request_context, "request", None)
        headers = getattr(request, "headers", None) or {}
        header_user_id = (
            meta.get("user-id") or meta.get("x-user-id")
            or headers.get("x-user-id")
        )
        if header_user_id:
            supplied_secret = (
                meta.get("x-mcp-secret") or meta.get("mcp-secret")
                or headers.get("x-mcp-secret")
            )
            expected_secret = get_settings().MCP_SHARED_SECRET
            if not expected_secret or not supplied_secret or not compare_digest(
                str(supplied_secret), expected_secret
            ):
                raise PermissionError("Access Denied: Remote MCP authentication failed.")
            return uuid.UUID(str(header_user_id))
    except PermissionError:
        raise
    except Exception:  # noqa: BLE001 - fall through to the ContextVar for local stdio calls
        pass

    # 2. Attempt resolution from execution context variable (stdio transport)
    bound_id = current_user_id_ctx.get()
    if bound_id:
        return bound_id

    raise PermissionError("Access Denied: Unauthenticated MCP tool execution context.")


settings = get_settings()
USER_TZ = ZoneInfo(settings.DEFAULT_TIMEZONE)  # backwards-compatible default for direct callers
DEFAULT_DUE_TIME = time(9, 0)  # used when the model sends a date with no time


def _parse_iso_datetime(value: str | None, timezone_name: str | None = None) -> datetime | None:
    """Parse an ISO 8601 string into a UTC-aware datetime.

    * Offset or 'Z' present -> honoured, then converted to UTC.
    * No offset (naive)     -> interpreted as the user's local time, then converted
      to UTC, so it is never silently read as server-local time.
    * Date only             -> 09:00 local time on that date.
    """
    if not value or not value.strip():
        return None
    cleaned = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as err:
        raise ValueError(
            f"Invalid datetime '{value}'. Must be ISO 8601 format (e.g., '2026-10-25T18:00:00+05:30')."
        ) from err

    if len(cleaned) <= 10:  # 'YYYY-MM-DD'
        parsed = datetime.combine(parsed.date(), DEFAULT_DUE_TIME)
    if parsed.tzinfo is None:
        tz_name = timezone_name or current_user_timezone_ctx.get() or settings.DEFAULT_TIMEZONE
        try:
            user_tz = ZoneInfo(tz_name)
        except Exception as exc:
            raise ValueError(f"Invalid user timezone: {tz_name}") from exc
        parsed = parsed.replace(tzinfo=user_tz)
    return parsed.astimezone(timezone.utc)


# --- Tool Argument Validation Schemas ---

class CreateTaskInput(BaseModel):
    title: str = Field(..., min_length=1, max_length=255, description="Clear, actionable task summary.")
    description: str | None = Field(default=None, description="Optional Markdown notes, context, or links.")
    due_at: str | None = Field(
        default=None,
        description="ISO 8601 timestamp with timezone offset (e.g., '2026-10-31T23:59:59Z').",
    )
    priority: str = Field(
        default="medium",
        description="Task priority. Allowed values: 'low', 'medium', 'high'.",
    )

    @field_validator("priority")
    @classmethod
    def check_priority(cls, v: str) -> str:
        if v.lower() not in {"low", "medium", "high"}:
            raise ValueError("Priority must be one of: 'low', 'medium', 'high'.")
        return v.lower()


class UpdateTaskInput(BaseModel):
    task_id: str = Field(..., description="UUID string identifying the task to update.")
    new_title: str | None = Field(default=None, min_length=1, max_length=255)
    new_due_at: str | None = Field(
        default=None,
        description="Updated ISO 8601 timestamp (e.g., '2026-11-05T09:00:00+05:30') or empty string to unset.",
    )
    new_priority: str | None = Field(
        default=None,
        description="Updated priority: 'low', 'medium', 'high'.",
    )

    @field_validator("new_priority")
    @classmethod
    def check_new_priority(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        if v.lower() not in {"low", "medium", "high"}:
            raise ValueError("Priority must be one of: 'low', 'medium', 'high'.")
        return v.lower()


# --- Standardized MCP Tools ---

@mcp.tool(
    name="create_task",
    description=(
        "Create a new task for the authenticated user. Args: title (short summary); "
        "description (optional notes); due_at (optional, ISO 8601 WITH UTC offset, e.g. "
        "'2026-11-07T10:00:00+05:30'; resolve words like tomorrow to a real date first); "
        "priority ('low', 'medium' or 'high')."
    ),
)
async def create_task(
    title: str,
    description: str | None = None,
    due_at: str | None = None,
    priority: str = "medium",
    ctx: Any = None,
) -> str:
    """
    Args:
        title: Short title describing the task.
        description: Detailed notes or instructions.
        due_at: ISO 8601 datetime format (e.g. '2026-10-20T17:00:00Z').
        priority: Urgency indicator ('low', 'medium', 'high').
    """
    user_id = _resolve_authenticated_user_id(ctx)
    args = CreateTaskInput(title=title, description=description, due_at=due_at, priority=priority)
    parsed_due = _parse_iso_datetime(args.due_at)

    task_in = TaskCreate(
        title=args.title,
        description=args.description,
        due_at=parsed_due,
        priority=TaskPriority(args.priority),
        source="mcp_agent",
    )

    async with async_session_factory() as db:
        # Duplicate prevention: same exact due time OR a highly similar title (live tasks only).
        conflict = await TaskService.find_conflict(
            db=db,
            user_id=user_id,
            title=task_in.title,
            due_at=parsed_due,
            similarity_threshold=settings.TASK_TITLE_SIMILARITY,
        )
        if conflict is not None:
            existing, reason = conflict
            if reason == "same_time":
                what = f"another task is already due at exactly this time: '{existing.title}'"
            else:
                what = f"a very similar task already exists: '{existing.title}'"
            return json.dumps(
                {
                    "status": "conflict",
                    "created": False,
                    "reason": reason,
                    "message": (
                        f"NOT CREATED - {what} (task_id {existing.id}). Warn the user about this "
                        f"conflict and ask which they prefer: (1) OVERWRITE the existing task with "
                        f"the new details, (2) EDIT the existing task (they tell you what to change), "
                        f"or (3) CANCEL. To overwrite or edit, call update_task with task_id "
                        f"{existing.id} and the new_title / new_due_at / new_priority to apply; to "
                        f"cancel, do nothing. Do not call create_task again for this request."
                    ),
                    "existing_task": TaskResponse.model_validate(existing).model_dump(mode="json"),
                },
                indent=2,
            )

        task = await TaskService.create_task(db=db, user_id=user_id, data=task_in)
        return json.dumps(TaskResponse.model_validate(task).model_dump(mode="json"), indent=2)


@mcp.tool(
    name="list_tasks",
    description="List active non-deleted tasks for the user with optional status and priority filters.",
)
async def list_tasks(
    status: str | None = None,
    priority: str | None = None,
    ctx: Any = None,
) -> str:
    """
    Args:
        status: Filter tasks by state ('pending', 'in_progress', 'completed').
        priority: Filter tasks by urgency ('low', 'medium', 'high').
    """
    user_id = _resolve_authenticated_user_id(ctx)

    status_enum = TaskStatus(status.lower()) if status else None
    priority_enum = TaskPriority(priority.lower()) if priority else None

    async with async_session_factory() as db:
        tasks = await TaskService.list_tasks(
            db=db,
            user_id=user_id,
            status=status_enum,
            priority=priority_enum,
        )
        data = [TaskResponse.model_validate(t).model_dump(mode="json") for t in tasks]
        return json.dumps(data, indent=2)


@mcp.tool(
    name="get_task",
    description="Retrieve full details for a single task by its unique UUID.",
)
async def get_task(task_id: str, ctx: Any = None) -> str:
    """
    Args:
        task_id: Valid UUID string identifying the target task.
    """
    user_id = _resolve_authenticated_user_id(ctx)
    try:
        parsed_task_id = uuid.UUID(task_id.strip())
    except ValueError:
        return json.dumps({"error": f"Invalid UUID format: '{task_id}'"})

    async with async_session_factory() as db:
        task = await TaskService.get_task(db=db, user_id=user_id, task_id=parsed_task_id)
        if not task:
            return json.dumps({"error": f"Task '{task_id}' not found."})
        return json.dumps(TaskResponse.model_validate(task).model_dump(mode="json"), indent=2)


@mcp.tool(
    name="search_tasks",
    description="Perform full-text search across titles and descriptions of the user's tasks.",
)
async def search_tasks(query: str, ctx: Any = None) -> str:
    """
    Args:
        query: Keywords to search within task title and description fields.
    """
    user_id = _resolve_authenticated_user_id(ctx)
    sanitized = query.strip()
    if not sanitized:
        return json.dumps([])

    async with async_session_factory() as db:
        tasks = await TaskService.list_tasks(db=db, user_id=user_id, search=sanitized)
        data = [TaskResponse.model_validate(t).model_dump(mode="json") for t in tasks]
        return json.dumps(data, indent=2)


@mcp.tool(
    name="update_task",
    description=(
        "Edit an existing task. Args: task_id (UUID from list_tasks/search_tasks); then any of "
        "new_title, new_due_at (ISO 8601 WITH UTC offset, e.g. '2026-11-07T10:00:00+05:30'; empty "
        "string removes the deadline) and new_priority ('low'/'medium'/'high'). Only the fields you "
        "pass are changed. Changing new_due_at also moves the task's reminder to 15 minutes before "
        "the new time."
    ),
)
async def update_task(
    task_id: str,
    new_title: str | None = None,
    new_due_at: str | None = None,
    new_priority: str | None = None,
    ctx: Any = None,
) -> str:
    """
    Args:
        task_id: UUID of the task to update.
        new_title: Optional replacement title.
        new_due_at: Optional replacement ISO 8601 timestamp (empty string clears it).
        new_priority: Optional replacement priority ('low', 'medium', 'high').
    """
    user_id = _resolve_authenticated_user_id(ctx)
    try:
        args = UpdateTaskInput(
            task_id=task_id,
            new_title=new_title,
            new_due_at=new_due_at,
            new_priority=new_priority,
        )
        parsed_id = uuid.UUID(args.task_id.strip())
    except ValueError as exc:
        return json.dumps({"error": f"Invalid input: {exc}"})

    # Build the patch from provided fields only. Passing explicit Nones would count as
    # "set" in Pydantic (exclude_unset) and overwrite NOT NULL columns such as title.
    fields: dict[str, Any] = {}
    if args.new_title and args.new_title.strip():
        fields["title"] = args.new_title.strip()
    if args.new_priority:
        fields["priority"] = TaskPriority(args.new_priority)
    if args.new_due_at is not None:
        # "" clears the deadline; anything else must parse.
        try:
            fields["due_at"] = (
                _parse_iso_datetime(args.new_due_at) if args.new_due_at.strip() else None
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
    if not fields:
        return json.dumps(
            {"error": "Nothing to update: provide new_title, new_due_at or new_priority."}
        )

    patch = TaskUpdate(**fields)

    async with async_session_factory() as db:
        # TaskService.update_task also re-schedules the reminder (15 min before the new due_at).
        updated = await TaskService.update_task(
            db=db,
            user_id=user_id,
            task_id=parsed_id,
            data=patch,
        )
        if not updated:
            return json.dumps({"error": f"Task '{task_id}' not found."})
        return json.dumps(TaskResponse.model_validate(updated).model_dump(mode="json"), indent=2)


@mcp.tool(
    name="complete_task",
    description="Mark a task as completed and set the completion timestamp.",
)
async def complete_task(task_id: str, ctx: Any = None) -> str:
    """
    Args:
        task_id: UUID of the task to complete.
    """
    user_id = _resolve_authenticated_user_id(ctx)
    try:
        parsed_id = uuid.UUID(task_id.strip())
    except ValueError:
        return json.dumps({"error": f"Invalid UUID: '{task_id}'"})

    async with async_session_factory() as db:
        completed = await TaskService.complete_task(
            db=db,
            user_id=user_id,
            task_id=parsed_id,
        )
        if not completed:
            return json.dumps({"error": f"Task '{task_id}' not found."})
        return json.dumps(TaskResponse.model_validate(completed).model_dump(mode="json"), indent=2)


@mcp.tool(
    name="delete_task",
    description="Soft-delete a task. Requires explicit confirm=True safeguard flag.",
)
async def delete_task(
    task_id: str,
    confirm: bool = False,
    ctx: Any = None,
) -> str:
    """
    Args:
        task_id: UUID of the task to soft-delete.
        confirm: Safety switch. Must be explicitly True. If False, the operation is blocked.
    """
    if not confirm:
        return json.dumps({
            "status": "confirmation_required",
            "message": (
                f"Destructive action blocked: deleting task '{task_id}' requires explicit "
                "user confirmation. Ask the user for confirmation and re-run with confirm=True."
            ),
        })

    user_id = _resolve_authenticated_user_id(ctx)
    try:
        parsed_id = uuid.UUID(task_id.strip())
    except ValueError:
        return json.dumps({"error": f"Invalid UUID: '{task_id}'"})

    async with async_session_factory() as db:
        success = await TaskService.delete_task(
            db=db,
            user_id=user_id,
            task_id=parsed_id,
        )
        if not success:
            return json.dumps({"error": f"Task '{task_id}' not found."})
        return json.dumps({"status": "success", "message": f"Task {task_id} deleted."})


if __name__ == "__main__":
    # Standard entrypoint for stdio or SSE transport
    mcp.run()