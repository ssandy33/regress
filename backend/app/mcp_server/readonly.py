"""The guarantees behind "read-only" for the MCP tools (issue #480).

* Database: a separate engine whose connections run with SQLite's
  ``query_only`` pragma, so a write fails inside SQLite whatever the code does.
* Schwab: a client that offers only quotes and option chains. It has no account,
  order or transaction methods.

There is one deliberate exception. When the saved Schwab access token has expired,
``SchwabTokenManager`` refreshes it and saves the new tokens through its own
connection, exactly as it does for the web app.
"""

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.services.market_client import StubSchwabClient
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError, SchwabTokenManager
from app.services.schwab_client import SchwabClient


def make_readonly_engine(url: str) -> Engine:
    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _set_query_only(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA query_only=ON")
        cursor.close()

    return engine


ReadOnlySession = sessionmaker(
    bind=make_readonly_engine(settings.database_url), autoflush=False
)


_NOT_CONNECTED = "schwab_not_connected: connect Schwab in Regress settings."
_SIGN_IN_EXPIRED = "schwab_sign_in_expired: reconnect Schwab in Regress settings."
_REFRESH_FAILED = "schwab_refresh_failed: the Schwab token could not be refreshed. Try again later."

_AUTH_REASONS = {
    SchwabAuthCode.TOKEN_MISSING: _NOT_CONNECTED,
    SchwabAuthCode.NOT_CONFIGURED: _NOT_CONNECTED,
    SchwabAuthCode.TOKEN_EXPIRED: _SIGN_IN_EXPIRED,
    SchwabAuthCode.REFRESH_FAILED_401: _SIGN_IN_EXPIRED,
}


class ReadOnlyMarketClient:
    """Quotes and option chains, and nothing else."""

    def __init__(self) -> None:
        self._client = SchwabClient()

    def get_quote(self, ticker: str) -> dict:
        return self._client.get_quote(ticker)

    def get_option_chain(self, ticker: str, **kwargs) -> dict:
        return self._client.get_option_chain(ticker, **kwargs)


def get_readonly_market_client(
    db: Session,
) -> tuple[ReadOnlyMarketClient | StubSchwabClient | None, str | None]:
    """Return ``(client, None)``, or ``(None, reason)`` when prices are unavailable.

    Refreshes the Schwab token first if it has expired.
    """
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        return StubSchwabClient(db), None
    try:
        SchwabTokenManager().get_access_token()
    except SchwabAuthError as exc:
        return None, _AUTH_REASONS.get(exc.code, _REFRESH_FAILED)
    return ReadOnlyMarketClient(), None


def market_source() -> str:
    """Name the live price source for a response's ``source`` field."""
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        return "synthetic QA prices"
    return "Schwab market data"
