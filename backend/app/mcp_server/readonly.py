"""The guarantees behind "read-only" for the MCP tools (issue #480).

* Database: a separate engine whose connections run with SQLite's
  ``query_only`` pragma, so a write fails inside SQLite whatever the code does.
* Schwab: a client that offers only quotes and option chains, and that uses the
  stored access token without ever refreshing it. A refresh would rotate and save
  tokens. It has no account, order or transaction methods.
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


class _NoRefreshSchwabClient(SchwabClient):
    """``SchwabClient`` that never triggers a token refresh."""

    def _headers(self) -> dict:
        token = SchwabTokenManager().get_access_token_without_refresh()
        return {"Authorization": f"Bearer {token}"}


class ReadOnlyMarketClient:
    """Quotes and option chains, and nothing else."""

    def __init__(self) -> None:
        self._client = _NoRefreshSchwabClient()

    def get_quote(self, ticker: str) -> dict:
        return self._client.get_quote(ticker)

    def get_option_chain(self, ticker: str, **kwargs) -> dict:
        return self._client.get_option_chain(ticker, **kwargs)


def get_readonly_market_client(
    db: Session,
) -> tuple[ReadOnlyMarketClient | StubSchwabClient | None, str | None]:
    """Return ``(client, None)``, or ``(None, reason)`` when prices are unavailable."""
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        return StubSchwabClient(db), None
    try:
        SchwabTokenManager().get_access_token_without_refresh()
    except SchwabAuthError as exc:
        if exc.code == SchwabAuthCode.REFRESH_REQUIRED:
            return None, (
                "schwab_token_expired: the saved Schwab token has expired and this read-only "
                "server may not refresh it. Open the Regress dashboard, then try again."
            )
        return None, "schwab_not_connected: connect Schwab in Regress settings."
    return ReadOnlyMarketClient(), None


def market_source() -> str:
    """Name the live price source for a response's ``source`` field."""
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        return "synthetic QA prices"
    return "Schwab market data"
