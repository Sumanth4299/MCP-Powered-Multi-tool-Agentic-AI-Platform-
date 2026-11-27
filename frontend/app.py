"""
Productivity Agent - Streamlit front end.

Layout
  Sidebar (top -> bottom):  profile card + settings  ·  "New Chat"  ·  scrollable chat history
  Main panel:               the active chat thread only (tasks and reminders open from the header)

The app talks to the FastAPI backend over HTTP only; it never touches a database.
"""
import html

import streamlit as st

from frontend.components.auth_view import render_auth_view
from frontend.components.chat import render_chat
from frontend.components.task_panel import render_task_panel
from frontend.styles import APP_CSS
from frontend.utils.api_client import APIClient, APIError
from frontend.utils.timezones import TIMEZONES

st.set_page_config(
    page_title="Productivity Agent",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)
st.markdown(APP_CSS, unsafe_allow_html=True)


# --------------------------------------------------------------------------- session state

def _init_session() -> None:
    defaults = {
        "auth_token": None,
        "user": None,
        "active_thread_id": None,
        "conversations": [],
        "messages_by_thread": {},
        "refresh_convos": True,
        "refresh_tasks": True,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _bootstrap_conversations() -> None:
    """Load the chat list, make sure one chat is active, and create a first chat if none exist."""
    if st.session_state.get("refresh_convos", True):
        try:
            st.session_state["conversations"] = APIClient.get_conversations()
            st.session_state["refresh_convos"] = False
        except APIError as exc:
            st.error(f"Could not load your chats: {exc.message}")
            st.session_state["conversations"] = []

    convos = st.session_state["conversations"]
    if not convos and not st.session_state.get("refresh_convos", True):
        try:
            created = APIClient.create_conversation("New Session")
            st.session_state["conversations"] = [created]
            convos = st.session_state["conversations"]
        except APIError as exc:
            st.error(f"Could not start a chat: {exc.message}")
            st.stop()

    known = {c["thread_id"] for c in convos}
    if convos and st.session_state.get("active_thread_id") not in known:
        st.session_state["active_thread_id"] = convos[0]["thread_id"]  # most recent first


def _switch_thread(thread_id: str) -> None:
    """Open `thread_id`, always showing what the SERVER has stored for it."""
    st.session_state.setdefault("messages_by_thread", {}).pop(thread_id, None)  # force a fresh load
    st.session_state["active_thread_id"] = thread_id
    st.rerun()


def _start_new_chat() -> None:
    """New Chat: ask the backend for a brand-new conversation thread, then open it empty."""
    active = st.session_state.get("active_thread_id")
    current = st.session_state.get("messages_by_thread", {}).get(active)
    if current is not None and not any(m.get("role") == "user" for m in current):
        st.toast("You're already in a new chat.", icon="✨")  # don't pile up empty chats
        return
    try:
        convo = APIClient.create_conversation("New Session")
    except APIError as exc:
        st.error(exc.message)
        return
    st.session_state["refresh_convos"] = True
    _switch_thread(convo["thread_id"])


def _logout() -> None:
    for key in (
        "auth_token", "user", "active_thread_id", "gcal_info", "cached_tasks",
        "messages_by_thread", "seen_notification_ids", "pending_prompt",
    ):
        st.session_state.pop(key, None)
    st.session_state["conversations"] = []
    st.session_state["refresh_convos"] = True
    st.rerun()


# --------------------------------------------------------------------------- sidebar

def _render_settings() -> None:
    """Timezone, Google Calendar and sign-out (opens from the gear next to the profile card)."""
    user = st.session_state.get("user") or {}
    current = user.get("timezone") or "UTC"
    options = list(TIMEZONES)
    if current not in options:
        options.insert(0, current)

    st.markdown("**🌍 Timezone**")
    st.caption("Decides how “6pm” is read and how times are shown.")
    choice = st.selectbox("Timezone", options, index=options.index(current), key="tz_picker", label_visibility="collapsed")
    if choice != current:
        try:
            st.session_state["user"] = APIClient.update_timezone(choice)
            st.session_state["refresh_tasks"] = True
            st.rerun()
        except APIError as exc:
            st.error(exc.message)

    st.divider()
    st.markdown("**📅 Google Calendar**")
    if "gcal_info" not in st.session_state:
        try:
            st.session_state["gcal_info"] = APIClient.google_status()
        except APIError as exc:
            st.caption(f"Status unavailable: {exc.message}")
            st.session_state["gcal_info"] = {}
    info = st.session_state["gcal_info"]

    if info.get("connected"):
        st.success("Connected", icon="✅")
        if st.button("Disconnect", key="gcal_disconnect", use_container_width=True):
            try:
                APIClient.google_disconnect()
                st.session_state.pop("gcal_info", None)
                st.rerun()
            except APIError as exc:
                st.error(exc.message)
    elif not info.get("configured"):
        st.caption("Not configured on this server (set GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).")
    else:
        try:
            url = APIClient.google_connect()["authorization_url"]
            st.link_button("🔗 Connect Google Calendar", url, use_container_width=True)
        except APIError as exc:
            st.error(exc.message)
        if st.button("↻ I've connected - check status", key="gcal_refresh", use_container_width=True):
            st.session_state.pop("gcal_info", None)
            st.rerun()

    st.divider()
    if st.button("🚪 Sign out", key="logout_btn", use_container_width=True):
        _logout()


def render_sidebar() -> None:
    user = st.session_state.get("user") or {}
    name = (user.get("name") or "You").strip()
    email = user.get("email") or ""
    zone = user.get("timezone") or "UTC"

    with st.sidebar:
        # ---- TOP: profile ----------------------------------------------------------------
        card, gear = st.columns([5, 1.2], vertical_alignment="center")
        card.markdown(
            f"""
            <div class="profile-card">
                <div class="avatar">{html.escape(name[:1].upper() or "?")}</div>
                <div class="meta">
                    <div class="name">{html.escape(name)}</div>
                    <div class="sub">{html.escape(email)}</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        with gear.popover("⚙️", help=f"Settings · {zone}"):
            _render_settings()

        # ---- MIDDLE: the one prominent action -------------------------------------------------
        st.write("")
        if st.button("➕  New Chat", key="new_chat_btn", use_container_width=True):
            _start_new_chat()

        # ---- BOTTOM: history -------------------------------------------------------------------
        st.markdown('<div class="sidebar-label">Recent chats</div>', unsafe_allow_html=True)
        convos = st.session_state.get("conversations", [])
        active = st.session_state.get("active_thread_id")

        with st.container(height=440, border=False):  # scrolls on its own when the list is long
            if not convos:
                st.caption("No chats yet.")
            for convo in convos:
                tid = convo["thread_id"]
                title = (convo.get("title") or "New chat").strip() or "New chat"
                label = title if len(title) <= 30 else title[:29] + "…"
                is_active = tid == active
                if st.button(
                    f"💬  {label}" if is_active else label,
                    key="thread_active" if is_active else f"thread_{tid}",
                    use_container_width=True,
                    disabled=is_active,
                    help=title,
                ):
                    _switch_thread(tid)


# --------------------------------------------------------------------------- main panel

@st.dialog("📋 My tasks", width="large")
def _show_tasks() -> None:
    st.session_state["refresh_tasks"] = True  # always show fresh data when opened
    render_task_panel()


@st.fragment(run_every="30s")
def _reminder_watcher() -> None:
    """Invisible: pops a toast when the scheduler delivers a new reminder."""
    try:
        unread = APIClient.list_notifications(unread_only=True)
    except APIError:
        return
    seen = st.session_state.setdefault("seen_notification_ids", set())
    for item in unread:
        if item["id"] not in seen:
            st.toast(item["title"], icon="🔔")
            seen.add(item["id"])


def _render_header() -> None:
    convos = st.session_state.get("conversations", [])
    active = st.session_state.get("active_thread_id")
    title = next((c.get("title") for c in convos if c["thread_id"] == active), None) or "New chat"

    try:
        unread = APIClient.list_notifications(unread_only=True)
    except APIError:
        unread = []

    left, bell, tasks = st.columns([6, 1.25, 1.5], vertical_alignment="center")
    left.markdown(
        f"""
        <div class="chat-header">
            <div class="chat-title">{html.escape(title)}</div>
            <div class="chat-sub">Your assistant can add, edit and look up tasks for you</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    with bell.popover(f"🔔 {len(unread)}" if unread else "🔔", use_container_width=True):
        st.markdown("**Reminders**")
        if not unread:
            st.caption("You're all caught up.")
        for item in unread[:6]:
            st.info(f"**{item['title']}**\n\n{item['message']}")
        if unread and st.button("Mark all as read", key="notif_read_all", use_container_width=True):
            try:
                APIClient.mark_all_notifications_read()
            except APIError as exc:
                st.error(exc.message)
            st.rerun()

    if tasks.button("📋 Tasks", key="open_tasks", use_container_width=True):
        _show_tasks()

    st.markdown('<div class="header-rule"></div>', unsafe_allow_html=True)


def render_main() -> None:
    _render_header()
    render_chat()       # the main panel is exclusively the active chat thread
    _reminder_watcher()


# --------------------------------------------------------------------------- entry point

def main() -> None:
    _init_session()

    if not st.session_state.get("auth_token"):
        render_auth_view()
        return

    _bootstrap_conversations()
    render_sidebar()
    render_main()


main()
