"""The FIFO lot matching behind realized P&L: pure functions, fixture transactions."""

from datetime import date, datetime
from decimal import Decimal as D

import pytest

from app.services.realized_pnl import Transaction, compute_realized, holding_term

START, END = date(2024, 1, 1), date(2027, 3, 31)


class Book:
    """Builds transactions in order, so that each test reads as a trade diary."""

    def __init__(self):
        self.transactions = []

    def add(self, day, symbol, quantity, price, **extra):
        fields = {
            "account": "0", "kind": "trade", "underlying": symbol, "fees": D(0), **extra,
        }
        self.transactions.append(
            Transaction(
                id=str(len(self.transactions)),
                at=datetime.fromisoformat(f"{day}T10:00" if len(day) == 10 else day),
                symbol=symbol,
                quantity=D(str(quantity)),
                price=None if price is None else D(str(price)),
                **{**fields, "fees": D(str(fields["fees"]))},
            )
        )
        return self

    def option(self, day, quantity, price, put_call="put", strike=20, expires="2026-06-19",
               underlying="SOFI", **extra):
        symbol = f"{underlying} {expires} {put_call} {strike}"
        return self.add(
            day, symbol, quantity, price, underlying=underlying, put_call=put_call,
            strike=D(str(strike)), expiration=date.fromisoformat(expires),
            multiplier=D(100), **extra,
        )

    def realized(self, year=2026, start=START, end=END, held=None):
        held = None if held is None else {("0", k): D(str(v)) for k, v in held.items()}
        return compute_realized(self.transactions, year, start, end, held)

    def rows(self, **options):
        return self.realized(**options).rows


def pnls(rows):
    return [None if r.realized_pnl is None else float(r.realized_pnl) for r in rows]


# --- Stock ---


@pytest.mark.unit
def test_fifo_splits_a_sale_over_several_lots():
    book = Book().add("2025-01-10", "NOK", 100, 4).add("2026-02-10", "NOK", 100, 5)
    book.add("2026-05-01", "NOK", -150, 6)
    first, second = book.rows()
    assert (first.quantity, first.open_date, first.term) == (100, date(2025, 1, 10), "long_term")
    assert (second.quantity, second.open_date, second.term) == (50, date(2026, 2, 10), "short_term")
    assert pnls([first, second]) == [200.0, 50.0]


@pytest.mark.unit
def test_fees_raise_cost_and_lower_proceeds():
    book = Book().add("2026-01-05", "NOK", 100, 4, fees=1).add("2026-03-05", "NOK", -100, 5, fees=2)
    (row,) = book.rows()
    assert (row.cost_basis, row.proceeds, row.realized_pnl) == (D(401), D(498), D(97))


@pytest.mark.unit
def test_split_lots_add_up_to_the_cent():
    book = Book().add("2026-01-05", "NOK", 3, 1, fees="0.01")
    for day in ("2026-02-01", "2026-02-02", "2026-02-03"):
        book.add(day, "NOK", -1, 2)
    assert sum(r.cost_basis for r in book.rows()) == D("3.01")


@pytest.mark.unit
@pytest.mark.parametrize(
    "opened, closed, expected",
    [
        ("2025-03-10", "2026-03-09", "short_term"),
        ("2025-03-10", "2026-03-10", "short_term"),  # exactly one year is not more than one
        ("2025-03-10", "2026-03-11", "long_term"),
        ("2024-02-29", "2025-02-28", "short_term"),
        ("2024-02-29", "2025-03-01", "long_term"),
    ],
)
def test_one_year_boundary(opened, closed, expected):
    assert holding_term(date.fromisoformat(opened), date.fromisoformat(closed)) == expected


@pytest.mark.unit
def test_only_closes_in_the_year_count_but_earlier_sales_use_up_lots():
    book = Book().add("2024-05-01", "NOK", 100, 1).add("2024-06-01", "NOK", 100, 2)
    book.add("2025-12-31", "NOK", -100, 3).add("2026-01-01", "NOK", -100, 3)
    assert pnls(book.rows(year=2025)) == [200.0]
    assert pnls(book.rows(year=2026)) == [100.0]
    assert book.rows(year=2024) == []


