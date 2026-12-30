"""The guarantees behind "read-only" for the MCP tools (issue #480).

* Database: a separate engine whose connections run with SQLite's
  ``query_only`` pragma, so a write fails inside SQLite whatever the code does.
* Schwab: a client that offers only quotes, option chains, cash balances, past
  transactions and holdings. It has no order methods. Balances and holdings
  come back without account numbers; transactions are Schwab's raw records, which
  :mod:`app.services.realized_pnl_schwab` strips. Nothing it reads is saved.

There is one deliberate exception. When the saved Schwab access token has expired,
``SchwabTokenManager`` refreshes it and saves the new tokens through its own
connection, exactly as it does for the web app.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.services.market_client import StubSchwabClient
from app.services.realized_pnl import Holding
from app.services.schwab_account_value import _extract_cash
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError, SchwabTokenManager
from app.services.schwab_client import SchwabClient


logger = logging.getLogger(__name__)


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


TRANSACTION_TYPES = "TRADE,RECEIVE_AND_DELIVER,JOURNAL"


@dataclass(frozen=True)
class CashBalance:
    account_type: str | None
    cash: float | None


@dataclass(frozen=True)
class ShortOption:
    """An option sold short that an account holds now."""

    ticker: str
    put_call: Literal["put", "call"]
    strike: float
    expiration: str  # YYYY-MM-DD
    contracts: int
    average_price: float | None  # per share, what Schwab says it was sold for


@dataclass(frozen=True)
class AccountSnapshot:
    """One account's cash, and its short options: None when they could not be read."""

    balance: CashBalance
    short_options: list[ShortOption] | None


class ReadOnlySchwabClient:
    """Quotes, option chains, balances, past transactions and holdings. Only reads."""

    def __init__(self) -> None:
        self._client = SchwabClient()

    def get_quote(self, ticker: str) -> dict:
        return self._client.get_quote(ticker)

    def get_option_chain(self, ticker: str, **kwargs) -> dict:
        return self._client.get_option_chain(ticker, **kwargs)

    def get_account_snapshots(self) -> list[AccountSnapshot]:
        """Each account's type, cash and short options, live. The rest is dropped here."""
        accounts = [raw["securitiesAccount"] for raw in self._client.get_accounts()]
        hashes: dict[str, str] = {}
        try:
            hashes = {
                account["accountNumber"]: account["hashValue"]
                for account in self._client.get_account_numbers()
            }
        except Exception as exc:  # noqa: BLE001 — the balances are still worth returning.
            _log_positions_failure(exc)
        snapshots = []
        for account in accounts:
            account_hash = hashes.get(account.get("accountNumber"))
            options = None
            if account_hash:
                try:
                    options = self.get_short_options(account_hash)
                except Exception as exc:  # noqa: BLE001 — same as above.
                    _log_positions_failure(exc)
            balance = CashBalance(account_type=account.get("type"), cash=_extract_cash(account))
            snapshots.append(AccountSnapshot(balance, options))
        return snapshots

    def get_short_options(self, account_hash: str) -> list[ShortOption]:
        """The options one account is short now. Everything else is dropped here.

        Raises ``ValueError`` when one cannot be read: leaving it out would overstate
        free cash.
        """
        options = (_short_option(p) for p in self._client.get_account_positions(account_hash))
        return [option for option in options if option]

    def get_account_hashes(self) -> list[str]:
        """The opaque id of each account. The account numbers are dropped here."""
        return [account["hashValue"] for account in self._client.get_account_numbers()]

    def get_transactions(self, account_hash: str, start: str, end: str) -> list[dict]:
        """Trades, deliveries and journaled positions: everything that can move a security."""
        return self._client.get_transactions(account_hash, start, end, TRANSACTION_TYPES)

    def get_holdings(self, account_hash: str) -> dict[str, Holding]:
        """What the account holds now, by Schwab's symbol. Everything else is dropped here."""
        return {
            position["instrument"]["symbol"]: _holding(position)
            for position in self._client.get_account_positions(account_hash)
        }


def _holding(position: dict) -> Holding:
    quantity = Decimal(str(position.get("longQuantity") or 0)) - Decimal(
        str(position.get("shortQuantity") or 0)
    )
    side = "averageLongPrice" if quantity > 0 else "averageShortPrice"
    average = position.get("averagePrice") or position.get(side)
    return Holding(
        quantity=quantity,
        average_price=abs(Decimal(str(average))) if average else None,
        is_option=position["instrument"].get("assetType") == "OPTION",
    )


def _short_option(position: dict) -> ShortOption | None:
    # Imported here because that module imports this one.
    from app.services.realized_pnl_schwab import _read_contract

    instrument = position.get("instrument") or {}
    contracts = int(position.get("shortQuantity") or 0)
    if instrument.get("assetType") != "OPTION" or contracts <= 0:
        return None
    contract = _read_contract(instrument)
    if contract is None or contract.expiration is None:
        raise ValueError("a short option position could not be read")
    average = position.get("averagePrice") or position.get("averageShortPrice")
    return ShortOption(
        ticker=contract.underlying,
        put_call=contract.put_call,
        strike=float(contract.strike),
        expiration=contract.expiration.isoformat(),
        contracts=contracts,
        average_price=abs(float(average)) if average else None,
    )


def _log_positions_failure(exc: Exception) -> None:
    logger.warning(
        "mcp.positions",
        extra={"event": "mcp.positions", "outcome": "failed", "error_class": type(exc).__name__},
    )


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
