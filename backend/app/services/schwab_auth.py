"""Schwab OAuth 2.0 token manager.

Thread-safe singleton that manages access/refresh token lifecycle.
Access tokens expire in 30 minutes. Refresh tokens expire 7 days after they are
issued, and refreshing the access token does not extend that.
"""

import logging
import threading
from datetime import datetime, timedelta, timezone
from enum import Enum

import httpx

from app.config import get_schwab_credentials, settings
from app.services.encryption import (
    ENCRYPTED_PREFIX, ENCRYPTED_SETTING_KEYS, decrypt_value, encrypt_value,
    get_encryption_key,
)
from app.services.schwab_connection import (
    REFRESH_TOKEN_LIFETIME,
    get_refresh_token_deadline,
)

logger = logging.getLogger(__name__)

SCHWAB_TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
SCHWAB_AUTHORIZE_URL = "https://api.schwabapi.com/v1/oauth/authorize"
SCHWAB_REDIRECT_URI = "https://127.0.0.1:8089/callback"
# Per Schwab's Swagger UI for /trader/v1/accounts/{hash}/transactions, the OAuth
# grant must declare scope=readonly. Without it, /transactions silently returns
# 200 + [] while /accounts continues to work. See issue #125.
SCHWAB_OAUTH_SCOPE = "readonly"

# Refresh access token when it expires within this many seconds
ACCESS_TOKEN_REFRESH_BUFFER_SECONDS = 120


class SchwabAuthCode(str, Enum):
    """Stable error codes for SchwabAuthError dispatch."""
    TOKEN_MISSING = "token_missing"
    TOKEN_EXPIRED = "token_expired"
    NOT_CONFIGURED = "not_configured"
    REFRESH_FAILED_401 = "refresh_failed_401"
    REFRESH_FAILED = "refresh_failed"
    NETWORK_ERROR = "network_error"
    API_401 = "api_401"


class SchwabAuthError(Exception):
    """Raised when Schwab authentication fails and re-auth is needed."""

    def __init__(self, message: str, code: SchwabAuthCode = SchwabAuthCode.REFRESH_FAILED):
        super().__init__(message)
        self.code = code