@pytest.mark.unit
def test_short_sale_is_closed_by_buying_back():
    book = Book().add("2026-01-05", "NOK", -100, 6, effect="open")
    book.add("2026-02-05", "NOK", 100, 5, effect="close")
    (row,) = book.rows()
    assert (row.side, row.close_reason, row.holding_days) == ("short", "buy_to_close", 31)
    assert (row.proceeds, row.cost_basis, row.realized_pnl) == (D(600), D(500), D(100))
    assert any(note.startswith("short_sale") for note in row.notes)


@pytest.mark.unit
def test_accounts_do_not_share_lots():
    book = Book().add("2026-01-05", "NOK", 100, 4, account="1").add("2026-02-05", "NOK", -100, 5)
    assert pnls(book.rows()) == [None]


# --- Missing data ---


@pytest.mark.unit
def test_close_without_an_opening_lot_is_null_with_a_reason():
    (row,) = Book().add("2026-02-05", "NVDA", -10, 180).rows()
    assert row.proceeds == D(1800)
    assert (row.cost_basis, row.realized_pnl, row.open_date, row.term) == (None,) * 4
    for name in ("cost_basis", "realized_pnl", "open_date", "holding_days", "term", "wash_sale"):
        assert row.null_reasons[name]


@pytest.mark.unit
def test_shares_older_than_the_data_are_sold_first_and_have_no_cost():
    book = Book().add("2026-01-05", "SOFI", 100, 10).add("2026-06-01", "SOFI", -150, 12)
    # 50 held now, so 100 were already there before the data starts.
    first, second = book.rows(held={"SOFI": 50})
    assert (first.quantity, first.realized_pnl) == (100, None)
    assert (second.quantity, second.realized_pnl) == (50, D(100))


@pytest.mark.unit
def test_more_shares_in_the_data_than_held_makes_costs_unknown():
    book = Book().add("2026-01-05", "SOFI", 200, 10).add("2026-06-01", "SOFI", -50, 12)
    (row,) = book.rows(held={"SOFI": 50})
    assert row.realized_pnl is None
    assert row.null_reasons["cost_basis"].startswith("shares_do_not_reconcile")


@pytest.mark.unit
def test_missing_price_is_null():
    book = Book().add("2026-01-05", "NOK", 100, None).add("2026-02-05", "NOK", -100, 5)
    (row,) = book.rows()
    assert row.null_reasons["cost_basis"].startswith("price_missing")


# --- Splits and transfers ---


@pytest.mark.unit
def test_forward_split_keeps_cost_and_opening_date():
    book = Book().add("2025-01-05", "NVDA", 10, 1000)
    book.add("2025-06-10", "NVDA", 90, None, kind="split").add("2026-06-01", "NVDA", -100, 120)
    (row,) = book.rows()
    assert (row.realized_pnl, row.term) == (D(2000), "long_term")
    assert any("10-for-1" in note for note in row.notes)


@pytest.mark.unit
@pytest.mark.parametrize("kind, quantity", [("split", 37), ("split", -90), ("transfer", 100)])
def test_unclear_share_changes_are_flagged_not_guessed(kind, quantity):
    book = Book().add("2025-01-05", "NVDA", 100, 10)
    book.add("2025-06-10", "NVDA", quantity, None, kind=kind).add("2026-06-01", "NVDA", -10, 12)
    (row,) = book.rows()
    assert row.realized_pnl is None
    assert row.null_reasons["cost_basis"].startswith("share_adjustment_undetermined")


# --- Options ---


@pytest.mark.unit
def test_short_option_expires_worthless():
    book = Book().option("2026-05-01", -2, 0.5, fees=1.3, effect="open")
    book.option("2026-06-19", 2, 0, kind="expiration")
    (row,) = book.rows()
    assert (row.side, row.close_reason, row.close_date) == ("short", "expired", date(2026, 6, 19))
    assert (row.proceeds, row.cost_basis, row.realized_pnl) == (D("98.70"), 0, D("98.70"))


