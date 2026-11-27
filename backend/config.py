# backend/config.py
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Development-only fallback. Rejected when ENVIRONMENT=production.
_DEV_ENCRYPTION_KEY = "t_h-XyZ1234567890abcdefghijklmnopqrstuvwxyz="

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def resolve_local_path(path: str) -> Path:
    """Anchor a relative file path to the project folder (not the current directory).

    Without this, starting the app from a different folder would silently create a second,
    empty database next to wherever you happened to be.
    """
    p = Path(path).expanduser()
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


def resolve_database_url(url: str) -> str:
    """Normalise DATABASE_URL for the async engine.

    * ``sqlite:///./productivity.db``  ->  ``sqlite+aiosqlite:///<project>/productivity.db``
    * in-memory SQLite and non-SQLite URLs are returned unchanged
    """
    prefix_plain, prefix_async = "sqlite:///", "sqlite+aiosqlite:///"
    if url.startswith(prefix_plain):
        url = prefix_async + url[len(prefix_plain):]
    if url.startswith(prefix_async):
        raw = url[len(prefix_async):]
        if raw and not raw.startswith(":memory:"):
            return prefix_async + resolve_local_path(raw).as_posix()
    return url


class Settings(BaseSettings):
    """
    Application runtime configuration loaded from environment variables
    (and an optional .env file) with strict typing via Pydantic Settings v2.
    """

    ENVIRONMENT: str = Field(default="development", description="development | production")
    DEBUG: bool = Field(default=False, description="Verbose SQL logging. Keep false in production.")

    # Hybrid storage: PostgreSQL = permanent user accounts, SQLite = transient working data.
    USER_DB_URL: str = Field(
        default="postgresql+psycopg://postgres:postgres@localhost:5432/productivity_agent",
        description="PostgreSQL URL holding ONLY the users table (accounts / login)",
    )
    TASK_DB_URL: str = Field(
        default="sqlite:///./tasks.db",
        description="SQLite URL holding tasks, reminders, conversations, notifications, integrations",
    )
    AGENT_MEMORY_DB: str = Field(
        default="agent_memory.db",
        description="SQLite file holding LangGraph conversation state",
    )

    # JWT Security Configurations
    SECRET_KEY: str = Field(default="", description="HMAC secret key used for signing JWTs")
    ALGORITHM: str = Field(default="HS256", description="Symmetric signing algorithm")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=60 * 24, description="JWT TTL in minutes")

    # Google Gemini & LLM settings
    GEMINI_API_KEY: str = Field(default="", description="Google Gemini API key")
    GEMINI_MODEL: str = Field(default="gemini-3.8-flash", description="Gemini model variant")
    # Google answers 429 (quota) / 503 (overloaded). The client library retries these with
    # exponential back-off; its default of 6 retries can keep one request busy for minutes.
    GEMINI_MAX_RETRIES: int = Field(default=2, ge=0, le=6, description="Retries per model call")
    GEMINI_TIMEOUT_SECONDS: float = Field(default=45.0, gt=0, description="Timeout per model call")
    # Hard ceiling for one whole chat turn. Must stay below the UI's 180 s HTTP timeout.
    AGENT_TIMEOUT_SECONDS: float = Field(default=150.0, gt=0, description="Max time for one turn")
    AGENT_RECURSION_LIMIT: int = Field(default=12, ge=3, description="Max graph steps per turn")

    # Task lifecycle (tasks are transient)
    TASK_RETENTION_DAYS: int = Field(default=0, ge=0, description="Hard-delete tasks older than this; 0 disables task deletion")
    NOTIFICATION_RETENTION_DAYS: int = Field(default=30, ge=1, description="Delete in-app notifications older than this")
    TASK_RETENTION_KEEP_FUTURE_DUE: bool = Field(
        default=True,
        description="Keep an old task whose due date is still in the future (set false for a strict age rule)",
    )
    TASK_TITLE_SIMILARITY: float = Field(
        default=0.85, ge=0.5, le=1.0, description="Title similarity that counts as a duplicate"
    )

    # Shared credential for optional remote MCP transports (never expose user IDs as auth).
    MCP_SHARED_SECRET: str = Field(default="", description="Shared secret required for remote MCP identity headers")

    # Cryptography / Token Encryption
    ENCRYPTION_KEY: str = Field(
        default=_DEV_ENCRYPTION_KEY,
        description="Fernet key used to encrypt Google OAuth refresh tokens",
    )

    # Timezone used when a user/tool does not specify one
    DEFAULT_TIMEZONE: str = Field(default="Asia/Kolkata", description="IANA timezone name")

    # Google OAuth2 Settings
    GOOGLE_CLIENT_ID: str = Field(default="", description="Google Cloud OAuth2 Client ID")
    GOOGLE_CLIENT_SECRET: str = Field(default="", description="Google Cloud OAuth2 Client Secret")
    GOOGLE_REDIRECT_URI: str = Field(
        default="http://localhost:8000/integrations/google/callback",
        description="Must exactly match an Authorized Redirect URI in Google Cloud",
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.strip().lower() == "production"

    @model_validator(mode="after")
    def _validate(self) -> "Settings":
        try:
            ZoneInfo(self.DEFAULT_TIMEZONE)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"DEFAULT_TIMEZONE '{self.DEFAULT_TIMEZONE}' is not a valid IANA zone") from exc

        if self.is_production:
            problems: list[str] = []
            if len(self.SECRET_KEY) < 32:
                problems.append("SECRET_KEY must be at least 32 characters")
            if self.ENCRYPTION_KEY == _DEV_ENCRYPTION_KEY:
                problems.append("ENCRYPTION_KEY is still the development default")
            else:
                try:
                    Fernet(self.ENCRYPTION_KEY.encode())
                except Exception:  # noqa: BLE001
                    problems.append("ENCRYPTION_KEY is not a valid Fernet key")
            if not self.GEMINI_API_KEY:
                problems.append("GEMINI_API_KEY is empty")
            if self.DEBUG:
                problems.append("DEBUG must be false in production")
            if problems:
                raise ValueError("Invalid production configuration: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
