"""Realized gains for a tax year, from live Schwab transactions.

Shared by ``GET /api/pnl/realized`` and the MCP tool ``get_realized_pnl``. This reads
Schwab, turns its transactions into the plain records :mod:`app.services.realized_pnl`
works on, and builds the response. The lot matching itself is in that module.

Why live transactions and not the journal: the journal only holds what was imported or
typed in, from one account, with fees rounded and no lot history, and its assignments
carry no share price. A tax figure needs the broker's own record. So there is no journal
fallback: without Schwab the figures are null, with a reason. The journal is only compared
with the result (:mod:`app.services.realized_pnl_check`): a close it has and Schwab's data
lacks means the totals are partial, and the response says so. ``diagnostics`` counts what
Schwab sent and what was skipped, because the raw records cannot be seen in production.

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
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config import settings
from app.mcp_server.readonly import NOT_CONNECTED, auth_failure_reason, get_readonly_client
from app.models.database import Position, Trade
from app.models.schemas import (
    RealizedDataWindow,
    RealizedDiagnostics,
    RealizedDiagnosticsYear,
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
from app.services.realized_pnl_check import Issue, JournalTrade, find_issues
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
    "The result is compared with the Regress journal. When complete is false, warnings say "
    "which trades are missing or have no known cost, and the totals are partial.",
    "An option that expires is realized on its expiration date. Dates are Arizona time.",
]


class InvalidYearError(ValueError):
    """The year is out of range. The message is safe to show to the caller."""


def current_tax_year() -> int:
    return datetime.now(TRADER_TZ).year


# --- Normalizing Schwab's JSON ---

_STOCK_TYPES = {"EQUITY", "COLLECTIVE_INVESTMENT", "ETF", "MUTUAL_FUND"}
_CASH_TYPES = {"CURRENCY", "CASH_EQUIVALENT"}
_UNNAMED_TYPES = {"", "UNKNOWN"}
_DELIVERY_TYPES = {"RECEIVE_AND_DELIVER", "RECEIVE_DELIVER"}
_LEGACY_FEE_KEYS = ("commission", "secFee", "optRegFee", "rFee", "cdscFee", "otherCharges")
_OCC_RE = re.compile(
    r"^(?P<root>[A-Z0-9./$-]+?)\s*(?P<date>\d{6})(?P<side>[CP])(?P<strike>\d{8})$"
)
# "FORD MTR CO DEL 09/18/2026 $15 Call", or the same in a symbol: "F 09/18/2026 15.00 C".
_WORDS_RE = re.compile(
    r"(?P<date>\d{2}/\d{2}/(?:\d{4}|\d{2}))\s+\$?(?P<strike>\d+(?:\.\d+)?)\s*"
    r"(?P<side>CALL|PUT|C|P)\b"
)
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9./]*$")
_OPEN_RE = re.compile(r"\bto open\b|\bopening\b")
_CLOSE_RE = re.compile(r"\bto close\b|\bclosing\b")


@dataclass
class YearTally:
    """Counts what Schwab sent for one year, and what became of it."""

    raw: int = 0
    types: Counter = field(default_factory=Counter)
    asset_types: Counter = field(default_factory=Counter)
    position_effects: Counter = field(default_factory=Counter)
    options_missing_metadata: int = 0
    dates: list[date] = field(default_factory=list)
    legs: int = 0
    dropped: Counter = field(default_factory=Counter)
    # Stock, options and other instruments that had to be skipped: (symbol, date, reason).
    unusable: list[tuple[str, Optional[date], str]] = field(default_factory=list)

    def drop(self, reason: str, symbol: str = "", on: Optional[datetime] = None) -> None:
        """Count something skipped. With a symbol it is a hole in the result, and reported."""
        self.dropped[reason] += 1
        if symbol:
            self.unusable.append((symbol, on.date() if on else None, reason))


@dataclass(frozen=True)
class _Contract:
    symbol: str
    underlying: str
    put_call: str
    strike: Decimal
    expiration: Optional[date]


@dataclass
class _Leg:
    item: dict
    symbol: str
    underlying: str
    contract: Optional[_Contract]
    multiplier: Decimal
    quantity: Decimal
    price: Optional[Decimal]
    all_in: bool = False  # the price came from the net amount, so it includes the fees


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


def _date(text: str, *formats: str) -> Optional[date]:
    for form in formats:
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            continue
    return None


def _symbol(instrument: dict) -> str:
    return " ".join(str(instrument.get("symbol") or "").split()).upper()


def _read_contract(instrument: dict) -> Optional[_Contract]:
    """The option's terms: from its OCC symbol, else its fields, else its description.

    Schwab leaves put/call, strike and the rest out for many expired contracts, but the
    symbol always has them. Both legs of a round trip get the same symbol either way.
    """
    symbol = _symbol(instrument)
    underlying = str(instrument.get("underlyingSymbol") or "").strip().upper()
    put_call = str(instrument.get("putCall") or "").lower()
    strike = _number(instrument.get("strikePrice"))
    expires = _local_time(instrument.get("expirationDate"))
    expiration = expires.date() if expires else None

    occ = _OCC_RE.match(symbol)
    if occ and (day := _date(occ["date"], "%y%m%d")):
        root = occ["root"]
        return _Contract(
            symbol=f"{root} {occ['date']}{occ['side']}{occ['strike']}",
            # An adjusted contract has a digit after the ticker: F1.
            underlying=underlying or root.rstrip("0123456789") or root,
            put_call="call" if occ["side"] == "C" else "put",
            strike=Decimal(occ["strike"]) / 1000,
            expiration=day,
        )

    words = _WORDS_RE.search(symbol) or _WORDS_RE.search(
        str(instrument.get("description") or "").upper()
    )
    if words:
        if put_call not in ("put", "call"):
            put_call = "call" if words["side"].startswith("C") else "put"
        strike = strike or Decimal(words["strike"])
        expiration = expiration or _date(words["date"], "%m/%d/%Y", "%m/%d/%y")
    underlying = underlying or symbol.split(" ")[0].split("_")[0]
    if put_call not in ("put", "call") or not strike or not underlying:
        return None
    if expiration:
        code = f"{expiration:%y%m%d}{put_call[0].upper()}{int(strike * 1000):08d}"
        symbol = f"{underlying} {code}"
    if not symbol:
        return None
    return _Contract(symbol, underlying, put_call, strike, expiration)


def _kind_of_item(item: dict) -> str:
    """``cash`` (fees included), ``option``, ``stock`` or ``other``."""
    instrument = item["instrument"]
    asset = str(instrument.get("assetType") or "").upper()
    if asset in _CASH_TYPES:
        return "cash"
    if item.get("feeType") and (asset in _UNNAMED_TYPES or not _number(item.get("amount"))):
        return "cash"
    if asset == "OPTION" or instrument.get("putCall") or _OCC_RE.match(_symbol(instrument)):
        return "option"
    return "stock" if asset in _STOCK_TYPES | _UNNAMED_TYPES else "other"


def _signed_quantity(
    item: dict, multiplier: Decimal, net: Optional[Decimal], delivered: bool
) -> Optional[Decimal]:
    """Positive when received, negative when given.

    ``net`` is the transaction's cash when this is its only leg. ``delivered`` means the item
    moved without being traded, so its cost says nothing about its direction.
    """
    amount, cost = _number(item.get("amount")), _number(item.get("cost"))
    if not amount:
        price = _number(item.get("price"))
        if not price or not cost:
            return None
        amount = abs(cost / (price * multiplier))
    instruction = str(item.get("instruction") or "").upper()
    if instruction.startswith("SELL"):
        return -abs(amount)
    if instruction.startswith("BUY") or amount < 0:
        return abs(amount) if instruction.startswith("BUY") else amount
    # A positive amount is a purchase, or an unsigned sale. The cash tells them apart.
    proceeds = ZERO if delivered else cost or ZERO
    if net:
        # Money that went out can still be a sale: the fees were more than the proceeds.
        sold = net > 0 or -net < proceeds
    else:
        sold = proceeds > 0
    return -amount if sold else amount


def _effect(item: dict, text: str) -> Optional[str]:
    """``open`` or ``close``. None when Schwab does not say; the ledger then decides."""
    for value in (item.get("positionEffect"), item.get("instruction")):
        value = str(value or "").upper()
        if "OPEN" in value:
            return "open"
        if "CLOS" in value:
            return "close"
    opening, closing = _OPEN_RE.search(text), _CLOSE_RE.search(text)
    if bool(opening) == bool(closing):  # neither, or a roll that names both
        return None
    return "open" if opening else "close"


def _fees(raw: dict, gross: Optional[Decimal]) -> Decimal:
    """Total fees: the gap between the trade's value and the cash that moved.

    ``netAmount`` is exact, so it is preferred. The listed fees are used when it is absent
    or does not fit the trade.
    """
    net = _number(raw.get("netAmount"))
    if net and gross is not None:  # a roll can be worth exactly 0 before fees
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


def _split_fees(fees: Decimal, legs: list[_Leg]) -> list[Decimal]:
    """Share the fees by contracts (100 shares count as one). The shares add up exactly."""
    sizes = [abs(leg.quantity) * leg.multiplier for leg in legs]
    total, left, shares = sum(sizes), fees, []
    for size in sizes[:-1]:
        shares.append((fees * size / total).quantize(Decimal("0.0001")))
        left -= shares[-1]
    return [*shares, left]


def _removal_kind(text: str, quantity: Decimal) -> str:
    expired = "expir" in text
    delivered = "assign" in text or "exercis" in text
    if expired and not delivered:
        return "expiration"
    if delivered and not expired:
        # The wording can cover both; which side was held decides.
        return "assignment" if quantity > 0 else "exercise"
    return "removal"  # unnamed or ambiguous: the ledger looks at what the shares did


def _read_legs(raw: dict, moved: bool, at: datetime, tally: YearTally) -> list[_Leg]:
    """One leg for every stock or option item, so a roll gives two."""
    kinds = [(item, _kind_of_item(item)) for item in raw["transferItems"]]
    securities = [(item, kind) for item, kind in kinds if kind != "cash"]
    if not securities:
        tally.drop("no_security_item")
    net = _number(raw.get("netAmount")) if len(securities) == 1 else None
    legs = []
    for item, kind in securities:
        instrument = item["instrument"]
        symbol = _symbol(instrument)
        name = symbol or "an unnamed instrument"
        if kind == "other":
            tally.drop(f"unsupported_asset_type:{str(instrument['assetType'])[:40]}", name, at)
            continue
        tally.position_effects[str(item.get("positionEffect") or "missing")[:40]] += 1
        contract, multiplier = None, Decimal(1)
        if kind == "option":
            if not instrument.get("putCall") or not _number(instrument.get("strikePrice")):
                tally.options_missing_metadata += 1
            contract = _read_contract(instrument)
            if contract is None:
                tally.drop("option_unreadable", name, at)
                continue
            multiplier = _number(instrument.get("optionPremiumMultiplier")) or Decimal(100)
        elif not symbol:
            tally.drop("no_symbol", name, at)
            continue

        delivered = moved or item.get("instruction") == "RECEIVE_DELIVER"
        cash = None if delivered and contract else net
        quantity = _signed_quantity(item, multiplier, cash, delivered)
        cost = _number(item.get("cost"))
        if quantity is None:
            # A listed 0 that cost nothing moved nothing. Anything else is a hole.
            harmless = _number(item.get("amount")) == 0 and not cost
            tally.drop("no_quantity", "" if harmless else name, at)
            continue

        price = _number(item.get("price"))
        price, all_in = None if price is None else abs(price), False
        if not price and cost and not delivered:
            price = abs(cost / (quantity * multiplier))
        elif cash and (price is None or (delivered and not price)):
            price, all_in = abs(cash / (quantity * multiplier)), True
        legs.append(
            _Leg(
                item=item,
                symbol=contract.symbol if contract else symbol,
                underlying=contract.underlying
                if contract
                else str(instrument.get("underlyingSymbol") or symbol).upper(),
                contract=contract,
                multiplier=multiplier,
                quantity=quantity,
                price=price,
                all_in=all_in,
            )
        )
    return legs


def normalize_transactions(
    raw_transactions: Iterable[dict],
    account: str,
    tally: Optional[YearTally] = None,
    seen: Optional[dict[str, list[dict]]] = None,
) -> list[Transaction]:
    """Turn one account's Schwab transactions into :class:`Transaction` records.

    Every stock, fund or option item becomes its own record. Whatever is skipped is counted
    in ``tally``. ``seen`` carries the ids already read, to use over several calls. The
    account number is never copied.
    """
    tally = YearTally() if tally is None else tally
    seen = {} if seen is None else seen
    result: list[Transaction] = []
    for raw in raw_transactions:
        tally.raw += 1
        tally.types[str(raw.get("type") or "missing")[:40]] += 1
        items = [
            {**item, "instrument": item.get("instrument") or {}}
            for item in raw.get("transferItems") or []
            if isinstance(item, dict)
        ]
        for item in items:
            if not item.get("feeType"):
                asset = item["instrument"].get("assetType") or "missing"
                tally.asset_types[str(asset)[:40]] += 1
        stamps = (raw.get(name) for name in ("tradeDate", "transactionDate", "time"))
        at = next((moment for stamp in stamps if (moment := _local_time(stamp))), None)
        if at:
            tally.dates.append(at.date())
        if str(raw.get("status") or "").upper() == "INVALID":
            tally.drop("status_invalid")
            continue

        key = str(raw.get("activityId") or raw.get("transactionId") or "")
        if key:
            earlier = seen.setdefault(key, [])
            if raw in earlier:
                tally.drop("duplicate")
                continue
            # The same id with other content is another trade, such as a second fill.
            earlier.append(raw)
            key = f"{key}.{len(earlier)}"
        else:
            unnamed = seen.setdefault("", [])
            unnamed.append(raw)
            key = f"unnamed.{len(unnamed)}"

        if at is None:
            names = [_symbol(i["instrument"]) for i in items if _kind_of_item(i) != "cash"]
            tally.drop("no_date", ", ".join(filter(None, names)))
            continue
        moved = str(raw.get("type") or "").upper() in _DELIVERY_TYPES
        raw = {**raw, "transferItems": items}
        legs = _read_legs(raw, moved, at, tally)
        if not legs:
            continue
        tally.legs += len(legs)

        gross = None
        if all(leg.price is not None for leg in legs):
            gross = sum(-leg.quantity * leg.price * leg.multiplier for leg in legs)
        fees = ZERO if any(leg.all_in for leg in legs) else _fees(raw, gross)
        text = str(raw.get("description") or "").lower()
        net = _number(raw.get("netAmount"))

        for index, (leg, fee) in enumerate(zip(legs, _split_fees(fees, legs))):
            contract, kind, when = leg.contract, "trade", at
            delivered = moved or leg.item.get("instruction") == "RECEIVE_DELIVER"
            if contract:
                free = not leg.price or (not net and not _number(leg.item.get("cost")))
                named = _removal_kind(text, leg.quantity)
                if (delivered and free) or (not leg.price and named != "removal"):
                    kind = named
                    # Schwab posts these on the next business day.
                    expires = contract.expiration
                    if expires and (kind == "expiration" or at.date() > expires):
                        when = datetime.combine(expires, datetime.min.time())
            elif moved and not net:
                kind = "split" if "split" in text else "transfer"
            result.append(
                Transaction(
                    id=f"{account}-{key}-{index}",
                    account=account,
                    at=when,
                    kind=kind,
                    symbol=leg.symbol,
                    underlying=leg.underlying,
                    quantity=leg.quantity,
                    price=leg.price,
                    fees=fee,
                    effect=_effect(leg.item, text),
                    put_call=contract.put_call if contract else None,
                    strike=contract.strike if contract else None,
                    expiration=contract.expiration if contract else None,
                    multiplier=leg.multiplier,
                    delivery=moved and not contract,
                )
            )
    return result


# --- Reading Schwab ---


@dataclass(frozen=True)
class History:
    transactions: list[Transaction]
    start: date
    end: date
    shares_held: Optional[dict[tuple[str, str], Decimal]]
    truncated_before: Optional[int]  # first year of history that could not be read
    accounts: int
    tallies: dict[int, YearTally]  # by calendar year, newest first


class _HistoryUnavailable(Exception):
    """The tax year itself could not be read. ``str()`` is a null reason."""


_cache: dict[int, tuple[float, History]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    _cache.clear()


def _year_window(year: int, now: datetime) -> tuple[str, str]:
    """The first and last millisecond of a year in Arizona, as the UTC stamps Schwab takes.

    Ends at ``now`` for the current year. Back to back, the windows have no gap or overlap.
    """
    start = datetime(year, 1, 1, tzinfo=TRADER_TZ)
    end = datetime(year + 1, 1, 1, tzinfo=TRADER_TZ) - timedelta(milliseconds=1)
    first, last = (
        moment.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="milliseconds")
        for moment in (start, min(end, now))
    )
    return f"{first}Z", f"{last}Z"


def _read_year(client, account_hash: str, year: int, now: datetime) -> list[dict]:
    rows = client.get_transactions(account_hash, *_year_window(year, now))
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
    raw: dict[int, list[list[dict]]] = {}  # by year, then by account
    first_year, truncated_before = year - LOOKBACK_YEARS, None
    for wanted in range(now.year, first_year - 1, -1):
        try:
            raw[wanted] = [_read_year(client, h, wanted, now) for h in hashes]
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
    transactions, tallies = [], {}
    seen: list[dict] = [{} for _ in hashes]
    for wanted, accounts in raw.items():
        tally = tallies[wanted] = YearTally()
        for index, rows in enumerate(accounts):
            for t in normalize_transactions(rows, str(index), tally, seen[index]):
                # An expiration posted in January belongs to the December before.
                if t.at.date() >= start:
                    transactions.append(t)
                else:
                    tally.legs -= 1
                    tally.drop("before_data_window")
    shares: Optional[dict[tuple[str, str], Decimal]] = {}
    try:
        for index, account_hash in enumerate(hashes):
            for symbol, quantity in client.get_share_counts(account_hash).items():
                shares[(str(index), symbol.upper())] = Decimal(str(quantity))
    except SchwabClientError:
        shares = None
    return History(
        transactions, start, now.date(), shares, truncated_before, len(hashes), tallies
    )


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


def _totals(
    lots: list[ClosedLot], unavailable: Optional[str], complete: bool
) -> RealizedTotals:
    figures = {**_figures(lots, unavailable), "complete": complete}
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


def _ticker(underlying: str, lots: list[ClosedLot], complete: bool) -> RealizedTicker:
    reasons: dict[str, str] = {}
    # A ticker without rows is only listed when its closes are missing. That is not a 0.
    missing = None if lots else "closes_missing: Schwab's transactions have no close. See warnings."

    def pnl(name: str, term: Optional[str]) -> Optional[float]:
        chosen = [lot for lot in lots if term is None or lot.term == term]
        figures = _figures(chosen, missing)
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
        complete=complete,
        null_reasons=reasons,
    )


def _unusable_issues(history: History, year: int) -> list[Issue]:
    """Items Schwab sent that could not be used. Later years cannot change this one."""
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    for read, tally in history.tallies.items():
        if read <= year:
            for symbol, on, reason in tally.unusable:
                found[(symbol, reason)].append(on.isoformat() if on else "no date")
    return [
        Issue(
            f"record_unusable: {symbol}: Schwab sent records that could not be used "
            f"({reason}; {', '.join(sorted(set(dates)))}), so they are not in the totals.",
            ticker=symbol.replace("/", ".") if _TICKER_RE.match(symbol) else None,
        )
        for (symbol, reason), dates in found.items()
    ]


def _diagnostics(
    history: History, schwab_closes: int, journal_closes: int
) -> RealizedDiagnostics:
    return RealizedDiagnostics(
        accounts_read=history.accounts,
        years=[
            RealizedDiagnosticsYear(
                year=year,
                raw_transactions=tally.raw,
                transactions_by_type=dict(tally.types),
                items_by_asset_type=dict(tally.asset_types),
                position_effects=dict(tally.position_effects),
                options_missing_metadata=tally.options_missing_metadata,
                earliest_raw_date=min(tally.dates).isoformat() if tally.dates else None,
                latest_raw_date=max(tally.dates).isoformat() if tally.dates else None,
                normalized_legs=tally.legs,
                dropped=dict(tally.dropped),
                null_reasons={}
                if tally.dates
                else dict.fromkeys(
                    ("earliest_raw_date", "latest_raw_date"),
                    "no_dates: Schwab sent no dated transactions for this year.",
                ),
            )
            for year, tally in history.tallies.items()
        ],
        schwab_closes=schwab_closes,
        journal_closes=journal_closes,
    )


def build_response(
    year: int,
    lots: list[ClosedLot],
    history: Optional[History],
    unavailable: Optional[str] = None,
    synthetic: bool = False,
    issues: Iterable[Issue] = (),
    schwab_closes: int = 0,
    journal_closes: int = 0,
) -> RealizedPnlResponse:
    """``unavailable`` is the reason every figure is null, when nothing could be read."""
    reasons: dict[str, str] = {}
    window = diagnostics = None
    issues = list(issues)
    if history is None:
        reasons["data_window"] = reasons["diagnostics"] = unavailable
        issues.append(Issue(unavailable))
    else:
        diagnostics = _diagnostics(history, schwab_closes, journal_closes)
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
        account_wide = [reasons[name] for name in ("history", "shares_held") if name in reasons]
        issues = [*map(Issue, account_wide), *issues, *_unusable_issues(history, year)]
    complete = not any(issue.blocking for issue in issues)
    if not complete:
        reasons["complete"] = unavailable or (
            "incomplete: trades are missing or have no known cost, so the totals are partial. "
            "See warnings."
        )
    by_ticker: dict[str, list[ClosedLot]] = defaultdict(list)
    for lot in lots:
        by_ticker[lot.underlying].append(lot)
    # The journal and Schwab can write a share class differently: BRK.B and BRK/B.
    names = {name.replace("/", "."): name for name in by_ticker}
    partial = {
        names.get(issue.ticker, issue.ticker) for issue in issues if issue.blocking and issue.ticker
    }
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
        totals=_totals(lots, unavailable, complete),
        complete=complete,
        warnings=[issue.text for issue in sorted(issues, key=lambda i: not i.blocking)],
        diagnostics=diagnostics,
        by_ticker=[
            _ticker(name, by_ticker.get(name, []), name not in partial)
            for name in sorted(partial | set(by_ticker))
        ],
        notes=NOTES,
        null_reasons=reasons,
    )


def _read_journal(db: Session) -> list[JournalTrade]:
    def day(value: Optional[str]) -> Optional[date]:
        moment = _local_time(value)
        return moment.date() if moment else None

    rows = (
        db.query(Trade, Position.ticker)
        .join(Position, Trade.position_id == Position.id)
        .filter(Trade.trade_type.not_in(("buy_stock", "dividend")))
    )
    return [
        JournalTrade(
            ticker=ticker,
            trade_type=trade.trade_type,
            quantity=trade.quantity,
            strike=trade.strike,
            expiration=day(trade.expiration),
            on=day(trade.opened_at),
            closed_on=day(trade.closed_at),
        )
        for trade, ticker in rows
    ]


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
    realized = compute_realized(
        history.transactions, year, history.start, history.end, history.shares_held
    )
    issues, schwab_closes, journal_closes = find_issues(
        realized, _read_journal(db), year, history.end
    )
    return build_response(
        year,
        realized.rows,
        history,
        synthetic=synthetic,
        issues=issues,
        schwab_closes=schwab_closes,
        journal_closes=journal_closes,
    )
