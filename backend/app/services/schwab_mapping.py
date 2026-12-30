"""Turn Schwab Trader API transactions into journal option trades.

What Schwab really sends has no ``instruction``: a fill is a TRADE whose
``transferItems`` start with CURRENCY fee items, followed by one item per contract with
a signed ``amount`` and usually a ``positionEffect``. Reading those records is already
solved by :func:`app.services.realized_pnl_schwab.normalize_transactions`; this module
decides what each one means for the journal, which only tracks *short* options.

Pure functions: the caller passes in the journal's rows, nothing here reads a database.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from app.services.realized_pnl import Transaction
from app.services.realized_pnl_schwab import (
    TRADER_TZ,
    YearTally,
    _local_time,
    normalize_transactions,
)

# (ticker, "put" | "call", strike, expiration)
Contract = tuple[str, str, float, str]

_OPEN = {"put": "sell_put", "call": "sell_call"}
_BUY_CLOSE = {"put": "buy_put_close", "call": "buy_call_close"}
_ASSIGNED = {"put": "assignment", "call": "called_away"}
OPENING_TYPES = frozenset(_OPEN.values())
_SIDES = {
    trade_type: side
    for names in (_OPEN, _BUY_CLOSE, _ASSIGNED)
    for side, trade_type in names.items()
}
# How far apart Schwab may post an option's removal and the shares it delivered.
_DELIVERY_DAYS = 4


@dataclass(frozen=True)
class JournalOption:
    """One option trade already in the journal."""

    ticker: str
    trade_type: str
    strike: float
    expiration: str
    contracts: int
    opened_at: str


@dataclass(frozen=True)
class _Event:
    """One option leg. ``quantity`` is negative when contracts were sold."""

    account: int
    stamp: str
    day: date
    text: str
    leg: Transaction

    @property
    def contract(self) -> Contract:
        leg = self.leg
        return (leg.underlying, leg.put_call, float(leg.strike), leg.expiration.isoformat())


def local_day(stamp: str) -> Optional[date]:
    """The trader's calendar day of a journal or Schwab timestamp."""
    moment = _local_time(stamp)
    return moment.date() if moment else None


def _stamp(raw: dict) -> str:
    """When it happened, in UTC. Only a date when Schwab sends no time of day."""
    moments = [
        moment
        for name in ("time", "tradeDate", "transactionDate")
        if (moment := _local_time(raw.get(name)))
    ]
    timed = next((m for m in moments if (m.hour, m.minute, m.second) != (0, 0, 0)), None)
    if timed is None:
        return moments[0].date().isoformat()
    in_utc = timed.replace(tzinfo=TRADER_TZ).astimezone(timezone.utc)
    return in_utc.isoformat(timespec="seconds")


def _is_transfer(raw: dict) -> bool:
    return (
        str(raw.get("type") or "").upper() == "JOURNAL"
        or not float(raw.get("netAmount") or 0)
        and "transfer" in str(raw.get("description") or "").lower()
    )


def _merge_fills(events: Iterable[_Event]) -> list[_Event]:
    """Add up fills of one contract at the same second.

    One order is often filled in parts. The journal tells trades apart by contract and
    time, so parts with the same time would otherwise count as duplicates of each other.
    """
    merged: dict[tuple, _Event] = {}
    for event in events:
        leg = event.leg
        key = (event.contract, event.stamp, leg.kind, leg.effect, leg.quantity > 0)
        first = merged.get(key)
        if first is None:
            merged[key] = event
            continue
        total = first.leg.quantity + leg.quantity
        price = None
        if first.leg.price is not None and leg.price is not None:
            value = first.leg.price * first.leg.quantity + leg.price * leg.quantity
            price = value / total
        merged[key] = replace(
            first,
            leg=replace(first.leg, quantity=total, price=price, fees=first.leg.fees + leg.fees),
        )
    return list(merged.values())


class _Ledger:
    """What the journal holds, updated as the new trades are walked in order."""

    def __init__(self, journal: Iterable[JournalOption]) -> None:
        self.short: Counter[Contract] = Counter()
        self.long: Counter[Contract] = Counter()
        self._journaled: Counter[tuple] = Counter()
        either_side = []
        for row in journal:
            self._journaled[self._key(row)] += row.contracts
            side = _SIDES.get(row.trade_type)
            if side is None:
                either_side.append(row)
                continue
            sign = 1 if row.trade_type in OPENING_TYPES else -1
            contract = (row.ticker, side, row.strike, row.expiration)
            self.short[contract] += sign * row.contracts
        for row in either_side:  # "expired" does not say which side it closed
            put, call = (
                (row.ticker, side, row.strike, row.expiration) for side in ("put", "call")
            )
            self.short[put if self.short[put] > 0 else call] -= row.contracts

    @staticmethod
    def _key(row: JournalOption) -> tuple:
        # A contract expires once, and a CSV and the API can date that differently.
        day = None if row.trade_type == "expired" else local_day(row.opened_at)
        return (row.ticker, row.trade_type, row.strike, row.expiration, day)

    def take_journaled(self, row: JournalOption) -> bool:
        """True when the journal already has this trade.

        Compared by contract and day, counting contracts: a row typed in by hand or read
        from a CSV does not carry Schwab's time.
        """
        key = self._key(row)
        if self._journaled[key] <= 0:
            return False
        self._journaled[key] -= row.contracts
        return True


