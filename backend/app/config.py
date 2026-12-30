from typing import Literal, Optional

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application configuration loaded from environment variables and ``.env``.

    Only backend-owned settings are declared as fields. Undeclared keys in
    ``.env`` (such as the frontend-only NextAuth credentials) are ignored
    rather than rejected — see ``model_config`` and issue #222.
    """

    fred_api_key: str = ""
    schwab_app_key: str = ""
    schwab_app_secret: str = ""
    alpha_vantage_api_key: str = ""
    slack_webhook_url: str = ""
    schwab_encryption_key: str = ""
    nextauth_secret: Optional[str] = None
    allowed_users: str = ""
    # Comma-separated GitHub logins that may sign in but never change anything
    # (issue #510). Read-only wins when a login is also in ``allowed_users``.
    readonly_users: str = ""
    database_url: str = "sqlite:///./regression_tool.db"
    cache_ttl_daily_hours: int = 24
    cache_ttl_monthly_days: int = 7
    cors_origins: str = "http://localhost:3000,http://localhost:5173"

    # Deployment-environment discriminator (issue #349). Drives the QA seed
    # guard: ``seed-qa`` is hard-blocked when ``app_env == "production"`` so
    # synthetic test data can never be written to the prod database. Defaults
    # to ``"development"`` — prod compose sets ``APP_ENV=production`` explicitly.
    # Constrained to a Literal so a typo/casing drift fails closed at startup
    # rather than silently bypassing the seed/stub safety switches (#349).
    app_env: Literal["development", "qa", "production"] = "development"

    # Pricing-source mode (issue #349). ``"live"`` uses the real Schwab
    # market-data client; ``"stub"`` swaps in a deterministic in-DB stub
    # provider for the QA environment (where there is no Schwab feed). Defaults
    # to ``"live"`` and is never overridden in prod compose, so the stub path is
    # unreachable on production by configuration.
    pricing_mode: Literal["live", "stub"] = "live"

    # Axiom centralized logging (optional). When ``axiom_api_token`` is unset
    # the Axiom handler is not attached and behavior is identical to today.
    # See ``backend/app/logging_axiom.py`` and ``deploy/LOGGING.md``.
    axiom_api_token: Optional[str] = None
    axiom_dataset: str = "regression-tool"

    # Remote MCP server (issue #480). Off unless the public URL, the GitHub
    # OAuth App credentials and ``allowed_users`` are all set. The OAuth App is
    # separate from the NextAuth one; its callback is
    # ``<mcp_public_url>/oauth/github/callback``.
    mcp_public_url: str = ""
    mcp_github_client_id: str = ""
    mcp_github_client_secret: str = ""
    # Comma-separated, matched exactly. The defaults are Claude's hosted
    # connector and Grok Bot, which signs in through cursor.com.
    mcp_allowed_redirect_uris: str = (
        "https://claude.ai/api/mcp/auth_callback,"
        "https://www.cursor.com/agents/mcp/oauth/callback"
    )
    mcp_scan_calls_per_minute: int = Field(default=10, ge=1)
    # Owner-level kill switch for every MCP write tool (issue tracked
    # alongside #498's post-merge review). ``true`` lets clients that hold the
    # matching write scope — see ``app/mcp_auth/config.py`` — call set_rules
    # and the watchlist add/remove tools. ``false`` makes every write tool
    # refuse, even for a correctly scoped token, without changing what reads can
    # do and without revoking any token. Scopes still appear on the consent
    # screen so the kill switch can be flipped back on without a re-authorize
    # round.
    mcp_writes_enabled: bool = True

    # Schwab -> journal sync (app/services/journal_sync.py). Runs shortly after
    # startup, then every ``market_minutes`` around US market hours on weekdays and
    # every ``idle_minutes`` the rest of the time. ``enabled=false`` stops only the
    # background job: POST /api/journal/sync still works.
    journal_sync_enabled: bool = True
    journal_sync_startup_delay_seconds: int = Field(default=30, ge=0)
    journal_sync_market_minutes: int = Field(default=10, ge=1)
    journal_sync_idle_minutes: int = Field(default=60, ge=1)

    # ``extra="ignore"`` so undeclared keys in ``.env`` (e.g. the
    # frontend-only NextAuth ``GITHUB_ID`` / ``GITHUB_SECRET``) do not trip
    # pydantic-settings v2's default ``extra="forbid"`` — which raises a
    # ``ValidationError`` at import and echoes the offending secret value
    # into the traceback. See issue #222.
    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }


settings = Settings()


def get_fred_api_key() -> str:
    """Get FRED API key, checking DB settings as fallback."""
    if settings.fred_api_key:
        return settings.fred_api_key
    try:
        from app.models.database import SessionLocal, AppSetting

        db = SessionLocal()
        try:
            entry = (
                db.query(AppSetting).filter(AppSetting.key == "fred_api_key").first()
            )
            if entry:
                return entry.value
        finally:
            db.close()
    except Exception:
        pass
    return ""


def get_slack_webhook_url() -> str:
    """Get Slack webhook URL, checking DB settings as fallback."""
    if settings.slack_webhook_url:
        return settings.slack_webhook_url
    try:
        from app.models.database import SessionLocal, AppSetting

        db = SessionLocal()
        try:
            entry = (
                db.query(AppSetting)
                .filter(AppSetting.key == "slack_webhook_url")
                .first()
            )
            if entry:
                return entry.value
        finally:
            db.close()
    except Exception:
        pass
    return ""


def get_schwab_credentials() -> tuple[str, str]:
    """Get Schwab app key and secret, checking DB settings as fallback."""
    app_key = settings.schwab_app_key
    app_secret = settings.schwab_app_secret
    if app_key and app_secret:
        return app_key, app_secret
    try:
        from app.models.database import SessionLocal, AppSetting
        from app.services.encryption import decrypt_value, get_encryption_key

        db = SessionLocal()
        try:
            key_entry = (
                db.query(AppSetting).filter(AppSetting.key == "schwab_app_key").first()
            )
            secret_entry = (
                db.query(AppSetting)
                .filter(AppSetting.key == "schwab_app_secret")
                .first()
            )
            enc_key = get_encryption_key()
            # Per-field, env-wins precedence (#221): only consult the DB row
            # for a half the env did NOT already supply. A stale ``app_settings``
            # row must never clobber an env-supplied credential.
            if not app_key and key_entry:
                app_key = decrypt_value(key_entry.value) if enc_key else key_entry.value
            if not app_secret and secret_entry:
                app_secret = (
                    decrypt_value(secret_entry.value) if enc_key else secret_entry.value
                )
        finally:
            db.close()
    except Exception:
        pass
    return app_key, app_secret
