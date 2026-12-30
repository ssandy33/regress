"""Reading the next earnings date out of Nasdaq's sentence about it."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
import requests

from app.services import nasdaq_client
from app.services.nasdaq_client import NasdaqEarnings, lookup_earnings_date, parse_report_text

TODAY = date(2026, 12, 30)
# Real answers, shortened.
ESTIMATED = (
    "American Airlines Group Inc. Common Stock is estimated to report earnings on  01/26/2027. "
    "The upcoming earnings date is derived from an algorithm based on a company's historical "
    "reporting dates. Our vendor, Zacks Investment Research, might revise this date in the future."
)
CONFIRMED = (
    "JP Morgan Chase & Co. Common Stock is expected* to report earnings on  01/14/2027 before "
    "market open.  The report will be for the fiscal Quarter ending Dec 2026."
)
NO_DATE = (
    "Our vendor, Zacks Investment Research, hasn't provided us with the upcoming earnings "
    "report date."
)
NONE_LISTED = "none_listed: Nasdaq gives no upcoming date"


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, expected",
    [
        (ESTIMATED, ("2027-01-26", "estimated")),
        (CONFIRMED, ("2027-01-14", "confirmed")),
        ("The date 01/26/2027 is derived from an algorithm.", ("2027-01-26", "estimated")),
        ("Reported on 10/22/2026. Expected to report on 1/6/2027.", ("2027-01-06", "confirmed")),
        ("Expected to report earnings on 12/30/2026.", ("2026-12-30", "confirmed")),
        ("Expected to report earnings on 12/29/2026.", (None, None)),
        ("Expected to report earnings on 13/45/2027.", (None, None)),
        (NO_DATE, (None, None)),
        ("", (None, None)),
    ],
)
def test_parse_report_text(text, expected):
    earnings = parse_report_text(text, TODAY)
    assert (earnings.date, earnings.status) == expected
    assert earnings.failure == (None if expected[0] else NONE_LISTED)


@pytest.fixture
def get():
    nasdaq_client.clear_cache()
    with patch("app.services.nasdaq_client.requests.get") as get:
        yield get
    nasdaq_client.clear_cache()


def _answer(text: str) -> Mock:
    return Mock(status_code=200, json=lambda: {"data": {"reportText": text}})


def _in_days(days: int) -> date:
    return datetime.now(timezone.utc).date() + timedelta(days=days)


@pytest.mark.unit
def test_a_date_is_cached_for_12_hours(get):
    day = _in_days(20)
    get.return_value = _answer(f"is expected to report earnings on {day:%m/%d/%Y}")
    for _ in range(2):
        assert lookup_earnings_date("AAL") == NasdaqEarnings(day.isoformat(), "confirmed")
    get.assert_called_once()

    earnings, fetched_at = nasdaq_client._cache["AAL"]
    nasdaq_client._cache["AAL"] = (earnings, fetched_at - timedelta(hours=12))
    lookup_earnings_date("AAL")
    assert get.call_count == 2


@pytest.mark.unit
def test_a_cached_date_that_has_passed_is_asked_for_again(get):
    old = NasdaqEarnings(_in_days(-1).isoformat(), "confirmed")
    nasdaq_client._cache["AAL"] = (old, datetime.now(timezone.utc))
    get.return_value = _answer(NO_DATE)
    assert lookup_earnings_date("AAL").failure == NONE_LISTED


@pytest.mark.unit
def test_request(get):
    get.return_value = _answer(NO_DATE)
    for symbol in ("BRK-B", "BRK/B", "BRK.B"):
        lookup_earnings_date(symbol)
    assert {call.args[0] for call in get.call_args_list} == {
        "https://api.nasdaq.com/api/analyst/BRK.B/earnings-date"
    }
    kwargs = get.call_args.kwargs
    assert kwargs["headers"] == {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    assert kwargs["timeout"] == 8


@pytest.mark.unit
@pytest.mark.parametrize(
    "answer, failure",
    [
        ({"side_effect": requests.ReadTimeout("https://api")}, "lookup_failed: network error ReadTimeout"),
        ({"return_value": Mock(status_code=403)}, "lookup_failed: HTTP 403"),
        (
            {"return_value": Mock(status_code=200, json=Mock(side_effect=ValueError))},
            "lookup_failed: malformed response",
        ),
        ({"return_value": Mock(status_code=200, json=lambda: [])}, "lookup_failed: malformed response"),
        # An unknown symbol is HTTP 200 with no data.
        ({"return_value": Mock(status_code=200, json=lambda: {"data": None})}, NONE_LISTED),
        ({"return_value": _answer(NO_DATE)}, NONE_LISTED),
    ],
)
def test_failures_are_explained_and_not_cached(get, answer, failure):
    get.configure_mock(**answer)
    for _ in range(2):
        assert lookup_earnings_date("AAL") == NasdaqEarnings(failure=failure)
    assert get.call_count == 2