def _classify(event: _Event, ledger: _Ledger, deliveries: list[_Event]) -> tuple[str, str]:
    """Return ``(trade_type, "")``, or ``("", why it is not a journal trade)``."""
    leg, contract = event.leg, event.contract
    side, has_short = leg.put_call, ledger.short[contract] > 0
    if leg.kind == "trade":
        if leg.quantity < 0:
            long = ledger.long[contract] > 0
            closes = leg.effect == "close" or (leg.effect is None and long)
            return ("", "long_option") if closes else (_OPEN[side], "")
        closes = leg.effect == "close" or (leg.effect is None and has_short)
        return (_BUY_CLOSE[side], "") if closes else ("", "long_option")
    if leg.kind == "expiration":
        return "expired", ""
    if leg.kind == "assignment" or (leg.kind == "exercise" and has_short):
        return _ASSIGNED[side], ""
    if leg.kind == "exercise":
        return "", "long_option"
    if leg.kind != "removal":
        return "", "transfer"
    # Removed without saying why: assigned when the shares moved too, else expired.
    shares = abs(leg.quantity) * 100 * (1 if side == "put" else -1)
    for other in deliveries:
        stock = other.leg
        if (
            other.account == event.account
            and stock.underlying == leg.underlying
            and stock.quantity == shares
            and abs((other.day - event.day).days) <= _DELIVERY_DAYS
            and stock.price in (None, Decimal(0), leg.strike)
        ):
            return _ASSIGNED[side], ""
    if event.day >= leg.expiration:
        return "expired", ""
    return "", "unclear_removal"


def map_transactions(
    accounts: Iterable[Iterable[dict]], journal: Iterable[JournalOption]
) -> tuple[list[dict], Counter]:
    """Map every account's raw transactions to journal trades, oldest first.

    Returns ``(trades, skipped)``. A trade the journal already has is returned with
    ``already_journaled`` set. ``skipped`` counts what is not an option trade the journal
    tracks, by reason; ``no_open_leg`` is a close whose opening the journal never had,
    which would otherwise close some other contract.
    """
    options: list[_Event] = []
    deliveries: list[_Event] = []
    skipped: Counter[str] = Counter()
    for account, raws in enumerate(accounts):
        seen: dict[str, list[dict]] = {}
        for raw in raws:
            if _is_transfer(raw):
                skipped["transfer"] += 1
                continue
            tally = YearTally()
            legs = normalize_transactions([raw], str(account), tally, seen)
            skipped.update(tally.dropped)
            for leg in legs:
                stamp = _stamp(raw)
                event = _Event(
                    account, stamp, local_day(stamp), str(raw.get("description") or ""), leg
                )
                if not leg.put_call:
                    deliveries.append(event)
                    skipped["stock"] += 1
                elif leg.expiration is None:
                    skipped["option_unreadable"] += 1
                elif leg.kind == "trade" and leg.price is None:
                    skipped["no_price"] += 1
                else:
                    options.append(event)

    ledger = _Ledger(journal)
    trades: list[dict] = []
    for event in sorted(_merge_fills(options), key=lambda e: e.stamp):
        leg, contract = event.leg, event.contract
        contracts = int(abs(leg.quantity))
        ticker, side, strike, expiration = contract

        def row(trade_type: str) -> JournalOption:
            return JournalOption(
                ticker, trade_type, strike, expiration, contracts, event.stamp
            )

        trade_type, why_not = _classify(event, ledger, deliveries)
        known = bool(trade_type) and ledger.take_journaled(row(trade_type))
        if why_not == "long_option" and leg.kind == "trade" and leg.quantity > 0:
            # Without a positionEffect, a close that is already journaled looks like a
            # purchase, because the journal no longer has anything to close.
            if leg.effect is None and ledger.take_journaled(row(_BUY_CLOSE[side])):
                trade_type, why_not, known = _BUY_CLOSE[side], "", True
            else:
                ledger.long[contract] += contracts
        elif why_not == "long_option":
            ledger.long[contract] -= contracts
        if why_not:
            skipped[why_not] += 1
            continue
        if not known:
            if trade_type in OPENING_TYPES:
                ledger.short[contract] += contracts
            elif ledger.short[contract] > 0:
                ledger.short[contract] -= contracts
            else:
                skipped["no_open_leg"] += 1
                continue
        premium = float(leg.price or 0) if leg.kind == "trade" else 0.0
        trades.append(
            {
                "ticker": ticker,
                "trade_type": trade_type,
                "strike": strike,
                "expiration": expiration,
                "premium": round(-premium if trade_type in _BUY_CLOSE.values() else premium, 4),
                "fees": round(max(float(leg.fees), 0.0), 2),
                "quantity": contracts,
                "opened_at": event.stamp,
                "already_journaled": known,
            }
        )
    return trades, skipped