class SchwabTokenManager:
    """Thread-safe singleton managing Schwab OAuth tokens."""

    _instance = None
    _init_lock = threading.Lock()

    def __new__(cls):
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._lock = threading.Lock()
        self._cached_access_token: str | None = None
        self._cached_access_token_expires: datetime | None = None
        self._initialized = True

    def is_configured(self) -> bool:
        """Check if Schwab tokens exist in DB."""
        try:
            from app.models.database import SessionLocal
            db = SessionLocal()
            try:
                value = _read_setting(db, "schwab_access_token")
                return value is not None and bool(value)
            finally:
                db.close()
        except Exception:
            return False

    def get_refresh_token_expiry(self) -> str | None:
        """Return the refresh token expiry as ISO string, or None."""
        try:
            from app.models.database import SessionLocal
            db = SessionLocal()
            try:
                deadline = get_refresh_token_deadline(db)
                return deadline.isoformat() if deadline else None
            finally:
                db.close()
        except Exception:
            return None

    def get_refresh_token_issued_at(self) -> str | None:
        """Return when the current refresh token was issued as ISO string, or None.

        That is the last real Schwab login; refreshing the access token does not
        move it. None until a fresh login on a DB that predates this field.
        """
        try:
            from app.models.database import SessionLocal, AppSetting
            db = SessionLocal()
            try:
                entry = db.query(AppSetting).filter(
                    AppSetting.key == "schwab_refresh_token_issued_at"
                ).first()
                return entry.value if entry else None
            finally:
                db.close()
        except Exception:
            return None

    def invalidate_token(self):
        """Clear cached access token to force refresh on next call."""
        with self._lock:
            self._cached_access_token = None
            self._cached_access_token_expires = None

    def get_access_token(self) -> str:
        """Return a valid access token, refreshing if needed."""
        with self._lock:
            now = datetime.now(timezone.utc)

            # Return cached token if still valid
            if (
                self._cached_access_token
                and self._cached_access_token_expires
                and (self._cached_access_token_expires - now).total_seconds()
                > ACCESS_TOKEN_REFRESH_BUFFER_SECONDS
            ):
                return self._cached_access_token

            # Try to load from DB
            from app.models.database import SessionLocal, AppSetting
            db = SessionLocal()
            try:
                access_value = _read_setting(db, "schwab_access_token")
                expires_entry = db.query(AppSetting).filter(
                    AppSetting.key == "schwab_access_token_expires"
                ).first()

                if access_value and expires_entry:
                    expires_dt = datetime.fromisoformat(expires_entry.value)
                    if (expires_dt - now).total_seconds() > ACCESS_TOKEN_REFRESH_BUFFER_SECONDS:
                        self._cached_access_token = access_value
                        self._cached_access_token_expires = expires_dt
                        return self._cached_access_token

                # Need to refresh
                self._refresh_tokens(db)
                return self._cached_access_token
            finally:
                db.close()

    def _refresh_tokens(self, db):
        """Exchange the refresh token for a new access token.

        Schwab normally hands back the same refresh token, whose 7-day life keeps
        running, so its expiry and issue time only move when the token changes.
        """
        refresh_value = _read_setting(db, "schwab_refresh_token")
        refresh_expires = get_refresh_token_deadline(db)

        if not refresh_value:
            raise SchwabAuthError(
                "No Schwab refresh token found. "
                "Run 'python -m app.cli schwab-auth' to authorize.",
                code=SchwabAuthCode.TOKEN_MISSING,
            )

        # Check if refresh token itself is expired
        if refresh_expires:
            now_utc = datetime.now(timezone.utc)
            if refresh_expires <= now_utc:
                raise SchwabAuthError(
                    "Schwab refresh token has expired. "
                    "Run 'python -m app.cli schwab-auth' to re-authorize.",
                    code=SchwabAuthCode.TOKEN_EXPIRED,
                )
            # Warn if refresh token expires within 48 hours
            hours_remaining = (refresh_expires - now_utc).total_seconds() / 3600
            if hours_remaining <= 48:
                logger.warning(
                    "Schwab refresh token expires in %.1f hours — "
                    "re-authorization needed soon",
                    hours_remaining,
                )

        app_key, app_secret = get_schwab_credentials()
        if not app_key or not app_secret:
            raise SchwabAuthError(
                "Schwab app key/secret not configured. "
                "Run 'python -m app.cli schwab-auth' to set up.",
                code=SchwabAuthCode.NOT_CONFIGURED,
            )

        try:
            resp = httpx.post(
                SCHWAB_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_value,
                },
                auth=(app_key, app_secret),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=30,
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                raise SchwabAuthError(
                    "Schwab token refresh failed (401). "
                    "Run 'python -m app.cli schwab-auth' to re-authorize.",
                    code=SchwabAuthCode.REFRESH_FAILED_401,
                ) from e
            logger.error("Schwab token refresh HTTP error: %s", e)
            raise SchwabAuthError(
                "Schwab token refresh failed. "
                "Run 'python -m app.cli schwab-auth' to re-authorize.",
                code=SchwabAuthCode.REFRESH_FAILED,
            ) from e
        except httpx.RequestError as e:
            logger.error("Schwab token refresh request error: %s", e)
            raise SchwabAuthError(
                "Unable to reach Schwab API for token refresh. Please try again later.",
                code=SchwabAuthCode.NETWORK_ERROR,
            ) from e

        token_data = resp.json()
        now = datetime.now(timezone.utc)
        access_expires = now.replace(microsecond=0) + timedelta(
            seconds=token_data.get("expires_in", 1800)
        )
        new_refresh_value = token_data.get("refresh_token") or refresh_value

        # Store in DB. The refresh token is rewritten even when unchanged so a
        # legacy plaintext row still gets encrypted.
        _upsert_setting(db, "schwab_access_token", token_data["access_token"])
        _upsert_setting(db, "schwab_refresh_token", new_refresh_value)
        _upsert_setting(db, "schwab_access_token_expires", access_expires.isoformat())
        if new_refresh_value != refresh_value:
            _stamp_new_refresh_token(db, now)
        db.commit()

        # Update in-memory cache
        self._cached_access_token = token_data["access_token"]
        self._cached_access_token_expires = access_expires

        logger.info(
            "Schwab tokens refreshed, access expires %s, scope=%s",
            access_expires.isoformat(),
            token_data.get("scope", "(none returned)"),
        )


