"""Transferred positions and the journal's part in realized P&L: pure functions.

The Schwab records have the shapes seen in production: an account whose history starts on
2026-08-19 with positions moved into it, no positionEffect, positive amounts, and the
original cost where a trade has its cash.
"""

import json
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from app.mcp_server.readonly import _holding
from app.services import realized_pnl_schwab as service
from app.services.realized_pnl import Holding
from app.services.realized_pnl_check import JournalTrade
from app.services.realized_pnl_journal import realize
from app.services.realized_pnl_samples import mask
from app.services.schwab_client import SchwabClientError

NOW = datetime(2026, 12, 28, 18, tzinfo=timezone.utc)
ARRIVED = "2026-08-19T04:00:00+0000"
ACCOUNT, HASH, ACTIVITY, ORDER = "87654321", "A1B2C3D4E5F6HASH", 99887766551, 55443322110
F_CALL = "F     260918C00015000"
MOVED = [
    ("BB", 100, 9.935, 993.50),
    ("F", 100, 13.2066, 1320.66),
    ("NOK", 100, 16.72, 1672.00),
    ("NVDA", 6, 226.795, 1360.77),
    ("SOFI", 300, 18.42, 5526.00),
]


def record(number, items, net=None, kind="TRADE", at=ARRIVED, **extra):
    raw = {
        "activityId": ACTIVITY + number, "orderId": ORDER, "accountNumber": ACCOUNT,
        "hashValue": HASH, "time": at, "tradeDate": at, "type": kind, "status": "VALID",
        "transferItems": items, **extra,
    }
    return raw if net is None else {**raw, "netAmount": net}


def moved(number, symbol, amount, price, cost, net=0.0, **extra):
    instrument = {"assetType": "EQUITY", "symbol": symbol, "instrumentId": 7}
    item = {"instrument": instrument, "amount": amount, "price": price, "cost": cost}
    return record(number, [item], net, **extra)


def f_call(amount, price, cost, **extra):
    instrument = {
        "assetType": "OPTION", "symbol": F_CALL, "putCall": "CALL", "strikePrice": 15,
        "expirationDate": "2026-09-18T04:00:00+0000", "underlyingSymbol": "F",
    }
    return {"instrument": instrument, "amount": amount, "price": price, "cost": cost, **extra}


def schwab_records(net=0.0):
    removed = "REMOVAL OF OPTION DUE TO EXPIRATION"
    return [
        *(moved(n, *position, net=net) for n, position in enumerate(MOVED)),
        record(10, [f_call(-1, 0.2, 20.0)], 19.34),
        record(
            11, [f_call(1, 0.0, 0.0, positionEffect="CLOSING")], 0.0, "RECEIVE_AND_DELIVER",
            "2026-09-21T04:00:00+0000", description=removed,
        ),
    ]


def journal(ticker, kind, day, quantity, strike=None, expires=None, price=0.0, fees=0.0, **extra):
    stock = kind.endswith("_stock")
    return JournalTrade(
        ticker, kind, quantity, strike, date.fromisoformat(expires) if expires else None,
        date.fromisoformat(day), premium=0.0 if stock else price,
        unit_amount=price if stock else None, fees=fees, **extra,
    )