@pytest.mark.unit
def test_buy_to_close():
    book = Book().option("2026-05-01", -1, 1.0, fees=0.66, effect="open")
    book.option("2026-05-20", 1, 0.4, fees=0.66, effect="close")
    (row,) = book.rows()
    assert (row.close_reason, row.holding_days) == ("buy_to_close", 19)
    assert (row.proceeds, row.cost_basis, row.realized_pnl) == (D("99.34"), D("40.66"), D("58.68"))


@pytest.mark.unit
def test_long_options_sold_and_expired():
    book = Book().option("2026-05-01", 2, 1.0, "call", effect="open")
    book.option("2026-05-10", -1, 1.5, "call", effect="close")
    book.option("2026-06-19", -1, 0, "call", kind="expiration")
    sold, expired = book.rows()
    assert (sold.close_reason, sold.realized_pnl) == ("sale", D(50))
    assert (expired.side, expired.close_reason, expired.realized_pnl) == ("long", "expired", D(-100))


@pytest.mark.unit
def test_an_unmarked_opening_sale_is_recognized_once_the_contract_is_gone():
    book = Book().option("2026-05-01", -1, 1.0).option("2026-06-19", 1, 0, kind="expiration")
    assert pnls(book.rows()) == [100.0]


def _assigned_put(book, **removal):
    book.option("2026-05-01", -1, 2.0, fees=0.66, effect="open")
    return book.option("2026-06-19", 1, 0, **{"kind": "assignment", **removal})


@pytest.mark.unit
@pytest.mark.parametrize("delivery", ["trade", "transfer", None])
def test_put_assignment_folds_premium_into_basis(delivery):
    """The share leg may come as a trade, as a bare delivery, or not at all."""
    book = _assigned_put(Book())
    if delivery == "trade":
        book.add("2026-06-22", "SOFI", 100, 20)
    elif delivery == "transfer":
        book.add("2026-06-19", "SOFI", 100, None, kind="transfer", delivery=True)
    book.add("2026-08-03", "SOFI", -100, 21)
    option, stock = book.rows()
    assert (option.close_reason, option.realized_pnl) == ("assigned", 0)
    assert any("$199.34" in note for note in option.notes)
    # 2000 at the strike, less 199.34 of premium.
    assert (stock.cost_basis, stock.realized_pnl) == (D("1800.66"), D("299.34"))
    assert stock.close_reason == "sale"
    assert any(note.startswith("premium_folded_into_basis") for note in stock.notes)


@pytest.mark.unit
def test_covered_call_assignment_adds_premium_to_proceeds():
    book = Book().add("2025-01-10", "SOFI", 100, 15)
    book.option("2026-05-01", -1, 1.0, "call", effect="open")
    book.option("2026-06-19", 1, 0, "call", kind="assignment").add("2026-06-19", "SOFI", -100, 20)
    rows = book.rows()
    assert len(rows) == 2
    stock = next(r for r in rows if not r.is_option)
    assert (stock.proceeds, stock.cost_basis, stock.realized_pnl) == (D(2100), D(1500), D(600))
    assert (stock.close_reason, stock.term) == ("assigned", "long_term")
    assert any(note.startswith("premium_folded_into_proceeds") for note in stock.notes)


@pytest.mark.unit
def test_exercised_long_call_adds_premium_to_basis():
    book = Book().option("2026-05-01", 1, 1.0, "call", effect="open")
    book.option("2026-06-19", -1, 0, "call", kind="exercise").add("2026-07-01", "SOFI", -100, 25)
    option, stock = book.rows()
    assert option.close_reason == "exercised"
    assert (stock.cost_basis, stock.realized_pnl) == (D(2100), D(400))


@pytest.mark.unit
def test_assignments_share_one_delivery():
    book = Book()
    for price in (1.0, 3.0):
        book.option("2026-05-01", -1, price, strike=20, effect="open")
    for _ in range(2):
        book.option("2026-06-19", 1, 0, kind="assignment")
    book.add("2026-06-19", "SOFI", 200, 20).add("2026-08-03", "SOFI", -200, 20)
    stock = [r for r in book.rows() if not r.is_option]
    assert sum(r.quantity for r in stock) == 200
    assert sum(r.realized_pnl for r in stock) == D(400)


