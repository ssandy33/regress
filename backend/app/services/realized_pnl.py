"""Realized gains and losses from brokerage transactions. No database, no network.

``compute_realized`` takes normalized transactions (see
:mod:`app.services.realized_pnl_schwab`) and returns one row per closed lot.

* Lots are matched first in, first out, per account and per symbol (options by their
  full OCC symbol).
* Fees are part of the money on both sides: they raise the cost of a buy and lower the
  proceeds of a sale.
* Assignment and exercise follow the IRS treatment: the option closes at zero, and its
  premium moves into the cost or the proceeds of the stock that was delivered.
* Nothing is guessed. A lot whose cost is not known gives a row with a null result and
  a reason.

All money is ``Decimal``. Lots are split to the cent, so the rows of a sale always add
up to exactly what the sale brought in.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Iterable, Literal, Mapping, Optional

ZERO = Decimal(0)
_CENT = Decimal("0.01")
# Fractional-share dust left by rounding at the broker.
_QUANTITY_TOLERANCE = Decimal("0.0001")

WASH_SALE_DAYS = 30
# An assignment on a Friday can post its share delivery the next business day.
_DELIVERY_MAX_GAP = timedelta(days=5)
# An option that expires on a Friday can be posted after a long weekend.
POSTING_LAG = timedelta(days=4)

# "transfer_in" opens a lot that was moved here. "transfer" is a share change of unknown cause.
Kind = Literal[
    "trade", "removal", "expiration", "assignment", "exercise", "split", "transfer", "transfer_in"
]
BasisSource = Literal["schwab_position_average_price", "schwab_transfer_cost", "journal"]
CloseReason = Literal["sale", "buy_to_close", "expired", "assigned", "exercised"]
Term = Literal["short_term", "long_term"]

NO_OPENING_LOT = (
    "no_opening_lot: the purchase or opening trade is not in the available transactions, "
    "so its cost is unknown."
)
PREMIUM_UNKNOWN = (
    "option_premium_unknown: these shares came from an option whose opening trade is not in "
    "the available transactions, so the premium cannot be added to the figures."
)
_INFERRED_NOTES = {
    "expiration": "inferred: Schwab did not name the reason; no shares moved at the strike.",
    "assignment": "inferred: Schwab did not name the reason; shares moved at the strike.",
    "exercise": "inferred: Schwab did not name the reason; shares moved at the strike.",
}
PRICE_MISSING = "price_missing: Schwab sent no usable price for this transaction."
ADJUSTMENT_UNKNOWN = (
    "share_adjustment_undetermined: a split, transfer or other share change for this ticker "
    "could not be worked out from the transactions."
)
TRANSFER_COST_UNKNOWN = (
    "transferred_in: Schwab sent no cost for this transferred position, and neither the "
    "holdings nor the journal has one."
)
TRANSFER_DATE_UNKNOWN = "transferred_in: original purchase date unknown"
UNRECONCILED = (
    "shares_do_not_reconcile: the transactions add up to more shares than Schwab says are "
    "held, so some sales are missing and the lots cannot be trusted."
)
REMOVAL_UNKNOWN = (
    "option_removal_unclassified: Schwab removed this option before expiration without saying "
    "why."
)


@dataclass(frozen=True)
class Holding:
    """What an account holds now. ``quantity`` is negative for a short position."""

    quantity: Decimal
    average_price: Optional[Decimal] = None  # per share, also for options
    is_option: bool = False


@dataclass(frozen=True)
class Transaction:
    """One security movement. ``quantity`` is positive when received, negative when given."""

    id: str
    account: str
    at: datetime  # naive, in the trader's time zone
    kind: Kind
    symbol: str
    underlying: str
    quantity: Decimal
    price: Optional[Decimal]  # per share, also for options
    fees: Decimal = ZERO
    effect: Optional[Literal["open", "close"]] = None
    put_call: Optional[Literal["put", "call"]] = None
    strike: Optional[Decimal] = None
    expiration: Optional[date] = None
    multiplier: Decimal = Decimal(1)
    # True for a share movement that is not an ordinary trade.
    delivery: bool = False
    note: str = ""
    # Schwab's record does not settle whether this was received or given.
    direction_unsure: bool = False
    # For a transfer in: when the position was first opened, and where its cost comes from.
    acquired: Optional[date] = None
    basis_source: Optional[BasisSource] = None

    @property
    def is_option(self) -> bool:
        return self.put_call is not None

    @property
    def net_cash(self) -> Optional[Decimal]:
        """Signed dollars after fees: positive when money came in."""
        if self.price is None:
            return None
        return (-self.quantity * self.price * self.multiplier - self.fees).quantize(_CENT)


@dataclass
class ClosedLot:
    account: str
    transaction_id: str
    underlying: str
    symbol: str
    put_call: Optional[str]
    strike: Optional[Decimal]
    expiration: Optional[date]
    side: Literal["long", "short"]
    quantity: Decimal
    proceeds: Optional[Decimal]
    cost_basis: Optional[Decimal]
    open_date: Optional[date]
    close_date: date
    close_reason: Optional[CloseReason]
    notes: list[str] = field(default_factory=list)
    null_reasons: dict[str, str] = field(default_factory=dict)
    wash_sale: Optional[bool] = None
    source: Literal["schwab", "journal"] = "schwab"
    basis_source: Optional[BasisSource] = None
    transferred_in: bool = False

    @property
    def is_option(self) -> bool:
        return self.put_call is not None

    @property
    def realized_pnl(self) -> Optional[Decimal]:
        if self.proceeds is None or self.cost_basis is None:
            return None
        return self.proceeds - self.cost_basis

    @property
    def holding_days(self) -> Optional[int]:
        return None if self.open_date is None else (self.close_date - self.open_date).days

    @property
    def term(self) -> Optional[Term]:
        return None if self.open_date is None else holding_term(self.open_date, self.close_date)


@dataclass
class _Lot:
    side: Literal["long", "short"]
    quantity: Decimal
    cash: Optional[Decimal]  # what a long lot cost, or what a short lot brought in
    opened: Optional[date]
    opened_by: Optional[str]
    unknown: str = ""  # why ``cash`` is None
    notes: list[str] = field(default_factory=list)
    arrived: Optional[date] = None  # the day of the transaction that brought it here
    transferred_in: bool = False
    basis_source: Optional[BasisSource] = None


@dataclass(frozen=True)
class Purchase:
    id: str
    underlying: str
    on: date
    quantity: Decimal
    is_option: bool


def holding_term(opened: date, closed: date) -> Term:
    """Long-term only when closed after the one-year anniversary of the opening date."""
    try:
        anniversary = opened.replace(year=opened.year + 1)
    except ValueError:  # Feb 29
        anniversary = date(opened.year + 1, 2, 28)
    return "long_term" if closed > anniversary else "short_term"


def _take(total: Optional[Decimal], part: Decimal, whole: Decimal) -> Optional[Decimal]:
    """The cents of ``total`` that belong to ``part`` out of ``whole``."""
    if total is None or part == whole:
        return total
    return (total * part / whole).quantize(_CENT)


@dataclass(frozen=True)
class UnmatchedOpen:
    """An opening trade whose close is not in the transactions, though there must be one."""

    underlying: str
    symbol: str
    opened: date
    quantity: Optional[Decimal]  # None for stock: only the ticker's total is known to be off


@dataclass(frozen=True)
class Realized:
    rows: list[ClosedLot]
    unmatched_opens: list[UnmatchedOpen]
    closed: list[ClosedLot] = field(default_factory=list)  # every year that was read
    purchases: list[Purchase] = field(default_factory=list)


def _event_order(t: Transaction):
    # An option expires or is assigned after the day's trading.
    at = t.at if t.kind == "trade" else datetime.combine(t.at.date(), time.max)
    return (at, t.effect != "open", t.id)


# --- Transfers: which way did it move? ---


def settle_directions(
    transactions: Iterable[Transaction], held: Optional[Mapping[tuple[str, str], Decimal]]
) -> list[Transaction]:
    """Correct legs that Schwab's record leaves open, using what the account holds now.

    A stock leg that looks given away, with nothing in the data to give, was received when
    the account still holds that many shares. An option leg is settled by the position held
    now or, once the contract is gone, by the way it was removed.
    """
    result = sorted(transactions, key=_event_order)
    moves: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for t in result:
        moves[(t.account, t.symbol)] += t.quantity
    received: set[tuple[str, str]] = set()
    running: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for index, t in enumerate(result):
        key = (t.account, t.symbol)
        now = (held or {}).get(key, ZERO)
        others = moves[key] - t.quantity
        if t.kind == "removal" and not running[key]:
            # Nothing to remove, and the position shows up later: it was moved in.
            if now * t.quantity > 0 or others * t.quantity < 0:
                t = result[index] = replace(t, kind="transfer_in")
        elif t.kind == "transfer" and t.quantity > 0 and not running[key]:
            # The first shares of an account that had none cannot be a split.
            if held is None or abs(now - moves[key]) <= _QUANTITY_TOLERANCE:
                t = result[index] = replace(t, kind="transfer_in")
        if t.direction_unsure and t.quantity < 0:
            if t.is_option:
                flip = now > 0 or (not now and others < 0)
            else:
                # Read as received, the account must not start out short.
                fits = now - others + t.quantity >= -_QUANTITY_TOLERANCE
                flip = key not in received and now >= -t.quantity and fits
            if flip:
                moves[key] -= 2 * t.quantity
                note = "" if t.is_option else (
                    "still_held: Schwab's record does not say which way these shares moved. "
                    "The account still holds them, so they were moved in, not sold."
                )
                t = result[index] = replace(
                    t, quantity=-t.quantity, kind="transfer_in", note=note
                )
        if t.quantity > 0:
            received.add(key)
        running[key] += t.quantity
    return result


# --- Assignment and exercise: pair each option with the shares it delivered ---


def _orient_removals(transactions: Iterable[Transaction]) -> list[Transaction]:
    """Point every option removal against the position it removes.

    A removal can only shrink a position. Schwab sometimes sends its quantity unsigned,
    which would make an expiring long option look like a short one.
    """
    held: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    result = []
    swapped: dict[str, Kind] = {"assignment": "exercise", "exercise": "assignment"}
    for t in sorted(transactions, key=_event_order):
        if t.is_option:
            key = (t.account, t.symbol)
            if t.kind != "trade" and held[key] * t.quantity > 0:
                t = replace(t, quantity=-t.quantity, kind=swapped.get(t.kind, t.kind))
            held[key] += t.quantity
        result.append(t)
    return result


def _delivered_shares(option: Transaction) -> Decimal:
    """Signed shares the account receives. Works for assignment and for exercise.

    ``option.quantity`` is positive when a short option is removed, negative for a long
    one. A put assigned to its writer, or a call used by its owner, brings shares in.
    """
    shares = option.quantity * option.multiplier
    return shares if option.put_call == "put" else -shares


def _link_deliveries(
    transactions: Iterable[Transaction],
) -> tuple[list[Transaction], dict[str, list[Transaction]]]:
    """Settle why each option was removed, and move delivered shares under that option.

    Returns the remaining transactions and, by option transaction id, its share legs.
    """
    stream: dict[str, Transaction] = {t.id: t for t in transactions}
    unclaimed = {
        t.id: t.quantity
        for t in stream.values()
        if not t.is_option
        and (t.kind in ("trade", "transfer") or (t.kind == "transfer_in" and t.delivery))
    }
    links: dict[str, list[Transaction]] = {}

    removals = [
        t for t in stream.values() if t.kind in ("removal", "assignment", "exercise")
    ]
    # Events Schwab named come first, so an unnamed removal cannot take their shares.
    for option in sorted(removals, key=lambda t: (t.kind == "removal", t.at, t.id)):
        needed = _delivered_shares(option)
        named = option.kind != "removal"
        candidates = sorted(
            (
                stock
                for stock_id, left in unclaimed.items()
                if left * needed > 0
                and (stock := stream[stock_id]).account == option.account
                and stock.symbol == option.underlying
                and abs(stock.at.date() - option.at.date()) <= _DELIVERY_MAX_GAP
                and (
                    (stock.price == option.strike and (named or stock.at.date() >= option.at.date()))
                    or (stock.delivery and (named or stock.price in (None, ZERO, option.strike)))
                )
            ),
            key=lambda t: (not t.delivery, abs(t.at - option.at), t.id),
        )
        if not named:
            available = sum((abs(unclaimed[c.id]) for c in candidates), ZERO)
            if available >= abs(needed):
                kind: Kind = "assignment" if option.quantity > 0 else "exercise"
            elif option.expiration and option.at.date() >= option.expiration:
                kind = "expiration"
            else:
                continue
            option = replace(option, kind=kind, note=_INFERRED_NOTES[kind])
            stream[option.id] = option
            if kind == "expiration":
                continue

        legs = []
        for stock in candidates:
            if not needed:
                break
            left = unclaimed[stock.id]
            taken = left if abs(left) <= abs(needed) else needed
            fees = (stock.fees * taken / stock.quantity).quantize(_CENT)
            legs.append(
                replace(
                    stock,
                    id=f"{stock.id}:{option.id}",
                    quantity=taken,
                    price=option.strike,
                    fees=fees,
                    kind="trade",
                )
            )
            unclaimed[stock.id] = left - taken
            needed -= taken
        if needed:
            # The contract fixes both the share count and the price, so this is not a guess.
            legs.append(
                replace(
                    option,
                    id=f"{option.id}:shares",
                    kind="trade",
                    symbol=option.underlying,
                    quantity=needed,
                    price=option.strike,
                    fees=ZERO if legs else option.fees,
                    effect=None,
                    put_call=None,
                    strike=None,
                    expiration=None,
                    multiplier=Decimal(1),
                    note="shares_from_contract: Schwab listed no share movement, so the shares "
                    "come from the contract's own terms.",
                )
            )
        links[option.id] = legs

    remaining = []
    for transaction in stream.values():
        left = unclaimed.get(transaction.id, transaction.quantity)
        if left == transaction.quantity:
            remaining.append(transaction)
        elif left:
            fees = (transaction.fees * left / transaction.quantity).quantize(_CENT)
            remaining.append(replace(transaction, quantity=left, fees=fees))
    return remaining, links


# --- The lot ledger ---


class _Ledger:
    def __init__(self) -> None:
        self.lots: dict[tuple[str, str], list[_Lot]] = defaultdict(list)
        self.closed: list[ClosedLot] = []
        self.purchases: list[Purchase] = []
        # Stocks whose share count is wrong: no lot of theirs has a trustworthy cost.
        self.untrusted: set[tuple[str, str]] = set()
        # Symbols known to have had no position before the data starts. A sale with nothing
        # to sell is then a short sale, even when Schwab does not mark it as opening.
        self.started_empty: set[tuple[str, str]] = set()
        # An opening trade of each symbol, for its underlying and expiration.
        self.instruments: dict[tuple[str, str], Transaction] = {}
        # Closing transaction id -> opening transaction id -> quantity it used up.
        self._consumed: dict[str, dict[Optional[str], Decimal]] = defaultdict(
            lambda: defaultdict(Decimal)
        )

    def apply(
        self,
        t: Transaction,
        close_reason: Optional[CloseReason] = None,
        extra_cash: Optional[Decimal] = ZERO,
        unknown: str = "",
        notes: Iterable[str] = (),
    ) -> None:
        """Close opposite lots first, then open a lot with whatever is left.

        ``extra_cash`` is option premium folded into a share delivery, signed like
        ``net_cash``. ``None`` means the premium is unknown.
        """
        notes = [*filter(None, [t.note]), *notes]
        key = (t.account, t.symbol)
        cash = t.net_cash
        if cash is None:
            unknown = unknown or PRICE_MISSING
            if t.kind == "transfer_in":
                unknown = TRANSFER_COST_UNKNOWN
        elif extra_cash is None:
            cash, unknown = None, unknown or PREMIUM_UNKNOWN
        else:
            cash += extra_cash
        bought = t.quantity > 0
        # Dollars on this side of the trade: cost when buying, proceeds when selling.
        amount = None if cash is None else (-cash if bought else cash)
        left = abs(t.quantity)
        closes: Literal["long", "short"] = "short" if bought else "long"
        reason = close_reason or ("buy_to_close" if bought else "sale")

        if not (t.is_option and t.effect == "open"):
            lots = self.lots[key]
            while left and (lot := next((x for x in lots if x.side == closes), None)):
                size = min(left, lot.quantity)
                lot_cash = _take(lot.cash, size, lot.quantity)
                part = _take(amount, size, left)
                self._close(t, lot, size, lot_cash, part, reason, unknown, notes)
                lot.quantity -= size
                if lot.cash is not None:
                    lot.cash -= lot_cash
                if amount is not None:
                    amount -= part
                left -= size
                if not lot.quantity:
                    lots.remove(lot)
        if not left:
            return

        # An unmarked option trade with nothing to close is an opening trade. If that is
        # wrong, the lot outlives its contract and is reported by ``unmatched_opens``.
        moved_in = t.kind == "transfer_in"
        opens = moved_in or t.effect == "open" or (
            t.effect is None and (t.is_option or bought or key in self.started_empty)
        )
        if not opens:
            missing = _Lot(closes, left, None, None, None, unknown=NO_OPENING_LOT)
            self._close(t, missing, left, None, amount, reason, unknown, notes)
            return
        if key in self.untrusted:
            amount, unknown = None, UNRECONCILED
        side: Literal["long", "short"] = "long" if bought else "short"
        # Moving a position between accounts is not a purchase: its own date counts.
        opened = t.acquired if moved_in else t.at.date()
        self.lots[key].append(
            _Lot(
                side,
                left,
                amount,
                opened,
                t.id,
                unknown=unknown,
                notes=notes,
                arrived=t.at.date(),
                transferred_in=moved_in,
                basis_source=None if amount is None else t.basis_source,
            )
        )
        self.instruments[key] = t
        if bought and opened and (not t.is_option or t.put_call == "call"):
            self.purchases.append(Purchase(t.id, t.underlying, opened, left, t.is_option))

    def _close(self, t, lot, size, lot_cash, part, reason, unknown, notes) -> None:
        long = lot.side == "long"
        proceeds, cost = (part, lot_cash) if long else (lot_cash, part)
        reasons: dict[str, str] = {}
        opening_side, closing_side = (
            ("cost_basis", "proceeds") if long else ("proceeds", "cost_basis")
        )
        if lot_cash is None:
            reasons[opening_side] = lot.unknown
        if part is None:
            reasons[closing_side] = unknown
        if reasons:
            reasons["realized_pnl"] = next(iter(reasons.values()))
        if lot.opened is None:
            undated = TRANSFER_DATE_UNKNOWN if lot.transferred_in else lot.unknown
            reasons.update(dict.fromkeys(("open_date", "holding_days", "term"), undated))
        row_notes = [*lot.notes, *notes]
        if not long and not t.is_option:
            row_notes.append(
                "short_sale: the holding period is counted from the day the short was opened."
            )
        self.closed.append(
            ClosedLot(
                account=t.account,
                transaction_id=t.id,
                underlying=t.underlying,
                symbol=t.symbol,
                put_call=t.put_call,
                strike=t.strike,
                expiration=t.expiration,
                side=lot.side,
                quantity=size,
                proceeds=proceeds,
                cost_basis=cost,
                open_date=lot.opened,
                close_date=t.at.date(),
                close_reason=reason,
                notes=row_notes,
                null_reasons=reasons,
                basis_source=lot.basis_source,
                transferred_in=lot.transferred_in,
            )
        )
        self._consumed[t.id][lot.opened_by] += size

    def settle_option(self, option: Transaction, legs: list[Transaction]) -> None:
        """Assignment or exercise: the option closes at 0, its premium goes to the shares."""
        assigned = option.kind == "assignment"
        reason: CloseReason = "assigned" if assigned else "exercised"
        first = len(self.closed)
        self.apply(replace(option, price=ZERO, fees=ZERO, effect="close"), reason)
        rows = self.closed[first:]
        premium: Optional[Decimal] = ZERO
        for row in rows:
            opening = row.proceeds if row.side == "short" else row.cost_basis
            if opening is None:
                premium = None
                continue
            if premium is not None:
                premium += opening if row.side == "short" else -opening
            row.proceeds = row.cost_basis = ZERO
            row.notes += [
                f"{option.kind}: the option closed at 0.",
                f"premium_folded_into_stock: ${opening} of premium is counted in the stock's "
                "figures, not here.",
            ]

        total = sum((abs(leg.quantity) for leg in legs), ZERO)
        for leg in legs:
            size = abs(leg.quantity)
            part = _take(premium, size, total)
            if premium is not None:
                premium -= part
            total -= size
            notes = [f"{option.kind}: shares moved at the {option.put_call}'s strike."]
            if part is not None:
                bought = leg.quantity > 0
                where = "basis" if bought else "proceeds"
                # Cash in raises proceeds but lowers cost.
                verb = "added to" if (part > 0) != bought else "taken off"
                notes.append(
                    f"premium_folded_into_{where}: ${abs(part)} of option premium was {verb} "
                    f"the {'cost basis' if bought else 'proceeds'} of {size.normalize():f} "
                    "shares."
                )
            self.apply(leg, reason, extra_cash=part, notes=notes)

    def adjust_shares(self, t: Transaction) -> None:
        """Apply a split, or give up on the ticker's costs when the change is unclear."""
        lots = self.lots[(t.account, t.symbol)]
        held = sum((lot.quantity for lot in lots if lot.side == "long"), ZERO)
        shorts = any(lot.side == "short" for lot in lots)
        if t.kind == "split" and t.quantity > 0 and held and not shorts:
            ratio = Fraction(held + t.quantity) / Fraction(held)
            if ratio.denominator <= 4:
                for lot in lots:
                    lot.quantity = lot.quantity * ratio.numerator / ratio.denominator
                    lot.notes.append(
                        f"split_adjusted: {ratio.numerator}-for-{ratio.denominator}."
                    )
                return
        for lot in lots:
            lot.cash, lot.unknown = None, ADJUSTMENT_UNKNOWN
        if t.quantity > 0:
            lots.append(
                _Lot("long", t.quantity, None, None, t.id, unknown=ADJUSTMENT_UNKNOWN)
            )
            return
        left = -t.quantity
        while left and lots:
            size = min(left, lots[0].quantity)
            lots[0].quantity -= size
            left -= size
            if not lots[0].quantity:
                lots.pop(0)

    def unmatched_opens(self, year: int, data_end: date) -> list[UnmatchedOpen]:
        """Lots still open that should be gone, if the missing close can fall in ``year``."""
        result = []
        for key, t in self.instruments.items():
            lots = [lot for lot in self.lots[key] if lot.arrived and lot.arrived.year <= year]
            if t.is_option:
                gone = t.expiration and t.expiration < data_end - POSTING_LAG
                if gone and year <= t.expiration.year:
                    result += [
                        UnmatchedOpen(t.underlying, t.symbol, lot.arrived, lot.quantity)
                        for lot in lots
                    ]
            elif key in self.untrusted and lots:
                result.append(UnmatchedOpen(t.underlying, t.symbol, lots[0].arrived, None))
        return result

    def flag_wash_sales(
        self, data_start: date, data_end: date, elsewhere: Iterable[Purchase]
    ) -> None:
        window = timedelta(days=WASH_SALE_DAYS)
        by_underlying = defaultdict(list)
        for bought in [*self.purchases, *elsewhere]:
            by_underlying[bought.underlying].append(bought)
        for row in self.closed:
            pnl = row.realized_pnl
            if pnl is None:
                row.null_reasons["wash_sale"] = "result_unknown: only a loss can be a wash sale."
                continue
            if pnl >= 0:
                row.wash_sale = False
                continue
            # The purchase being sold is not its own replacement, unless part of it is kept.
            used = self._consumed[row.transaction_id]
            near = [
                b
                for b in by_underlying[row.underlying]
                if abs(b.on - row.close_date) <= window and b.quantity > used.get(b.id, ZERO)
            ]
            stock = next((b for b in near if not b.is_option), None)
            if stock:
                row.wash_sale = True
                row.notes.append(
                    f"wash_sale: {row.underlying} stock was bought on {stock.on}, within "
                    f"{WASH_SALE_DAYS} days of this loss. The basis is not adjusted."
                )
            elif near:
                row.null_reasons["wash_sale"] = (
                    f"possible: {row.underlying} calls were bought on {near[0].on}. Options may "
                    "or may not count as substantially identical."
                )
            elif row.close_date + window > data_end:
                row.null_reasons["wash_sale"] = (
                    f"not_yet_known: buying {row.underlying} up to {row.close_date + window} "
                    "would make this a wash sale. No such purchase so far."
                )
            elif row.close_date - window < data_start:
                row.null_reasons["wash_sale"] = (
                    "history_missing: the 30 days before this sale are not fully covered."
                )
            else:
                row.wash_sale = False


