"""Builds each MCP tool's response from the app's existing services (#480).

Most functions take a read-only session and only read. There are two
deliberate exceptions: ``set_rules`` takes a writable session and persists
edits to the ``rules_config`` app_settings row through the same Pydantic
validation and persistence path the web Settings page uses, and the watchlist
add / remove tools take a writable session and mutate the single ``watchlist``
table through the same persistence path the web UI uses.
"""

import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.mcp_server.readonly import (
    AccountSnapshot,
    ReadOnlySchwabClient,
    ShortOption,
    get_readonly_client,
    market_source,
)
from app.mcp_server.schemas import (
    CashAccountItem,
    CashResponse,
    ConnectionStatusResponse,
    JournalSync,
    OpenOptionItem,
    OpenOptionsResponse,
    PositionItem,
    PositionsResponse,
    RuleChange,
    RulesResponse,
    ScanCandidate,
    ScanResponse,
    ScanTickerResult,
    SchwabConnection,
    SchwabConnectionState,
    SchwabConnectionSummary,
    SetRulesResponse,
    TradeHistoryResponse,
    TradeItem,
    TradeStatus,
    WatchlistItem,
    WatchlistResponse,
)
from app.models.database import AppSetting, Position, Trade, WatchlistTicker
from app.models.schemas import (
    OptionScanRequest,
    RealizedPnlResponse,
    TradingReadinessResponse,
)
from app.routers.options import _resolve_scan_rules
from app.services import journal, realized_pnl_schwab
from app.services.alpha_vantage_client import count_calls
from app.services.dashboard import (
    QuoteView,
    _fetch_option_chains_parallel,
    _fetch_quotes_parallel,
)
from app.services.dashboard_legs import (
    OPTION_MULTIPLIER,
    TRADE_TYPE_TO_OPTION_TYPE,
    build_option_leg_index,
    compute_dte,
    derive_open_legs,
)
from app.services.journal_sync import read_sync_status
from app.services.earnings_dates import NextEarnings, list_overrides, resolve_next_earnings
from app.services.options_scanner import (
    NoExpirationsInWindowError,
    OptionScanner,
    evaluate_watchlist_gate,
)
from app.mcp_auth.config import public_url
from app.models.database import AppSetting
from app.services.quote_freshness import assess_quote
from app.services.rules_config import (
    RULES_CONFIG_KEY,
    RULES_CONFIG_SCHEMA_VERSION,
    RulesConfig,
    load_rules_config,
)
from app.services.schwab_client import SchwabClientError
from app.services.schwab_connection import (
    EXPIRING_SOON_HOURS,
    parse_iso,
    read_connection_facts,
)
from app.services.trading_health import get_trading_readiness
from app.services.watchlist import add_ticker, list_watchlist, normalize_ticker, remove_ticker

from pydantic import ValidationError

logger = logging.getLogger(__name__)

JOURNAL = "Regress journal"
WATCHLIST_SOURCE = "Regress watchlist"
MAX_TRADES = 500
MAX_SCAN_TICKERS = 20
# One watchlist entry per scanned ticker, so the cap matches the scan cap.
MAX_WATCHLIST_TICKERS = MAX_SCAN_TICKERS
SCAN_WORKERS = 4
_TICKER_RE = re.compile(r"[A-Z][A-Z0-9./-]{0,9}")

Strategy = Literal["cash_secured_put", "covered_call"]


