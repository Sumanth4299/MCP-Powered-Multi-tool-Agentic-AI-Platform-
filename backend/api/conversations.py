import asyncio
from datetime import datetime, timezone
import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent.graph import create_agent_graph
from backend.agent.state import ToolExecutionRecord
from backend.api.deps import get_current_user
from backend.config import get_settings
from backend.database import async_session_factory, get_db
from backend.models.conversation import Conversation
from backend.models.user import User

logger = logging.getLogger("conversations")
settings = get_settings()

router = APIRouter(prefix="/conversations", tags=["Conversations"])

_DEFAULT_TITLES = {"New Conversation", "New Session", "Initial Session"}


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = []
        for part in content:
            if isinstance(part, dict):
                text_parts.append(part.get("text", ""))
            elif hasattr(part, "text"):
                text_parts.append(part.text)
            else:
                text_parts.append(str(part))
        return "".join(text_parts).strip()
    return str(content)


class ConversationCreate(BaseModel):
    title: str = Field(default="New Conversation", max_length=255)


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    thread_id: str
    title: str
    summary: str | None
    created_at: datetime
    updated_at: datetime


class SendMessageRequest(BaseModel):
    message: str = Field(..., min_length=1)


class HistoryMessage(BaseModel):
    role: str  # 'user' | 'assistant'
    content: str


class SendMessageResponse(BaseModel):
    thread_id: str
    response: str
    tool_calls: list[ToolExecutionRecord]


@router.post("", response_model=ConversationResponse, status_code=status.HTTP_201_CREATED)
async def create_conversation(
    payload: ConversationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConversationResponse:
    thread_id = f"thread_{uuid.uuid4().hex[:16]}"
    conversation = Conversation(
        user_id=current_user.id,
        title=payload.title,
        thread_id=thread_id,
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return ConversationResponse.model_validate(conversation)


@router.get("", response_model=list[ConversationResponse])
async def list_conversations(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[ConversationResponse]:
    stmt = (
        select(Conversation)
        .where(Conversation.user_id == current_user.id)
        .order_by(Conversation.updated_at.desc())
    )
    result = await db.execute(stmt)
    return [ConversationResponse.model_validate(c) for c in result.scalars().all()]


async def _get_owned_conversation(
    db: AsyncSession, thread_id: str, user_id: uuid.UUID
) -> Conversation:
    result = await db.execute(
        select(Conversation).where(
            Conversation.thread_id == thread_id,
            Conversation.user_id == user_id,
        )
    )
    convo = result.scalar_one_or_none()
    if not convo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation thread not found.",
        )
    return convo


def _map_agent_error(exc: Exception) -> tuple[int, str]:
    """Translate an agent/LLM failure into an HTTP status and a message fit for end users."""
    lowered = str(exc).lower()
    if any(s in lowered for s in ("429", "quota", "rate limit", "resource_exhausted", "resourceexhausted")):
        return (
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Google's AI quota is used up or rate-limited right now. Please wait a minute and try again.",
        )
    if any(s in lowered for s in ("503", "unavailable", "overloaded", "high demand")):
        return (
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Google's AI model is overloaded at the moment. Please try again in a few seconds.",
        )
    if "recursion" in lowered:
        return (
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "The assistant got stuck working on that request. Please rephrase it or break it into smaller steps.",
        )
    return (
        status.HTTP_502_BAD_GATEWAY,
        "The AI model could not complete the request. Please try again.",
    )


_TIMEOUT_DETAIL = "The AI model took too long to answer (Google may be busy). Please try again in a moment."


def _ndjson(event: dict[str, Any]) -> str:
    """One newline-delimited JSON event for the streaming endpoint."""
    return json.dumps(event, default=str, ensure_ascii=False) + "\n"


def _tool_outcome(output: Any) -> str:
    """Classify a tool result so the UI can show success / conflict / error."""
    text = output if isinstance(output, str) else str(output)
    if text.startswith("Tool execution failed"):
        return "error"
    try:
        data = json.loads(text)
    except ValueError:
        return "ok"
    if isinstance(data, dict):
        if data.get("status") == "conflict":
            return "conflict"
        if data.get("status") == "confirmation_required":
            return "needs_confirmation"
        if "error" in data:
            return "error"
    return "ok"


async def _touch_conversation(thread_id: str, user_id: uuid.UUID, first_message: str) -> None:
    """Bump updated_at and auto-title a fresh chat. Best effort: never fails the reply."""
    try:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Conversation).where(
                    Conversation.thread_id == thread_id,
                    Conversation.user_id == user_id,
                )
            )
            convo = result.scalar_one_or_none()
            if convo is not None:
                convo.updated_at = datetime.now(timezone.utc)
                if convo.title in _DEFAULT_TITLES:
                    convo.title = first_message.strip().replace("\n", " ")[:60] or convo.title
                await session.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Could not update conversation %s", thread_id)


