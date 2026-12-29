"""The journal's part in realized P&L. Pure functions: no database, no network.

Schwab only returns what happened in an account since it was opened. Positions moved there
come without their history, and closes in the old account are not there at all. The journal
fills both gaps:

* :func:`price_transfers` gives a transferred position its cost and its original date.
* :func:`fill_in` adds the closes that Schwab does not have. The journal goes through the
  same lot ledger as Schwab's transactions, so fees, first in first out and assignments work
  the same way.

Where both have a close, Schwab's row is used.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Mapping, Optional

from app.services.realized_pnl import (
    POSTING_LAG,
    ZERO,
    ClosedLot,
    Holding,
    OpenLot,
    Purchase,
    Realized,
    Transaction,
    UnmatchedOpen,
    compute_realized,
    open_lots,
    settle_directions,
    take_part,
)
from app.services.realized_pnl_check import (
    Issue,
    JournalTrade,
    close_date,
    find_issues,
    option_key,
    plain_ticker,
    settle_expirations,
    tally_closes,
)

ACCOUNT = "journal"
# How far apart the two records may date the same event.
_SAME_EVENT = timedelta(days=5)
_ONE_SHARE = Decimal(1)
_DOLLAR = Decimal(1)
_OPENS = {"sell_put", "sell_call"}
_BUYS_BACK = {"buy_put_close", "buy_call_close"}
_ASSIGNED = {"assignment", "called_away"}

NOT_AT_SCHWAB = "from_journal: Schwab's transactions do not have this close."


def _decimal(value: Optional[float]) -> Optional[Decimal]:
    return None if value is None else Decimal(str(value))


def journal_transactions(
    trades: Iterable[JournalTrade], spelling: Mapping[str, str]
) -> list[Transaction]:
    """The journal as ledger records. ``trades`` come from ``settle_expirations``.

    ``spelling`` maps a plain ticker to the way Schwab writes it.
    """
    result = []
    for number, t in enumerate(sorted(trades, key=lambda t: t.on)):
        ticker = spelling.get(plain_ticker(t.ticker), plain_ticker(t.ticker))
        quantity = Decimal(t.quantity)
        common = {
            "id": f"{ACCOUNT}-{number:06d}",
            "account": ACCOUNT,
            "at": datetime.combine(close_date(t), time.min),
            "underlying": ticker,
            "fees": _decimal(t.fees) or ZERO,
        }
        if t.trade_type in ("buy_stock", "sell_stock"):
            bought = t.trade_type == "buy_stock"
            result.append(
                Transaction(
                    **common,
                    kind="trade",
                    symbol=ticker,
                    quantity=quantity if bought else -quantity,
                    price=_decimal(t.unit_amount),
                    effect="open" if bought else "close",
                )
            )
            continue
        if t.strike is None or t.side is None:
            continue
        opens = t.trade_type in _OPENS
        traded = opens or t.trade_type in _BUYS_BACK
        price = _decimal(t.premium) if traded else ZERO
        contract = option_key(t, t.side)
        symbol = f"{ticker} {t.side} {contract.strike}"
        if t.expiration:
            code = f"{t.expiration:%y%m%d}{t.side[0].upper()}{int(contract.strike * 1000):08d}"
            symbol = f"{ticker} {code}"
        result.append(
            Transaction(
                **common,
                kind="trade"
                if traded
                else "assignment"
                if t.trade_type in _ASSIGNED
                else "expiration",
                symbol=symbol,
                quantity=-quantity if opens else quantity,
                price=None if price is None else abs(price),
                effect="open" if opens else "close",
                put_call=t.side,
                strike=contract.strike,
                expiration=t.expiration,
                multiplier=Decimal(100),
            )
        )
    return result


# --- Transferred positions ---


def _journal_lot(t: Transaction, journal: list[Transaction]) -> Optional[OpenLot]:
    """The journal's lot for a position that was moved, when there is exactly one."""
    side = "long" if t.quantity > 0 else "short"
    lots = [
        lot
        for lot in open_lots(journal, t.at.date()).get(t.symbol, [])
        if lot.side == side and lot.quantity == abs(t.quantity)
    ]
    if len({lot.opened for lot in lots}) > 1 and t.net_cash is not None:
        lots = [lot for lot in lots if _same_money(lot.cash, t.net_cash)]
    return lots[0] if len({lot.opened for lot in lots}) == 1 else None