def compute_realized(
    transactions: Iterable[Transaction],
    year: int,
    data_start: date,
    data_end: date,
    shares_held: Optional[Mapping[tuple[str, str], Decimal]] = None,
    purchases_elsewhere: Iterable[Purchase] = (),
) -> Realized:
    """Return every lot closed in ``year``, oldest first, and the opens with a lost close.

    ``shares_held`` is what Schwab says each account holds at ``data_end``, keyed by
    (account, symbol). With it, shares owned before ``data_start`` are recognized: first
    in, first out sells those first, and their cost is unknown. Without it (``None``),
    such shares cannot be noticed and a later purchase is matched instead.
    ``purchases_elsewhere`` only count for the wash-sale flags.
    """
    ledger = _run_ledger(transactions, data_end, shares_held)
    ledger.flag_wash_sales(data_start, data_end, purchases_elsewhere)
    rows = [row for row in ledger.closed if row.close_date.year == year]
    return Realized(
        rows=sorted(rows, key=lambda r: (r.close_date, r.symbol)),
        unmatched_opens=ledger.unmatched_opens(year, data_end),
        closed=ledger.closed,
        purchases=ledger.purchases,
    )


@dataclass(frozen=True)
class OpenLot:
    side: Literal["long", "short"]
    quantity: Decimal
    cash: Optional[Decimal]
    opened: Optional[date]


