"""Comparing Schwab's closes with the journal's: pure functions."""

from datetime import date
from decimal import Decimal as D

import pytest

from app.services.realized_pnl import ClosedLot, Realized, UnmatchedOpen
from app.services.realized_pnl_check import JournalTrade, find_issues

END, EXPIRES = date(2026, 12, 28), date(2026, 2, 20)


def closed(underlying="MARA", put_call="put", quantity=1, on=date(2026, 2, 5), **extra):
    terms = (D(15), EXPIRES) if put_call else (None, None)
    return ClosedLot(
        account="0", transaction_id="1", underlying=underlying, symbol=underlying,
        put_call=put_call, strike=terms[0], expiration=terms[1], side="short",
        quantity=D(quantity), open_date=date(2026, 1, 5), close_date=on,
        close_reason="buy_to_close",
        **{"proceeds": D(90), "cost_basis": D(180), **extra},
    )


def journal(kind, on=date(2026, 2, 5), ticker="MARA", quantity=1, closed_on=None):
    stock = kind == "sell_stock"
    return JournalTrade(
        ticker, kind, quantity, None if stock else 15.0, None if stock else EXPIRES, on, closed_on
    )


def check(rows=(), trades=(), opens=()):
    issues, _, _ = find_issues(Realized(list(rows), list(opens)), trades, 2026, END)
    return [(i.text.split(":")[0], i.ticker, i.blocking) for i in issues]


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["buy_put_close", "expired", "assignment"])
def test_matching_closes_give_no_issue(kind):
    # The reason and the exact day may differ; the contract and the year may not.
    assert check([closed(on=date(2026, 2, 20))], [journal(kind)]) == []


@pytest.mark.unit
def test_close_only_in_the_journal_blocks_and_is_named():
    issues, schwab, known = find_issues(Realized([], []), [journal("buy_put_close")], 2026, END)
    assert (schwab, known) == (0, 1)
    (issue,) = issues
    assert (issue.ticker, issue.blocking) == ("MARA", True)
    assert "MARA put 15 exp 2026-02-20" in issue.text and "2026-02-05" in issue.text


@pytest.mark.unit
def test_quantities_are_compared():
    trades = [journal("buy_put_close"), journal("buy_put_close", date(2026, 2, 6))]
    assert check([closed()], trades) == [("schwab_close_missing", "MARA", True)]
    assert check([closed(quantity=2)], trades) == []


@pytest.mark.unit
def test_close_only_at_schwab_is_a_warning():
    assert check([closed()]) == [("journal_close_missing", "MARA", False)]


@pytest.mark.unit
def test_other_years_are_ignored_and_expirations_use_the_contract_date():
    assert check(trades=[journal("buy_put_close", date(2025, 12, 31))]) == []
    new_year = JournalTrade("F", "expired", 1, 15.0, date(2025, 12, 31), date(2026, 1, 2))
    assert check(trades=[new_year]) == []


@pytest.mark.unit
def test_side_of_an_expiration_comes_from_the_opening_rows():
    trades = [
        journal("sell_put"), journal("sell_call"), journal("expired"), journal("expired"),
    ]
    assert check([closed(), closed(put_call="call")], trades) == []
    issues, _, _ = find_issues(
        Realized([], []), [journal("sell_call"), journal("expired")], 2026, END
    )
    assert "MARA call 15" in issues[0].text


@pytest.mark.unit
def test_leg_marked_closed_without_a_closing_row():
    marked = journal("sell_put", date(2026, 1, 5), closed_on=EXPIRES)
    assert check(trades=[marked]) == [("schwab_close_missing", "MARA", True)]
    # With a closing row it is the same close, not a second one.
    assert check([closed()], [marked, journal("buy_put_close")]) == []


@pytest.mark.unit
def test_stock_sales():
    sold = closed("BRK/B", None, 100)
    assert check([sold], [journal("sell_stock", ticker="BRK.B", quantity=100)]) == []
    assert check([], [journal("sell_stock", ticker="NOK", quantity=100)]) == [
        ("schwab_close_missing", "NOK", True)
    ]


@pytest.mark.unit
def test_called_away_shares_need_no_sale_row():
    rows = [closed("SOFI", "call"), closed("SOFI", None, 100)]
    assert check(rows, [journal("called_away", ticker="SOFI")]) == []


@pytest.mark.unit
def test_unknown_costs_and_lost_closes_block():
    reasons = {"realized_pnl": "no_opening_lot: the opening trade is not available."}
    row = closed(proceeds=None, null_reasons=reasons)
    opens = [
        UnmatchedOpen("F", "F 260918C00015000", date(2026, 8, 19), D(1)),
        UnmatchedOpen("SOFI", "SOFI", date(2026, 3, 1), None),
    ]
    assert check([row], [journal("buy_put_close")], opens) == [
        ("unmatched_open", "F", True),
        ("no_opening_lot", "MARA", True),
        ("unmatched_open", "SOFI", True),
    ]