JOURNAL = [
    journal("F", "sell_put", "2026-02-17", 1, 13.5, "2026-03-27", 0.30, 0.66),
    journal("F", "assignment", "2026-03-17", 1, 13.5, "2026-03-27"),
    journal("F", "sell_call", "2026-05-14", 1, 15.0, "2026-06-26", 0.39, 0.66),
    journal("F", "buy_call_close", "2026-05-20", 1, 15.0, "2026-06-26", -0.14, 0.66),
    journal("F", "sell_call", "2026-05-21", 1, 14.5, "2026-06-18", 0.15, 0.66),
    journal("F", "expired", "2026-06-22", 1, 14.5, "2026-06-18"),
    journal("F", "sell_call", "2026-06-25", 1, 15.0, "2026-07-17", 0.18, 0.66),
    journal("F", "buy_call_close", "2026-07-06", 1, 15.0, "2026-07-17", -0.05, 0.01),
    journal("F", "sell_call", "2026-07-13", 1, 15.0, "2026-08-21", 0.39, 0.66),
    journal("F", "buy_call_close", "2026-08-06", 1, 15.0, "2026-08-21", -0.10, 0.66),
    journal("F", "sell_call", "2026-08-07", 1, 15.0, "2026-09-18", 0.20, 0.66),
    journal("F", "expired", "2026-09-21", 1, 15.0, "2026-09-18"),
    journal("SOFI", "sell_call", "2025-12-26", 3, 31.0, "2026-01-23", 0.42, 1.99),
    journal("SOFI", "expired", "2026-01-26", 3, 31.0, "2026-01-23"),
    journal("SOFI", "sell_call", "2026-02-02", 3, 31.0, "2026-03-20", 0.27, 1.99),
    journal("SOFI", "buy_call_close", "2026-02-12", 3, 31.0, "2026-03-20", -0.08, 1.98),
    journal("MARA", "sell_put", "2025-12-08", 1, 10.0, "2026-01-16", 0.62, 0.66),
    journal("MARA", "buy_put_close", "2026-01-06", 1, 10.0, "2026-01-16", -0.33, 0.66),
    journal("MARA", "sell_put", "2026-01-26", 1, 10.0, "2026-02-20", 0.69, 0.66),
    journal("MARA", "buy_put_close", "2026-02-12", 1, 10.0, "2026-02-20", -2.45, 0.66),
    journal("MARA", "sell_put", "2026-01-21", 2, 9.0, "2026-02-20", 0.48, 1.33),
    journal("MARA", "buy_put_close", "2026-02-12", 2, 9.0, "2026-02-20", -1.57, 1.32),
    journal("NOK", "buy_stock", "2026-06-02", 100, price=16.72),
    journal("NVDA", "buy_stock", "2026-08-17", 6, price=226.795),
]
HELD = {symbol: Holding(D(amount), D(str(price))) for symbol, amount, price, _ in MOVED}


class Client:
    def __init__(self, records, held=HELD):
        self.records, self.held = records, held

    def get_account_hashes(self):
        return [HASH]

    def get_transactions(self, _hash, start, end):
        return [r for r in self.records if start <= r["tradeDate"] <= end]

    def get_holdings(self, _hash):
        return self.held


def respond(records, trades=JOURNAL, held=HELD, year=2026):
    history = service._fetch_history(Client(records, held), year, NOW)
    result = realize(
        history.transactions, trades, year, history.start, history.end, history.holdings,
        history.window_start,
    )
    return service.build_response(year, result, history)


def rows_of(body):
    terms = (body.short_term, body.long_term)
    return [
        *(row for term in terms for group in (term.stock, term.options) for row in group.rows),
        *body.unknown_term,
    ]


def codes(body):
    return [warning.split(":")[0] for warning in body.warnings]


def sale(symbol, amount, price, day="2026-10-05", effect="CLOSING", number=50):
    cash = round(-amount * price, 2)
    raw = moved(number, symbol, amount, price, cash, cash, at=f"{day}T15:30:00+0000")
    if effect:
        raw["transferItems"][0]["positionEffect"] = effect
    return raw


# --- Transfers in ---


@pytest.mark.unit
@pytest.mark.parametrize("net", [0.0, None])
@pytest.mark.parametrize("held", [HELD, {}])
def test_shares_moved_in_are_openings_not_sales(net, held):
    body = respond(schwab_records(net), trades=[], held=held)
    assert [row.symbol for row in rows_of(body)] == ["F 260918C00015000"]
    assert body.totals.realized_pnl == 19.34
    stocks = [t for t in body.diagnostics.transfers_in if t.symbol != "F 260918C00015000"]
    assert [(t.symbol, t.side, t.quantity, t.cost_basis) for t in stocks] == [
        (symbol, "long", amount, cost) for symbol, amount, _, cost in MOVED
    ]
    source = "schwab_position_average_price" if held else "schwab_transfer_cost"
    assert {t.basis_source for t in stocks} == {source}
    assert all(t.null_reasons["open_date"].startswith("transferred_in") for t in stocks)