class InvalidInputError(ValueError):
    """Bad tool input. The message is safe to show to the caller."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Schwab connection status ---

SCHWAB_CONNECTION_NAME = "Schwab"
_SETTINGS_PATH = "/settings"
_ISSUED_AT_UNKNOWN = (
    "not_recorded: Regress did not persist this timestamp on an earlier auth. "
    "Reconnect Schwab in Regress settings to record it."
)


def _reconnect_url() -> str:
    base = public_url()
    return f"{base}{_SETTINGS_PATH}" if base else _SETTINGS_PATH


def _schwab_status(expires_at: datetime | None) -> SchwabConnectionState:
    """Map an expiry to the four-state status enum (connected branch)."""
    if expires_at is None:
        return "ok"
    remaining = expires_at - datetime.now(timezone.utc)
    if remaining.total_seconds() <= 0:
        return "expired"
    if remaining <= timedelta(hours=EXPIRING_SOON_HOURS):
        return "expiring_soon"
    return "ok"


def _schwab_connection_summary(db: Session) -> SchwabConnectionSummary:
    """The compact block embedded in get_cash and get_positions."""
    facts = read_connection_facts(db)
    if not facts["configured"]:
        return SchwabConnectionSummary(
            status="not_connected",
            null_reasons={
                "expires_at": "not_connected: Schwab has not been set up in Regress."
            },
        )
    expires_dt = parse_iso(facts["expires_at"])
    status = _schwab_status(expires_dt)
    reasons: dict[str, str] = {}
    if expires_dt is None:
        reasons["expires_at"] = _ISSUED_AT_UNKNOWN
    return SchwabConnectionSummary(
        status=status,
        expires_at=expires_dt.isoformat() if expires_dt else None,
        null_reasons=reasons,
    )


def _journal_sync(db: Session) -> JournalSync:
    state = read_sync_status(db)
    if state["last_run_at"] is None:
        never = "never_run: the journal has not been synced from Schwab yet."
    else:
        never = "no_success: no sync has succeeded yet. See last_error."
    reasons = {name: never for name, value in state.items() if value is None}
    if state["last_run_at"] and state["last_error"] is None:
        reasons["last_error"] = "no_error: the last sync worked."
    if state["last_success_at"] and state["cursor_date"] is None:
        reasons["cursor_date"] = "nothing_read: the journal already has trades from today."
    return JournalSync(**state, null_reasons=reasons)


def get_connection_status(db: Session) -> ConnectionStatusResponse:
    facts = read_connection_facts(db)
    reconnect = _reconnect_url()
    if not facts["configured"]:
        not_connected_reason = "not_connected: Schwab has not been set up in Regress."
        connection = SchwabConnection(
            name=SCHWAB_CONNECTION_NAME,
            connected=False,
            status="not_connected",
            reconnect_url=reconnect,
            null_reasons={
                field: not_connected_reason
                for field in ("issued_at", "expires_at", "hours_remaining")
            },
        )
        return ConnectionStatusResponse(
            as_of=_now(),
            source="Regress Schwab connection state",
            notes=[
                "Schwab refresh tokens last 7 days per Schwab policy; after that, "
                "prices and cash stay null until the owner reconnects at reconnect_url."
            ],
            connections=[connection],
            journal_sync=_journal_sync(db),
        )

    issued_dt = parse_iso(facts["issued_at"])
    expires_dt = parse_iso(facts["expires_at"])
    status = _schwab_status(expires_dt)
    reasons: dict[str, str] = {}
    hours_remaining = None
    if issued_dt is None:
        reasons["issued_at"] = _ISSUED_AT_UNKNOWN
    if expires_dt is None:
        for field in ("expires_at", "hours_remaining"):
            reasons[field] = _ISSUED_AT_UNKNOWN
    else:
        delta = expires_dt - datetime.now(timezone.utc)
        hours_remaining = round(delta.total_seconds() / 3600, 1)
    connection = SchwabConnection(
        name=SCHWAB_CONNECTION_NAME,
        connected=True,
        status=status,
        issued_at=issued_dt.isoformat() if issued_dt else None,
        expires_at=expires_dt.isoformat() if expires_dt else None,
        hours_remaining=hours_remaining,
        reconnect_url=reconnect,
        null_reasons=reasons,
    )
    return ConnectionStatusResponse(
        as_of=_now(),
        source="Regress Schwab connection state",
        notes=[
            "Schwab refresh tokens last 7 days per Schwab policy; after that, "
            "prices and cash stay null until the owner reconnects at reconnect_url."
        ],
        connections=[connection],
        journal_sync=_journal_sync(db),
    )


# --- get_health_status ---


def get_health_status(db: Session) -> TradingReadinessResponse:
    return get_trading_readiness(db)


# --- get_realized_pnl ---


def get_realized_pnl(db: Session, year: Optional[int]) -> RealizedPnlResponse:
    try:
        return realized_pnl_schwab.get_realized_pnl(db, year)
    except realized_pnl_schwab.InvalidYearError as exc:
        raise InvalidInputError(str(exc)) from None


# --- Prices ---


def _null_price(name: str, reason: str) -> dict:
    """Return ``null_reasons`` entries for a price and everything that describes it."""
    return dict.fromkeys((name, f"{name}_as_of", "price_status", "quote_age_minutes"), reason)


def _price_fields(
    name: str,
    price: float | None,
    quote_time_ms: int | None,
    unavailable: str,
    now: datetime | None = None,
) -> dict:
    """Return a price with its quote time, age and status.

    An old price is still returned, marked ``last_session`` or ``stale``. It is null,
    with ``unavailable`` as the reason, only when there is no price at all.
    """
    if price is None:
        return {"null_reasons": _null_price(name, unavailable)}
    quote = assess_quote(quote_time_ms, now)
    fields: dict = {
        name: price,
        f"{name}_as_of": quote.quoted_at,
        "price_status": quote.price_status,
        "quote_age_minutes": None if quote.age_seconds is None else quote.age_seconds // 60,
        "null_reasons": {},
    }
    if quote.quoted_at is None:
        fields["null_reasons"] = _null_price(
            name, "quote_time_missing: Schwab sent no time for this price, so its age is unknown."
        )
        del fields["null_reasons"][name]
    return fields


# --- get_positions ---


def get_positions(db: Session) -> PositionsResponse:
    positions = journal.get_positions(db, status="open")
    client, feed_reason = get_readonly_client(db)
    views: dict[str, QuoteView] = {}
    if client is not None:
        _prices, views, _failed = _fetch_quotes_parallel(
            [p["ticker"] for p in positions], schwab_configured=True, db=db, client=client
        )

    items = []
    for position in positions:
        view = views.get(position["ticker"], QuoteView())
        price = _price_fields(
            "last_price",
            view.last,
            view.quote_time_ms,
            feed_reason or "quote_unavailable: Schwab returned no price.",
        )
        current_basis = position["current_shares_adjusted_basis"]
        if current_basis is None:
            price["null_reasons"]["current_shares_adjusted_basis"] = (
                "no_shares: no shares are held."
                if position["shares"] <= 0
                else "not_known: the journal's trades do not add up to the shares held."
            )
        items.append(
            PositionItem(
                ticker=position["ticker"],
                shares=position["shares"],
                broker_cost_basis=round(position["broker_cost_basis"], 2),
                premiums_collected=round(position["total_premiums"], 2),
                adjusted_cost_basis=round(position["adjusted_cost_basis"], 2),
                current_shares_adjusted_basis=(
                    None if current_basis is None else round(current_basis, 2)
                ),
                **price,
            )
        )
    items.sort(key=lambda item: item.ticker)
    return PositionsResponse(
        as_of=_now(),
        source=f"{JOURNAL}; prices: {market_source()}",
        positions=items,
        schwab_connection=_schwab_connection_summary(db),
    )


# --- get_open_options ---


# (ticker, "put" | "call", strike, expiration). BRK/B and BRK.B are the same stock.
_Contract = tuple[str, str, float, str]


def _contract(ticker: str, put_call: str, strike: float, expiration: str) -> _Contract:
    return (ticker.replace("/", "."), put_call, round(float(strike), 4), str(expiration)[:10])


def _short_contracts(options: list[ShortOption]) -> Counter[_Contract]:
    held: Counter[_Contract] = Counter()
    for option in options:
        key = _contract(option.ticker, option.put_call, option.strike, option.expiration)
        held[key] += option.contracts
    return held


def _journal_contracts(positions: list[dict]) -> Counter[_Contract]:
    held: Counter[_Contract] = Counter()
    for position in positions:
        for trade in position["trades"]:
            put_call = TRADE_TYPE_TO_OPTION_TYPE.get(trade["trade_type"])
            if put_call and not trade["closed_at"]:
                key = _contract(
                    position["ticker"], put_call, trade["strike"], trade["expiration"]
                )
                held[key] += trade["quantity"]
    return held


def _sync_note(
    db: Session, journal_held: Counter[_Contract], schwab_held: Counter[_Contract]
) -> list[str]:
    """One note when the journal and Schwab disagree about the open short options."""

    def describe(contracts: Counter[_Contract]) -> str:
        names = ", ".join(
            f"{count}x {ticker} {expiration} ${strike:g} {put_call}"
            for (ticker, put_call, strike, expiration), count in sorted(contracts.items())
        )
        return f"{contracts.total()} short option(s) ({names})"

    missing, extra = schwab_held - journal_held, journal_held - schwab_held
    found = []
    if missing:
        found.append(f"Schwab shows {describe(missing)} the journal does not")
    if extra:
        found.append(f"the journal shows {describe(extra)} Schwab does not")
    if not found:
        return []
    last = read_sync_status(db)["last_success_at"] or "never"
    return [f"journal_out_of_sync: {'; '.join(found)}. Last journal sync: {last}."]


def _live_short_options(client) -> tuple[list[ShortOption] | None, str | None]:
    """Every account's short options at Schwab now, or ``(None, reason)``."""
    if not isinstance(client, ReadOnlySchwabClient):
        return None, "not_available: the synthetic QA feed has no option positions."
    try:
        hashes = client.get_account_hashes()
        return [o for account in hashes for o in client.get_short_options(account)], None
    except Exception as exc:  # noqa: BLE001 — the journal's options are still worth returning.
        logger.warning(
            "mcp.positions",
            extra={
                "event": "mcp.positions",
                "outcome": "failed",
                "error_class": type(exc).__name__,
            },
        )
        return None, "positions_unavailable: Schwab did not return positions. Try again later."


