"""Is a realized P&L complete? Pure functions: no database, no network.

Schwab's transactions are the source of the figures, and the journal is a second record of
the same trades. A close that only the journal knows means Schwab's data has a hole, so the
totals are partial. The journal is never used for the figures themselves.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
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


def _ticker(name: str) -> str:
    """Schwab writes share classes as BRK/B, the journal may use BRK.B."""
    return name.strip().upper().replace("/", ".")


def _dates(values: Iterable[date]) -> str:
    return ", ".join(day.isoformat() for day in sorted(set(values)))


def _contracts(quantity: Decimal) -> str:
    return f"{quantity.normalize():f}"


def schwab_closes(rows: Iterable[ClosedLot]) -> Closes:
    closes: Closes = defaultdict(_Closes)
    for row in rows:
        strike = None if row.strike is None else Decimal(row.strike)
        key = Instrument(_ticker(row.underlying), row.put_call, strike, row.expiration)
        closes[key].add(row.quantity, row.close_date)
    return dict(closes)


def journal_closes(
    trades: Iterable[JournalTrade], year: int, data_end: date, schwab: Closes
) -> Closes:
    """Everything the journal says was closed in ``year``.

    An option leg can also be marked closed on its opening row, without a closing row. That
    counts only when its contract has no closing row at all, so nothing counts twice.
    """
    trades = [t for t in trades if t.on]
    closes: Closes = defaultdict(_Closes)
    opened: dict[Instrument, Decimal] = defaultdict(Decimal)
    marked: list[tuple[Instrument, JournalTrade]] = []
    for t in trades:
        if t.trade_type in _OPENED_SIDE and t.strike is not None:
            key = _option(t, _OPENED_SIDE[t.trade_type])
            opened[key] += t.quantity
            if t.closed_on:
                marked.append((key, t))

    has_closing_row: set[Instrument] = set()
    used: dict[Instrument, Decimal] = defaultdict(Decimal)
    # Closes that name their side come first, so an expiration gets what is left.
    for t in sorted(trades, key=lambda t: t.trade_type == "expired"):
        if t.trade_type == "sell_stock":
            if t.on.year == year:
                closes[Instrument(_ticker(t.ticker))].add(t.quantity, t.on)
            continue
        if t.trade_type not in _CLOSED_SIDE or t.strike is None:
            continue
        side = _CLOSED_SIDE[t.trade_type]
        if side is None:
            side = max(
                ("put", "call"),
                key=lambda s: (
                    opened.get(_option(t, s), ZERO) - used[_option(t, s)],
                    schwab.get(_option(t, s), _Closes()).quantity - used[_option(t, s)],
                ),
            )
        key = _option(t, side)
        used[key] += t.quantity
        has_closing_row.add(key)
        on = t.on
        if t.trade_type in _REMOVED and t.expiration:
            on = min(on, t.expiration)  # posted on the next business day
        if on.year == year:
            closes[key].add(t.quantity, on)

    for key, t in marked:
        settled = t.closed_on <= data_end - POSTING_LAG  # Schwab has had time to post it
        if key not in has_closing_row and t.closed_on.year == year and settled:
            closes[key].add(t.quantity, t.closed_on)
    return dict(closes)


def _option(t: JournalTrade, side: str) -> Instrument:
    strike = Decimal(str(round(t.strike, 3)))
    return Instrument(_ticker(t.ticker), side, strike, t.expiration)


def _journal_issues(schwab: Closes, journal: Closes) -> list[Issue]:
    issues = []
    delivered: dict[str, Decimal] = defaultdict(Decimal)
    for key, closed in journal.items():
        found = schwab.get(key, _Closes())
        tolerance = ZERO if key.put_call else _SHARE_TOLERANCE
        if closed.quantity - found.quantity > tolerance:
            issues.append(
                Issue(
                    f"schwab_close_missing: {key}: the journal has {_contracts(closed.quantity)} "
                    f"closed ({_dates(closed.dates)}), Schwab's transactions have "
                    f"{_contracts(found.quantity)}. The difference is not in the totals.",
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
                _ticker(underlying),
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
                "has expired, but Schwab's transactions do not show how it was closed."
            )
        issues.append(Issue(text, _ticker(lot.underlying)))
    return issues


def find_issues(
    realized: Realized, trades: Iterable[JournalTrade], year: int, data_end: date
) -> tuple[list[Issue], int, int]:
    """Return the issues, blocking ones first, and how many instruments each side closed."""
    schwab = schwab_closes(realized.rows)
    journal = journal_closes(trades, year, data_end, schwab)
    issues = [*_journal_issues(schwab, journal), *_ledger_issues(realized)]
    issues.sort(key=lambda issue: (not issue.blocking, issue.ticker or "", issue.text))
    return issues, len(schwab), len(journal)