@pytest.mark.unit
@pytest.mark.parametrize(
    "kind, text",
    [("JOURNAL", None), ("RECEIVE_AND_DELIVER", None), ("TRADE", "ACAT TRANSFER"),
     ("RECEIVE_AND_DELIVER", "TRANSFER OF SECURITY")],
)
def test_every_kind_of_transfer_opens_a_lot(kind, text):
    raw = moved(1, "BB", 100, 9.935, 993.50, kind=kind, description=text)
    (transfer,) = respond([raw], trades=[]).diagnostics.transfers_in
    assert (transfer.symbol, transfer.cost_basis) == ("BB", 993.5)


@pytest.mark.unit
def test_transfer_without_any_cost_uses_the_average_price():
    raw = moved(1, "BB", 100, None, None, kind="RECEIVE_AND_DELIVER")
    (transfer,) = respond([raw], trades=[]).diagnostics.transfers_in
    assert (transfer.cost_basis, transfer.basis_source) == (993.5, "schwab_position_average_price")
    body = respond([raw, sale("BB", -100, 11.0)], trades=[], held={})
    (row,) = rows_of(body)
    assert row.null_reasons["cost_basis"].startswith("transferred_in: Schwab sent no cost")
    assert body.complete is False


@pytest.mark.unit
@pytest.mark.parametrize("amount, net", [(100, 993.50), (-100, 0.0), (-100, None)])
def test_unclear_legs_of_shares_still_held_were_moved_in(amount, net):
    """A positive amount with positive cash, or shares given away for nothing."""
    raw = moved(1, "BB", amount, 9.935, 993.50, net)
    body = respond([raw], trades=[])
    assert (rows_of(body), body.complete) == ([], True)
    assert body.diagnostics.transfers_in[0].quantity == 100


@pytest.mark.unit
def test_a_real_sale_stays_a_sale_while_other_shares_are_held():
    # 200 were there before Schwab's data starts; 100 are sold for cash and 100 are left.
    body = respond([sale("BB", -100, 11.0, effect=None)], trades=[])
    (row,) = rows_of(body)
    assert (row.close_reason, row.proceeds, row.realized_pnl) == ("sale", 1100.0, None)
    assert codes(body) == ["no_opening_lot", "journal_close_missing"]
    assert body.diagnostics.raw_samples[0].why == ["no_opening_lot", "missing_position_effect"]


@pytest.mark.unit
def test_selling_transferred_shares_uses_their_original_date_and_cost():
    held = {**HELD, "NOK": Holding(D(60), D("16.72"))}
    body = respond([*schwab_records(), sale("NOK", -40, 20.0), sale("BB", -100, 11.0, number=51)],
                   held={k: v for k, v in held.items() if k != "BB"})
    nok, bb = (next(r for r in rows_of(body) if r.symbol == s) for s in ("NOK", "BB"))
    assert (nok.open_date, nok.term, nok.realized_pnl) == ("2026-06-02", "short_term", 131.2)
    assert (nok.transferred_in, nok.source) == (True, "schwab")
    assert nok.basis_source == "schwab_position_average_price"
    # Sold completely, so Schwab has no average price any more. The journal has no purchase.
    assert (bb.basis_source, bb.realized_pnl, bb.term) == ("schwab_transfer_cost", 106.5, None)
    assert bb.null_reasons["open_date"] == "transferred_in: original purchase date unknown"
    assert body.totals.realized_pnl == round(-95.88 + 131.2 + 106.5, 2)
    assert (body.complete, codes(body)) == (
        True, ["journal_close_missing", "term_unknown", "journal_close_missing"]
    )


@pytest.mark.unit
def test_average_price_is_not_used_when_it_covers_other_purchases():
    buy = sale("BB", 100, 20.0, day="2026-09-01", effect="OPENING")
    held = {"BB": Holding(D(200), D("14.9675"))}
    transfer = respond([schwab_records()[0], buy], trades=[], held=held).diagnostics.transfers_in[0]
    assert (transfer.cost_basis, transfer.basis_source) == (993.5, "schwab_transfer_cost")