def _schwab_only(
    options: list[ShortOption], journal_held: Counter[_Contract]
) -> list[dict]:
    """Schwab's contracts the journal lacks, shaped like the journal's positions."""
    known = Counter(journal_held)
    rows = []
    for option in options:
        key = _contract(option.ticker, option.put_call, option.strike, option.expiration)
        covered = min(known[key], option.contracts)
        known[key] -= covered
        if option.contracts > covered:
            trade = {
                "id": None,
                "trade_type": f"sell_{option.put_call}",
                "strike": option.strike,
                "expiration": option.expiration,
                "premium": option.average_price,
                "quantity": option.contracts - covered,
                "closed_at": None,
            }
            rows.append({"id": None, "ticker": option.ticker, "shares": 0, "trades": [trade]})
    return rows


def _open_option(
    leg: dict,
    feed_reason: str | None,
    fetched: bool,
    opened_at: str | None,
    at_schwab: bool | None,
    not_checked: str | None,
) -> OpenOptionItem:
    premium, mark = leg["premium"], leg["current_mid"]
    if leg["dte"] < 0:
        # An expired contract has no price, whatever a chain might still show.
        mark = None
        unavailable = "expired: this contract is past expiration but still open in the journal."
    else:
        unavailable = feed_reason or (
            "no_mark: Schwab has no price for this contract."
            if fetched
            else "chain_unavailable: the option chain could not be loaded."
        )
    price = _price_fields("current_price", mark, leg["quote_time_ms"], unavailable)
    reasons = price["null_reasons"]

    captured = leg["profit_target_status"]["captured_pct"] if mark is not None else None
    if captured is None:
        reasons["percent_of_max_profit_captured"] = reasons.get(
            "current_price", "no_credit: no premium was received to measure against."
        )
    in_journal = leg["id"] is not None
    if not in_journal:
        reasons["opened_at"] = "not_in_journal: Schwab's positions do not say when it was sold."
    if premium is None:
        for name in ("premium_received_per_share", "premium_received_total"):
            reasons[name] = "missing: Schwab sent no average price for this position."
    if at_schwab is None:
        reasons["at_schwab"] = not_checked
    return OpenOptionItem(
        source="journal" if in_journal else "schwab_position",
        at_schwab=at_schwab,
        opened_at=opened_at,
        ticker=leg["ticker"],
        put_or_call=leg["type"],
        strike=leg["strike"],
        expiration=str(leg["expiration"])[:10],
        contracts=leg["quantity"],
        premium_received_per_share=premium,
        premium_received_total=(
            None
            if premium is None
            else round(premium * OPTION_MULTIPLIER * leg["quantity"], 2)
        ),
        percent_of_max_profit_captured=None if captured is None else round(captured * 100, 2),
        **price,
    )


def get_open_options(db: Session) -> OpenOptionsResponse:
    positions = journal.get_positions(db, status="open")
    client, feed_reason = get_readonly_client(db)
    held, not_checked = (
        (None, feed_reason) if client is None else _live_short_options(client)
    )
    journal_held = _journal_contracts(positions)
    notes = [
        "Each option price is that contract's own last quote, so a thinly traded contract "
        "can be older than its stock. Check price_status and quote_age_minutes."
    ]
    if held is None:
        unmatched: Counter[_Contract] = Counter()
        notes.append(
            "journal_only: Schwab's positions could not be checked, so an option sold since "
            "the last journal sync can be missing."
        )
    else:
        unmatched = _short_contracts(held)
        notes += _sync_note(db, journal_held, unmatched)
        positions = [*positions, *_schwab_only(held, journal_held)]

    opened_at = {t["id"]: t["opened_at"] for p in positions for t in p["trades"] if t["id"]}
    tickers = {p["ticker"] for p in positions if _journal_contracts([p])}
    chains: dict[str, dict] = {}
    if client is not None:
        chains, _failed = _fetch_option_chains_parallel(
            tickers, schwab_configured=True, db=db, client=client
        )
    options = []
    for leg in derive_open_legs(positions, {}, option_marks=build_option_leg_index(chains)):
        at_schwab = None
        if held is not None:
            key = _contract(leg["ticker"], leg["type"], leg["strike"], leg["expiration"])
            at_schwab = leg["id"] is None or unmatched[key] >= leg["quantity"]
            if leg["id"] is not None:
                unmatched[key] -= min(unmatched[key], leg["quantity"])
        options.append(
            _open_option(
                leg,
                feed_reason,
                leg["ticker"] in chains,
                opened_at.get(leg["id"]),
                at_schwab,
                not_checked,
            )
        )
    return OpenOptionsResponse(
        as_of=_now(),
        source=f"{JOURNAL}{'' if held is None else ' and Schwab positions'}; "
        f"prices: {market_source()}",
        notes=notes,
        options=options,
    )


# --- get_cash ---


def _live_accounts(db: Session) -> tuple[list[AccountSnapshot], str | None]:
    """Read balances and short options from Schwab now. Returns ``([], reason)`` when that fails."""
    client, reason = get_readonly_client(db)
    if reason:
        return [], reason
    if not isinstance(client, ReadOnlySchwabClient):
        return [], "not_available: the synthetic QA feed has no account balances."
    try:
        accounts = client.get_account_snapshots()
    except Exception as exc:  # noqa: BLE001 — the secured total is still worth returning.
        logger.warning(
            "mcp.balances",
            extra={
                "event": "mcp.balances",
                "outcome": "failed",
                "error_class": type(exc).__name__,
            },
        )
        return [], "balances_unavailable: Schwab did not return balances. Try again later."
    if not accounts:
        return [], "no_accounts: Schwab returned no accounts."
    return accounts, None


def _cash_securing(contracts: Counter[_Contract]) -> tuple[float, int]:
    """``(cash securing the puts, how many expired puts were left out)``."""
    secured, expired = 0.0, 0
    for (_ticker, put_call, strike, expiration), count in contracts.items():
        if put_call != "put":
            continue
        if compute_dte(expiration) < 0:
            expired += count
        else:
            secured += strike * OPTION_MULTIPLIER * count
    return round(secured, 2), expired