def _same_money(a: Optional[Decimal], b: Optional[Decimal]) -> bool:
    return a is not None and b is not None and abs(abs(a) - abs(b)) <= _DOLLAR


def price_transfers(
    transactions: Iterable[Transaction],
    holdings: Mapping[tuple[str, str], Holding],
    journal: list[Transaction],
    window_start: Optional[date],
) -> list[Transaction]:
    """Give every position that was moved in a cost and, from the journal, its real date.

    Schwab's average price covers the whole holding, so it is only used for a transfer when
    nothing else was bought.
    """
    transactions = list(transactions)
    other_opens = {
        (t.account, t.symbol, t.quantity > 0)
        for t in transactions
        if t.kind in ("trade", "split", "transfer") and t.effect != "close"
    }
    result = []
    for t in transactions:
        if t.kind == "trade" and t.is_option and t.effect is None and window_start:
            # A moved option can look like a trade on the day it arrived.
            lot = _journal_lot(t, journal)
            if lot and lot.opened < window_start and _same_money(lot.cash, t.net_cash):
                t = replace(
                    t,
                    kind="transfer_in",
                    acquired=lot.opened,
                    basis_source="schwab_transfer_cost",
                    note=f"transferred_in: moved into this account on {t.at.date()}. The journal "
                    f"has it opened on {lot.opened}.",
                )
            result.append(t)
            continue
        if t.kind != "transfer_in":
            result.append(t)
            continue

        lot = _journal_lot(t, journal)
        holding = holdings.get((t.account, t.symbol))
        average = None
        if holding and holding.average_price and holding.quantity * t.quantity > 0:
            average = holding.average_price
        mixed = (t.account, t.symbol, t.quantity > 0) in other_opens
        price, fees, source, where = None, ZERO, None, "unknown"
        if average and not mixed:
            price, source, where = average, "schwab_position_average_price", "Schwab's average price"
        elif t.price:
            price, fees = t.price, t.fees
            source, where = "schwab_transfer_cost", "the transfer record"
        elif lot and lot.cash is not None:
            price = lot.cash / (abs(t.quantity) * t.multiplier)
            source, where = "journal", "the journal"
        elif average:
            price, source = average, "schwab_position_average_price"
            where = "Schwab's average price, which also covers other purchases"
        note = f"transferred_in: moved into this account on {t.at.date()}. Cost from {where}."
        result.append(
            replace(
                t,
                price=price,
                fees=fees,
                basis_source=source,
                acquired=lot.opened if lot else None,
                note=" ".join(filter(None, [t.note, note])),
            )
        )
    return result


# --- Closes only the journal has ---


def _key(row: ClosedLot):
    return (plain_ticker(row.underlying), row.put_call, row.strike, row.expiration)


def _is_same_event(
    mine: ClosedLot, schwab: ClosedLot, window_start: Optional[date]
) -> bool:
    if abs(mine.close_date - schwab.close_date) <= _SAME_EVENT:
        return True
    # A contract identifies itself, so its dates may differ. But Schwab cannot have a close
    # from before its data starts, and stock sales of one ticker can be different sales.
    early = window_start is not None and mine.close_date < window_start - POSTING_LAG
    return mine.is_option and not early


