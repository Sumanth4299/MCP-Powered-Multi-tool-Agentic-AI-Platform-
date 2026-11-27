"""
End-to-end test against the RUNNING app (start_backend.bat first):
    uv run python scripts/smoke_test.py          (add --skip-reminder to skip the ~1 min reminder test)

It creates a throw-away user ("smoke-xxxx@example.com") and checks, in order: API + database,
login, manual task CRUD, data isolation between users, then Gemini-driven behaviour:
task creation with "tomorrow 6pm", editing it, conversation memory, the holiday tool and
finally reminder delivery by the background scheduler.
"""
import os
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

BASE = os.getenv("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
TZ = "Asia/Kolkata"
SKIP_REMINDER = "--skip-reminder" in sys.argv

passed = failed = 0


def check(ok: bool, label: str, detail: str = "") -> bool:
    global passed, failed
    if ok:
        passed += 1
        print(f"[ OK ] {label}")
    else:
        failed += 1
        print(f"[FAIL] {label}")
        for line in detail.strip().splitlines():
            print(f"       -> {line}")
    return ok


def parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main() -> int:
    http = httpx.Client(base_url=BASE, timeout=httpx.Timeout(150.0, connect=5.0))

    print("=" * 60)
    print(f" Smoke test against {BASE}")
    print("=" * 60)

    # --- 1. API + database ------------------------------------------------------------------
    try:
        r = http.get("/health")
    except httpx.HTTPError:
        check(False, "Backend reachable", "Start it first: double-click start_backend.bat")
        return 1
    check(r.status_code == 200, "Backend + database healthy", r.text)
    if r.status_code != 200:
        return 1
    health = r.json()
    check(health.get("users_db") == "postgresql", "Accounts are stored in PostgreSQL", r.text)
    check(health.get("tasks_db") == "sqlite", "Tasks are stored in SQLite", r.text)
    memory_on = r.json().get("conversation_memory") is True
    check(memory_on, "Conversation memory (checkpointer) is ON",
          "Look in the backend window for 'Conversation memory could NOT be started' and fix that error.")

    # --- 2. auth ----------------------------------------------------------------------------------
    email = f"smoke-{secrets.token_hex(4)}@example.com"
    pw = "SmokeTest-" + secrets.token_hex(6)
    r = http.post("/auth/register", json={"name": "Smoke Tester", "email": email, "password": pw, "timezone": TZ})
    check(r.status_code == 201, "Register new user", r.text)
    r = http.post("/auth/login", json={"email": email, "password": pw})
    if not check(r.status_code == 200, "Login returns a token", r.text):
        return 1
    auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = http.post("/auth/login", json={"email": email, "password": "wrong-password"})
    check(r.status_code == 401, "Wrong password is rejected (401)", r.text)
    r = http.get("/tasks")
    check(r.status_code in (401, 403), "Tasks need a login", f"got {r.status_code}")

    # --- 3. manual CRUD (proves the database stores tasks, no AI involved) -----------------
    r = http.post("/tasks", headers=auth, json={"title": "Manual DB test task", "priority": "high"})
    ok = check(r.status_code == 201, "Create task via REST (database write)", r.text)
    task_id = r.json().get("id") if ok else None
    r = http.get("/tasks", headers=auth)
    check(r.status_code == 200 and any(t["title"] == "Manual DB test task" for t in r.json()),
          "Task is stored and listed", r.text[:300])
    if task_id:
        r = http.post(f"/tasks/{task_id}/complete", headers=auth)
        check(r.status_code == 200 and r.json()["status"] == "completed", "Complete task", r.text)
        r = http.delete(f"/tasks/{task_id}", headers=auth)
        check(r.status_code == 204, "Soft-delete task", r.text)

    # --- 4. tenant isolation -------------------------------------------------------------------
    r = http.post("/tasks", headers=auth, json={"title": "Private task of user A"})
    a_task = r.json().get("id")
    email_b = f"smoke-{secrets.token_hex(4)}@example.com"
    http.post("/auth/register", json={"name": "Other User", "email": email_b, "password": pw, "timezone": TZ})
    tok_b = http.post("/auth/login", json={"email": email_b, "password": pw}).json().get("access_token", "")
    auth_b = {"Authorization": f"Bearer {tok_b}"}
    r = http.get(f"/tasks/{a_task}", headers=auth_b)
    check(r.status_code == 404, "Another user cannot read my task (404)", f"got {r.status_code}")
    r = http.get("/tasks", headers=auth_b)
    check(r.status_code == 200 and r.json() == [], "Another user's task list is empty", r.text[:200])

    # --- 5. AI behaviour -------------------------------------------------------------------------
    print("\n--- Gemini tests (each takes a few seconds) ---")
    r = http.post("/conversations", headers=auth, json={"title": "New Session"})
    thread = r.json()["thread_id"]

    def say(text: str) -> dict:
        resp = http.post(f"/conversations/{thread}/messages", headers=auth, json={"message": text})
        if resp.status_code != 200:
            return {"response": f"HTTP {resp.status_code}: {resp.text[:300]}", "tool_calls": []}
        return resp.json()

    tomorrow = (datetime.now(ZoneInfo(TZ)) + timedelta(days=1)).date()
    want_utc = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 18, 0, tzinfo=ZoneInfo(TZ)).astimezone(timezone.utc)

    out = say("Add a task to call mom tomorrow at 6pm")
    tools_used = [c.get("tool_name") for c in out["tool_calls"]]
    check("create_task" in tools_used, "Agent called create_task",
          f"tools used: {tools_used}\nreply: {out['response'][:300]}")
    tasks = http.get("/tasks", headers=auth).json()
    mom = next((t for t in tasks if "mom" in t["title"].lower()), None)
    if check(mom is not None, "Task created by the agent is in the database",
             f"tasks: {[t['title'] for t in tasks]}"):
        check(mom["source"] == "mcp_agent", "Task is marked as created by the agent", mom["source"])
        got = parse_dt(mom["due_at"]) if mom.get("due_at") else None
        check(got == want_utc, "'tomorrow at 6pm' = the right date and time (6:00 PM IST)",
              f"expected {want_utc.isoformat()} but stored {mom.get('due_at')}")

        out = say("Move the call mom task to 7pm tomorrow")
        mom2 = next((t for t in http.get("/tasks", headers=auth).json() if t["id"] == mom["id"]), None)
        want7 = want_utc + timedelta(hours=1)
        check(mom2 is not None and mom2.get("due_at") and parse_dt(mom2["due_at"]) == want7
              and "mom" in mom2["title"].lower(),
              "Agent edits the task (new time, title kept)",
              f"reply: {out['response'][:300]}\nstored due_at: {mom2 and mom2.get('due_at')}")

    # Duplicate prevention: a second task at exactly the same time must NOT be created.
    before = len(http.get("/tasks", headers=auth).json())
    out = say("Add a task to buy milk tomorrow at 7pm")
    after = http.get("/tasks", headers=auth).json()
    check(len(after) == before and not any("milk" in x["title"].lower() for x in after),
          "Same-time task is NOT created (duplicate prevention)",
          f"tasks before/after: {before}/{len(after)}\nreply: {out['response'][:300]}")
    check(any(w in out["response"].lower() for w in ("already", "conflict", "same time", "overwrite", "update", "existing")),
          "Agent warns about the conflict and offers overwrite / edit / cancel",
          f"reply: {out['response'][:300]}")

    # ...and the same for a near-identical title at a different time.
    out = say("Add a task to call Mom on Friday at 9am")
    after2 = http.get("/tasks", headers=auth).json()
    check(len([x for x in after2 if "mom" in x["title"].lower()]) == 1,
          "Similar-title task is NOT created (duplicate prevention)",
          f"tasks: {[x['title'] for x in after2]}\nreply: {out['response'][:300]}")

    say("Remember this: my favourite colour is teal. Just acknowledge.")
    out = say("What is my favourite colour? Answer in one word.")
    check("teal" in out["response"].lower(), "Agent remembers earlier messages", f"reply: {out['response'][:200]}")
    hist = http.get(f"/conversations/{thread}/messages", headers=auth)
    check(hist.status_code == 200 and len(hist.json()) >= 6, "Chat history can be reloaded",
          f"status {hist.status_code}, {len(hist.json()) if hist.status_code == 200 else 0} messages")

    out = say("Is 2026-10-02 a public holiday in India? Use your holiday tool.")
    check("check_holidays" in [c.get("tool_name") for c in out["tool_calls"]]
          and "gandhi" in out["response"].lower(),
          "Holiday tool works (Gandhi Jayanti)", f"reply: {out['response'][:300]}")

    # --- 6. reminders ---------------------------------------------------------------------------
    if SKIP_REMINDER:
        print("[SKIP] Reminder delivery (--skip-reminder)")
    else:
        print("\n--- Reminder test: waiting up to ~2 minutes for the scheduler ---")
        due = datetime.now(timezone.utc) + timedelta(seconds=20)
        r = http.post("/tasks", headers=auth, json={"title": "Reminder smoke test", "due_at": due.isoformat()})
        check(r.status_code == 201, "Create task due in 20 seconds", r.text)
        found = None
        deadline = time.time() + 120
        while time.time() < deadline and not found:
            time.sleep(5)
            items = http.get("/notifications", headers=auth, params={"unread_only": "true"}).json()
            found = next((n for n in items if "Reminder smoke test" in n["title"]), None)
        check(found is not None, "Scheduler delivered the reminder notification",
              "The background scheduler did not fire. Check the backend window for errors.")

    print("=" * 60)
    print(f" {passed} passed, {failed} failed")
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