def get_cash(db: Session) -> CashResponse:
    notes = [
        "Cash balances include the cash securing puts. Free cash is the balance less that cash.",
        "Every short put is treated as fully cash-secured, even in a margin account.",
    ]
    journal_held = _journal_contracts(journal.get_positions(db, status="open"))
    snapshots, unavailable = _live_accounts(db)
    balances_as_of = _now()
    live = bool(snapshots) and all(s.short_options is not None for s in snapshots)
    if live:
        schwab_held = _short_contracts([o for s in snapshots for o in s.short_options])
        secured, expired = _cash_securing(schwab_held)
        notes += _sync_note(db, journal_held, schwab_held)
    else:
        secured, expired = _cash_securing(journal_held)
        notes.append(
            "journal_only: Schwab's positions could not be read, so the cash securing puts "
            "comes from the journal. A put sold since the last journal sync is not counted, "
            "and free cash would then be too high."
        )
    if expired:
        where = "at Schwab" if live else "in the journal"
        notes.append(f"Left out {expired} expired put(s) still open {where}.")
    common: dict = {
        "as_of": _now(),
        "source": f"{'Schwab positions' if live else JOURNAL}; balances: Schwab, read live",
        "notes": notes,
        "cash_securing_puts_source": "schwab_positions" if live else "journal",
        "total_cash_securing_puts": secured,
        "schwab_connection": _schwab_connection_summary(db),
    }
    if unavailable:
        return CashResponse(
            **common,
            accounts=[],
            null_reasons=dict.fromkeys(
                ("balances_as_of", "total_cash_balance", "total_free_cash"), unavailable
            ),
        )

    accounts = []
    for number, snapshot in enumerate(snapshots, start=1):
        cash, reasons = snapshot.balance.cash, {}
        account_secured = free = None
        if cash is None:
            reasons["cash_balance"] = "missing: Schwab did not report cash for this account."
            reasons["free_cash"] = reasons["cash_balance"]
        if snapshot.short_options is None:
            reasons["cash_securing_puts"] = reasons["free_cash"] = (
                "positions_unavailable: Schwab did not return this account's positions, and "
                "the journal does not record which account a put is in."
            )
        else:
            account_secured, _ = _cash_securing(_short_contracts(snapshot.short_options))
            if cash is not None:
                free = round(cash - account_secured, 2)
        if snapshot.balance.account_type is None:
            reasons["account_type"] = "missing: Schwab did not report an account type."
        accounts.append(
            CashAccountItem(
                account=f"Account {number}",
                account_type=snapshot.balance.account_type,
                cash_balance=cash,
                cash_securing_puts=account_secured,
                free_cash=free,
                null_reasons=reasons,
            )
        )

    if any(account.cash_balance is None for account in accounts):
        reason = "missing: at least one account has no cash balance."
        totals: dict = {
            "null_reasons": {"total_cash_balance": reason, "total_free_cash": reason}
        }
    else:
        total = round(sum(account.cash_balance for account in accounts), 2)
        totals = {"total_cash_balance": total, "total_free_cash": round(total - secured, 2)}
    return CashResponse(**common, balances_as_of=balances_as_of, accounts=accounts, **totals)


# --- get_trade_history ---


_STOCK_TYPES = ("buy_stock", "sell_stock")
_ASSIGNED = ("assignment", "called_away")
_CLOSING_TYPES = ("buy_put_close", "buy_call_close", "expired", "sell_stock")


def _trade_status(trade: Trade) -> TradeStatus:
    if trade.trade_type in _ASSIGNED or trade.close_reason in ("assigned", "called_away"):
        return "assigned"
    if trade.close_reason == "rolled":
        return "rolled"
    if trade.closed_at or trade.trade_type in _CLOSING_TYPES:
        return "closed"
    return "opened"


def _trade_item(trade: Trade, ticker: str) -> TradeItem:
    reasons: dict[str, str] = {}
    is_stock = trade.trade_type in _STOCK_TYPES
    if is_stock:
        for name in ("strike", "expiration", "premium_per_share"):
            reasons[name] = "not_applicable: this is a stock trade."
        if trade.unit_amount is None:
            reasons["share_price"] = "missing: the journal has no price for this trade."
    else:
        reasons["share_price"] = "not_applicable: this is an option trade."
    if not trade.closed_at:
        reasons["closed_at"] = "not_recorded: the journal has no close date for this row."
    if not trade.close_reason:
        reasons["close_reason"] = "not_recorded: the journal has no close reason for this row."
    return TradeItem(
        ticker=ticker,
        trade_type=trade.trade_type,
        status=_trade_status(trade),
        strike=None if is_stock else trade.strike,
        expiration=None if is_stock else trade.expiration,
        quantity=trade.quantity,
        premium_per_share=None if is_stock else trade.premium,
        share_price=trade.unit_amount if is_stock else None,
        fees=trade.fees,
        opened_at=trade.opened_at,
        closed_at=trade.closed_at or None,
        close_reason=trade.close_reason or None,
        null_reasons=reasons,
    )


def get_trade_history(
    db: Session,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    status: Optional[TradeStatus] = None,
) -> TradeHistoryResponse:
    if start_date and end_date and start_date > end_date:
        raise InvalidInputError("start_date must not be after end_date.")

    def in_range(column):
        day = func.substr(column, 1, 10)
        bounds = [column.is_not(None)]
        if start_date:
            bounds.append(day >= start_date.isoformat())
        if end_date:
            bounds.append(day <= end_date.isoformat())
        return and_(*bounds)

    rows = (
        db.query(Trade, Position.ticker)
        .join(Position, Trade.position_id == Position.id)
        .filter(
            Trade.trade_type != "dividend",
            or_(in_range(Trade.opened_at), in_range(Trade.closed_at)),
        )
        .order_by(Trade.opened_at.desc(), Trade.id)
        .all()
    )
    matching = [
        (trade, ticker) for trade, ticker in rows if status in (None, _trade_status(trade))
    ]
    reasons = {}
    if start_date is None:
        reasons["start_date"] = "not_requested: no start date was given."
    if end_date is None:
        reasons["end_date"] = "not_requested: no end date was given."
    return TradeHistoryResponse(
        as_of=_now(),
        source=JOURNAL,
        notes=[
            "A trade is included when it was opened or closed inside the date range. "
            "Dividends are left out.",
            "A roll shows as rolled only when the journal records it that way. Otherwise it "
            "appears as a close and a new open.",
        ],
        start_date=start_date.isoformat() if start_date else None,
        end_date=end_date.isoformat() if end_date else None,
        total_matching=len(matching),
        truncated=len(matching) > MAX_TRADES,
        trades=[_trade_item(trade, ticker) for trade, ticker in matching[:MAX_TRADES]],
        null_reasons=reasons,
    )


