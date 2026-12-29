"""The guarantees behind "read-only" for the MCP tools (issue #480).

* Database: a separate engine whose connections run with SQLite's
  ``query_only`` pragma, so a write fails inside SQLite whatever the code does.
* Schwab: a client that offers only quotes, option chains, cash balances, past
  transactions and share counts. It has no order methods. Balances and share counts
  come back without account numbers; transactions are Schwab's raw records, which
  :mod:`app.services.realized_pnl_schwab` strips. Nothing it reads is saved.

There is one deliberate exception. When the saved Schwab access token has expired,
``SchwabTokenManager`` refreshes it and saves the new tokens through its own
connection, exactly as it does for the web app.
"""

from dataclasses import dataclass

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.services.market_client import StubSchwabClient
from app.services.schwab_account_value import _extract_cash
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


NOT_CONNECTED = "schwab_not_connected: connect Schwab in Regress settings."
_SIGN_IN_EXPIRED = "schwab_sign_in_expired: reconnect Schwab in Regress settings."
_REFRESH_FAILED = "schwab_refresh_failed: the Schwab token could not be refreshed. Try again later."

_AUTH_REASONS = {
    SchwabAuthCode.TOKEN_MISSING: NOT_CONNECTED,
    SchwabAuthCode.NOT_CONFIGURED: NOT_CONNECTED,
    SchwabAuthCode.TOKEN_EXPIRED: _SIGN_IN_EXPIRED,
    SchwabAuthCode.REFRESH_FAILED_401: _SIGN_IN_EXPIRED,
}


@dataclass(frozen=True)
class CashBalance:
    account_type: str | None
    cash: float | None


class ReadOnlySchwabClient:
    """Quotes, option chains, balances, past transactions and share counts. Only reads."""

    def __init__(self) -> None:
        self._client = SchwabClient()

    def get_quote(self, ticker: str) -> dict:
        return self._client.get_quote(ticker)

    def get_option_chain(self, ticker: str, **kwargs) -> dict:
        return self._client.get_option_chain(ticker, **kwargs)

    def get_cash_balances(self) -> list[CashBalance]:
        """Read each account's type and cash live. Everything else is dropped here."""
        accounts = [raw["securitiesAccount"] for raw in self._client.get_accounts()]
        return [
            CashBalance(account_type=account.get("type"), cash=_extract_cash(account))
            for account in accounts
        ]

    def get_account_hashes(self) -> list[str]:
        """The opaque id of each account. The account numbers are dropped here."""
        return [account["hashValue"] for account in self._client.get_account_numbers()]

    def get_transactions(self, account_hash: str, start: str, end: str) -> list[dict]:
        return self._client.get_transactions(account_hash, start, end)

    def get_share_counts(self, account_hash: str) -> dict[str, float]:
        """Net shares held now, by symbol. Options are left out."""
        return {
            position["instrument"]["symbol"]: (
                position.get("longQuantity", 0) - position.get("shortQuantity", 0)
            )
            for position in self._client.get_account_positions(account_hash)
            if position["instrument"].get("assetType") != "OPTION"
        }


def auth_failure_reason(exc: SchwabAuthError) -> str:
    """The null reason for a failed Schwab sign-in."""
    return _AUTH_REASONS.get(exc.code, _REFRESH_FAILED)


def get_readonly_client(
    db: Session,
) -> tuple[ReadOnlySchwabClient | StubSchwabClient | None, str | None]:
    """Return ``(client, None)``, or ``(None, reason)`` when Schwab is unavailable.

    Refreshes the Schwab token first if it has expired.
    """
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        return StubSchwabClient(db), None
    try:
        SchwabTokenManager().get_access_token()
    except SchwabAuthError as exc:
        return None, auth_failure_reason(exc)
    return ReadOnlySchwabClient(), None


def market_source() -> str:
    """Name the live price source for a response's ``source`` field."""
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        return "synthetic QA prices"
    return "Schwab market data"
