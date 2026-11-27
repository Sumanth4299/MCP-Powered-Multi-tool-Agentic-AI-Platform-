"""
Chat panel: renders ONLY the active conversation thread.

Each thread's messages live under st.session_state["messages_by_thread"][thread_id], so chats can
never bleed into each other; on first open a thread is loaded from the server (saved history).
While the assistant works, an st.status box shows what it is doing right now, "Thinking" while the
model reasons and "Running <tool>" while a tool executes, driven by the backend's streamed events.
"""
import json
from typing import Any

import streamlit as st

from frontend.utils.api_client import APIClient, APIError

TOOL_LABELS = {
    "create_task": "Creating task",
    "list_tasks": "Reading your tasks",
    "get_task": "Opening task",
    "search_tasks": "Searching tasks",
    "update_task": "Updating task",
    "complete_task": "Completing task",
    "delete_task": "Deleting task",
    "check_holidays": "Checking holidays",
    "get_calendar_events": "Reading your calendar",
    "check_calendar_availability": "Checking your availability",
}
OUTCOME_ICONS = {"ok": "✅", "conflict": "⚠️", "error": "❌", "needs_confirmation": "❓"}
OUTCOME_NOTES = {
    "conflict": "found a conflict (nothing was created)",
    "error": "hit a problem",
    "needs_confirmation": "is waiting for your confirmation",
}

SUGGESTIONS = [
    ("📝", "Add a task to call mom tomorrow at 6pm"),
    ("📋", "What tasks do I have coming up?"),
    ("🗓️", "Is next Monday a public holiday in India?"),
]


def _friendly(tool_name: str) -> str:
    return TOOL_LABELS.get(tool_name, tool_name.replace("_", " ").capitalize())


def _thread_messages(thread_id: str) -> list[dict[str, Any]]:
    """This thread's messages; loads the saved history from the server the first time."""
    store = st.session_state.setdefault("messages_by_thread", {})
    if thread_id not in store:
        try:
            store[thread_id] = [
                {"role": m["role"], "content": m["content"], "tools": []}
                for m in APIClient.get_history(thread_id)
            ]
        except APIError:
            store[thread_id] = []
    return store[thread_id]


def _render_empty_state() -> None:
    st.markdown(
        """
        <div class="hero">
            <div class="emoji">⚡</div>
            <h2>What can I help you plan?</h2>
            <p>Describe a task in plain English. I'll schedule it, set a reminder, and check
               holidays and your calendar for you.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    cols = st.columns(len(SUGGESTIONS))
    for i, (col, (icon, text)) in enumerate(zip(cols, SUGGESTIONS)):
        if col.button(f"{icon}  {text}", key=f"chip_{i}", use_container_width=True):
            st.session_state["pending_prompt"] = text
            st.rerun()


def _render_message(message: dict[str, Any]) -> None:
    with st.chat_message(message["role"]):
        if message.get("error"):
            st.error(message["content"])
            return
        st.markdown(message["content"])

        tools = message.get("tools") or []
        if tools:
            with st.expander(f"🛠️ {len(tools)} action{'s' if len(tools) != 1 else ''} taken", expanded=False):
                for call in tools:
                    st.caption(f"**{_friendly(call.get('tool_name', ''))}**")
                    st.code(json.dumps(call.get("tool_args", {}), indent=2, default=str), language="json")


def _run_turn(thread_id: str, messages: list[dict[str, Any]], prompt: str) -> None:
    """Send `prompt`, show live progress, then store the reply."""
    messages.append({"role": "user", "content": prompt, "tools": []})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        status = st.status("🧠 Thinking…", expanded=False)
        answer_slot = st.empty()
        final: dict[str, Any] | None = None
        tools_run = 0

        try:
            for event in APIClient.stream_message(thread_id, prompt):
                kind = event.get("type")

                if kind == "thinking":
                    status.update(label="🧠 Thinking…", state="running")

                elif kind == "tool_start":
                    label = _friendly(event.get("name", ""))
                    status.update(label=f"🔧 {label}…", state="running")

                elif kind == "tool_done":
                    tools_run += 1
                    outcome = event.get("outcome", "ok")
                    note = OUTCOME_NOTES.get(outcome, "done")
                    status.write(f"{OUTCOME_ICONS.get(outcome, '✅')} {_friendly(event.get('name', ''))}: {note}")

                elif kind == "final":
                    final = event

                elif kind == "error":
                    raise APIError(event.get("detail", "The assistant ran into a problem."), int(event.get("status", 502)))

            if final is None:
                raise APIError("The connection closed before the assistant finished. Please try again.", 502)

        except APIError as exc:
            status.update(label="Something went wrong", state="error", expanded=False)
            answer_slot.error(exc.message)
            messages.append({"role": "assistant", "content": exc.message, "tools": [], "error": True})
            return

        done_label = f"Done · {tools_run} action{'s' if tools_run != 1 else ''}" if tools_run else "Done"
        status.update(label=done_label, state="complete", expanded=False)
        answer_slot.markdown(final["response"])

    messages.append({"role": "assistant", "content": final["response"], "tools": final.get("tool_calls", [])})
    st.session_state["refresh_tasks"] = True   # the task list may have changed
    st.session_state["refresh_convos"] = True  # the chat gets auto-titled / moves to the top
    st.rerun()


def render_chat() -> None:
    thread_id = st.session_state.get("active_thread_id")
    if not thread_id:
        st.info("Start a new chat from the sidebar.")
        return

    messages = _thread_messages(thread_id)
    queued = st.session_state.pop("pending_prompt", None)  # set by the suggestion chips

    if not messages and not queued:
        _render_empty_state()
    for message in messages:
        _render_message(message)

    typed = st.chat_input("Ask me to add, change or find a task…")
    prompt = queued or typed
    if prompt:
        _run_turn(thread_id, messages, prompt)