# --- scan_option_chain ---

# The scan request's name for each saved rule it applies, in ``get_rules`` terms.
_SCAN_RULES = {
    "entry.dte_range.min": "min_dte",
    "entry.dte_range.max": "max_dte",
    "entry.min_monthly_return_pct": "min_return_pct",
    "entry.earnings_buffer_days": "exclude_earnings_dte",
    "universe.min_open_interest": "min_open_interest",
    "universe.max_bid_ask_spread_pct": "max_bid_ask_spread_pct",
}
_COVERED_CALL_RULES = {
    "entry.delta_range_cc.min": "min_delta",
    "entry.delta_range_cc.max": "max_delta",
    "entry.min_call_distance_pct": "min_call_distance_pct",
    "entry.min_call_distance_from_cost_basis_pct": "min_call_distance_from_cost_basis_pct",
}
_CASH_SECURED_PUT_RULES = {
    "entry.delta_range_csp.min": "min_delta",
    "entry.delta_range_csp.max": "max_delta",
}
# Checks that are part of the scan itself, with no saved setting.
_BUILT_IN_SCAN_CHECKS = [
    "watchlist: cash-secured puts are scanned only for tickers on the Regress watchlist. "
    "Covered calls scan every stock you hold 100+ shares of; the watchlist is only for put "
    "candidates.",
    "itm_put: a put strike above the stock price is rejected.",
    "zero_bid: a contract nobody is bidding on is rejected.",
]
_NOT_ENFORCED = {
    "universe.min_iv_rank": (
        "Not applied: Regress has no source for IV rank, so no strike is rejected for it."
    )
}
# ``fails_10pct_rule`` dates from when the rule was always 10%. It is a saved setting now.
_REJECTION_NAMES = {"fails_10pct_rule": "below_min_call_distance"}

_EARNINGS_SOURCE_NAMES = {
    "alpha_vantage_calendar": "Alpha Vantage calendar",
    "nasdaq": "Nasdaq",
    "projected_from_history": "Alpha Vantage report history",
}


def _missed_earnings_sources(earnings: NextEarnings) -> str | None:
    """Why the better sources gave no date, even when another one did."""
    if not earnings.misses:
        return None
    reasons = [
        # The first reason leads with its code, like every other null reason.
        f"{reason}." if n == 0 else f"{_EARNINGS_SOURCE_NAMES[source]}: {reason}."
        for n, (source, reason) in enumerate(earnings.misses.items())
    ]
    if earnings.date is None:
        reasons.append("Strikes near earnings were not filtered out.")
    else:
        reasons.append(f"The date shown is from: {_EARNINGS_SOURCE_NAMES[earnings.source]}.")
    return " ".join(reasons)


@dataclass(frozen=True)
class ScanFilters:
    """Caller overrides. ``None`` means use the saved rule."""

    min_dte: Optional[int] = None
    max_dte: Optional[int] = None
    min_delta: Optional[float] = None
    max_delta: Optional[float] = None
    min_return_pct: Optional[float] = None
    min_open_interest: Optional[int] = None
    max_bid_ask_spread_pct: Optional[float] = None


def _clean_tickers(tickers: list[str]) -> list[str]:
    cleaned = list(dict.fromkeys(ticker.strip().upper() for ticker in tickers))
    if len(cleaned) > MAX_SCAN_TICKERS:
        raise InvalidInputError(f"Scan at most {MAX_SCAN_TICKERS} tickers at a time.")
    if not all(_TICKER_RE.fullmatch(ticker) for ticker in cleaned):
        raise InvalidInputError("One of the tickers is not valid.")
    return cleaned


def _not_scanned(
    ticker: str, reason: str, scan_reason: str | None = None, **fields
) -> ScanTickerResult:
    """``scan_reason`` is set when the ticker qualified but still could not be scanned."""
    return ScanTickerResult(
        ticker=ticker,
        status="not_scanned",
        scan_reason=scan_reason,
        null_reasons={
            **({} if scan_reason else {"scan_reason": reason}),
            **_null_price("current_price", reason),
            "scanned_at": reason,
            "next_earnings_date": reason,
            "next_earnings_date_note": reason,
            "next_earnings_date_source": reason,
            "cost_basis_per_share": reason,
        },
        **fields,
    )


def _no_expirations(error: NoExpirationsInWindowError, scan_reason: str) -> ScanTickerResult:
    return _not_scanned(
        error.ticker,
        f"no_expirations_in_window: {error.explanation}",
        scan_reason,
        nearest_expirations=[vars(expiration) for expiration in error.nearest],
    )


def _held_shares(positions: list[dict]) -> dict[str, int]:
    """Shares held by ticker, added up over every open position that has any."""
    held: Counter[str] = Counter()
    for position in positions:
        if position["shares"] > 0:
            held[position["ticker"].upper()] += position["shares"]
    return dict(held)


def _basis_per_share(positions: list[dict], ticker: str) -> float | None:
    """Broker basis per share, the same figure the app's own covered-call links use."""
    held = [p for p in positions if p["ticker"].upper() == ticker and p["shares"] > 0]
    shares = sum(p["shares"] for p in held)
    return round(sum(p["broker_cost_basis"] for p in held) / shares, 4) if shares else None


def _eligibility(
    ticker: str, strategy: Strategy, watchlist: list[str], held: dict[str, int]
) -> tuple[str | None, str | None]:
    """Return ``(scan_reason, None)`` when a ticker qualifies, else ``(None, why not)``."""
    if strategy == "cash_secured_put":
        gate = evaluate_watchlist_gate(ticker, watchlist)
        return ("watchlist", None) if gate.allowed else (None, f"not_on_watchlist: {gate.reason}")
    shares = held.get(ticker, 0)
    if shares >= OPTION_MULTIPLIER:
        return f"held_shares: {shares} shares held", None
    if shares:
        return None, (
            f"insufficient_shares: you hold {shares} {'share' if shares == 1 else 'shares'}; "
            f"a covered call needs {OPTION_MULTIPLIER}."
        )
    return None, "not_held: the journal shows no open position with shares of this stock."


