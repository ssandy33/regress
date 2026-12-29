"""The saved facts about the Schwab sign-in, read through the caller's own session.

Every surface that reports when the sign-in expires (MCP tools, dashboard, settings)
gets it from :func:`get_refresh_token_deadline`, so they always agree. Realized P&L
reads the same rows. Nothing here writes, or returns a token.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.database import AppSetting

# Schwab refresh tokens last 7 days from the login that issued them.
REFRESH_TOKEN_LIFETIME = timedelta(days=7)


def read_setting(db: Session, key: str) -> Optional[str]:
    entry = db.query(AppSetting).filter(AppSetting.key == key).first()
    return entry.value if entry and entry.value else None


def get_refresh_token_deadline(db: Session) -> Optional[datetime]:
    """When the current refresh token stops working: the single source of truth.

    This is the stored ``schwab_refresh_token_expires``. Only when that is missing
    (or unreadable) is it worked out as ``issued_at`` + 7 days. ``None`` if neither
    was recorded.
    """
    expires_at = parse_iso(read_setting(db, "schwab_refresh_token_expires"))
    if expires_at:
        return expires_at
    issued_at = parse_iso(read_setting(db, "schwab_refresh_token_issued_at"))
    return issued_at + REFRESH_TOKEN_LIFETIME if issued_at else None


def read_connection_facts(db: Session) -> dict:
    """The saved sign-in facts, timestamps as ISO strings; shared by every caller.

    ``issued_at`` is when the current refresh token was issued (the last real
    Schwab login), not when the access token was last refreshed.

    Reads through the caller's session rather than opening a fresh
    SessionLocal, so these fields never trigger the writeable engine.
    """
    deadline = get_refresh_token_deadline(db)
    return {
        # Match SchwabTokenManager.is_configured(): the access token is the
        # canonical "Schwab has been set up" flag.
        "configured": bool(read_setting(db, "schwab_access_token")),
        "issued_at": read_setting(db, "schwab_refresh_token_issued_at"),
        "expires_at": deadline.isoformat() if deadline else None,
    }


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