@pytest.mark.unit
def test_unsigned_option_moved_in_takes_its_side_from_what_followed():
    unsigned = record(1, [f_call(1, 0.2, 20.0)], 0.0)
    sold = record(2, [f_call(-1, 0.5, 50.0, positionEffect="CLOSING")], 50.0,
                  at="2026-09-01T15:30:00+0000")
    (long,) = rows_of(respond([unsigned, sold], trades=[], held={}))
    assert (long.side, long.realized_pnl) == ("long", 30.0)
    (short,) = rows_of(respond([unsigned, schwab_records()[-1]], trades=[], held={}))
    assert (short.side, short.realized_pnl) == ("short", 20.0)


@pytest.mark.unit
@pytest.mark.parametrize(
    "sides, quantity, average",
    [
        ({"longQuantity": 6, "averagePrice": 226.795}, 6, "226.795"),
        ({"shortQuantity": 2, "averagePrice": 0.2}, -2, "0.2"),
        ({"shortQuantity": 2, "averageShortPrice": 0.3}, -2, "0.3"),
        ({"longQuantity": 6}, 6, None),
    ],
)
def test_holdings_carry_the_average_price(sides, quantity, average):
    holding = _holding({"instrument": {"assetType": "EQUITY", "symbol": "X"}, **sides})
    assert holding.quantity == quantity
    assert holding.average_price == (None if average is None else D(average))


# --- The journal ---


@pytest.mark.unit
def test_the_whole_of_2026():
    body = respond(schwab_records())
    assert {t.underlying: t.total_pnl for t in body.by_ticker} == {
        "F": 97.37, "SOFI": 177.04, "MARA": -370.29,
    }
    assert {t.underlying: t.sources for t in body.by_ticker} == {
        "F": ["schwab", "journal"], "SOFI": ["journal"], "MARA": ["journal"],
    }
    assert (body.totals.realized_pnl, body.totals.journal_realized_pnl) == (-95.88, -115.22)
    assert (body.totals.journal_rows, body.totals.excluded_rows) == (9, 0)
    assert (body.complete, body.totals.complete, body.warnings) == (True, True, [])
    assert sorted(row.realized_pnl for row in rows_of(body)) == [
        -220.65, -177.32, 12.33, 14.34, 19.34, 23.68, 27.68, 27.68, 53.03, 124.01,
    ]
    assert all(row.instrument_type == "option" for row in rows_of(body))
    # The call both sources have is Schwab's, with the journal's opening date.
    (call,) = [row for row in rows_of(body) if row.symbol == "F 260918C00015000"]
    assert (call.source, call.open_date, call.close_date) == ("schwab", "2026-08-07", "2026-09-18")
    # Expirations count on the expiration date, not on the day they were posted.
    (expired,) = [row for row in rows_of(body) if row.symbol == "F 260618C00014500"]
    assert (expired.close_date, expired.close_reason) == ("2026-06-18", "expired")
    assert any(note.startswith("from_journal") for note in expired.notes)


@pytest.mark.unit
def test_transferred_shares_get_their_date_from_the_journal():
    body = respond(schwab_records())
    dates = {t.symbol: t.open_date for t in body.diagnostics.transfers_in}
    assert dates == {
        "BB": None, "SOFI": None, "NOK": "2026-06-02", "NVDA": "2026-08-17",
        "F": "2026-03-17", "F 260918C00015000": "2026-08-07",
    }
    assert body.diagnostics.account_windows[0].first_transaction_date == "2026-08-19"


@pytest.mark.unit
def test_without_any_schwab_history_the_journal_gives_the_same_total():
    body = respond([], held={})
    assert (body.totals.realized_pnl, body.totals.journal_rows) == (-95.88, 10)
    assert (body.complete, body.warnings) == (True, [])
    earlier = respond([], held={}, year=2025)
    assert (earlier.totals.realized_pnl, earlier.complete) == (0.0, True)


