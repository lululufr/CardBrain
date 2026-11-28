"""Runtime configuration, read from environment variables (prefix CARDBRAIN_) or a .env file."""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback,"
    "https://claude.com/api/mcp/auth_callback"
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CARDBRAIN_", env_file=".env", extra="ignore")

    # Storage
    data_dir: Path = Path("data")

    # Public side: MCP + OAuth token/registration endpoints. Must be reachable by Anthropic.
    public_base_url: str = "http://localhost:8000"
    public_bind: str = "0.0.0.0"
    public_port: int = 8000

    # Admin side: web UI + OAuth consent page. Keep it behind the bastion.
    admin_base_url: str = "http://localhost:8080"
    admin_bind: str = "0.0.0.0"
    admin_port: int = 8080
    # Optional extra protection for the admin UI (HTTP Basic, user "admin").
    admin_password: str | None = None

    # Secret used to sign CSRF tokens. Generated and persisted in data_dir if empty.
    secret_key: str | None = None

    # Sync schedule (cron syntax, 5 fields) and timezone.
    sync_cron: str = "0 4 * * *"
    timezone: str = "Europe/Paris"

    # Playwright
    browser_headless: bool = True
    fetch_timeout_seconds: int = 45

    # OAuth
    allowed_redirect_uris: str = DEFAULT_REDIRECT_URIS
    access_token_ttl_seconds: int = 3600
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 30
    max_oauth_clients: int = 50

    # Set to "systemd" by deploy/cardbrain.service: enables the update page actions.
    updater: str | None = None

    # Basic per-IP rate limit on the public side (requests per minute).
    public_rate_limit_per_minute: int = 240
    # Trust X-Forwarded-For (only when running behind your own reverse proxy).
    trust_proxy_headers: bool = True

    @field_validator("public_base_url", "admin_base_url")
    @classmethod
    def _normalize_base_url(cls, value: str) -> str:
        """Accept 'cardbrain.example.com' as well as 'https://cardbrain.example.com/'."""
        value = value.strip().rstrip("/")
        if "://" not in value:
            value = "https://" + value
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"URL invalide : {value!r}")
        return value

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cardbrain.db"

    @property
    def mcp_url(self) -> str:
        return self.public_base_url.rstrip("/") + "/mcp"

    @property
    def public_host_header(self) -> str:
        return urlparse(self.public_base_url).netloc

    @property
    def redirect_uri_allowlist(self) -> list[str]:
        return [u.strip() for u in self.allowed_redirect_uris.split(",") if u.strip()]

    def resolved_secret_key(self) -> str:
        if self.secret_key:
            return self.secret_key
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / "secret.key"
        if not path.exists():
            path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        self.secret_key = path.read_text(encoding="utf-8").strip()
        return self.secret_key


@lru_cache
def get_settings() -> Settings:
    return Settings()
