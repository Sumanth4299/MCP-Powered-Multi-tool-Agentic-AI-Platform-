from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Literal
import uuid
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage, trim_messages
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, StateGraph

from backend.agent.prompts import AGENT_SYSTEM_PROMPT
from backend.agent.state import AgentState, ToolExecutionRecord
from backend.agent.tools import get_federated_tools
from backend.config import get_settings


settings = get_settings()
logger = logging.getLogger("agent")


# Conversations are persisted, so cap what is replayed to the model each turn.
MAX_HISTORY_MESSAGES = 40


def _drop_unanswered_tool_calls(messages: list[Any]) -> list[Any]:
    """Remove tool calls that never received a result.

    If a turn is cut short (timeout, Gemini 503, server restart) the saved thread can end with
    an AI message that asked for a tool but has no tool result. Gemini rejects such histories
    ("function call must be followed by a function response"), which would break every later
    message in that chat.
    """
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    kept = [
        m
        for m in messages
        if not (
            isinstance(m, AIMessage)
            and m.tool_calls
            and any(tc.get("id") not in answered for tc in m.tool_calls)
        )
    ]
    valid_ids = {
        tc.get("id") for m in kept if isinstance(m, AIMessage) for tc in (m.tool_calls or [])
    }
    return [m for m in kept if not (isinstance(m, ToolMessage) and m.tool_call_id not in valid_ids)]


def _resolve_timezone(config: RunnableConfig | None) -> str:
    """Per-user timezone from the request config, else the server default."""
    configurable = (config or {}).get("configurable") or {}
    name = configurable.get("user_timezone") or settings.DEFAULT_TIMEZONE
    try:
        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - invalid/unknown zone name
        name = settings.DEFAULT_TIMEZONE
    return name


def _current_datetime_instruction(now: datetime, tz_name: str | None = None) -> str:
    """Current time plus a pre-computed date table.

    LLMs are unreliable at calendar arithmetic ("next Friday", "day after
    tomorrow"), so relative dates are resolved here, in code.
    """
    tz_name = tz_name or settings.DEFAULT_TIMEZONE
    local_now = now.astimezone(ZoneInfo(tz_name))
    today = local_now.date()
    current_time = local_now.strftime("%A, %Y-%m-%d %H:%M:%S")
    place = ", Hyderabad, Telangana" if tz_name == "Asia/Kolkata" else ""

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).strftime("%A, %Y-%m-%d")

    example = local_now.replace(hour=10, minute=0, second=0, microsecond=0).isoformat()
    offset_str = local_now.strftime("%z")
    offset_str = f"{offset_str[:3]}:{offset_str[3:]}"

    return (
        f"Current date and time: {current_time} ({tz_name}{place}).\n"
        f"UTC offset: {offset_str}. Example due_at for 10:00 today: {example}\n"
        f"Yesterday: {day(-1)}\n"
        f"Today: {day(0)}\n"
        f"Tomorrow: {day(1)}\n"
        f"Day after tomorrow: {day(2)}\n"
        "Coming days: " + ", ".join(day(i) for i in range(3, 9)) + "."
    )


def _build_system_prompt(now: datetime, tz_name: str | None = None) -> str:
    return (
        f"{AGENT_SYSTEM_PROMPT}\n\n"
        f"{_current_datetime_instruction(now, tz_name)}"
    )