def _candidate(strike) -> ScanCandidate:
    reasons: dict[str, str] = {}
    if strike.delta is None:
        reasons["delta"] = "missing: no delta is available, so the delta filter was not applied."
        reasons["delta_source"] = reasons["delta"]
    if strike.breakeven is None:
        reasons["breakeven"] = "not_applicable: only reported for cash-secured puts."
    if strike.mid <= 0:
        reasons["spread_percent"] = "missing: there is no mid price to measure against."
    return ScanCandidate(
        rank=strike.rank,
        strike=strike.strike,
        expiration=strike.expiration,
        days_to_expiration=strike.dte,
        bid=strike.bid,
        ask=strike.ask,
        mid=strike.mid,
        spread_percent=(
            round((strike.ask - strike.bid) / strike.mid * 100, 2) if strike.mid > 0 else None
        ),
        delta=strike.delta,
        delta_source=None if strike.delta is None else strike.greeks_source,
        open_interest=strike.open_interest,
        volume=strike.volume,
        premium_per_contract=strike.premium_per_contract,
        return_percent=strike.return_on_capital_pct,
        monthly_return_percent=strike.monthly_return_pct,
        annualized_return_percent=strike.annualized_return_pct,
        distance_from_price_percent=strike.distance_from_price_pct,
        breakeven=strike.breakeven,
        null_reasons=reasons,
    )


def _scan_one(
    client,
    request: OptionScanRequest,
    scan_reason: str,
    earnings_override: str | None,
    started_at: datetime,
) -> ScanTickerResult:
    earnings = resolve_next_earnings(request.ticker, earnings_override, asked_at=started_at)
    scanner = OptionScanner(client=client, earnings_lookup=lambda _ticker: earnings.date)
    try:
        result = scanner.scan(request)
        if result["nearest_expirations"]:
            raise NoExpirationsInWindowError(
                request.ticker, request.min_dte, request.max_dte, result["nearest_expirations"]
            )
    except NoExpirationsInWindowError as exc:
        return _no_expirations(exc, scan_reason)
    except Exception as exc:  # noqa: BLE001 — one bad ticker must not fail the rest.
        logger.warning(
            "mcp.scan_ticker",
            extra={
                "event": "mcp.scan_ticker",
                "outcome": "failed",
                "error_class": type(exc).__name__,
            },
        )
        # The scanner wraps Schwab's error in its own, so name the one underneath.
        cause = type(exc.__cause__ or exc).__name__
        return _not_scanned(
            request.ticker,
            f"scan_failed: {cause} while loading the option chain.",
            scan_reason,
        )
    price = _price_fields(
        "current_price",
        result["current_price"],
        result["quote_time_ms"],
        "quote_unavailable: Schwab returned no price.",
    )
    reasons = price["null_reasons"]
    if missed := _missed_earnings_sources(earnings):
        reasons["next_earnings_date"] = missed
    if earnings.source is None:
        reasons["next_earnings_date_source"] = "not_available: no source gave a date."
    if request.cost_basis is None:
        reasons["cost_basis_per_share"] = "not_applicable: only used for covered calls."
    return ScanTickerResult(
        ticker=request.ticker,
        status="scanned",
        scan_reason=scan_reason,
        scanned_at=result["scan_time"],
        next_earnings_date=earnings.date,
        next_earnings_date_status=earnings.status,
        next_earnings_date_source=earnings.source,
        next_earnings_date_note=earnings.note,
        earnings_sources_tried=earnings.sources_tried,
        expirations_near_earnings=result["near_earnings_expirations"],
        cost_basis_per_share=request.cost_basis,
        candidates=[_candidate(strike) for strike in result["recommendations"]],
        rejection_counts=Counter(
            _REJECTION_NAMES.get(name, name)
            for rejected in result["rejected"]
            for name in (reason.split(":")[0] for reason in rejected.rejection_reasons)
        ),
        **price,
    )


def scan_option_chain(
    db: Session, tickers: list[str] | None, strategy: Strategy, filters: ScanFilters
) -> ScanResponse:
    symbols = _clean_tickers(tickers or [])
    if strategy == "cash_secured_put" and not symbols:
        raise InvalidInputError(
            "Give at least one ticker. Only covered_call can be scanned without tickers."
        )
    rules = load_rules_config(db)
    watchlist = list_watchlist(db)
    overrides = list_overrides(db)
    client, feed_reason = get_readonly_client(db)
    # The same open positions ``get_positions`` reports.
    positions = journal.get_positions(db, status="open") if strategy == "covered_call" else []
    held = _held_shares(positions)
    if strategy == "covered_call":
        notes = [
            "Covered calls scan every stock you hold 100+ shares of; the watchlist is only for "
            "put candidates."
        ]
        source = "rules, shares held and cost basis: Regress"
    else:
        notes = ["Cash-secured puts are scanned only for tickers on your Regress watchlist."]
        source = "rules and watchlist: Regress"
    if not symbols:
        eligible = sorted(t for t, shares in held.items() if shares >= OPTION_MULTIPLIER)
        symbols = eligible[:MAX_SCAN_TICKERS]
        if not eligible:
            notes.append("You hold no stock with 100 or more shares, so nothing was scanned.")
        elif len(eligible) > len(symbols):
            notes.append(
                f"You hold {len(eligible)} stocks with 100+ shares. Only the first "
                f"{len(symbols)} alphabetically were scanned; give tickers to scan the others: "
                f"{', '.join(eligible[MAX_SCAN_TICKERS:])}."
            )

    def build_request(ticker: str, cost_basis: float | None) -> OptionScanRequest:
        request = OptionScanRequest(
            ticker=ticker,
            strategy=strategy,
            cost_basis=cost_basis,
            # The scanner insists on a figure but only uses it to size a trade,
            # and sizes are not part of this response.
            capital_available=1.0,
            **vars(filters),
        )
        _resolve_scan_rules(request, rules)
        return request

    # Only its filters are read, so the ticker does not matter.
    template = build_request("", None)
    if template.min_dte > template.max_dte or template.min_delta > template.max_delta:
        raise InvalidInputError(
            "A minimum is above its maximum. Any limit you leave out comes from your saved rules."
        )

    results: dict[str, ScanTickerResult] = {}
    requests: list[tuple[OptionScanRequest, str]] = []
    for ticker in symbols:
        scan_reason, blocked = _eligibility(ticker, strategy, watchlist, held)
        basis = _basis_per_share(positions, ticker)
        if scan_reason is None:
            results[ticker] = _not_scanned(ticker, blocked)
        elif feed_reason:
            results[ticker] = _not_scanned(ticker, feed_reason, scan_reason)
        elif strategy == "covered_call" and not basis:
            results[ticker] = _not_scanned(
                ticker,
                "no_cost_basis: the journal has no cost basis for these shares.",
                scan_reason,
            )
        else:
            requests.append((build_request(ticker, basis), scan_reason))

    if requests:
        started_at = datetime.now(timezone.utc)
        with count_calls() as av_calls, ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
            scans = [
                # A copied context, so that the worker's calls are counted too.
                pool.submit(
                    copy_context().run,
                    _scan_one,
                    client,
                    request,
                    scan_reason,
                    overrides.get(request.ticker),
                    started_at,
                )
                for request, scan_reason in requests
            ]
            for scan in scans:
                result = scan.result()
                results[result.ticker] = result
        logger.debug(
            "Alpha Vantage HTTP calls in this scan: %d",
            av_calls.value,
            extra={"event": "provider_call", "provider": "alpha_vantage"},
        )

    names = _SCAN_RULES | (
        _COVERED_CALL_RULES if strategy == "covered_call" else _CASH_SECURED_PUT_RULES
    )
    return ScanResponse(
        as_of=_now(),
        source=f"{market_source()}; {source}",
        notes=notes,
        strategy=strategy,
        filters={rule: getattr(template, name) for rule, name in names.items()},
        rules_not_applied=_NOT_ENFORCED,
        results=[results[ticker] for ticker in symbols],
    )