def _read_setting(db, key: str) -> str | None:
    """Read an AppSetting value, decrypting if needed."""
    from cryptography.fernet import InvalidToken
    from app.models.database import AppSetting
    entry = db.query(AppSetting).filter(AppSetting.key == key).first()
    if not entry or not entry.value:
        return None
    if key in ENCRYPTED_SETTING_KEYS and get_encryption_key():
        try:
            return decrypt_value(entry.value)
        except InvalidToken:
            # Only fall back for legacy unprefixed (plaintext) rows.
            # If the value has the ENC: prefix, the key is wrong — fail fast.
            if not entry.value.startswith("ENC:"):
                logger.warning("Failed to decrypt %s — returning raw value", key)
                return entry.value
            raise
    return entry.value


def get_stored_schwab_credentials(db) -> tuple[str, str]:
    """Return the configured (app key, app secret), "" for each one missing.

    Each value comes from the environment when set there, else from app_settings:
    the same precedence token refresh uses (``get_schwab_credentials``), so a
    reconnect and later refreshes agree on the credentials.

    A stored value that can't be decrypted counts as missing, so the caller asks
    for it again instead of sending ciphertext to Schwab.
    """
    from cryptography.fernet import InvalidToken

    def _read(key: str) -> str:
        try:
            value = (_read_setting(db, key) or "").strip()
        except InvalidToken:
            value = ENCRYPTED_PREFIX
        if value.startswith(ENCRYPTED_PREFIX):
            logger.warning("Stored %s could not be decrypted", key)
            return ""
        return value

    return (
        settings.schwab_app_key or _read("schwab_app_key"),
        settings.schwab_app_secret or _read("schwab_app_secret"),
    )


def _upsert_setting(db, key: str, value: str):
    """Insert or update an AppSetting row, encrypting sensitive keys."""
    from app.models.database import AppSetting
    store_value = value
    if key in ENCRYPTED_SETTING_KEYS and get_encryption_key():
        store_value = encrypt_value(value)
    entry = db.query(AppSetting).filter(AppSetting.key == key).first()
    if entry:
        entry.value = store_value
    else:
        db.add(AppSetting(key=key, value=store_value))


def _stamp_new_refresh_token(db, now: datetime) -> datetime:
    """Record when a newly obtained refresh token was issued and expires.

    Call only when the refresh token itself is new, never for an access-token refresh.
    """
    issued_at = now.replace(microsecond=0)
    expires_at = issued_at + REFRESH_TOKEN_LIFETIME
    _upsert_setting(db, "schwab_refresh_token_expires", expires_at.isoformat())
    _upsert_setting(db, "schwab_refresh_token_issued_at", issued_at.isoformat())
    return expires_at


def store_schwab_tokens(db, app_key: str, app_secret: str, token_data: dict):
    """Store Schwab OAuth credentials and tokens in the database.

    Args:
        db: SQLAlchemy session
        app_key: Schwab app key
        app_secret: Schwab app secret
        token_data: Token response from Schwab (must have access_token, refresh_token)
    """
    now = datetime.now(timezone.utc)
    access_expires = now.replace(microsecond=0) + timedelta(
        seconds=token_data.get("expires_in", 1800)
    )

    _upsert_setting(db, "schwab_app_key", app_key)
    _upsert_setting(db, "schwab_app_secret", app_secret)
    _upsert_setting(db, "schwab_access_token", token_data["access_token"])
    _upsert_setting(db, "schwab_refresh_token", token_data["refresh_token"])
    _upsert_setting(db, "schwab_access_token_expires", access_expires.isoformat())
    refresh_expires = _stamp_new_refresh_token(db, now)
    db.commit()

    SchwabTokenManager().invalidate_token()
    logger.info("Schwab tokens stored, access expires %s", access_expires.isoformat())

    return {
        "access_token_expires": access_expires.isoformat(),
        "refresh_token_expires": refresh_expires.isoformat(),
    }


def get_schwab_token_manager() -> SchwabTokenManager:
    """FastAPI dependency returning the singleton token manager."""
    return SchwabTokenManager()
