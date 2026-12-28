"""Realized gains for a tax year, from live Schwab transactions.

Shared by ``GET /api/pnl/realized`` and the MCP tool ``get_realized_pnl``. This reads
Schwab, turns its transactions into the plain records :mod:`app.services.realized_pnl`
works on, and builds the response. The lot matching itself is in that module.

Why live transactions and not the journal: the journal only holds what was imported or
typed in, from one account, with fees rounded and no lot history, and its assignments
carry no share price. A tax figure needs the broker's own record. So there is no journal
fallback: without Schwab the figures are null, with a reason.

Caching: the transactions are kept in memory for 15 minutes, like the first tier of
:mod:`app.services.schwab_account_value`. They are not written to the database cache,
because MCP reads run on a query-only connection, and because a 24-hour cache would hide
today's sale.

Dates are the trader's calendar (America/Phoenix), which also decides the default year.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config import settings
from app.mcp_server.readonly import NOT_CONNECTED, auth_failure_reason, get_readonly_client
from app.models.schemas import (
    RealizedDataWindow,
    RealizedFigures,
    RealizedGroup,
    RealizedOption,
    RealizedPnlResponse,
    RealizedRow,
    RealizedTerm,
    RealizedTicker,
    RealizedTotals,
)
from app.services.market_client import StubSchwabClient
from app.services.realized_pnl import ZERO, ClosedLot, Transaction, compute_realized
from app.services.schwab_auth import SchwabAuthError
from app.services.schwab_client import SchwabClientError
from app.services.schwab_connection import read_connection_facts

logger = logging.getLogger(__name__)

TRADER_TZ = ZoneInfo("America/Phoenix")
_EASTERN = ZoneInfo("America/New_York")
# Tax years before the current one that can be asked for.
MAX_YEARS_BACK = 6
# Years of history read before the tax year, to find opening lots.
LOOKBACK_YEARS = 2
# Schwab returns at most this many transactions per call and does not say when it cut some.
_MAX_PER_CALL = 3000
CACHE_TTL_SECONDS = 15 * 60

METHOD = (
    "FIFO lot matching from Schwab transactions; may differ from Schwab's 1099-B (Schwab's "
    "default lot method and wash-sale adjustments may differ)"
)
NOTES = [
    "Estimated, not tax advice. Check it against Schwab's own realized gain/loss page before "
    "acting on it.",
    "Lots are matched first in, first out within each account. If a different lot method is set "
    "at Schwab, or lots were picked by hand, Schwab's figures will differ.",
    "Commissions and fees are included: they raise cost and lower proceeds.",
    "Assignment and exercise: the option closes at 0 and its premium moves into the stock. A put "
    "you sold that is assigned lowers the stock's cost basis; a covered call that is assigned "
    "raises the stock's proceeds. Those rows carry a premium_folded note.",
    "Long-term means closed after the one-year anniversary of the opening date. Options use "
    "their own holding period. The IRS normally treats gains on options you wrote, and on short "
    "sales, as short-term however long they were open.",
    "Wash sales are flagged, never adjusted: a loss is flagged when the same stock was bought "
    "within 30 days before or after it. Only accounts connected to Regress are checked, so "
    "purchases elsewhere (an IRA, a spouse's account) are not seen.",
    "Rows whose cost is unknown are listed, left out of every total, and counted in "
    "excluded_rows.",
    "An option that expires is realized on its expiration date. Dates are Arizona time.",
]


class InvalidYearError(ValueError):
    """The year is out of range. The message is safe to show to the caller."""


def current_tax_year() -> int:
    return datetime.now(TRADER_TZ).year


# --- Normalizing Schwab's JSON ---

_STOCK_TYPES = {"EQUITY", "COLLECTIVE_INVESTMENT", "ETF", "MUTUAL_FUND"}
_LEGACY_FEE_KEYS = ("commission", "secFee", "optRegFee", "rFee", "cdscFee", "otherCharges")
_OCC_RE = re.compile(r"^(?P<root>[A-Z0-9./]+?)\s*(\d{6})[CP]\d{8}$")


def _number(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _local_time(raw: Any) -> Optional[datetime]:
    """Schwab's timestamp as naive Arizona time.

    Midnight UTC or midnight Eastern is a bare date, not a moment, so it keeps its date.
    """
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment
    for zone in (timezone.utc, _EASTERN):
        there = moment.astimezone(zone)
        if (there.hour, there.minute, there.second) == (0, 0, 0):
            return there.replace(tzinfo=None)
    return moment.astimezone(TRADER_TZ).replace(tzinfo=None)


def _signed_quantity(item: dict) -> Optional[Decimal]:
    quantity = _number(item.get("amount"))
    if quantity and str(item.get("instruction", "")).startswith("SELL"):
        return -abs(quantity)
    return quantity


def _effect(item: dict):
    """OPENING / CLOSING, or the older ``*_TO_OPEN`` instruction. Anything else is unknown."""
    text = f"{item.get('positionEffect', '')} {item.get('instruction', '')}"
    if "OPEN" in text:
        return "open"
    return "close" if "CLOS" in text else None


def _multiplier(item: dict) -> Decimal:
    if item["instrument"]["assetType"] != "OPTION":
        return Decimal(1)
    return _number(item["instrument"].get("optionPremiumMultiplier")) or Decimal(100)


def _fees(raw: dict, gross: Optional[Decimal]) -> Decimal:
    """Total fees: the gap between the trade's value and the cash that moved.

    ``netAmount`` is exact, so it is preferred. The listed fees are used when it is absent
    or does not fit the trade.
    """
    net = _number(raw.get("netAmount"))
    if net and gross:
        gap = gross - net
        if abs(gap) <= abs(gross) / 20 + 10:
            return gap
    listed = sum(
        (
            abs(_number(item.get("cost")) or _number(item.get("amount")) or ZERO)
            for item in raw["transferItems"]
            if item.get("feeType")
        ),
        ZERO,
    )
    legacy = raw.get("fees")
    if not listed and isinstance(legacy, dict):
        listed = sum((abs(_number(legacy.get(k)) or ZERO) for k in _LEGACY_FEE_KEYS), ZERO)
    return listed


def normalize_transactions(raw_transactions: Iterable[dict], account: str) -> list[Transaction]:
    """Turn one account's Schwab transactions into :class:`Transaction` records.

    Cash movements, invalid entries and instruments other than stocks, funds and options
    are dropped. The account number is never copied.
    """
    result: dict[str, Transaction] = {}
    for position, raw in enumerate(raw_transactions):
        if raw.get("status") in ("INVALID", "PENDING"):
            continue
        items = [item for item in raw.get("transferItems") or [] if isinstance(item, dict)]
        raw = {**raw, "transferItems": items}
        at = _local_time(raw.get("tradeDate") or raw.get("transactionDate") or raw.get("time"))
        securities = [
            item
            for item in items
            if not item.get("feeType")
            and (item.get("instrument") or {}).get("assetType") in {"OPTION", *_STOCK_TYPES}
            and _signed_quantity(item)
        ]
        if at is None or not securities:
            continue

        prices = [_number(item.get("price")) for item in securities]
        gross = None
        if None not in prices:
            gross = sum(
                -_signed_quantity(item) * price * _multiplier(item)
                for item, price in zip(securities, prices)
            )
        fees = _fees(raw, gross)
        fee_share = (fees / len(securities)).quantize(Decimal("0.0001"))
        moved = raw.get("type") == "RECEIVE_AND_DELIVER"
        text = str(raw.get("description") or "").lower()
        net = _number(raw.get("netAmount"))

        for index, item in enumerate(securities):
            instrument, quantity, price = item["instrument"], _signed_quantity(item), prices[index]
            option = instrument["assetType"] == "OPTION"
            symbol = " ".join(str(instrument.get("symbol") or "").split()).upper()
            occ = _OCC_RE.match(symbol)
            underlying = str(
                instrument.get("underlyingSymbol") or (occ and occ["root"]) or symbol
            ).upper()
            if not symbol:
                continue
            if price is not None:
                price = abs(price)
            elif net and len(securities) == 1:
                # Everything that moved, fees included, so none are added again.
                price, fee_share = abs(net / quantity / _multiplier(item)), ZERO

            kind = "trade"
            when = at
            put_call = strike = expiration = None
            if option:
                put_call = str(instrument.get("putCall") or "").lower()
                strike = _number(instrument.get("strikePrice"))
                expires = _local_time(instrument.get("expirationDate"))
                expiration = expires.date() if expires else None
                if put_call not in ("put", "call") or strike is None:
                    continue
                legacy_removal = item.get("instruction") == "RECEIVE_DELIVER"
                if (moved or legacy_removal) and not price:
                    if "expir" in text:
                        kind = "expiration"
                    elif "assign" in text or "exercis" in text:
                        # The wording can cover both; which side was held decides.
                        kind = "assignment" if quantity > 0 else "exercise"
                    else:
                        kind = "removal"
                    # Schwab posts these on the next business day.
                    if expires and (kind == "expiration" or when.date() > expires.date()):
                        when = datetime.combine(expires.date(), datetime.min.time())
            elif moved and not net:
                kind = "split" if "split" in text else "transfer"

            key = raw.get("activityId") or raw.get("transactionId") or f"{at}-{position}"
            identifier = f"{account}-{key}-{index}"
            result[identifier] = Transaction(
                id=identifier,
                account=account,
                at=when,
                kind=kind,
                symbol=symbol,
                underlying=underlying,
                quantity=quantity,
                price=price,
                fees=fee_share,
                effect=_effect(item),
                put_call=put_call,
                strike=strike,
                expiration=expiration,
                multiplier=_multiplier(item),
                delivery=moved and not option,
            )
    return list(result.values())


# --- Reading Schwab ---


@dataclass(frozen=True)
class History:
    transactions: list[Transaction]
    start: date
    end: date
    shares_held: Optional[dict[tuple[str, str], Decimal]]
    truncated_before: Optional[int]  # first year of history that could not be read


class _HistoryUnavailable(Exception):
    """The tax year itself could not be read. ``str()`` is a null reason."""


_cache: dict[int, tuple[float, History]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    _cache.clear()


def _read_year(client, account_hash: str, year: int, now: datetime) -> list[dict]:
    start = datetime(year, 1, 1, tzinfo=TRADER_TZ)
    end = min(datetime(year + 1, 1, 1, tzinfo=TRADER_TZ) - timedelta(seconds=1), now)
    stamps = [
        moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for moment in (start, end)
    ]
    rows = client.get_transactions(account_hash, *stamps)
    if len(rows) >= _MAX_PER_CALL:
        raise SchwabClientError("Schwab returned a cut-off transaction list")
    return rows


def _fetch_history(client, year: int, now: datetime) -> History:
    """Read the tax year, everything after it, and up to two years before it.

    Everything up to today is read even for a past year: it is needed to compare with the
    shares held now, and to see purchases just after the year end. Years are read newest
    first and reading stops at the first failure before the tax year, so the history that
    is used never has a hole in it.
    """
    hashes = client.get_account_hashes()
    if not hashes:
        raise _HistoryUnavailable("no_accounts: Schwab returned no accounts.")
    raw: dict[int, list[dict]] = defaultdict(list)
    first_year, truncated_before = year - LOOKBACK_YEARS, None
    for wanted in range(now.year, first_year - 1, -1):
        try:
            for index, account_hash in enumerate(hashes):
                raw[index].extend(_read_year(client, account_hash, wanted, now))
        except SchwabClientError as exc:
            logger.warning(
                "realized_pnl.chunk",
                extra={
                    "event": "realized_pnl.chunk",
                    "outcome": "failed",
                    "error_class": type(exc).__name__,
                    "year": wanted,
                },
            )
            if wanted >= year:
                raise _HistoryUnavailable(
                    f"transactions_unavailable: Schwab did not return the {wanted} "
                    "transactions. Try again later."
                ) from None
            first_year, truncated_before = wanted + 1, wanted
            break

    start = date(first_year, 1, 1)
    transactions = [
        t
        for index, rows in raw.items()
        for t in normalize_transactions(rows, account=str(index))
        # One account may have answered for a year that another did not.
        if t.at.date() >= start
    ]
    shares: Optional[dict[tuple[str, str], Decimal]] = {}
    try:
        for index, account_hash in enumerate(hashes):
            for symbol, quantity in client.get_share_counts(account_hash).items():
                shares[(str(index), symbol.upper())] = Decimal(str(quantity))
    except SchwabClientError:
        shares = None
    return History(transactions, start, now.date(), shares, truncated_before)


def _load_history(client, year: int) -> History:
    """Return the cached history, or read it. The lock keeps two callers from both reading."""
    with _cache_lock:
        cached = _cache.get(year)
        if cached and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]
        started = time.monotonic()
        outcome = "failed"
        try:
            history = _fetch_history(client, year, datetime.now(TRADER_TZ))
            complete = history.truncated_before is None and history.shares_held is not None
            outcome = "success" if complete else "degraded"
        finally:
            logger.info(
                "realized_pnl.fetch",
                extra={
                    "event": "realized_pnl.fetch",
                    "outcome": outcome,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
        # A failed holdings read is worth retrying at once. Missing old years are not: Schwab
        # may never return them, and retrying would repeat every call.
        if history.shares_held is not None:
            _cache[year] = (time.monotonic(), history)
        return history


# --- Building the response ---


def _money(value: Optional[Decimal]) -> Optional[float]:
    return None if value is None else float(value) + 0.0  # never -0.0


def _row(lot: ClosedLot) -> RealizedRow:
    reasons = dict(lot.null_reasons)
    option = None
    if lot.is_option:
        option = RealizedOption(
            put_or_call=lot.put_call,
            strike=float(lot.strike),
            expiration=lot.expiration.isoformat() if lot.expiration else None,
            null_reasons={}
            if lot.expiration
            else {"expiration": "not_sent: Schwab sent no expiration date."},
        )
    else:
        reasons["option"] = "not_an_option: this row is stock."
    return RealizedRow(
        underlying=lot.underlying,
        symbol=lot.symbol,
        instrument_type="option" if lot.is_option else "stock",
        option=option,
        side=lot.side,
        quantity=float(lot.quantity),
        proceeds=_money(lot.proceeds),
        cost_basis=_money(lot.cost_basis),
        realized_pnl=_money(lot.realized_pnl),
        open_date=lot.open_date.isoformat() if lot.open_date else None,
        close_date=lot.close_date.isoformat(),
        holding_days=lot.holding_days,
        term=lot.term,
        close_reason=lot.close_reason,
        wash_sale=lot.wash_sale,
        notes=lot.notes,
        null_reasons=reasons,
    )


def _figures(lots: list[ClosedLot], unavailable: Optional[str]) -> dict:
    """Sum the lots with a known result. No lots is 0; only unknown ones is null."""
    known = [lot for lot in lots if lot.realized_pnl is not None]
    excluded = len(lots) - len(known)
    if excluded and not known:
        unavailable = "all_rows_excluded: no row here has a known cost."
    names = ("proceeds", "cost_basis", "realized_pnl")
    if unavailable:
        return {
            **dict.fromkeys(names),
            "excluded_rows": excluded,
            "null_reasons": dict.fromkeys(names, unavailable),
        }
    return {
        **{name: _money(sum((getattr(lot, name) for lot in known), ZERO)) for name in names},
        "excluded_rows": excluded,
    }


def _term(lots: list[ClosedLot], unavailable: Optional[str]) -> RealizedTerm:
    def group(options: bool) -> RealizedGroup:
        chosen = [lot for lot in lots if lot.is_option is options]
        return RealizedGroup(**_figures(chosen, unavailable), rows=[_row(lot) for lot in chosen])

    return RealizedTerm(
        stock=group(False),
        options=group(True),
        total=RealizedFigures(**_figures(lots, unavailable)),
    )


def _totals(lots: list[ClosedLot], unavailable: Optional[str]) -> RealizedTotals:
    figures = _figures(lots, unavailable)
    results = [lot.realized_pnl for lot in lots if lot.realized_pnl is not None]
    if figures["realized_pnl"] is None:
        reason = figures["null_reasons"]["realized_pnl"]
        figures["null_reasons"].update(gains=reason, losses=reason)
        return RealizedTotals(**figures, gains=None, losses=None)
    return RealizedTotals(
        **figures,
        gains=_money(sum((r for r in results if r > 0), ZERO)),
        losses=_money(sum((r for r in results if r < 0), ZERO)),
    )


def _ticker(underlying: str, lots: list[ClosedLot]) -> RealizedTicker:
    reasons: dict[str, str] = {}

    def pnl(name: str, term: Optional[str]) -> Optional[float]:
        chosen = [lot for lot in lots if term is None or lot.term == term]
        figures = _figures(chosen, None)
        if figures["realized_pnl"] is None:
            reasons[name] = figures["null_reasons"]["realized_pnl"]
        return figures["realized_pnl"]

    return RealizedTicker(
        underlying=underlying,
        short_term_pnl=pnl("short_term_pnl", "short_term"),
        long_term_pnl=pnl("long_term_pnl", "long_term"),
        total_pnl=pnl("total_pnl", None),
        wash_sale_flags=sum(lot.wash_sale is True for lot in lots),
        excluded_rows=sum(lot.realized_pnl is None for lot in lots),
        null_reasons=reasons,
    )


def build_response(
    year: int,
    lots: list[ClosedLot],
    history: Optional[History],
    unavailable: Optional[str] = None,
    synthetic: bool = False,
) -> RealizedPnlResponse:
    """``unavailable`` is the reason every figure is null, when nothing could be read."""
    reasons: dict[str, str] = {}
    window = None
    if history is None:
        reasons["data_window"] = unavailable
    else:
        window = RealizedDataWindow(start=history.start.isoformat(), end=history.end.isoformat())
        if history.truncated_before is not None:
            reasons["history"] = (
                f"history_incomplete: Schwab did not return transactions from "
                f"{history.truncated_before} or earlier, so lots opened then have no known cost."
            )
        if history.shares_held is None:
            reasons["shares_held"] = (
                "holdings_unavailable: Schwab did not return the shares held now. Shares "
                "bought before the data window cannot be noticed, so the cost of stock sales "
                "may come from a later purchase."
            )
    by_ticker: dict[str, list[ClosedLot]] = defaultdict(list)
    for lot in lots:
        by_ticker[lot.underlying].append(lot)
    return RealizedPnlResponse(
        year=year,
        as_of=datetime.now(timezone.utc).isoformat(),
        source="synthetic QA transactions" if synthetic else "Schwab transactions",
        method=METHOD,
        data_source="synthetic" if synthetic else "schwab_transactions",
        data_window=window,
        short_term=_term([lot for lot in lots if lot.term == "short_term"], unavailable),
        long_term=_term([lot for lot in lots if lot.term == "long_term"], unavailable),
        unknown_term=[_row(lot) for lot in lots if lot.term is None],
        totals=_totals(lots, unavailable),
        by_ticker=[_ticker(name, by_ticker[name]) for name in sorted(by_ticker)],
        notes=NOTES,
        null_reasons=reasons,
    )


def get_realized_pnl(db: Session, year: Optional[int] = None) -> RealizedPnlResponse:
    """Realized gains and losses for a tax year. Reads Schwab; changes nothing."""
    this_year = current_tax_year()
    year = this_year if year is None else year
    if not this_year - MAX_YEARS_BACK <= year <= this_year:
        raise InvalidYearError(
            f"year must be from {this_year - MAX_YEARS_BACK} to {this_year}."
        )
    if settings.pricing_mode == "live" and not read_connection_facts(db)["configured"]:
        return build_response(year, [], None, unavailable=NOT_CONNECTED)
    client, reason = get_readonly_client(db)
    if client is None:
        return build_response(year, [], None, unavailable=reason)
    synthetic = isinstance(client, StubSchwabClient)
    try:
        history = _load_history(client, year)
    except SchwabAuthError as exc:
        return build_response(year, [], None, unavailable=auth_failure_reason(exc))
    except SchwabClientError:
        reason = "accounts_unavailable: Schwab did not return the accounts. Try again later."
        return build_response(year, [], None, unavailable=reason)
    except _HistoryUnavailable as exc:
        return build_response(year, [], None, unavailable=str(exc))
    lots = compute_realized(
        history.transactions, year, history.start, history.end, history.shares_held
    )
    return build_response(year, lots, history, synthetic=synthetic)
