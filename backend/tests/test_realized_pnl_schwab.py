"""Turning Schwab's raw transactions into records: pure functions."""

from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from app.services import realized_pnl_schwab as service
from app.services.realized_pnl_demo import option, stock
from app.services.realized_pnl_schwab import normalize_transactions
from app.services.schwab_client import SchwabClientError

DAY, EXPIRES = date(2026, 5, 1), date(2026, 6, 19)


def one(raw):
    (transaction,) = normalize_transactions([raw], "0")
    return transaction


@pytest.mark.unit
def test_option_trade():
    t = one(option(1, DAY, "SOFI", "PUT", 20.0, EXPIRES, -2, 1.5, fee=1.32))
    assert (t.symbol, t.underlying, t.put_call) == ("SOFI 260619P00020000", "SOFI", "put")
    assert (t.strike, t.expiration, t.multiplier) == (20, EXPIRES, 100)
    assert (t.quantity, t.price, t.fees) == (-2, D("1.5"), D("1.32"))
    assert t.net_cash == D("298.68")


@pytest.mark.unit
def test_buy_fees_from_net_amount():
    raw = {**stock(1, DAY, "NOK", 100, 5.0), "netAmount": -501.25}
    assert (one(raw).fees, one(raw).net_cash) == (D("1.25"), D("-501.25"))


@pytest.mark.unit
def test_listed_fees_are_used_without_a_net_amount():
    raw = option(1, DAY, "SOFI", "PUT", 20.0, EXPIRES, 1, 1.0, fee=0.66)
    del raw["netAmount"]
    assert one(raw).net_cash == D("-100.66")


@pytest.mark.unit
def test_missing_price_comes_from_net_amount():
    raw = {**stock(1, DAY, "NOK", -100, 5.0), "netAmount": 499.0}
    del raw["transferItems"][0]["price"]
    assert one(raw).net_cash == D("499.00")


@pytest.mark.unit
@pytest.mark.parametrize(
    "effect, expected", [("OPENING", "open"), ("CLOSING", "close"), ("AUTOMATIC", None)]
)
def test_position_effect(effect, expected):
    raw = stock(1, DAY, "NOK", 100, 5.0)
    raw["transferItems"][0]["positionEffect"] = effect
    assert one(raw).effect == expected


@pytest.mark.unit
def test_older_instruction_shape():
    raw = option(1, DAY, "SOFI", "PUT", 20.0, EXPIRES, 1, 1.0)
    raw["transferItems"][0]["instruction"] = "SELL_TO_OPEN"
    assert (one(raw).quantity, one(raw).effect) == (-1, "open")


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, quantity, kind",
    [
        ("Removed due to Expiration", 1, "expiration"),
        ("Option Assignment", 1, "assignment"),
        ("Exercise/Assignment", -1, "exercise"),
        ("Exercise/Assignment", 1, "assignment"),
        ("", 1, "removal"),
    ],
)
def test_option_removals(text, quantity, kind):
    monday = date(2026, 6, 22)
    t = one(option(1, monday, "SOFI", "PUT", 20.0, EXPIRES, quantity, 0, description=text))
    assert (t.kind, t.at.date()) == (kind, EXPIRES)


@pytest.mark.unit
def test_share_deliveries_without_cash():
    extra = {"type": "RECEIVE_AND_DELIVER", "netAmount": 0}
    split = one({**stock(1, DAY, "NVDA", 90, 0.0), **extra, "description": "Stock Split"})
    moved = one({**stock(1, DAY, "NVDA", 90, 0.0), **extra, "description": "Journal"})
    unnamed = one({**stock(1, DAY, "NVDA", 90, 0.0), **extra})
    assert (split.kind, moved.kind, unnamed.kind) == ("split", "transfer_in", "transfer")


@pytest.mark.unit
def test_irrelevant_records_are_dropped():
    cash = stock(1, DAY, "USD", 5, 1.0)
    cash["transferItems"][0]["instrument"]["assetType"] = "CURRENCY"
    invalid = {**stock(2, DAY, "NOK", 1, 1.0), "status": "INVALID"}
    assert normalize_transactions([cash, invalid, {}, {"transferItems": None}], "0") == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2026-01-01T01:30:00+0000", "2025-12-31"),  # after hours on Dec 31
        ("2025-12-31T00:00:00+0000", "2025-12-31"),  # a bare date in UTC
        ("2025-12-31T05:00:00+0000", "2025-12-31"),  # a bare date in New York
    ],
)
def test_dates_are_the_traders_calendar(raw, expected):
    assert service._local_time(raw).date().isoformat() == expected


class FakeClient:
    def __init__(self, fails=()):
        self.fails, self.calls = fails, []

    def get_account_hashes(self):
        return ["H"]

    def get_transactions(self, _hash, start, end):
        self.calls.append((start, end))
        if int(start[:4]) in self.fails:
            raise SchwabClientError("boom", status_code=400)
        return []

    def get_holdings(self, _hash):
        return {}


NOW = datetime(2026, 12, 28, 18, tzinfo=timezone.utc)


@pytest.mark.unit
def test_history_is_read_in_windows_of_at_most_a_year():
    client = FakeClient()
    history = service._fetch_history(client, 2026, NOW)
    assert (history.start, history.end) == (date(2024, 1, 1), date(2026, 12, 28))
    assert [start[:4] for start, _ in client.calls] == ["2026", "2025", "2024"]
    assert client.calls[0][1] == "2026-12-28T18:00:00.000Z"
    for start, end in client.calls:
        assert (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days <= 365


@pytest.mark.unit
def test_failed_older_year_shortens_the_history():
    client = FakeClient(fails={2024})
    history = service._fetch_history(client, 2026, NOW)
    assert (history.start, history.truncated_before) == (date(2025, 1, 1), 2024)
    body = service.build_response(2026, None, history)
    assert body.complete is False
    assert body.warnings[0].startswith("history_incomplete")
    assert [year.year for year in body.diagnostics.years] == [2026, 2025]


@pytest.mark.unit
def test_failed_tax_year_makes_everything_unavailable():
    with pytest.raises(service._HistoryUnavailable, match="transactions_unavailable"):
        service._fetch_history(FakeClient(fails={2026}), 2026, NOW)


@pytest.mark.unit
def test_missing_holdings_are_reported_and_not_cached(monkeypatch):
    def fail(_hash):
        raise SchwabClientError("boom")

    service.clear_cache()
    client = FakeClient()
    with monkeypatch.context() as patch:
        patch.setattr(client, "get_holdings", fail)
        history = service._load_history(client, service.current_tax_year())
    body = service.build_response(2026, None, history)
    assert body.null_reasons["shares_held"].startswith("holdings_unavailable")
    assert body.complete is False
    # The next request tries again, and that answer is kept.
    first = service._load_history(client, service.current_tax_year())
    assert first.holdings == {}
    assert service._load_history(client, service.current_tax_year()) is first
    service.clear_cache()
