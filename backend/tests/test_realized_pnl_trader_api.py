"""Realistic Trader API transactions through to realized rows: pure functions.

Unlike the QA records these look like what Schwab sends: fee items first, padded OCC
symbols, no ``instruction``, and expired contracts without their put/call or strike.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from app.services import realized_pnl_schwab as service
from app.services.realized_pnl import compute_realized
from app.services.realized_pnl_schwab import YearTally, normalize_transactions
from app.services.schwab_client import _to_iso8601

START, END = date(2024, 1, 1), date(2026, 12, 28)


def fee(kind, cost):
    instrument = {"assetType": "CURRENCY", "symbol": "CURRENCY_USD", "instrumentId": 1}
    return {"instrument": instrument, "amount": 0.0, "cost": -cost, "feeType": kind}


def leg(symbol, amount, price, effect=None, full=False, **extra):
    """A security item. Options get only the fields that expired contracts keep."""
    option = len(symbol) == 21
    instrument = {
        "assetType": "OPTION" if option else "EQUITY",
        "symbol": symbol,
        "instrumentId": 2,
    }
    if option and full:
        instrument |= {
            "expirationDate": f"20{symbol[6:8]}-{symbol[8:10]}-{symbol[10:12]}T04:00:00+0000",
            "putCall": "CALL" if symbol[12] == "C" else "PUT",
            "strikePrice": int(symbol[13:]) / 1000,
            "underlyingSymbol": symbol[:6].strip(),
            "optionPremiumMultiplier": 100,
        }
    cost = round(-amount * price * (100 if option else 1), 2)
    item = {"instrument": instrument, "amount": amount, "cost": cost, "price": price}
    return item | ({"positionEffect": effect} if effect else {}) | extra


_ids = iter(range(10**6))


def trade(day, *legs, fees=0.66, **extra):
    net = round(sum(item["cost"] for item in legs) - fees, 2)
    items = [fee("COMMISSION", round(fees - 0.01, 2)), fee("OPT_REG_FEE", 0.01)] if fees else []
    stamp = f"{day}T15:30:00+0000"
    return {
        "activityId": next(_ids), "time": stamp, "tradeDate": stamp, "type": "TRADE",
        "status": "VALID", "netAmount": net, "transferItems": [*items, *legs], **extra,
    }


def removal(day, symbol, amount, description, *shares):
    record = trade(day, leg(symbol, amount, 0.0), *shares, fees=0, description=description)
    return {**record, "type": "RECEIVE_AND_DELIVER"}


def realize(*raws, year=2026, tally=None):
    transactions = normalize_transactions(raws, "0", tally)
    return compute_realized(transactions, year, START, END)


def summary(rows):
    return [(r.symbol, r.close_reason, r.realized_pnl) for r in rows]


F_CALL, F_NEXT = "F     260821C00015000", "F     260918C00015000"
MARA_PUT = "MARA  260220P00015000"
SOFI_PUT = "SOFI  250620P00020000"


@pytest.mark.unit
@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("effects", [("OPENING", "CLOSING"), (None, None), ("AUTOMATIC",) * 2])
def test_buy_to_close(full, effects):
    opened, closed = effects
    (row,) = realize(
        trade("2026-07-20", leg(F_CALL, -1, 0.5, opened, full=True)),
        trade("2026-08-10", leg(F_CALL, 1, 0.2, closed, full=full)),
    ).rows
    assert summary([row]) == [("F 260821C00015000", "buy_to_close", D("28.68"))]
    assert (row.side, row.underlying, row.put_call) == ("short", "F", "call")
    assert (row.strike, row.expiration) == (15, date(2026, 8, 21))


@pytest.mark.unit
def test_sell_to_close():
    (row,) = realize(
        trade("2026-07-20", leg(F_CALL, 2, 0.5)), trade("2026-08-10", leg(F_CALL, -2, 0.8))
    ).rows
    assert (row.side, row.close_reason, row.realized_pnl) == ("long", "sale", D("58.68"))


@pytest.mark.unit
def test_put_closed_at_a_loss():
    (row,) = realize(
        trade("2026-01-12", leg(MARA_PUT, -1, 0.9, "OPENING")),
        trade("2026-02-05", leg(MARA_PUT, 1, 1.8, "CLOSING")),
    ).rows
    assert row.realized_pnl == D("-91.32")


@pytest.mark.unit
def test_roll_with_both_legs_in_one_transaction():
    result = realize(
        trade("2026-07-20", leg(F_CALL, -2, 0.5, "OPENING")),
        trade(
            "2026-08-19", leg(F_CALL, 2, 0.1, "CLOSING"), leg(F_NEXT, -2, 0.2, "OPENING"), fees=2.64
        ),
        removal("2026-09-21", F_NEXT, 2, "REMOVAL OF OPTION DUE TO EXPIRATION"),
    )
    # Each leg bears half of the roll's 2.64: 99.34 - 21.32 and 40 - 1.32.
    assert summary(result.rows) == [
        ("F 260821C00015000", "buy_to_close", D("78.02")),
        ("F 260918C00015000", "expired", D("38.68")),
    ]
    assert result.rows[1].close_date == date(2026, 9, 18)
    assert result.unmatched_opens == []


@pytest.mark.unit
def test_fees_follow_contracts_and_add_up():
    raw = trade("2026-08-19", leg(F_CALL, 1, 0.1), leg(F_NEXT, -2, 0.05), fees=1.0)
    legs = normalize_transactions([raw], "0")
    assert [t.fees for t in legs] == [D("0.3333"), D("0.6667")]


@pytest.mark.unit
@pytest.mark.parametrize("amount", [1, -1])
def test_expiration_of_a_long_option_whatever_the_sign(amount):
    (row,) = realize(
        trade("2026-07-20", leg(F_CALL, 1, 0.5)),
        removal("2026-08-24", F_CALL, amount, "REMOVAL OF OPTION DUE TO EXPIRATION"),
    ).rows
    assert (row.side, row.close_reason, row.realized_pnl) == ("long", "expired", D("-50.66"))


@pytest.mark.unit
@pytest.mark.parametrize("together", [True, False])
def test_assignment(together):
    """The shares can come in the option's own transaction or in one of their own."""
    text, shares = "REMOVAL OF OPTION DUE TO ASSIGNMENT", leg("SOFI", 100, 20.0)
    if together:
        events = [removal("2025-06-20", SOFI_PUT, 1, text, shares)]
    else:
        events = [removal("2025-06-20", SOFI_PUT, 1, text), trade("2025-06-20", shares, fees=0)]
    option, stock = realize(
        trade("2025-05-01", leg(SOFI_PUT, -1, 1.0)),
        *events,
        trade("2025-08-01", leg("SOFI", -100, 21.0), fees=0),
        year=2025,
    ).rows
    assert (option.close_reason, option.realized_pnl) == ("assigned", 0)
    assert (stock.cost_basis, stock.realized_pnl) == (D("1900.66"), D("199.34"))


