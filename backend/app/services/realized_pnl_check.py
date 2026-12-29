"""Is a realized P&L complete? Pure functions: no database, no network.

Schwab's transactions come first, and the journal is a second record of the same trades.
:mod:`app.services.realized_pnl_journal` turns closes that only the journal has into rows. A
close that neither source can account for means the totals are partial.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Iterable, Optional

from app.services.realized_pnl import POSTING_LAG, ZERO, ClosedLot, Realized

_CLOSED_SIDE = {
    "buy_put_close": "put",
    "assignment": "put",
    "buy_call_close": "call",
    "called_away": "call",
    "expired": None,  # the journal does not say which side expired
}
_OPENED_SIDE = {"sell_put": "put", "sell_call": "call"}
_REMOVED = ("expired", "assignment", "called_away")
# The journal keeps whole shares only.
_SHARE_TOLERANCE = Decimal(1)


@dataclass(frozen=True)
class JournalTrade:
    ticker: str
    trade_type: str
    quantity: int
    strike: Optional[float]
    expiration: Optional[date]
    on: Optional[date]
    closed_on: Optional[date] = None
    close_reason: Optional[str] = None
    premium: Optional[float] = None  # per share, negative when paid
    unit_amount: Optional[float] = None  # price per share of stock
    fees: float = 0.0
    side: Optional[str] = None  # put or call, once ``settle_expirations`` has run


@dataclass(frozen=True)
class Issue:
    text: str
    ticker: Optional[str] = None
    blocking: bool = True  # False: worth saying, but the totals are still complete


@dataclass(frozen=True)
class Instrument:
    ticker: str
    put_call: Optional[str] = None
    strike: Optional[Decimal] = None
    expiration: Optional[date] = None

    def __str__(self) -> str:
        if self.put_call is None:
            return f"{self.ticker} stock"
        expires = self.expiration or "unknown"
        return f"{self.ticker} {self.put_call} {self.strike.normalize():f} exp {expires}"


@dataclass
class _Closes:
    quantity: Decimal = ZERO
    dates: tuple[date, ...] = ()

    def add(self, quantity, on: date) -> None:
        self.quantity += quantity
        self.dates += (on,)


Closes = dict[Instrument, _Closes]


def plain_ticker(name: str) -> str:
    """Schwab writes share classes as BRK/B, the journal may use BRK.B."""
    return name.strip().upper().replace("/", ".")


def _dates(values: Iterable[date]) -> str:
    return ", ".join(day.isoformat() for day in sorted(set(values)))


def _contracts(quantity: Decimal) -> str:
    return f"{quantity.normalize():f}"


def tally_closes(rows: Iterable[ClosedLot]) -> Closes:
    closes: Closes = defaultdict(_Closes)
    for row in rows:
        strike = None if row.strike is None else Decimal(row.strike)
        key = Instrument(plain_ticker(row.underlying), row.put_call, strike, row.expiration)
        closes[key].add(row.quantity, row.close_date)
    return dict(closes)


def _tally_opens(trades: Iterable[JournalTrade]) -> dict[Instrument, Decimal]:
    opened: dict[Instrument, Decimal] = defaultdict(Decimal)
    for t in trades:
        if t.trade_type in _OPENED_SIDE and t.strike is not None:
            opened[option_key(t, _OPENED_SIDE[t.trade_type])] += t.quantity
    return opened


def settle_expirations(trades: Iterable[JournalTrade], schwab: Closes) -> list[JournalTrade]:
    """Set the side of every option trade, and give full expirations their missing row.

    The journal does not say whether a put or a call expired; the opening trades do. It can
    also mark an opening row as fully expired without a closing row.
    """
    trades = [t for t in trades if t.on]
    opened = _tally_opens(trades)
    used: dict[Instrument, Decimal] = defaultdict(Decimal)
    result = []
    # Closes that name their side come first, so an expiration gets what is left.
    for t in sorted(trades, key=lambda t: t.trade_type == "expired"):
        side = _OPENED_SIDE.get(t.trade_type) or _CLOSED_SIDE.get(t.trade_type)
        if t.trade_type in _CLOSED_SIDE and t.strike is not None:
            if side is None:
                side = max(
                    ("put", "call"),
                    key=lambda s: (
                        opened.get(option_key(t, s), ZERO) - used[option_key(t, s)],
                        schwab.get(option_key(t, s), _Closes()).quantity
                        - used[option_key(t, s)],
                    ),
                )
            used[option_key(t, side)] += t.quantity
        result.append(replace(t, side=side))

    for index, t in enumerate(result):
        if (
            t.trade_type in _OPENED_SIDE
            and t.close_reason == "full_expiration"
            and t.expiration
            and t.strike is not None
            and option_key(t, t.side) not in used
        ):
            result[index] = replace(t, closed_on=None, close_reason=None)
            result.append(
                replace(
                    result[index],
                    trade_type="expired",
                    on=t.expiration,
                    premium=0.0,
                    fees=0.0,
                )
            )
    return result


def close_date(t: JournalTrade) -> date:
    """The day a close counts. Expirations and assignments are posted a business day late."""
    return min(t.on, t.expiration) if t.trade_type in _REMOVED and t.expiration else t.on


def journal_closes(
    trades: Iterable[JournalTrade], year: int, data_end: date, schwab: Closes
) -> Closes:
    """Everything the journal says was closed in ``year``.

    An option leg can also be marked closed on its opening row, without a closing row. That
    counts only when its contract has no closing row at all, so nothing counts twice.
    """
    closes: Closes = defaultdict(_Closes)
    marked: list[tuple[Instrument, JournalTrade]] = []
    has_closing_row: set[Instrument] = set()
    for t in settle_expirations(trades, schwab):
        if t.trade_type == "sell_stock":
            if t.on.year == year:
                closes[Instrument(plain_ticker(t.ticker))].add(t.quantity, t.on)
        elif t.strike is None:
            continue
        elif t.trade_type in _OPENED_SIDE:
            if t.closed_on:
                marked.append((option_key(t, t.side), t))
        elif t.trade_type in _CLOSED_SIDE:
            key = option_key(t, t.side)
            has_closing_row.add(key)
            if close_date(t).year == year:
                closes[key].add(t.quantity, close_date(t))

    for key, t in marked:
        settled = t.closed_on <= data_end - POSTING_LAG  # Schwab has had time to post it
        if key not in has_closing_row and t.closed_on.year == year and settled:
            closes[key].add(t.quantity, t.closed_on)
    return dict(closes)


def option_key(t: JournalTrade, side: str) -> Instrument:
    strike = Decimal(str(round(t.strike, 3)))
    return Instrument(plain_ticker(t.ticker), side, strike, t.expiration)


def _journal_issues(schwab: Closes, journal: Closes, filled_in: Closes) -> list[Issue]:
    issues = []
    delivered: dict[str, Decimal] = defaultdict(Decimal)
    for key, closed in journal.items():
        found = max(
            (source.get(key, _Closes()) for source in (schwab, filled_in)),
            key=lambda closes: closes.quantity,
        )
        tolerance = ZERO if key.put_call else _SHARE_TOLERANCE
        if closed.quantity - found.quantity > tolerance:
            issues.append(
                Issue(
                    f"schwab_close_missing: {key}: the journal has {_contracts(closed.quantity)} "
                    f"closed ({_dates(closed.dates)}), but only "
                    f"{_contracts(found.quantity)} could be accounted for. The difference is not in the totals.",
                    key.ticker,
                )
            )
        if key.put_call == "call":
            # A call that was assigned sold its shares; the journal has no sale row for them.
            delivered[key.ticker] += closed.quantity * 100

    extra: dict[str, list[str]] = defaultdict(list)
    for key, closed in schwab.items():
        known = journal.get(key, _Closes()).quantity
        if not key.put_call:
            known += delivered[key.ticker] + _SHARE_TOLERANCE
        if closed.quantity > known:
            extra[key.ticker].append(f"{key} ({_dates(closed.dates)})")
    issues += [
        Issue(
            f"journal_close_missing: {ticker}: Schwab has closes the journal lacks. They are "
            f"in the totals: {'; '.join(names)}.",
            ticker,
            blocking=False,
        )
        for ticker, names in extra.items()
    ]
    return issues


def _ledger_issues(realized: Realized) -> list[Issue]:
    unknown: dict[tuple[str, str, str], list[ClosedLot]] = defaultdict(list)
    for row in realized.rows:
        if row.realized_pnl is None:
            reason = row.null_reasons["realized_pnl"]
            unknown[(row.underlying, row.symbol, reason)].append(row)
    issues = []
    for (underlying, symbol, reason), rows in unknown.items():
        code, _, text = reason.partition(": ")
        quantity = _contracts(sum((row.quantity for row in rows), ZERO))
        issues.append(
            Issue(
                f"{code}: {symbol}: {quantity} closed ({_dates(r.close_date for r in rows)}) "
                f"but not counted: {text}",
                plain_ticker(underlying),
            )
        )
    undated: dict[str, list[ClosedLot]] = defaultdict(list)
    for row in realized.rows:
        if row.realized_pnl is not None and row.term is None:
            undated[row.symbol].append(row)
    for symbol, rows in undated.items():
        issues.append(
            Issue(
                f"term_unknown: {symbol}: the original purchase date of the shares closed on "
                f"{_dates(r.close_date for r in rows)} is not known. The result is in the total, "
                "but in neither the short-term nor the long-term part.",
                plain_ticker(rows[0].underlying),
                blocking=False,
            )
        )
    for lot in realized.unmatched_opens:
        if lot.quantity is None:
            text = (
                f"unmatched_open: {lot.symbol}: Schwab's transactions leave more shares than "
                f"are held now, so a sale since {lot.opened} is missing."
            )
        else:
            text = (
                f"unmatched_open: {lot.symbol}: {_contracts(lot.quantity)} opened {lot.opened} "
                "has expired, but no transaction shows how it was closed."
            )
        issues.append(Issue(text, plain_ticker(lot.underlying)))
    return issues


def find_issues(
    realized: Realized,
    trades: Iterable[JournalTrade],
    year: int,
    data_end: date,
    filled_in: Optional[Closes] = None,
) -> tuple[list[Issue], int, int]:
    """Return the issues, blocking ones first, and how many instruments each side closed.

    ``filled_in`` is what the journal itself could be turned into rows for.
    """
    schwab = tally_closes(row for row in realized.rows if row.source == "schwab")
    journal = journal_closes(trades, year, data_end, schwab)
    issues = [*_journal_issues(schwab, journal, filled_in or {}), *_ledger_issues(realized)]
    issues.sort(key=lambda issue: (not issue.blocking, issue.ticker or "", issue.text))
    return issues, len(schwab), len(journal)