@pytest.mark.unit
def test_assignment_with_unknown_premium_leaves_the_stock_cost_unknown():
    book = Book().option("2026-06-19", 1, 0, kind="assignment").add("2026-08-03", "SOFI", -100, 21)
    option, stock = book.rows()
    assert option.realized_pnl is None
    assert stock.null_reasons["cost_basis"].startswith("option_premium_unknown")


@pytest.mark.unit
def test_unnamed_removal_is_settled_by_whether_shares_moved():
    assigned = _assigned_put(Book(), kind="removal").add("2026-06-22", "SOFI", 100, 20)
    (option,) = assigned.rows()
    assert option.close_reason == "assigned"
    (expired,) = _assigned_put(Book(), kind="removal").rows()
    assert (expired.close_reason, expired.realized_pnl) == ("expired", D("199.34"))
    assert all(any(n.startswith("inferred") for n in r.notes) for r in (option, expired))


@pytest.mark.unit
def test_unnamed_removal_before_expiration_is_not_guessed():
    book = Book().option("2026-05-01", -1, 2.0, effect="open").option("2026-05-20", 1, 0, kind="removal")
    (row,) = book.rows()
    assert (row.close_reason, row.realized_pnl) == (None, None)
    assert row.null_reasons["close_reason"].startswith("option_removal_unclassified")


# --- Wash sales ---


def _loss(*purchases, end=END, start=START):
    book = Book().add("2025-01-10", "SOFI", 100, 20).add("2026-06-15", "SOFI", -100, 15)
    for day in purchases:
        book.add(day, "SOFI", 10, 15)
    (row,) = book.rows(start=start, end=end)
    return row


@pytest.mark.unit
@pytest.mark.parametrize("bought", ["2026-05-16", "2026-06-15T15:00", "2026-07-15"])
def test_loss_with_a_purchase_within_30_days_is_a_wash_sale(bought):
    row = _loss(bought)
    assert row.wash_sale is True
    assert row.realized_pnl == D(-500)  # flagged, not adjusted
    assert any(note.startswith("wash_sale") for note in row.notes)


@pytest.mark.unit
@pytest.mark.parametrize("bought", ["2026-05-15", "2026-07-16"])
def test_purchase_31_days_away_is_not_a_wash_sale(bought):
    assert _loss(bought).wash_sale is False


@pytest.mark.unit
def test_gain_is_never_a_wash_sale():
    book = Book().add("2026-06-01", "SOFI", 100, 10).add("2026-06-15", "SOFI", -50, 15)
    assert book.rows()[0].wash_sale is False


@pytest.mark.unit
def test_the_lot_sold_is_not_its_own_replacement():
    book = Book().add("2026-06-01", "SOFI", 100, 20).add("2026-06-15", "SOFI", -100, 15)
    assert book.rows()[0].wash_sale is False
    partly = Book().add("2026-06-01", "SOFI", 100, 20).add("2026-06-15", "SOFI", -50, 15)
    assert partly.rows()[0].wash_sale is True


@pytest.mark.unit
def test_put_assignment_counts_as_a_purchase():
    book = Book().add("2025-01-10", "SOFI", 100, 30).add("2026-06-10", "SOFI", -100, 21)
    row = next(r for r in _assigned_put(book).rows() if not r.is_option)
    assert row.wash_sale is True


@pytest.mark.unit
def test_call_purchase_is_only_possibly_a_wash_sale():
    book = Book().add("2025-01-10", "SOFI", 100, 20).add("2026-06-01", "SOFI", -100, 15)
    (row,) = book.option("2026-06-10", 1, 1.0, "call", effect="open").rows()
    assert row.wash_sale is None
    assert row.null_reasons["wash_sale"].startswith("possible")


@pytest.mark.unit
def test_wash_sale_window_still_open_is_null():
    row = _loss(end=date(2026, 7, 1))
    assert row.wash_sale is None
    assert row.null_reasons["wash_sale"].startswith("not_yet_known")