@pytest.mark.unit
@pytest.mark.parametrize("hint", ["instruction", "cost", "netAmount"])
def test_unsigned_amounts_get_their_sign_from(hint):
    sale = trade("2026-07-20", leg(F_CALL, -1, 0.5))
    item = sale["transferItems"][-1]
    item["amount"] = 1
    if hint == "instruction":
        item["instruction"] = "SELL_TO_OPEN"
    if hint != "cost":
        del item["cost"]
    if hint != "netAmount":
        del sale["netAmount"]
    assert normalize_transactions([sale], "0")[0].quantity == -1


@pytest.mark.unit
def test_unsigned_sale_worth_less_than_its_fees():
    sale = trade("2026-07-20", leg(F_CALL, -1, 0.005))
    sale["transferItems"][-1]["amount"] = 1
    assert normalize_transactions([sale], "0")[0].quantity == -1


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, expected",
    [("Buy to Close", "close"), ("SELL TO OPEN", "open"), ("to close / to open", None), ("", None)],
)
def test_effect_from_the_description(text, expected):
    raw = trade("2026-07-20", leg(F_CALL, 1, 0.5), description=text)
    assert normalize_transactions([raw], "0")[0].effect == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "instrument",
    [
        {"symbol": "F     260918C00015000"},
        {"symbol": "F260918C00015000"},
        {"symbol": "F1    260918C00015000"},
        {"symbol": "F 09/18/2026 15.00 C"},
        {"symbol": "F_X1", "description": "FORD MTR CO DEL 09/18/2026 $15 Call"},
        {
            "symbol": "", "underlyingSymbol": "F", "putCall": "CALL", "strikePrice": 15,
            "expirationDate": "2026-09-18T04:00:00+0000",
        },
    ],
)
def test_contract_terms_are_recovered(instrument):
    contract = service._read_contract(instrument)
    assert (contract.underlying, contract.put_call) == ("F", "call")
    assert (contract.strike, contract.expiration) == (15, date(2026, 9, 18))
    if not instrument["symbol"].startswith("F1"):
        assert contract.symbol == "F 260918C00015000"