def _agent_inputs(
    thread_id: str, user_id: uuid.UUID, user_timezone: str, message: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    config = {
        "configurable": {"thread_id": thread_id, "user_timezone": user_timezone},
        # Stops a confused model from looping between "agent" and "tools" indefinitely.
        "recursion_limit": settings.AGENT_RECURSION_LIMIT,
    }
    initial_state = {
        "messages": [HumanMessage(content=message)],
        "user_id": user_id,
        "user_timezone": user_timezone,
        "current_thread_id": thread_id,
        "tool_call_history": [],
        "pending_confirmation": False,
    }
    return initial_state, config


@router.get("/{thread_id}/messages", response_model=list[HistoryMessage])
async def get_history(
    thread_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[HistoryMessage]:
    """Replay the user-visible part of a thread (survives page reloads and restarts)."""
    await _get_owned_conversation(db, thread_id, current_user.id)

    checkpointer = getattr(request.app.state, "checkpointer", None)
    if checkpointer is None:
        return []

    try:
        graph = create_agent_graph(checkpointer=checkpointer)
        snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    except Exception:  # noqa: BLE001
        logger.exception("Could not load history for %s", thread_id)
        return []

    history: list[HistoryMessage] = []
    for message in (snapshot.values or {}).get("messages", []):
        if isinstance(message, HumanMessage):
            text = _extract_text(message.content)
            if text:
                history.append(HistoryMessage(role="user", content=text))
        elif isinstance(message, AIMessage):
            text = _extract_text(message.content)
            if text:  # skip pure tool-call turns
                history.append(HistoryMessage(role="assistant", content=text))
    return history


@router.post("/{thread_id}/messages", response_model=SendMessageResponse)
async def send_message(
    thread_id: str,
    payload: SendMessageRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SendMessageResponse:
    convo = await _get_owned_conversation(db, thread_id, current_user.id)

    # Use the checkpointer (agent_memory.db) opened in main.lifespan so earlier turns of
    # this thread are loaded back in. (None -> stateless, e.g. in SQLite tests.)
    app_graph = create_agent_graph(
        checkpointer=getattr(request.app.state, "checkpointer", None)
    )

    initial_state, config = _agent_inputs(
        thread_id, current_user.id, current_user.timezone, payload.message
    )

    try:
        # Hard ceiling for the whole turn (all model calls + tools), kept below the UI's
        # 180 s HTTP timeout so the user always gets an answer instead of a frozen page.
        final_state = await asyncio.wait_for(
            app_graph.ainvoke(initial_state, config=config),
            timeout=settings.AGENT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        logger.warning("Agent turn timed out after %ss (thread %s)", settings.AGENT_TIMEOUT_SECONDS, thread_id)
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=_TIMEOUT_DETAIL) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Agent run failed for thread %s", thread_id)
        code, detail = _map_agent_error(exc)
        raise HTTPException(status_code=code, detail=detail) from exc

    # Update conversation audit fields (title the thread after its first message)
    convo.updated_at = datetime.now(timezone.utc)
    if convo.title in _DEFAULT_TITLES:
        convo.title = payload.message.strip().replace("\n", " ")[:60] or convo.title
    await db.commit()

    agent_message = _extract_text(final_state["messages"][-1].content)
    return SendMessageResponse(
        thread_id=thread_id,
        response=agent_message or "I wasn't able to produce a reply. Please rephrase and try again.",
        tool_calls=final_state.get("tool_call_history", []),
    )


@router.post("/{thread_id}/messages/stream")
async def stream_message(
    thread_id: str,
    payload: SendMessageRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Same turn as POST /messages, but streamed as newline-delimited JSON events so the UI can
    show what the assistant is doing right now:

        {"type": "thinking"}                               model is reasoning
        {"type": "tool_start", "name": ..., "args": {}}    a tool is about to run
        {"type": "tool_done",  "name": ..., "outcome": "ok|conflict|error|needs_confirmation"}
        {"type": "final", "response": ..., "tool_calls": [...]}
        {"type": "error", "status": 429, "detail": ...}    terminal; nothing else follows
    """
    # Ownership is checked BEFORE streaming starts so a wrong thread is a clean 404.
    await _get_owned_conversation(db, thread_id, current_user.id)

    # Plain values only: the request-scoped session is not usable once streaming has begun.
    user_id, user_timezone, message = current_user.id, current_user.timezone, payload.message
    checkpointer = getattr(request.app.state, "checkpointer", None)

    async def event_stream():
        app_graph = create_agent_graph(checkpointer=checkpointer)
        initial_state, config = _agent_inputs(thread_id, user_id, user_timezone, message)

        yield _ndjson({"type": "thinking"})

        final_text = ""
        history: list[Any] = []
        reported = 0
        try:
            async with asyncio.timeout(settings.AGENT_TIMEOUT_SECONDS):
                async for update in app_graph.astream(initial_state, config=config, stream_mode="updates"):
                    for node, data in (update or {}).items():
                        if not isinstance(data, dict):
                            continue

                        if node == "agent":
                            reply = data["messages"][-1]
                            calls = getattr(reply, "tool_calls", None) or []
                            if calls:
                                for call in calls:
                                    yield _ndjson(
                                        {"type": "tool_start", "name": call["name"], "args": call.get("args", {})}
                                    )
                            else:
                                final_text = _extract_text(reply.content)

                        elif node == "tools":
                            history = data.get("tool_call_history") or history
                            for record in history[reported:]:
                                yield _ndjson(
                                    {
                                        "type": "tool_done",
                                        "name": record["tool_name"],
                                        "outcome": _tool_outcome(record.get("output")),
                                    }
                                )
                            reported = len(history)
                            yield _ndjson({"type": "thinking"})  # the model now reads the results
        except TimeoutError:
            logger.warning("Streamed agent turn timed out after %ss (thread %s)", settings.AGENT_TIMEOUT_SECONDS, thread_id)
            yield _ndjson({"type": "error", "status": status.HTTP_504_GATEWAY_TIMEOUT, "detail": _TIMEOUT_DETAIL})
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Streamed agent run failed for thread %s", thread_id)
            code, detail = _map_agent_error(exc)
            yield _ndjson({"type": "error", "status": code, "detail": detail})
            return

        await _touch_conversation(thread_id, user_id, message)
        yield _ndjson(
            {
                "type": "final",
                "thread_id": thread_id,
                "response": final_text or "I wasn't able to produce a reply. Please rephrase and try again.",
                "tool_calls": history,
            }
        )

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
