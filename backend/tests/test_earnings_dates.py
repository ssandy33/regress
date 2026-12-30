"""Estimating and choosing the next earnings date for an option scan."""

from datetime import date, datetime
from unittest.mock import patch

import pytest

from app.models.schemas import OptionScanRequest
from app.services import earnings_dates, options_scanner
from app.services.alpha_vantage_client import EarningsHistory, EarningsLookup
from app.services.earnings_dates import estimate_next_earnings, resolve_next_earnings
from app.services.nasdaq_client import NasdaqEarnings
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


NO_NASDAQ = NasdaqEarnings(failure="lookup_failed: HTTP 403")


@pytest.fixture
def sources():
    """Fix today, and stand in for the calendar, Nasdaq and the report history.

    Every source has a date, and each has a different one.
    """
    with (
        patch.object(earnings_dates, "today_utc", return_value=TODAY),
        patch.object(earnings_dates, "lookup_next_earnings_date") as calendar,
        patch.object(earnings_dates, "lookup_nasdaq") as nasdaq,
        patch.object(earnings_dates, "lookup_historical_earnings") as history,
    ):
        calendar.return_value = EarningsLookup("found", "2027-01-28")
        nasdaq.return_value = NasdaqEarnings("2027-01-27", "confirmed")
        history.return_value = EarningsHistory(AAL_HISTORY)
        yield calendar, nasdaq, history


@pytest.mark.unit
def test_sources_are_asked_in_order_until_one_has_a_date(sources):
    calendar, nasdaq, history = sources

    def resolve(override=None):
        chosen = resolve_next_earnings("AAL", override)
        asked = [source.called for source in sources]
        for source in sources:
            source.reset_mock()
        assert chosen.note.startswith(f"{chosen.status}: ")
        return (chosen.status, chosen.date, chosen.source), chosen.sources_tried, asked

    assert resolve("2026-12-30") == (
        ("override", "2026-12-30", "override"), [], [False, False, False]
    )
    # An override in the past is ignored.
    assert resolve("2026-12-29") == (
        ("confirmed", "2027-01-28", "alpha_vantage_calendar"),
        ["alpha_vantage_calendar"],
        [True, False, False],
    )
    calendar.return_value = EarningsLookup("lookup_failed", detail="down")
    assert resolve() == (
        ("confirmed", "2027-01-27", "nasdaq"),
        ["alpha_vantage_calendar", "nasdaq"],
        [True, True, False],
    )
    nasdaq.return_value = NO_NASDAQ
    everything = ["alpha_vantage_calendar", "nasdaq", "projected_from_history"]
    assert resolve() == (
        ("estimated", "2027-01-26", "projected_from_history"), everything, [True, True, True]
    )
    history.return_value = EarningsHistory([], "lookup_failed: down")
    assert resolve() == (("unknown", None, None), everything, [True, True, True])


@pytest.mark.unit
@pytest.mark.parametrize("calendar_status", ["none_scheduled", "lookup_failed", "no_api_key"])
@pytest.mark.parametrize("status", ["confirmed", "estimated"])
def test_nasdaq_is_asked_whenever_the_calendar_has_no_date(sources, calendar_status, status):
    calendar, nasdaq, _history = sources
    calendar.return_value = EarningsLookup(calendar_status, detail="down")
    nasdaq.return_value = NasdaqEarnings("2027-02-11", status)
    chosen = resolve_next_earnings("VALE", None)
    assert (chosen.status, chosen.date) == (status, "2027-02-11")
    assert chosen.misses["alpha_vantage_calendar"].startswith(f"{calendar_status}: ")


@pytest.mark.unit
def test_projection_says_how_and_why_it_was_needed(sources):
    calendar, nasdaq, history = sources
    calendar.return_value = EarningsLookup("none_scheduled")
    nasdaq.return_value = NO_NASDAQ
    chosen = resolve_next_earnings("AAL", None)
    assert chosen.note == (
        "estimated: projected from past report dates (same quarter last year + 364 days); "
        "not confirmed."
    )
    assert chosen.misses["nasdaq"] == "lookup_failed: HTTP 403"
    history.assert_called_once_with("AAL", save=False)
    assert calendar.call_args.kwargs["save"] is False


@pytest.mark.unit
def test_unknown_with_too_little_history(sources):
    calendar, nasdaq, history = sources
    calendar.return_value, nasdaq.return_value = EarningsLookup("none_scheduled"), NO_NASDAQ
    history.return_value = EarningsHistory([])
    chosen = resolve_next_earnings("AAL", None)
    assert (chosen.status, chosen.date, chosen.source) == ("unknown", None, None)
    assert chosen.misses["projected_from_history"].startswith("not_enough_history")


@pytest.mark.unit
@pytest.mark.parametrize(
    "source, status",
    [
        ("override", "override"),
        ("alpha_vantage_calendar", "confirmed"),
        ("nasdaq", "confirmed"),
        ("nasdaq", "estimated"),
        ("projected_from_history", "estimated"),
    ],
)
def test_aal_put_expiring_four_days_before_earnings_is_left_out(
    sources, monkeypatch, source, status
):
    """Earnings on 2027-01-26 with the 7-day buffer rules out the 2027-01-22 expiration."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=tz)

    monkeypatch.setattr(options_scanner, "datetime", Clock)
    calendar, nasdaq, _history = sources
    calendar.return_value = (
        EarningsLookup("found", "2027-01-26")
        if source == "alpha_vantage_calendar"
        else EarningsLookup("lookup_failed")
    )
    nasdaq.return_value = (
        NasdaqEarnings("2027-01-26", status) if source == "nasdaq" else NO_NASDAQ
    )
    earnings = resolve_next_earnings("AAL", "2027-01-26" if source == "override" else None)
    assert (earnings.source, earnings.status, earnings.date) == (source, status, "2027-01-26")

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
