# MCP-Based Personal Productivity Agent  (local version)

Talk to it in plain English ("remind me to call mom tomorrow at 6pm"). A Gemini-powered agent
creates and edits your tasks, checks Indian holidays, city weather and (optionally) your Google
Calendar, while a background worker shows reminders in the app.

## Start here (Windows)

**Where your data lives (hybrid storage)**

| Data | Stored in | Why |
|---|---|---|
| User accounts / login | **PostgreSQL** (`USER_DB_URL`) | permanent |
| Tasks, reminders, chats, notifications, calendar link | **SQLite** `tasks.db` (`TASK_DB_URL`) | transient working data |
| Assistant conversation memory | **SQLite** `agent_memory.db` | transient |

Tasks are **retained by default**. Optional hard deletion can be enabled with `TASK_RETENTION_DAYS` (see "Auto-cleanup" below).

**Upgrading from the previous (all-SQLite) version**

1. Stop the app. Put the new files over your project folder.
2. Edit `.env`: remove the old `DATABASE_URL` line and add
   ```
   USER_DB_URL=postgresql+psycopg://postgres:YOUR_PASSWORD@localhost:5432/productivity_agent
   TASK_DB_URL=sqlite:///./tasks.db
   ```
   (`USER_DB_URL` is your original PostgreSQL URL. Your old accounts are still in that database. The
   other new settings are optional; see `.env.example`.)
3. Make sure the PostgreSQL service is running and the database exists.
4. Run `uv sync --all-extras` (re-installs the PostgreSQL driver next to the SQLite packages).
5. The previous version's `productivity.db` is no longer used and can be deleted.

**First-time setup:** install PostgreSQL, `createdb productivity_agent`, copy `.env.example` to `.env`,
fill it in, then double-click `setup.bat` to sync all dependencies with uv. Install uv first if it
isn't available (`winget install --id=astral-sh.uv --exact`).

**Check everything before starting** - double-click `check_setup.bat`.
It tests your `.env`, PostgreSQL, SQLite, Gemini and the tools, and says exactly what to fix.

**Run the app** - double-click `run_all.bat` to start the backend and frontend in separate windows,
or start them individually in this order:

1. `start_backend.bat`   (leave the window open; wait for "Application startup complete")
2. `start_frontend.bat`  (opens http://localhost:8501)

**Verify it really works end to end** - with the backend running, double-click `smoke_test.bat`.
It checks that accounts and tasks land in the right databases, then login, task storage, data isolation,
"tomorrow at 6pm", duplicate prevention, editing, conversation memory, holidays and reminders.

## Using it

* **Sign in**, then check the **🌍 Timezone** in the sidebar. Accounts made with the old sign-up
  form are set to *UTC*; switch to *Asia/Kolkata* so "6pm" means 6pm for you and times display correctly.
* Try: *"Add a task to submit the report tomorrow at 6pm"*, *"What's on my list?"*,
  *"Move it to 7pm"* (edits the task and its reminder), *"Is 2 October a holiday?"*, *"Delete the report task"* (it asks to confirm).
* The main panel is just the chat. **📋 Tasks** (top right) opens your task list; **🔔** shows reminders
  (15 minutes before a deadline, or at the deadline if it is sooner) and a pop-up appears when one arrives.
  The **⚙️** next to your profile holds timezone, Google Calendar and sign-out.
* Conversations are remembered, even after you refresh the page. **➕ New Chat** starts a separate
  conversation; **Previous Conversations** reloads a saved one. Chats never share messages or memory.
* **Auto-cleanup:** tasks are retained by default (`TASK_RETENTION_DAYS=0`). To enable permanent deletion, set a positive number of days; upcoming tasks are protected when `TASK_RETENTION_KEEP_FUTURE_DUE=true`. In-app notifications expire after 30 days by default (`NOTIFICATION_RETENTION_DAYS`). The sweep runs daily at 03:30 and once whenever the backend starts.
* **No duplicates:** the assistant will not create a task at the same exact time as one of your
  open tasks, or with a very similar title. if you ask for a task at a time that already has one, the assistant says
  so and asks whether to overwrite it, edit it, or cancel.

## Google Calendar (optional)

Skip this unless you want calendar lookups. Everything else works without it.

1. Google Cloud Console > create an OAuth client of type *Web application*; enable *Google Calendar API*.
2. Authorised redirect URI: `http://localhost:8000/integrations/google/callback`
3. Put `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`, restart the backend.
4. In the sidebar click **Connect Google Calendar**, approve in the new tab, come back and press
   **I've connected - check status**.


## Additional MCP tools (demo integrations)

The agent discovers tools from multiple FastMCP servers at runtime. In addition to tasks and Google Calendar, it now exposes:

- **Indian holidays:** `check_holidays` for a date and `list_holidays` for a date range. The bundled dataset is a demonstration dataset for 2026 only; an empty result outside that year is not proof that a date is a working day.
- **Weather:** `get_weather` for current conditions and a 1-7 day forecast for a named city. It uses the Open-Meteo geocoding and forecast APIs and does not require a Google API key. Example: *"What's the weather in Hyderabad for the next 3 days?"*

These integrations demonstrate how a new MCP server can be registered in `backend/agent/tools.py` without changing the agent's core graph.

## If something goes wrong

| Symptom | Fix |
|---|---|
| `check_setup` says PostgreSQL not reachable | Start the PostgreSQL service (Windows: Services > postgresql-x64-NN). Check the password in `USER_DB_URL`. Sign-in and sign-up need it; the backend will not start without it. |
| `check_setup` says `TASK_DB_URL is ...` | Set `TASK_DB_URL=sqlite:///./tasks.db`. |
| `No module named 'langgraph.checkpoint.sqlite'` | Run `uv sync --all-extras`. |
| Reply says Google is overloaded / quota used up | Google returned 503 / 429. The app retries only twice and answers within ~2.5 minutes. Wait a minute, or lower traffic / use another key. |
| `database is locked` | Only one backend should run at a time. Close any second `start_backend` window. |
| `check_setup` says Gemini failed | Read the hint under it: wrong model name, rejected key, or quota. |
| Assistant forgets earlier messages | `http://127.0.0.1:8000/health` must show `"conversation_memory": true`. If not, the backend window shows why. |
| Task time off by 5 h 30 m | Set your timezone in the sidebar (see above). |
| "Unable to connect to the backend" | `start_backend.bat` isn't running (or crashed - read its window). |
| Port already in use | Close the old backend/Streamlit window and start again. |
| "Google Calendar is not linked" | Optional feature; see the Google section, or ignore it. |

Run the automated tests with `uv run pytest -v` (they use in-memory SQLite for both databases, so no PostgreSQL is needed, and a fake Gemini).

## Project layout

```
backend/        FastAPI app: auth, tasks, conversations (LangGraph agent), notifications, Google OAuth
mcp_servers/    FastMCP tool servers: task_server, calendar_server, holiday_server, weather_server
frontend/       Streamlit UI
scripts/        check_setup.py, smoke_test.py, generate_keys.py
tests/          pytest suite
```

Design rules: the AI never sees or sets `user_id` (injected from your login); every query is filtered
by user; deleting needs explicit confirmation; times are stored in UTC and shown in your timezone;
task data lives in normal tables, chat memory in LangGraph's own tables.

## Limits

Tables are created automatically at startup (no migrations tool). Holiday data covers 2026 only. Weather uses Open-Meteo (no API key required for demo/non-commercial use); forecasts require a named city.
Notifications are in-app only. Run a single backend process (the reminder worker lives inside it).
Accounts and tasks live in different databases, so a task can't be linked to its owner by a database
constraint; ownership is enforced in every query instead. Deleting a user does not delete their tasks
(the 7-day cleanup removes them). Statements cannot join across the two databases.