def _borrow_cost(schwab: ClosedLot, mine: ClosedLot) -> ClosedLot:
    """Schwab's close with the journal's opening side, for a lot Schwab has no opening for."""
    opening = "proceeds" if mine.side == "short" else "cost_basis"
    closing = "cost_basis" if mine.side == "short" else "proceeds"
    if (
        schwab.realized_pnl is not None
        or getattr(schwab, closing) is None
        or mine.realized_pnl is None
        or mine.close_reason in ("assigned", "exercised")
        or (mine.side, mine.quantity) != (schwab.side, schwab.quantity)
    ):
        return schwab
    solved = {opening, "realized_pnl", "open_date", "holding_days", "term", "wash_sale"}
    reasons = {k: v for k, v in schwab.null_reasons.items() if k not in solved}
    if "wash_sale" in mine.null_reasons:
        reasons["wash_sale"] = mine.null_reasons["wash_sale"]
    return replace(
        schwab,
        **{opening: getattr(mine, opening)},
        open_date=mine.open_date,
        wash_sale=mine.wash_sale,
        basis_source="journal",
        null_reasons=reasons,
        notes=[*schwab.notes, "basis_from_journal: Schwab has no opening trade for this lot."],
    )


@dataclass
class _Pool:
    """What is left of Schwab's closes to match with the journal's."""

    rows: list[ClosedLot]
    left: list[Decimal] = field(init=False)
    improved: dict[int, ClosedLot] = field(default_factory=dict)  # by id() of Schwab's row

    def __post_init__(self) -> None:
        self.left = [row.quantity for row in self.rows]
        self._by_key = defaultdict(list)
        for index, row in enumerate(self.rows):
            self._by_key[_key(row)].append(index)

    def unmatched(self, mine: ClosedLot, window_start: Optional[date]) -> Decimal:
        """Use up Schwab's closes of the same instrument. Returns what they do not cover."""
        left = mine.quantity
        same = [
            i
            for i in self._by_key[_key(mine)]
            if self.left[i] and _is_same_event(mine, self.rows[i], window_start)
        ]
        for i in sorted(same, key=lambda i: abs(self.rows[i].close_date - mine.close_date)):
            size = min(left, self.left[i])
            if size == mine.quantity == self.rows[i].quantity:
                self.improved[id(self.rows[i])] = _borrow_cost(self.rows[i], mine)
            self.left[i] -= size
            left -= size
            if not left:
                break
        # The journal keeps whole shares only.
        rounding = not mine.is_option and left < mine.quantity and left <= _ONE_SHARE
        return ZERO if rounding else left


def _purchases_only_at_schwab(
    schwab: Iterable[Purchase], journal: list[Transaction]
) -> list[Purchase]:
    known = [(t.underlying, t.quantity, t.at.date()) for t in journal if t.quantity > 0]
    known += [
        (t.underlying, t.quantity * 100, t.at.date())
        for t in journal
        if t.kind == "assignment" and t.put_call == "put"
    ]
    return [
        p
        for p in schwab
        if not any(
            p.underlying == name and p.quantity == quantity and abs(p.on - day) <= _SAME_EVENT
            for name, quantity, day in known
        )
    ]


@dataclass(frozen=True)
class Result:
    realized: Realized  # Schwab's rows and the journal's
    issues: list[Issue]
    schwab_closes: int
    journal_closes: int
    transfers: list[Transaction]