async def agent_node(
    state: AgentState,
    config: RunnableConfig | None = None,
) -> dict[str, Any]:
    """LLM decision node using Gemini with federated MCP tools."""
    user_id = state["user_id"]

    tools = await get_federated_tools(user_id=user_id)
    
    # 1. Initialize models manually to handle all errors (including 504 timeouts)
    primary_llm = ChatGoogleGenerativeAI(
        model=settings.GEMINI_MODEL,
        google_api_key=settings.GEMINI_API_KEY,
        temperature=0.0,
        max_retries=1,
        timeout=settings.GEMINI_TIMEOUT_SECONDS,
    ).bind_tools(tools)
    
    backup_llm = ChatGoogleGenerativeAI(
        model="gemini-3.5-flash",
        google_api_key=settings.GEMINI_API_KEY,
        temperature=0.0,
        max_retries=settings.GEMINI_MAX_RETRIES,
        timeout=settings.GEMINI_TIMEOUT_SECONDS,
    ).bind_tools(tools)

    tz_name = _resolve_timezone(config)
    now = datetime.now(ZoneInfo(tz_name))

    # Replay only the recent window; start on a human turn so tool-call/tool-result
    # pairs are never split (Gemini rejects orphaned function responses).
    messages = _drop_unanswered_tool_calls(list(state["messages"]))
    if len(messages) > MAX_HISTORY_MESSAGES:
        messages = trim_messages(
            messages,
            max_tokens=MAX_HISTORY_MESSAGES,
            token_counter=len,
            strategy="last",
            start_on="human",
            include_system=True,
        )

    if not messages or not isinstance(messages[0], SystemMessage):
        messages.insert(
            0,
            SystemMessage(content=_build_system_prompt(now, tz_name)),
        )
    elif isinstance(messages[0].content, str):
        system_content = messages[0].content.split(
            "\n\nCurrent date and time:", maxsplit=1
        )[0]
        messages[0] = SystemMessage(
            content=(
                f"{system_content}\n\n"
                f"{_current_datetime_instruction(now, tz_name)}"
            )
        )
    else:
        messages.insert(
            1,
            SystemMessage(content=_current_datetime_instruction(now, tz_name)),
        )

    # 2. Try primary model, fallback manually to catch 503, 504, and 429 errors
    try:
        response = await primary_llm.ainvoke(messages)
    except Exception as e:
        logger.warning(f"Primary model failed ({e}). Falling back to backup model.")
        response = await backup_llm.ainvoke(messages)

    return {"messages": [response]}


async def guardrails_and_tools_node(
    state: AgentState,
) -> dict[str, Any]:
    """
    Execute Gemini tool calls with safety interception.
    Record tool execution telemetry in tool_call_history.
    """
    user_id = state["user_id"]
    last_message = state["messages"][-1]

    tool_messages: list[ToolMessage] = []
    execution_records: list[ToolExecutionRecord] = []

    tools_by_name = {
        tool.name: tool
        for tool in await get_federated_tools(
            user_id=user_id, user_timezone=state.get("user_timezone")
        )
    }

    # Safely extract tool calls from the last message.
    tool_calls = getattr(last_message, "tool_calls", None) or []

    if not isinstance(tool_calls, list):
        tool_calls = []

    for call in tool_calls:
        tool_name = call["name"]
        tool_args = call["args"]
        call_id = call["id"]

        # Require explicit confirmation before deleting a task.
        if (
            tool_name == "delete_task"
            and not tool_args.get("confirm", False)
        ):
            output_str = (
                "Action Blocked: Deleting a task requires explicit user "
                "confirmation. Ask the user for confirmation before "
                "calling delete_task with confirm=True."
            )

            tool_messages.append(
                ToolMessage(
                    content=output_str,
                    tool_call_id=call_id,
                )
            )

            execution_records.append(
                {
                    "tool_name": tool_name,
                    "tool_args": tool_args,
                    "output": output_str,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            continue

        tool_instance = tools_by_name.get(tool_name)

        if tool_instance is None:
            output_str = f"Tool '{tool_name}' is not registered."

            tool_messages.append(
                ToolMessage(
                    content=output_str,
                    tool_call_id=call_id,
                )
            )
            continue

        try:
            result = await tool_instance.ainvoke(tool_args)

            output_str = (
                result
                if isinstance(result, str)
                else json.dumps(result, default=str)
            )

        except Exception as exc:
            output_str = f"Tool execution failed: {str(exc)}"

        tool_messages.append(
            ToolMessage(
                content=output_str,
                tool_call_id=call_id,
            )
        )

        execution_records.append(
            {
                "tool_name": tool_name,
                "tool_args": tool_args,
                "output": output_str,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    return {
        "messages": tool_messages,
        "tool_call_history": (
            state.get("tool_call_history", []) + execution_records
        ),
    }


def should_continue(
    state: AgentState,
) -> Literal["tools", "__end__"]:
    """Route to tools only when a valid list of tool calls exists."""
    last_message = state["messages"][-1]

    tool_calls = getattr(last_message, "tool_calls", None)

    if isinstance(tool_calls, list) and len(tool_calls) > 0:
        return "tools"

    return "__end__"


def create_agent_graph(
    checkpointer: BaseCheckpointSaver | None = None,
) -> Any:
    """Build and compile the LangGraph workflow."""
    workflow = StateGraph(AgentState)

    workflow.add_node("agent", agent_node)
    workflow.add_node("tools", guardrails_and_tools_node)

    workflow.set_entry_point("agent")

    workflow.add_conditional_edges(
        "agent",
        should_continue,
        {
            "tools": "tools",
            "__end__": END,
        },
    )

    workflow.add_edge("tools", "agent")

    return workflow.compile(checkpointer=checkpointer)