# --- get_rules ---


def get_rules(db: Session) -> RulesResponse:
    rules = load_rules_config(db)
    # This rule can hold a masked account number, which never leaves the app.
    account_hidden = rules.position.sizing_cap_account not in (None, "", "sum")
    if account_hidden:
        position = rules.position.model_copy(update={"sizing_cap_account": None})
        rules = rules.model_copy(update={"position": position})
    reasons = {
        f"rules.{group}.{name}": "not_set: this limit is turned off."
        for group, fields in rules.model_dump().items()
        if isinstance(fields, dict)
        for name, value in fields.items()
        if value is None
    }
    if "rules.position.sizing_cap_account" in reasons:
        reasons["rules.position.sizing_cap_account"] = (
            "hidden: one specific account is selected, and account numbers are never returned."
            if account_hidden
            else "not_set: the first Schwab account is used."
        )
    return RulesResponse(
        as_of=_now(),
        source="Regress trading rules (saved settings, with defaults for anything unset)",
        rules=rules,
        rules_not_applied=_NOT_ENFORCED,
        built_in_scan_checks=_BUILT_IN_SCAN_CHECKS,
        null_reasons=reasons,
    )


# --- Watchlist tools ---


def _watchlist_response(db: Session) -> WatchlistResponse:
    rows = (
        db.query(WatchlistTicker)
        .order_by(WatchlistTicker.added_at, WatchlistTicker.ticker)
        .all()
    )
    tickers = [WatchlistItem(ticker=row.ticker, added_at=row.added_at) for row in rows]
    return WatchlistResponse(
        as_of=_now(),
        source=WATCHLIST_SOURCE,
        count=len(tickers),
        max_tickers=MAX_WATCHLIST_TICKERS,
        tickers=tickers,
    )


def get_watchlist(db: Session) -> WatchlistResponse:
    return _watchlist_response(db)


def _clean_watchlist_ticker(raw: str) -> str:
    ticker = normalize_ticker(raw)
    if not ticker:
        raise InvalidInputError("Give a ticker.")
    if not _TICKER_RE.fullmatch(ticker):
        raise InvalidInputError(f"{ticker} is not a valid ticker symbol.")
    return ticker


def _validate_optionable(db: Session, ticker: str) -> None:
    """Confirm Schwab lists an option chain for ``ticker``. Raises on refusal."""
    client, reason = get_readonly_client(db)
    if client is None:
        raise InvalidInputError(
            reason
            or "schwab_unavailable: Schwab market data is not available. "
            "Reconnect Schwab in Regress settings and try again."
        )
    if not isinstance(client, ReadOnlySchwabClient):
        # QA stub feed. It has no universe of optionable symbols, so do not
        # second-guess the caller: any syntactically valid ticker is accepted.
        return
    try:
        chain = client.get_option_chain(ticker, contract_type="ALL")
    except SchwabClientError:
        raise InvalidInputError(
            f"{ticker} is not a tradable optionable symbol on Schwab."
        ) from None
    except Exception as exc:  # noqa: BLE001 — a transient failure is not a refusal.
        logger.warning(
            "mcp.watchlist_validate",
            extra={
                "event": "mcp.watchlist_validate",
                "outcome": "failed",
                "error_class": type(exc).__name__,
            },
        )
        raise InvalidInputError(
            "Could not validate the ticker with Schwab right now. Try again later."
        ) from None
    if not (chain.get("callExpDateMap") or chain.get("putExpDateMap")):
        raise InvalidInputError(
            f"{ticker} has no option chain on Schwab, so it is not optionable."
        )


def add_to_watchlist(db: Session, raw_ticker: str) -> WatchlistResponse:
    """Normalize, validate, and add ``raw_ticker`` to the watchlist.

    Reuses the same persistence path as the web UI (:func:`add_ticker`) so
    the watchlist row the MCP tool writes is identical to one the UI writes.
    """
    ticker = _clean_watchlist_ticker(raw_ticker)
    current = list_watchlist(db)
    if ticker in current:
        raise InvalidInputError(f"{ticker} is already on the watchlist.")
    if len(current) >= MAX_WATCHLIST_TICKERS:
        raise InvalidInputError(
            f"The watchlist already has {MAX_WATCHLIST_TICKERS} tickers, "
            "which is the scan cap. Remove one first."
        )
    _validate_optionable(db, ticker)
    add_ticker(db, ticker)
    return _watchlist_response(db)


def remove_from_watchlist(db: Session, raw_ticker: str) -> WatchlistResponse:
    """Normalize and remove ``raw_ticker`` from the watchlist.

    Reuses the same persistence path as the web UI (:func:`remove_ticker`).
    Only the ``watchlist`` row is touched; positions, trades and journal
    entries for that ticker are never read or changed.
    """
    ticker = _clean_watchlist_ticker(raw_ticker)
    if ticker not in list_watchlist(db):
        raise InvalidInputError(f"{ticker} is not on the watchlist.")
    remove_ticker(db, ticker)
    return _watchlist_response(db)


# --- set_rules ---

# The five nested-group names set_rules accepts as the first segment of any
# dotted path. ``schema_version`` is deliberately excluded — it is restamped on
# save, never set by a caller.
_RULE_GROUPS = ("universe", "entry", "position", "risk", "management")

