"""Estimating and choosing the next earnings date for an option scan."""

from datetime import date, datetime
from unittest.mock import patch

import pytest

from app.models.schemas import OptionScanRequest
from app.services import earnings_dates, options_scanner
from app.services.alpha_vantage_client import EarningsLookup
from app.services.earnings_dates import estimate_next_earnings, resolve_next_earnings
from app.services.options_scanner import OptionScanner

TODAY = date(2026, 12, 30)
AAL_HISTORY = ["2025-10-23", "2026-01-27", "2026-04-23", "2026-07-23", "2026-10-22"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "history, today, expected",
    [
        (AAL_HISTORY, TODAY, "2027-01-26"),
        (list(reversed(AAL_HISTORY)), TODAY, "2027-01-26"),
        # The projection is due today, which still counts.
        (AAL_HISTORY, date(2027, 1, 26), "2027-01-26"),
        # It has passed with no new report: last report + median gap (91), repeated.
        (AAL_HISTORY, date(2027, 1, 27), "2027-04-22"),
        # Two reports a year: "four back" is not last year, so the gap is used.
        (["2025-02-10", "2025-08-12", "2026-02-10", "2026-08-11"], TODAY, "2027-02-09"),
        (["2026-07-23", "2026-10-22"], TODAY, "2027-01-21"),
        # Reports dated in the future are not history.
        ([*AAL_HISTORY, "2027-02-02"], TODAY, "2027-01-26"),
        (["2026-10-22"], TODAY, None),
        (["2024-07-23", "2024-10-22"], TODAY, None),  # stopped reporting
        ([], TODAY, None),
    ],
)
def test_estimate(history, today, expected):
    estimate = estimate_next_earnings(history, today)
    assert (estimate and estimate[0]) == expected


@pytest.fixture
def sources():
    """Fix today, and stand in for the calendar and the report history."""
    with (
        patch.object(earnings_dates, "today_utc", return_value=TODAY),
        patch.object(earnings_dates, "lookup_next_earnings_date") as calendar,
        patch.object(earnings_dates, "get_historical_earnings", return_value=AAL_HISTORY) as history,
    ):
        calendar.return_value = EarningsLookup("found", "2027-01-28")
        yield calendar, history


@pytest.mark.unit
def test_override_wins_without_calling_alpha_vantage(sources):
    calendar, history = sources
    chosen = resolve_next_earnings("AAL", "2026-12-30")
    assert (chosen.status, chosen.date) == ("override", "2026-12-30")
    calendar.assert_not_called()
    history.assert_not_called()


@pytest.mark.unit
def test_confirmed_date_beats_an_expired_override_and_an_estimate(sources):
    _calendar, history = sources
    chosen = resolve_next_earnings("AAL", "2026-12-29")
    assert (chosen.status, chosen.date) == ("confirmed", "2027-01-28")
    history.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("status", ["none_scheduled", "lookup_failed", "no_api_key"])
def test_estimate_is_used_whenever_the_calendar_has_no_date(sources, status):
    calendar, history = sources
    calendar.return_value = EarningsLookup(status)
    chosen = resolve_next_earnings("AAL", None)
    assert (chosen.status, chosen.date) == ("estimated", "2027-01-26")
    assert chosen.note == (
        "estimated: projected from past report dates (same quarter last year + 364 days); "
        "not confirmed."
    )
    assert chosen.lookup.status == status
    history.assert_called_once_with("AAL", save=False)


@pytest.mark.unit
def test_unknown_without_a_date_or_history(sources):
    calendar, history = sources
    calendar.return_value, history.return_value = EarningsLookup("none_scheduled"), []
    chosen = resolve_next_earnings("AAL", None)
    assert (chosen.status, chosen.date) == ("unknown", None)


@pytest.mark.unit
@pytest.mark.parametrize("status", ["confirmed", "estimated", "override"])
def test_aal_put_expiring_four_days_before_earnings_is_left_out(sources, monkeypatch, status):
    """Earnings on 2027-01-26 with the 7-day buffer rules out the 2027-01-22 expiration."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=tz)

    monkeypatch.setattr(options_scanner, "datetime", Clock)
    calendar, _history = sources
    calendar.return_value = (
        EarningsLookup("found", "2027-01-26")
        if status == "confirmed"
        else EarningsLookup("lookup_failed")
    )
    earnings = resolve_next_earnings("AAL", "2027-01-26" if status == "override" else None)
    assert (earnings.status, earnings.date) == (status, "2027-01-26")

    put = {"strikePrice": 14.0, "bid": 0.48, "ask": 0.50, "mark": 0.49, "delta": -0.25,
           "openInterest": 5000, "totalVolume": 100}

    class Client:
        def get_option_chain(self, _ticker, **_kwargs):
            return {
                "underlying": {"last": 15.0},
                "putExpDateMap": {
                    f"{day}:0": {"14.0": [put]} for day in ("2027-01-22", "2027-02-05")
                },
            }

        def get_quote(self, _symbol):
            return {"lastPrice": 18.0}

    request = OptionScanRequest(ticker="AAL", strategy="cash_secured_put", capital_available=1.0)
    request.min_dte = 14
    scanner = OptionScanner(client=Client(), earnings_lookup=lambda _ticker: earnings.date)
    result = scanner.scan(request)
    assert [r.expiration for r in result["recommendations"]] == ["2027-02-05"]
    assert result["near_earnings_expirations"] == ["2027-01-22"]