def fill_in(
    schwab: Realized,
    trades: list[JournalTrade],
    journal: list[Transaction],
    year: int,
    data_end: date,
    window_start: Optional[date],
) -> tuple[Realized, list[Issue], int, int]:
    """Add the closes Schwab does not have, then check that every close is accounted for."""
    first = min((t.at.date() for t in journal), default=data_end)
    elsewhere = _purchases_only_at_schwab(schwab.purchases, journal)
    mine = compute_realized(journal, year, first, data_end, None, elsewhere)

    pool = _Pool(schwab.closed)
    added, surprises = [], []
    for row in mine.rows:
        left = pool.unmatched(row, window_start)
        # An assigned option has no result of its own: its premium is in the stock.
        if not left or (row.is_option and row.close_reason == "assigned"):
            continue
        note = NOT_AT_SCHWAB
        if window_start and row.close_date < window_start:
            note += f" Its history starts on {window_start}."
        row = take_part(row, left)
        row.notes = [n for n in row.notes if not n.startswith("shares_from_contract")] + [note]
        row.source = "journal"
        row.basis_source = None if row.realized_pnl is None else "journal"
        added.append(row)
        covered = window_start and window_start <= row.close_date <= data_end - POSTING_LAG
        if covered and row.realized_pnl is not None:
            surprises.append(
                Issue(
                    f"journal_only_close: {row.symbol}: the journal has "
                    f"{row.quantity.normalize():f} closed on {row.close_date}, on a date Schwab's "
                    "transactions cover, but they do not have it. It is in the totals; check the "
                    "journal.",
                    plain_ticker(row.underlying),
                    blocking=False,
                )
            )

    rows = [pool.improved.get(id(row), row) for row in schwab.rows] + added
    combined = replace(
        schwab,
        rows=sorted(rows, key=lambda r: (r.close_date, r.symbol)),
        unmatched_opens=_never_closed(schwab, mine, trades),
    )
    issues, at_schwab, in_journal = find_issues(
        combined, trades, year, data_end, tally_closes(mine.rows)
    )
    issues = sorted([*issues, *surprises], key=lambda issue: not issue.blocking)
    return combined, issues, at_schwab, in_journal


def _never_closed(
    schwab: Realized, mine: Realized, trades: list[JournalTrade]
) -> list[UnmatchedOpen]:
    """Opening trades whose close neither source has."""

    def closed(rows: Iterable[ClosedLot]) -> dict[str, Decimal]:
        total: dict[str, Decimal] = defaultdict(Decimal)
        for row in rows:
            total[row.symbol] += row.quantity
        return total

    by_schwab, by_journal = closed(schwab.closed), closed(mine.closed)
    # The journal says these were closed, without saying how: reported by ``find_issues``.
    marked = {(plain_ticker(t.ticker), t.expiration) for t in trades if t.closed_on}
    opens = [
        lot
        for lot in schwab.unmatched_opens
        if lot.quantity is None or by_journal[lot.symbol] < lot.quantity
    ]
    reported = {lot.symbol for lot in opens}
    opens += [
        lot
        for lot in mine.unmatched_opens
        if lot.quantity is not None
        and lot.symbol not in reported
        and by_schwab[lot.symbol] < lot.quantity
        and not any(
            plain_ticker(lot.underlying) == name and expires and f"{expires:%y%m%d}" in lot.symbol
            for name, expires in marked
        )
    ]
    return opens


def realize(
    transactions: Iterable[Transaction],
    trades: Iterable[JournalTrade],
    year: int,
    data_start: date,
    data_end: date,
    holdings: Optional[Mapping[tuple[str, str], Holding]] = None,
    window_start: Optional[date] = None,
) -> Result:
    """Realized rows for ``year`` from Schwab's transactions and the journal together.

    ``window_start`` is the date of Schwab's first transaction, None when it has none.
    """
    held = None if holdings is None else {key: h.quantity for key, h in holdings.items()}
    transactions = settle_directions(transactions, held)
    spelling = {plain_ticker(t.underlying): t.underlying for t in transactions}

    # Which side expired can depend on Schwab's closes, so those are worked out first.
    closes = tally_closes(compute_realized(transactions, year, data_start, data_end, held).closed)
    trades = settle_expirations(trades, closes)
    journal = journal_transactions(trades, spelling)

    transactions = price_transfers(transactions, holdings or {}, journal, window_start)
    schwab = compute_realized(transactions, year, data_start, data_end, held)
    combined, issues, at_schwab, in_journal = fill_in(
        schwab, trades, journal, year, data_end, window_start
    )
    return Result(
        realized=combined,
        issues=issues,
        schwab_closes=at_schwab,
        journal_closes=in_journal,
        transfers=[t for t in transactions if t.kind == "transfer_in"],
    )
