"""
API Client: Typed wrapper for FastAPI backend communication.
Handles Bearer token injection, error normalisation (everything surfaces as APIError),
and expired-session handling.
"""

import json
import os
from collections.abc import Iterator
from typing import Any

import httpx
import streamlit as st

# Override in containers/production: BACKEND_URL=http://backend:8000
BACKEND_BASE_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")


class APIError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _error_message(response: httpx.Response) -> str:
    """Turn FastAPI's {"detail": ...} bodies into a readable sentence."""
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 - not JSON
        detail = None

    if isinstance(detail, str) and detail:
        return detail
    if isinstance(detail, list):  # pydantic validation errors
        parts = []
        for item in detail:
            if isinstance(item, dict):
                loc = ".".join(str(p) for p in item.get("loc", []) if p != "body")
                parts.append(f"{loc}: {item.get('msg', 'invalid value')}" if loc else str(item.get("msg", "")))
        if parts:
            return "; ".join(parts)
    return f"Server error ({response.status_code}). Please try again."


class APIClient:
    @staticmethod
    def _get_headers() -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = st.session_state.get("auth_token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @classmethod
    def _request(
        cls,
        method: str,
        endpoint: str,
        json_data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> Any:
        url = f"{BACKEND_BASE_URL}{endpoint}"
        headers = cls._get_headers()
        had_token = "Authorization" in headers

        try:
            with httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0)) as client:
                response = client.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_data,
                    params=params,
                )
        except httpx.ConnectError:
            raise APIError("Unable to connect to the backend server. Is it running?", 503)
        except httpx.TimeoutException:
            raise APIError("The server request timed out. Please try again.", 504)
        except httpx.HTTPError as exc:
            raise APIError(f"Network error: {exc}", 503)

        if response.status_code == 401 and had_token:
            # Token expired/invalid: drop the session and return to the login screen.
            for key in ("auth_token", "user", "active_thread_id"):
                st.session_state[key] = None
            st.session_state["conversations"] = []
            st.rerun(scope="app")

        if response.status_code >= 400:
            raise APIError(_error_message(response), response.status_code)

        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise APIError("The server returned an unexpected response.", 502)

    # --- Authentication Endpoints ---

    @classmethod
    def register(cls, name: str, email: str, password: str, timezone: str = "UTC") -> dict[str, Any]:
        return cls._request(
            "POST",
            "/auth/register",
            json_data={"name": name, "email": email, "password": password, "timezone": timezone},
        )

    @classmethod
    def login(cls, email: str, password: str) -> dict[str, Any]:
        return cls._request(
            "POST",
            "/auth/login",
            json_data={"email": email, "password": password},
        )

    @classmethod
    def get_me(cls) -> dict[str, Any]:
        return cls._request("GET", "/auth/me")

    @classmethod
    def update_timezone(cls, timezone: str) -> dict[str, Any]:
        return cls._request("PATCH", "/auth/me", json_data={"timezone": timezone})

    # --- Conversation Endpoints ---

    @classmethod
    def list_conversations(cls) -> list[dict[str, Any]]:
        return cls._request("GET", "/conversations")

    @classmethod
    def get_conversations(cls) -> list[dict[str, Any]]:
        """Alias of list_conversations()."""
        return cls.list_conversations()

    @classmethod
    def create_conversation(cls, title: str = "New Conversation") -> dict[str, Any]:
        return cls._request("POST", "/conversations", json_data={"title": title})

    @classmethod
    def get_history(cls, thread_id: str) -> list[dict[str, Any]]:
        return cls._request("GET", f"/conversations/{thread_id}/messages")

    @classmethod
    def send_message(cls, thread_id: str, message: str) -> dict[str, Any]:
        return cls._request(
            "POST",
            f"/conversations/{thread_id}/messages",
            json_data={"message": message},
            # Google can answer 429/503 and the backend retries; the backend itself gives up at
            # 150 s, so 180 s here means the UI never cuts the call off first.
            timeout=180.0,
        )

    @classmethod
    def stream_message(cls, thread_id: str, message: str) -> Iterator[dict[str, Any]]:
        """Send a chat message and yield live progress events from the backend.

        Events: {"type": "thinking"} | {"type": "tool_start", "name", "args"} |
                {"type": "tool_done", "name", "outcome"} | {"type": "final", "response", "tool_calls"} |
                {"type": "error", "status", "detail"}
        Failures to even start the turn (bad login, unknown thread, server down) raise APIError.
        """
        url = f"{BACKEND_BASE_URL}/conversations/{thread_id}/messages/stream"
        headers = cls._get_headers()
        try:
            # read=180: the backend itself gives up at 150 s, so the UI never cuts the call off first.
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=10.0)) as client:
                with client.stream("POST", url, headers=headers, json={"message": message}) as response:
                    if response.status_code == 401 and "Authorization" in headers:
                        for key in ("auth_token", "user", "active_thread_id"):
                            st.session_state[key] = None
                        st.session_state["conversations"] = []
                        st.rerun(scope="app")
                    if response.status_code >= 400:
                        response.read()
                        raise APIError(_error_message(response), response.status_code)
                    for line in response.iter_lines():
                        if line.strip():
                            try:
                                yield json.loads(line)
                            except ValueError:
                                continue  # ignore a malformed line rather than abort the whole turn
        except httpx.ConnectError:
            raise APIError("Unable to connect to the backend server. Is it running?", 503)
        except httpx.TimeoutException:
            raise APIError("The server request timed out. Please try again.", 504)
        except httpx.HTTPError as exc:
            raise APIError(f"Network error: {exc}", 503)

    # --- Task Management Endpoints ---

    @classmethod
    def list_tasks(
        cls,
        status: str | None = None,
        priority: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        params = {}
        if status:
            params["status"] = status
        if priority:
            params["priority"] = priority
        if search:
            params["search"] = search
        return cls._request("GET", "/tasks", params=params)

    @classmethod
    def complete_task(cls, task_id: str) -> dict[str, Any]:
        return cls._request("POST", f"/tasks/{task_id}/complete")

    @classmethod
    def delete_task(cls, task_id: str) -> None:
        cls._request("DELETE", f"/tasks/{task_id}")

    # --- Notifications ---

    @classmethod
    def list_notifications(cls, unread_only: bool = True) -> list[dict[str, Any]]:
        return cls._request("GET", "/notifications", params={"unread_only": str(unread_only).lower()})

    @classmethod
    def mark_all_notifications_read(cls) -> None:
        cls._request("POST", "/notifications/read-all")

    # --- Google Calendar integration ---

    @classmethod
    def google_status(cls) -> dict[str, Any]:
        return cls._request("GET", "/integrations/google/status")

    @classmethod
    def google_connect(cls) -> dict[str, Any]:
        return cls._request("GET", "/integrations/google/connect")

    @classmethod
    def google_disconnect(cls) -> None:
        cls._request("DELETE", "/integrations/google")