@pytest.mark.unit
def test_assignments_in_the_journal_fold_the_premium_into_the_stock():
    trades = [
        *JOURNAL[:2],
        journal("F", "sell_call", "2026-04-01", 1, 14.0, "2026-04-17", 0.50, 0.66),
        journal("F", "called_away", "2026-04-20", 1, 14.0, "2026-04-17"),
    ]
    (row,) = rows_of(respond([], trades, held={}))
    # 1400 + 49.34 of call premium, less 1350 - 29.34 of put premium.
    assert (row.symbol, row.proceeds, row.cost_basis) == ("F", 1449.34, 1320.66)
    assert (row.realized_pnl, row.close_date, row.source) == (128.68, "2026-04-17", "journal")
    assert sum(note.startswith("premium_folded") for note in row.notes) == 2


@pytest.mark.unit
def test_journal_stock_sales_are_first_in_first_out_or_unknown():
    trades = [
        journal("NOK", "buy_stock", "2026-01-05", 100, price=4.0, fees=1.0),
        journal("NOK", "buy_stock", "2026-01-20", 100, price=5.0),
        journal("NOK", "sell_stock", "2026-03-02", 150, price=6.0),
        journal("BB", "sell_stock", "2026-03-02", 10, price=9.0),
    ]
    body = respond([], trades, held={})
    results = [(row.symbol, row.quantity, row.realized_pnl) for row in rows_of(body)]
    assert results == [("NOK", 100, 199.0), ("NOK", 50, 50.0), ("BB", 10, None)]
    assert (body.complete, codes(body)) == (False, ["no_opening_lot"])


@pytest.mark.unit
def test_only_the_part_schwab_lacks_is_added():
    trades = [
        journal("F", "sell_call", "2026-08-07", 3, 15.0, "2026-09-18", 0.20, 1.98),
        journal("F", "buy_call_close", "2026-08-10", 2, 15.0, "2026-09-18", -0.10, 1.32),
        journal("F", "expired", "2026-09-21", 1, 15.0, "2026-09-18"),
    ]
    body = respond(schwab_records(), trades)
    # Two bought back in the old account: 38.68 - 21.32.
    assert sorted((r.source, r.quantity, r.realized_pnl) for r in rows_of(body)) == [
        ("journal", 2, 17.36), ("schwab", 1, 19.34),
    ]


@pytest.mark.unit
def test_different_sales_of_one_stock_are_not_taken_for_the_same():
    trades = [
        journal("BB", "buy_stock", "2026-01-05", 100, price=4.0),
        journal("BB", "sell_stock", "2026-02-05", 100, price=5.0),
    ]
    held = {k: v for k, v in HELD.items() if k != "BB"}
    body = respond([schwab_records()[0], sale("BB", -100, 11.0)], trades, held)
    assert sorted((r.source, r.realized_pnl) for r in rows_of(body)) == [
        ("journal", 100.0), ("schwab", 106.5),
    ]


@pytest.mark.unit
def test_a_close_only_the_journal_has_inside_schwabs_window_is_pointed_out():
    trades = [
        journal("MARA", "sell_put", "2026-09-01", 1, 10.0, "2026-10-16", 0.62, 0.66),
        journal("MARA", "buy_put_close", "2026-09-10", 1, 10.0, "2026-10-16", -0.33, 0.66),
    ]
    body = respond(schwab_records(), trades)
    assert body.complete is True
    assert "journal_only_close" in codes(body)


@pytest.mark.unit
def test_the_journal_supplies_a_cost_schwab_does_not_have():
    trades = [
        journal("BB", "buy_stock", "2026-06-05", 100, price=9.0),
        journal("BB", "sell_stock", "2026-10-05", 100, price=11.0),
    ]
    body = respond([sale("BB", -100, 11.0)], trades, held={})
    (row,) = rows_of(body)
    assert (row.source, row.basis_source, row.realized_pnl) == ("schwab", "journal", 200.0)
    assert (row.open_date, row.term, body.complete) == ("2026-06-05", "short_term", True)


@pytest.mark.unit
def test_an_expired_option_without_a_close_anywhere_is_incomplete():
    trade = journal("MARA", "sell_put", "2026-01-26", 1, 10.0, "2026-02-20", 0.69, 0.66)
    body = respond([], [trade], held={})
    assert (body.complete, codes(body)) == (False, ["unmatched_open"])
    fully = JournalTrade(**{**vars(trade), "close_reason": "full_expiration",
                            "closed_on": date(2026, 2, 20)})
    body = respond([], [fully], held={})
    assert (body.complete, body.totals.realized_pnl) == (True, 68.34)