@pytest.mark.unit
def test_what_is_dropped_is_counted_and_named():
    good = trade("2026-07-20", leg(F_CALL, -1, 0.5, "OPENING"))
    bad = trade("2026-07-21", leg("SOFI", 1, 1.0))
    bad["transferItems"][-1]["instrument"] |= {"assetType": "OPTION"}
    bond = trade("2026-07-22", leg("912828XY1", 1, 100.0))
    bond["transferItems"][-1]["instrument"]["assetType"] = "FIXED_INCOME"
    dateless = {**trade("2026-07-22", leg("NOK", 1, 5.0)), "tradeDate": None, "time": None}
    cash = trade("2026-07-23")
    invalid = {**trade("2026-07-23", leg("NOK", 1, 5.0)), "status": "INVALID"}
    tally = YearTally()
    legs = normalize_transactions([good, good, bad, bond, dateless, cash, invalid], "0", tally)
    assert (len(legs), tally.legs, tally.raw) == (1, 1, 7)
    assert tally.dropped == {
        "duplicate": 1, "option_unreadable": 1, "unsupported_asset_type:FIXED_INCOME": 1,
        "no_date": 1, "no_security_item": 1, "status_invalid": 1,
    }
    assert [name for name, _, _ in tally.unusable] == ["SOFI", "912828XY1", "NOK"]
    assert tally.options_missing_metadata == 2
    assert tally.position_effects == {"OPENING": 1, "missing": 1}
    assert tally.asset_types == {"OPTION": 3, "FIXED_INCOME": 1, "EQUITY": 2}


@pytest.mark.unit
def test_two_fills_with_the_same_id_are_both_kept():
    first = trade("2026-07-20", leg(F_CALL, -1, 0.5))
    second = {**trade("2026-07-20", leg(F_CALL, -1, 0.6)), "activityId": first["activityId"]}
    assert len({t.id for t in normalize_transactions([first, second, first], "0")}) == 2


@pytest.mark.unit
def test_pending_trades_count():
    raw = {**trade("2026-07-20", leg(F_CALL, -1, 0.5)), "status": "PENDING"}
    assert len(normalize_transactions([raw], "0")) == 1


# --- Lost closes ---


@pytest.mark.unit
def test_an_expired_contract_that_was_never_closed_is_reported():
    opened = trade("2025-12-01", leg(MARA_PUT, -1, 0.9, "OPENING"))
    # The close may have been in 2025 or in 2026, so both years are in doubt.
    for year in (2025, 2026):
        (lost,) = realize(opened, year=year).unmatched_opens
        assert (lost.symbol, lost.quantity) == ("MARA 260220P00015000", 1)
    assert realize(opened, year=2024).unmatched_opens == []


@pytest.mark.unit
def test_an_unmarked_close_without_its_opening_trade_is_not_silent():
    result = realize(trade("2026-02-05", leg(MARA_PUT, 1, 1.8)))
    assert result.rows == []
    assert [lost.symbol for lost in result.unmatched_opens] == ["MARA 260220P00015000"]


# --- The yearly windows ---

NOW = datetime(2026, 12, 28, 18, tzinfo=timezone.utc)


def stamps(year):
    return tuple(service._stamp(moment) for moment in service._year_window(year, NOW))


@pytest.mark.unit
def test_a_window_is_the_whole_year_in_arizona():
    assert stamps(2025) == (
        "2025-01-01T07:00:00.000Z", "2026-01-01T06:59:59.999Z",
    )
    assert stamps(2026)[1] == "2026-12-28T18:00:00.000Z"


@pytest.mark.unit
def test_windows_have_no_gap_or_overlap():
    windows = [stamps(year) for year in range(2020, 2027)]
    for (_, end), (start, _) in zip(windows, windows[1:]):
        gap = datetime.fromisoformat(start) - datetime.fromisoformat(end)
        assert gap == timedelta(milliseconds=1)


@pytest.mark.unit
def test_window_stamps_reach_schwab_unchanged():
    for stamp in stamps(2025):
        assert _to_iso8601(stamp) == stamp
