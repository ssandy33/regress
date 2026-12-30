"""Schwab's real transaction shapes through to journal trades: pure functions."""

import pytest

from app.services.schwab_mapping import JournalOption, map_transactions
from tests.test_realized_pnl_trader_api import fee, leg, removal, trade

F_CALL = "F     270219C00014000"
VALE_PUT = "VALE  270129P00009000"
DAY = "2026-12-30"


def journal(trade_type, on, *, ticker="VALE", strike=9.0, expiration="2027-01-29", contracts=1):
    return JournalOption(ticker, trade_type, strike, expiration, contracts, on)


def one(raw, rows=()):
    (mapped,), skipped = map_transactions([[raw]], rows)
    assert not skipped
    return mapped


@pytest.mark.unit
@pytest.mark.parametrize("effect", ["OPENING", None])
def test_the_december_30_fills(effect):
    """Fee items come first, amounts are negative, and there is no instruction."""
    trades, skipped = map_transactions(
        [[
            trade(DAY, leg(F_CALL, -1, 0.17, effect, full=True)),
            trade(DAY, leg(VALE_PUT, -1, 0.18, effect, full=True)),
        ]],
        [],
    )
    assert not skipped
    common = {
        "fees": 0.66, "quantity": 1, "opened_at": "2026-12-30T15:30:00+00:00",
        "already_journaled": False,
    }
    assert trades == [
        {"ticker": "F", "trade_type": "sell_call", "strike": 14.0,
         "expiration": "2027-02-19", "premium": 0.17, **common},
        {"ticker": "VALE", "trade_type": "sell_put", "strike": 9.0,
         "expiration": "2027-01-29", "premium": 0.18, **common},
    ]


@pytest.mark.unit
def test_cash_journal_and_system_transfer_are_skipped():
    transfer = trade(
        DAY, leg(VALE_PUT, -1, 0.18), fees=0, netAmount=0.0, description="System transfer"
    )
    cash = {**trade(DAY), "type": "JOURNAL", "transferItems": [fee("", 5.0)]}
    cash_only = {**trade(DAY), "transferItems": [fee("COMMISSION", 5.0)]}
    stock = trade(DAY, leg("F", 100, 11.0, "OPENING"))
    trades, skipped = map_transactions([[transfer, cash, cash_only, stock]], [])
    assert trades == []
    assert skipped == {"transfer": 2, "no_security_item": 1, "stock": 1}


@pytest.mark.unit
@pytest.mark.parametrize("effect", ["CLOSING", None])
def test_buying_back_what_the_journal_is_short_is_a_close(effect):
    mapped = one(
        trade(DAY, leg(VALE_PUT, 1, 0.05, effect)), [journal("sell_put", "2026-12-01")]
    )
    assert (mapped["trade_type"], mapped["premium"]) == ("buy_put_close", -0.05)


@pytest.mark.unit
def test_long_options_are_not_journaled():
    bought = trade("2026-12-28", leg(VALE_PUT, 1, 0.05))
    sold = trade(DAY, leg(VALE_PUT, -1, 0.09))
    trades, skipped = map_transactions([[bought, sold]], [])
    assert (trades, skipped) == ([], {"long_option": 2})


@pytest.mark.unit
def test_a_close_without_its_opening_does_not_touch_the_journal():
    """The recomputer would otherwise close some other put on the ticker."""
    other = journal("sell_put", "2026-12-01", strike=8.0)
    trades, skipped = map_transactions([[trade(DAY, leg(VALE_PUT, 1, 0.05, "CLOSING"))]], [other])
    assert (trades, skipped) == ([], {"no_open_leg": 1})


@pytest.mark.unit
def test_a_roll_gives_both_legs():
    later = "VALE  270219P00009000"
    raw = trade(DAY, leg(VALE_PUT, 1, 0.05, "CLOSING"), leg(later, -1, 0.2, "OPENING"), fees=1.32)
    trades, _ = map_transactions([[raw]], [journal("sell_put", "2026-12-01")])
    assert [(t["trade_type"], t["expiration"], t["fees"]) for t in trades] == [
        ("buy_put_close", "2027-01-29", 0.66), ("sell_put", "2027-02-19", 0.66),
    ]


@pytest.mark.unit
@pytest.mark.parametrize("same_account", [True, False])
def test_fills_in_the_same_second_are_added_up(same_account):
    first = trade(DAY, leg(VALE_PUT, -1, 0.18, "OPENING"))
    second = trade(DAY, leg(VALE_PUT, -3, 0.22, "OPENING"))
    accounts = [[first, second]] if same_account else [[first], [second]]
    (mapped,), _ = map_transactions(accounts, [])
    assert (mapped["quantity"], mapped["premium"], mapped["fees"]) == (4, 0.21, 1.32)


@pytest.mark.unit
@pytest.mark.parametrize(
    "opened_at", ["2026-12-30", "2026-12-30T15:30:00+00:00", "2026-12-30T18:02:11.123Z"]
)
def test_a_trade_already_in_the_journal_is_known_however_it_was_dated(opened_at):
    raws = [
        trade(DAY, leg(VALE_PUT, -1, 0.18, "OPENING")),
        trade(DAY, leg(VALE_PUT, -1, 0.19, "OPENING"), time=f"{DAY}T17:00:00+0000"),
    ]
    trades, _ = map_transactions([raws], [journal("sell_put", opened_at)])
    # One is journaled. The second fill of that day is new.
    assert [t["already_journaled"] for t in trades] == [True, False]


@pytest.mark.unit
def test_an_unmarked_close_already_journaled_is_known():
    rows = [journal("sell_put", "2026-12-01"), journal("buy_put_close", DAY)]
    assert one(trade(DAY, leg(VALE_PUT, 1, 0.05)), rows)["already_journaled"]


EXPIRED_PUT = "F     260918P00011000"
SOLD = journal("sell_put", "2026-08-20", ticker="F", strike=11.0, expiration="2026-09-18")


@pytest.mark.unit
def test_an_expiry_is_imported_once_whatever_date_the_journal_has():
    raw = removal("2026-09-21", EXPIRED_PUT, 1, "REMOVAL OF OPTION DUE TO EXPIRATION")
    mapped = one(raw, [SOLD])
    assert (mapped["trade_type"], mapped["premium"]) == ("expired", 0.0)
    done = journal("expired", "2026-09-18", ticker="F", strike=11.0, expiration="2026-09-18")
    assert one(raw, [SOLD, done])["already_journaled"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, shares, expected",
    [
        ("REMOVAL OF OPTION DUE TO ASSIGNMENT", None, "assignment"),
        ("", 100, "assignment"),
        ("", None, "expired"),
    ],
)
def test_a_removed_put(text, shares, expected):
    raws = [removal("2026-09-21", EXPIRED_PUT, 1, text)]
    if shares:
        raws.append(trade("2026-09-21", leg("F", shares, 11.0), fees=0))
    (mapped,), _ = map_transactions([raws], [SOLD])
    assert mapped["trade_type"] == expected


@pytest.mark.unit
def test_an_unexplained_early_removal_is_left_out():
    raw = removal("2026-09-10", EXPIRED_PUT, 1, "")
    trades, skipped = map_transactions([[raw]], [SOLD])
    assert (trades, skipped) == ([], {"unclear_removal": 1})
