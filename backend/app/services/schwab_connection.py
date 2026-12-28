"""The saved facts about the Schwab sign-in, read through the caller's own session.

Shared by the MCP connection tools (#500) and the trading-readiness check (#507), so
both read the same rows the same way. Nothing here writes, or returns a token.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.database import AppSetting

EXPIRING_SOON_HOURS = 48
REFRESH_TOKEN_LIFETIME = timedelta(days=7)


def read_setting(db: Session, key: str) -> Optional[str]:
    entry = db.query(AppSetting).filter(AppSetting.key == key).first()
    return entry.value if entry and entry.value else None


def read_connection_facts(db: Session) -> dict:
    """Pull the raw refresh-token timestamps once; shared by every caller.

    Reads through the caller's session rather than opening a fresh
    SessionLocal, so these fields never trigger the writeable engine.
    """
    return {
        # Match SchwabTokenManager.is_configured(): the access token is the
        # canonical "Schwab has been set up" flag.
        "configured": bool(read_setting(db, "schwab_access_token")),
        "issued_at": read_setting(db, "schwab_refresh_token_issued_at"),
        "expires_at": read_setting(db, "schwab_refresh_token_expires"),
    }


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