@pytest.mark.unit
def test_buying_at_schwab_soon_after_a_journal_loss_is_a_wash_sale():
    trades = [
        journal("BB", "buy_stock", "2026-06-05", 10, price=9.0),
        journal("BB", "sell_stock", "2026-08-14", 10, price=8.0),
    ]
    held = {"BB": Holding(D(5), D(8))}
    buy = sale("BB", 5, 8.0, day="2026-08-25", effect="OPENING")
    (row,) = rows_of(respond([buy], trades, held))
    assert (row.source, row.wash_sale) == ("journal", True)


# --- What the diagnostics show ---


@pytest.mark.unit
def test_raw_samples_show_the_shape_and_no_identifiers():
    records = schwab_records()
    records[0]["description"] = f"JOURNAL FROM ACCT {ACCOUNT} ...321 9876-5432 {HASH} 08/19/2026"
    body = respond(records)
    samples = body.diagnostics.raw_samples
    # The expiration has a positionEffect, so there is nothing to look into.
    assert len(samples) == 6
    text = json.dumps(body.model_dump())
    for secret in (ACCOUNT, HASH, str(ACTIVITY)[:9], str(ORDER), "...321", "5432"):
        assert secret not in text
    sample = next(s for s in samples if s.items[0].symbol == "BB")
    assert sample.why == ["transfer", "missing_position_effect"]
    assert sample.description == "JOURNAL FROM ACCT # # # # 08/19/2026"
    assert (sample.type, sample.status, sample.net_amount) == ("TRADE", "VALID", 0.0)
    item = sample.items[0]
    assert (item.amount, item.cost, item.price, item.asset_type) == (100, 993.5, 9.935, "EQUITY")
    assert item.position_effect is None and item.null_reasons["position_effect"]


@pytest.mark.unit
def test_at_most_20_samples_and_the_puzzling_ones_first():
    records = [moved(n, f"S{chr(65 + n)}", 1, 1.0, 1.0) for n in range(25)]
    samples = respond([*records, sale("ZZ", -1, 2.0)], [], held={}).diagnostics.raw_samples
    assert len(samples) == 20
    assert samples[0].why == ["no_opening_lot"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, expected",
    [
        ("FORD MTR CO DEL 09/18/2026 $15 Call", "FORD MTR CO DEL 09/18/2026 $15 Call"),
        ("TRANSFER TO XXXX-1234", "TRANSFER TO #"),
        ("acct#12345678,", "acct##,"),
        ("$12345678901", "$#"),
    ],
)
def test_mask(text, expected):
    assert mask(text) == expected


# --- Reading Schwab ---


@pytest.mark.unit
def test_a_full_answer_is_read_again_in_halves(monkeypatch):
    monkeypatch.setattr(service, "_MAX_PER_CALL", 3)
    records = [moved(n, "BB", 1, 1.0, 1.0, at=f"2026-0{n + 1}-10T15:00:00+0000") for n in range(8)]
    history = service._fetch_history(Client(records), 2026, NOW)
    assert history.tallies[2026].raw == 8
    same_moment = [moved(n, "BB", 1, 1.0, 1.0) for n in range(3)]
    with pytest.raises(service._HistoryUnavailable):
        service._fetch_history(Client(same_moment), 2026, NOW)


@pytest.mark.unit
def test_each_account_has_its_own_first_date():
    class Two(Client):
        def get_account_hashes(self):
            return ["A", "B"]

        def get_transactions(self, account_hash, start, end):
            return super().get_transactions(account_hash, start, end) if account_hash == "B" else []

        def get_holdings(self, _hash):
            raise SchwabClientError("boom")

    history = service._fetch_history(Two(schwab_records()), 2026, NOW)
    assert (history.first_dates, history.holdings) == ([None, date(2026, 8, 19)], None)
    assert history.window_start == date(2026, 8, 19)
