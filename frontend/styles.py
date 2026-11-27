"""Global CSS for the app: a clean SaaS-style look layered on the theme in .streamlit/config.toml.

Selectors use Streamlit's stable `data-testid` hooks plus the `st-key-<widget key>` classes
(Streamlit >= 1.39). If a future version renames something, the app still works; it just falls
back to Streamlit's default look for that element.
"""

ACCENT = "#4f46e5"

APP_CSS = f"""
<style>
/* ---------- Base typography ---------- */
html, body, [data-testid="stAppViewContainer"], [data-testid="stSidebar"] {{
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, -apple-system, "Helvetica Neue", Roboto, Arial, sans-serif;
    -webkit-font-smoothing: antialiased;
}}
h1, h2, h3 {{ letter-spacing: -0.015em; font-weight: 650; }}

/* ---------- Layout: tighter than Streamlit's defaults, chat-width column ---------- */
[data-testid="stMainBlockContainer"], .block-container {{
    padding-top: 1.1rem;
    padding-bottom: 6.5rem;
    max-width: 860px;
}}
footer, #MainMenu, [data-testid="stDecoration"] {{ display: none !important; }}
header[data-testid="stHeader"] {{ background: transparent; }}

/* ---------- Sidebar ---------- */
[data-testid="stSidebar"] {{
    background: #ffffff;
    border-right: 1px solid #e2e8f0;
}}
[data-testid="stSidebarUserContent"] {{ padding-top: 0.9rem; }}

.profile-card {{
    display: flex; align-items: center; gap: .7rem;
    padding: .65rem .75rem;
    background: linear-gradient(135deg, #eef2ff 0%, #f8fafc 100%);
    border: 1px solid #e0e7ff; border-radius: 14px;
}}
.profile-card .avatar {{
    flex: 0 0 auto; width: 38px; height: 38px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    background: {ACCENT}; color: #fff; font-weight: 700; font-size: 1.05rem;
}}
.profile-card .meta {{ min-width: 0; line-height: 1.25; }}
.profile-card .name {{ font-weight: 650; color: #0f172a; font-size: .95rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.profile-card .sub  {{ color: #64748b; font-size: .74rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}

.sidebar-label {{
    margin: 1rem 0 .35rem .15rem;
    font-size: .70rem; font-weight: 700; letter-spacing: .09em; text-transform: uppercase; color: #94a3b8;
}}

/* New Chat: the one prominent action */
.st-key-new_chat_btn button {{
    background: {ACCENT}; color: #fff; border: 0; border-radius: 12px;
    padding: .62rem 1rem; font-weight: 650; font-size: .95rem;
    box-shadow: 0 6px 16px rgba(79, 70, 229, .28);
    transition: transform .08s ease, box-shadow .15s ease, filter .15s ease;
}}
.st-key-new_chat_btn button:hover {{ filter: brightness(1.08); box-shadow: 0 8px 20px rgba(79, 70, 229, .36); color: #fff; border: 0; }}
.st-key-new_chat_btn button:active {{ transform: translateY(1px); }}
.st-key-new_chat_btn button p {{ color: #fff; }}

/* Conversation list */
[class*="st-key-thread_"] button {{
    background: transparent; border: 0; border-radius: 10px;
    justify-content: flex-start; text-align: left;
    padding: .46rem .7rem; color: #334155; font-weight: 500; font-size: .88rem; box-shadow: none;
}}
[class*="st-key-thread_"] button:hover {{ background: #f1f5f9; color: #0f172a; border: 0; }}
[class*="st-key-thread_"] button p {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; text-align: left; width: 100%; }}
.st-key-thread_active button, .st-key-thread_active button:disabled {{
    background: #eef2ff; color: {ACCENT}; font-weight: 650; opacity: 1;
    box-shadow: inset 3px 0 0 {ACCENT};
}}
.st-key-thread_active button p {{ color: {ACCENT}; }}

/* ---------- Main header ---------- */
.chat-header .chat-title {{ font-size: 1.22rem; font-weight: 650; color: #0f172a; line-height: 1.2;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.chat-header .chat-sub {{ color: #64748b; font-size: .8rem; margin-top: .1rem; }}
.header-rule {{ height: 1px; background: #e2e8f0; margin: .55rem 0 1rem 0; }}

/* ---------- Chat bubbles ---------- */
[data-testid="stChatMessage"] {{ background: transparent; padding: .3rem 0; gap: .7rem; align-items: flex-start; }}
[data-testid="stChatMessage"] [data-testid="stChatMessageContent"] {{
    background: #ffffff; border: 1px solid #e2e8f0;
    border-radius: 16px 16px 16px 5px; padding: .72rem 1rem;
    box-shadow: 0 1px 2px rgba(15, 23, 42, .05);
    max-width: 90%; line-height: 1.58; font-size: .96rem;
}}
[data-testid="stChatMessage"] [data-testid="stChatMessageContent"] p {{ margin-bottom: .45rem; }}
[data-testid="stChatMessage"] [data-testid="stChatMessageContent"] p:last-child {{ margin-bottom: 0; }}

/* user messages: right-aligned accent bubble */
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {{ flex-direction: row-reverse; }}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] {{
    background: {ACCENT}; border-color: {ACCENT}; color: #ffffff;
    border-radius: 16px 16px 5px 16px; box-shadow: 0 4px 12px rgba(79, 70, 229, .22);
}}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] * {{ color: #ffffff; }}

/* input */
[data-testid="stChatInput"] {{
    border: 1px solid #cbd5e1; border-radius: 16px; background: #ffffff;
    box-shadow: 0 6px 22px rgba(15, 23, 42, .08);
}}
[data-testid="stChatInput"]:focus-within {{ border-color: {ACCENT}; box-shadow: 0 6px 22px rgba(79, 70, 229, .18); }}

/* ---------- Status widget ("Thinking..." / "Running create_task...") ---------- */
[data-testid="stStatus"] {{
    border: 1px solid #e2e8f0; border-radius: 14px; background: #f8fafc; box-shadow: none; margin-bottom: .45rem;
}}
[data-testid="stStatus"] summary {{ font-size: .88rem; font-weight: 600; color: #475569; }}

/* ---------- Empty state ---------- */
.hero {{ text-align: center; padding: 2.6rem 1rem 1.2rem 1rem; }}
.hero .emoji {{ font-size: 2.4rem; }}
.hero h2 {{ margin: .35rem 0 .25rem 0; font-size: 1.55rem; color: #0f172a; }}
.hero p {{ color: #64748b; margin: 0 auto; max-width: 30rem; }}
[class*="st-key-chip_"] button {{
    border: 1px solid #e2e8f0; border-radius: 12px; background: #ffffff; color: #334155;
    font-weight: 500; font-size: .86rem; padding: .7rem .8rem; height: 100%; min-height: 3.2rem;
    box-shadow: 0 1px 2px rgba(15, 23, 42, .04);
}}
[class*="st-key-chip_"] button:hover {{ border-color: {ACCENT}; color: {ACCENT}; background: #f5f3ff; }}

/* ---------- Header action buttons, cards, dialog ---------- */
.st-key-open_tasks button, [data-testid="stPopover"] button {{
    border-radius: 12px; border: 1px solid #e2e8f0; background: #ffffff; font-weight: 600; font-size: .86rem;
}}
.st-key-open_tasks button:hover, [data-testid="stPopover"] button:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
[data-testid="stVerticalBlockBorderWrapper"] {{ border-radius: 12px; }}
[data-testid="stDialog"] div[role="dialog"] {{ border-radius: 18px; }}

/* ---------- Sign-in screen ---------- */
.auth-hero {{ text-align: center; margin: 2.2rem 0 1.4rem 0; }}
.auth-hero .logo {{
    display: inline-flex; width: 56px; height: 56px; border-radius: 16px; align-items: center; justify-content: center;
    background: linear-gradient(135deg, {ACCENT}, #7c3aed); color: #fff; font-size: 1.7rem;
    box-shadow: 0 10px 24px rgba(79, 70, 229, .32);
}}
.auth-hero h1 {{ margin: .8rem 0 .2rem 0; font-size: 1.85rem; color: #0f172a; }}
.auth-hero p {{ color: #64748b; margin: 0; }}
[data-testid="stForm"] {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 1.2rem; box-shadow: 0 6px 22px rgba(15, 23, 42, .06); }}
</style>
"""