# Rule paths whose value may be set to null to turn the limit off. Mirrors the
# Optional fields on the five group models in services/rules_config.py.
_NULLABLE_RULE_PATHS = frozenset(
    {
        "universe.min_iv_percentile",
        "position.sizing_cap_account",
        "position.max_open_positions",
        "risk.hard_max_loss_pct",
        "risk.max_consecutive_rolls",
    }
)


def _validate_updates_shape(updates: dict) -> None:
    """Pre-validate caller input before any merge.

    Rejects an empty payload, non-string keys, unknown top-level groups and
    null values on required fields, so clear field-level errors are reported
    before Pydantic sees the merged document.
    """
    if not isinstance(updates, dict) or not updates:
        raise InvalidInputError("Give at least one rule path to update.")
    errors: list[str] = []
    seen: set[str] = set()
    for raw_path, value in updates.items():
        if not isinstance(raw_path, str) or not raw_path.strip():
            errors.append("Every update key must be a non-empty dotted rule path.")
            continue
        path = raw_path.strip()
        if path in seen:
            errors.append(f"{path}: this path appears more than once.")
            continue
        seen.add(path)
        parts = path.split(".")
        if len(parts) < 2 or any(not part for part in parts):
            errors.append(f"{path}: not a dotted rule path (e.g. 'entry.min_monthly_return_pct').")
            continue
        if parts[0] not in _RULE_GROUPS:
            errors.append(
                f"{path}: unknown rule group '{parts[0]}'. "
                f"Use one of: {', '.join(_RULE_GROUPS)}."
            )
            continue
        if value is None and path not in _NULLABLE_RULE_PATHS:
            errors.append(
                f"{path}: this rule is required and cannot be set to null. "
                "Only optional limits can be turned off."
            )
    if errors:
        raise InvalidInputError("Invalid update: " + " ".join(errors))


def _apply_update(merged: dict, path: str, value) -> None:
    """Set the leaf at ``path`` to ``value``, creating empty dicts as needed.

    The walk fails fast when a mid-path segment holds a non-dict value — that
    means the caller named a leaf as if it were a group, and we want the
    Pydantic validator (not a KeyError) to surface the mistake.
    """
    parts = path.split(".")
    node = merged
    for part in parts[:-1]:
        existing = node.get(part)
        if not isinstance(existing, dict):
            # Replace with an empty dict so Pydantic can reject the shape with
            # a clear field-level error on the group model.
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def _format_validation_errors(exc: ValidationError) -> str:
    """Turn a Pydantic ValidationError into one sentence per bad field.

    The field path mirrors the dotted-path convention so a caller can map the
    message straight back to the key they sent. Values are omitted — error
    messages describe the constraint only, not what was sent.
    """
    pieces = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ()) if part != "schema_version")
        message = err.get("msg", "invalid value")
        pieces.append(f"{loc or 'rules'}: {message}")
    return "Invalid rule values. " + " ".join(pieces)


def _diff_rules(old: dict, new: dict, prefix: str = "") -> list[RuleChange]:
    """Return a flat list of leaf-level changes between two rule dumps.

    The two inputs have the same shape (both come from ``RulesConfig.model_dump``),
    so a one-sided walk is enough. ``schema_version`` is deliberately excluded
    from the diff; it is a bookkeeping field, not a rule.
    """
    changes: list[RuleChange] = []
    for key in sorted(set(old) | set(new)):
        if prefix == "" and key == "schema_version":
            continue
        path = f"{prefix}.{key}" if prefix else key
        left = old.get(key)
        right = new.get(key)
        if isinstance(left, dict) and isinstance(right, dict):
            changes.extend(_diff_rules(left, right, path))
        elif left != right:
            changes.append(RuleChange(path=path, old_value=left, new_value=right))
    return changes


def set_rules(
    db: Session,
    updates: dict,
    dry_run: bool = False,
) -> SetRulesResponse:
    """Apply a partial update to the saved trading rules.

    Reuses the exact same validation (``RulesConfig`` Pydantic model) and
    persistence (``app_settings[rules_config]`` JSON row) path as the web
    Settings page's ``PUT /api/settings/rules`` endpoint, so this tool cannot
    save anything the UI would reject.
    """
    _validate_updates_shape(updates)

    current = load_rules_config(db)
    current_dump = current.model_dump()
    merged = current.model_dump()
    for path, value in updates.items():
        _apply_update(merged, path.strip(), value)
    # The schema version is bookkeeping, never a caller input — restamp it so
    # a stale value cannot be persisted.
    merged["schema_version"] = RULES_CONFIG_SCHEMA_VERSION

    try:
        validated = RulesConfig(**merged)
    except ValidationError as exc:
        raise InvalidInputError(_format_validation_errors(exc)) from None

    new_dump = validated.model_dump()
    changes = _diff_rules(current_dump, new_dump)

    saved = False
    if changes and not dry_run:
        payload = validated.model_dump_json()
        row = (
            db.query(AppSetting).filter(AppSetting.key == RULES_CONFIG_KEY).first()
        )
        if row:
            row.value = payload
        else:
            db.add(AppSetting(key=RULES_CONFIG_KEY, value=payload))
        db.commit()
        saved = True
        logger.info(
            "mcp.rules_updated",
            extra={
                "event": "mcp.rules_updated",
                "tool": "set_rules",
                "changed_paths": sorted(change.path for change in changes),
            },
        )

    # The rules response is masked for sizing_cap_account the same way get_rules
    # masks it, so the caller never sees a stored account number back.
    display_rules = validated
    account_hidden = (
        validated.position.sizing_cap_account not in (None, "", "sum")
    )
    if account_hidden:
        display_rules = validated.model_copy(
            update={
                "position": validated.position.model_copy(
                    update={"sizing_cap_account": None}
                )
            }
        )
    reasons = {
        f"rules.{group}.{name}": "not_set: this limit is turned off."
        for group, fields in display_rules.model_dump().items()
        if isinstance(fields, dict)
        for name, value in fields.items()
        if value is None
    }
    if "rules.position.sizing_cap_account" in reasons:
        reasons["rules.position.sizing_cap_account"] = (
            "hidden: one specific account is selected, and account numbers are never returned."
            if account_hidden
            else "not_set: the first Schwab account is used."
        )

    notes = []
    if dry_run:
        notes.append("dry_run: validated the change but saved nothing.")
    if not changes:
        notes.append(
            "no_change: every value in updates matched the current rules, so nothing was saved."
        )

    return SetRulesResponse(
        as_of=_now(),
        source="Regress trading rules (saved settings)",
        notes=notes,
        dry_run=dry_run,
        saved=saved,
        changes=changes,
        rules=display_rules,
        null_reasons=reasons,
    )