def open_lots(transactions: Iterable[Transaction], as_of: date) -> dict[str, list[OpenLot]]:
    """The lots of a single account that were open at the end of ``as_of``, by symbol."""
    ledger = _run_ledger([t for t in transactions if t.at.date() <= as_of], as_of, None)
    return {
        symbol: [OpenLot(lot.side, lot.quantity, lot.cash, lot.opened) for lot in lots]
        for (_, symbol), lots in ledger.lots.items()
    }


def take_part(lot: ClosedLot, quantity: Decimal) -> ClosedLot:
    """The first ``quantity`` of a closed lot, with its share of the money."""
    return replace(
        lot,
        quantity=quantity,
        proceeds=_take(lot.proceeds, quantity, lot.quantity),
        cost_basis=_take(lot.cost_basis, quantity, lot.quantity),
        notes=list(lot.notes),
        null_reasons=dict(lot.null_reasons),
    )


def _run_ledger(
    transactions: Iterable[Transaction],
    data_end: date,
    shares_held: Optional[Mapping[tuple[str, str], Decimal]],
) -> _Ledger:
    stream, links = _link_deliveries(_orient_removals(transactions))
    ledger = _Ledger()

    stock_moves: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    expired_moves: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for t in [*stream, *(leg for legs in links.values() for leg in legs)]:
        if not t.is_option:
            stock_moves[(t.account, t.symbol)] += t.quantity
        elif t.expiration and t.expiration < data_end:
            expired_moves[(t.account, t.symbol)] += t.quantity
    # An expired contract is gone now, so if its moves cancel out it began at zero.
    ledger.started_empty |= {key for key, change in expired_moves.items() if not change}

    if shares_held is not None:
        for key, change in stock_moves.items():
            before = shares_held.get(key, ZERO) - change
            if before > _QUANTITY_TOLERANCE:
                ledger.lots[key].append(
                    _Lot("long", before, None, None, None, unknown=NO_OPENING_LOT)
                )
            elif before < -_QUANTITY_TOLERANCE:
                ledger.untrusted.add(key)
            else:
                ledger.started_empty.add(key)

    for t in sorted(stream, key=_event_order):
        if t.id in links:
            ledger.settle_option(t, links[t.id])
        elif t.kind == "expiration":
            ledger.apply(replace(t, price=ZERO, effect="close"), "expired")
        elif t.kind == "removal":
            first = len(ledger.closed)
            ledger.apply(replace(t, price=None, effect="close"), unknown=REMOVAL_UNKNOWN)
            for row in ledger.closed[first:]:
                row.close_reason = None
                row.null_reasons["close_reason"] = REMOVAL_UNKNOWN
        elif t.kind in ("split", "transfer"):
            ledger.adjust_shares(t)
        else:
            ledger.apply(t)

    return ledger
