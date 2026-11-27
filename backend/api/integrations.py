import asyncio
import html
import logging

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse, Response
from google_auth_oauthlib.flow import Flow
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user
from backend.config import get_settings
from backend.database import get_db
from backend.models.integration import IntegrationSettings
from backend.models.user import User
from backend.services.auth_service import create_oauth_state, decode_oauth_state
from backend.services.crypto_service import encrypt_token

logger = logging.getLogger("integrations")

router = APIRouter(prefix="/integrations", tags=["Integrations"])
settings = get_settings()

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
]


def _is_configured() -> bool:
    """True only when real Google OAuth credentials (not the .env placeholders) are set."""
    client_id = settings.GOOGLE_CLIENT_ID.strip()
    secret = settings.GOOGLE_CLIENT_SECRET.strip()
    return (
        client_id.endswith(".apps.googleusercontent.com")
        and not client_id.lower().startswith("your")
        and bool(secret)
        and not secret.lower().startswith("your")
    )


def _build_flow(state: str | None = None) -> Flow:
    client_config = {
        "web": {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [settings.GOOGLE_REDIRECT_URI],
        }
    }
    # The callback builds a *new* Flow, so an auto-generated PKCE code_verifier from
    # the connect step would be lost and the token exchange would fail.
    try:
        flow = Flow.from_client_config(
            client_config, scopes=SCOPES, state=state, autogenerate_code_verifier=False
        )
    except TypeError:  # older google-auth-oauthlib without PKCE support
        flow = Flow.from_client_config(client_config, scopes=SCOPES, state=state)
    flow.redirect_uri = settings.GOOGLE_REDIRECT_URI
    return flow


def _page(title: str, message: str, ok: bool, code: int = 200) -> HTMLResponse:
    colour = "#15803d" if ok else "#b91c1c"
    body = (
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1rem;"
        "text-align:center\">"
        f"<h1 style='color:{colour}'>{html.escape(title)}</h1>"
        f"<p>{html.escape(message)}</p>"
        "<p style='color:#64748b'>You can close this tab and return to the app.</p></body>"
    )
    return HTMLResponse(body, status_code=code)


@router.get("/google/status")
async def google_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    result = await db.execute(
        select(IntegrationSettings.id).where(
            IntegrationSettings.user_id == current_user.id,
            IntegrationSettings.provider == "google",
        )
    )
    return {"configured": _is_configured(), "connected": result.first() is not None}


@router.get("/google/connect")
async def google_connect(current_user: User = Depends(get_current_user)) -> dict[str, str]:
    """Initiates the Google OAuth2 flow; the signed `state` binds the result to this user."""
    if not _is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google Calendar is not configured on this server (GOOGLE_CLIENT_ID/SECRET).",
        )
    flow = _build_flow(state=create_oauth_state(current_user.id))
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    return {"authorization_url": auth_url}


@router.delete("/google", status_code=status.HTTP_204_NO_CONTENT)
async def google_disconnect(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await db.execute(
        delete(IntegrationSettings).where(
            IntegrationSettings.user_id == current_user.id,
            IntegrationSettings.provider == "google",
        )
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/google/callback", response_class=HTMLResponse)
async def google_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Exchanges the authorization code for tokens and stores the encrypted refresh token."""
    if error:
        return _page("Google Calendar not connected", f"Google reported: {error}.", ok=False, code=400)
    if not code or not state:
        return _page("Invalid request", "Missing authorization code or state.", ok=False, code=400)

    try:
        user_id = decode_oauth_state(state)
    except (jwt.PyJWTError, ValueError):
        return _page(
            "Link expired",
            "This connection link is invalid or has expired. Start again from the app.",
            ok=False,
            code=400,
        )

    flow = _build_flow(state=state)
    try:
        await asyncio.to_thread(flow.fetch_token, code=code)  # blocking HTTP call
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google token exchange failed: %s", exc)
        return _page("Connection failed", "Google rejected the authorization. Please try again.", ok=False, code=400)

    credentials = flow.credentials
    if not credentials.refresh_token:
        return _page(
            "No refresh token",
            "Google did not return a refresh token. Remove this app at "
            "myaccount.google.com/permissions and connect again.",
            ok=False,
            code=400,
        )

    result = await db.execute(
        select(IntegrationSettings).where(
            IntegrationSettings.user_id == user_id,
            IntegrationSettings.provider == "google",
        )
    )
    integration = result.scalar_one_or_none()

    encrypted = encrypt_token(credentials.refresh_token)
    joined_scopes = " ".join(credentials.scopes or SCOPES)

    if integration:
        integration.encrypted_refresh_token = encrypted
        integration.scope = joined_scopes
    else:
        db.add(
            IntegrationSettings(
                user_id=user_id,
                provider="google",
                encrypted_refresh_token=encrypted,
                scope=joined_scopes,
            )
        )

    await db.commit()
    return _page("Google Calendar connected", "Your calendar is now available to the assistant.", ok=True)
