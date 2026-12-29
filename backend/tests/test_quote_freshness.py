"""Unit tests for the shared quote-freshness function (issue #487).

These pin real dates on purpose: the NYSE calendar for a past or published
session does not change, and every call passes its own ``now``.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.services.dashboard_legs import MARKET_TZ
from app.services.quote_freshness import QuoteFreshness, assess_quote, read_quote_time_ms


def et(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=MARKET_TZ)


def ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


@pytest.mark.unit
@pytest.mark.parametrize(
    "age, status",
    [
        (timedelta(minutes=2), "live"),
        (timedelta(minutes=15), "live"),
        (timedelta(minutes=15, seconds=1), "stale"),
        (timedelta(days=1), "stale"),
    ],
)
def test_market_open(age, status):
    now = et(2026, 7, 8, 14)  # Wednesday
    assert assess_quote(ms(now - age), now).price_status == status


@pytest.mark.unit
@pytest.mark.parametrize(
    "now, quoted, status",
    [
        # Regular weekend: Friday July 10 is the latest session.
        (et(2026, 7, 11, 12), et(2026, 7, 10, 15, 58), "last_session"),
        (et(2026, 7, 12, 12), et(2026, 7, 10, 19), "last_session"),
        (et(2026, 7, 12, 12), et(2026, 7, 10, 11), "last_session"),
        (et(2026, 7, 12, 12), et(2026, 7, 9, 15, 58), "stale"),
        # Monday before the open, with Friday's quote and with a pre-market one.
        (et(2026, 7, 13, 8), et(2026, 7, 10, 15, 58), "last_session"),
        (et(2026, 7, 13, 8), et(2026, 7, 13, 7, 55), "last_session"),
        # Friday's quote stops being good enough the moment Monday opens.
        (et(2026, 7, 13, 9, 30), et(2026, 7, 10, 15, 58), "stale"),
        # The close itself counts as closed.
        (et(2026, 7, 8, 16), et(2026, 7, 8, 15), "last_session"),
    ],
)
def test_market_closed(now, quoted, status):
    assert assess_quote(ms(quoted), now).price_status == status


@pytest.mark.unit
@pytest.mark.parametrize(
    "now, status",
    [
        (et(2026, 12, 24, 12, 59), "stale"),  # still open, and the quote is old
        (et(2026, 12, 24, 13), "last_session"),  # early close
        (et(2026, 12, 25, 12), "last_session"),  # holiday
        (et(2026, 12, 26, 12), "last_session"),
        (et(2026, 12, 27, 12), "last_session"),
        (et(2026, 12, 28, 9, 29), "last_session"),
        (et(2026, 12, 28, 9, 30), "stale"),
    ],
)
def test_christmas_2026_early_close_holiday_and_weekend(now, status):
    assert assess_quote(ms(et(2026, 12, 24, 11)), now).price_status == status


@pytest.mark.unit
def test_reported_bug_age_is_real_and_keeps_growing():
    """The quote from #487: 3,349 minutes old, but reported as a frozen 1,384."""
    quoted = datetime(2026, 12, 24, 21, 55, tzinfo=timezone.utc)
    now = datetime(2026, 12, 27, 5, 44, tzinfo=timezone.utc)
    first = assess_quote(ms(quoted), now)
    later = assess_quote(ms(quoted), now + timedelta(minutes=13))
    assert (first.age_seconds // 60, first.price_status) == (3349, "last_session")
    assert (later.age_seconds // 60, later.price_status) == (3362, "last_session")
    assert first.quoted_at == quoted.isoformat()


@pytest.mark.unit
def test_first_days_of_a_year_look_back_to_december():
    now = et(2027, 1, 1, 12)
    assert assess_quote(ms(et(2026, 12, 31, 15)), now).price_status == "last_session"


@pytest.mark.unit
def test_no_timestamp_means_nothing_is_claimed():
    assert assess_quote(None) == QuoteFreshness(None, None, None)


@pytest.mark.unit
def test_a_quote_slightly_ahead_of_our_clock_is_new():
    now = et(2026, 7, 8, 14)
    quote = assess_quote(ms(now + timedelta(seconds=3)), now)
    assert (quote.age_seconds, quote.price_status) == (0, "live")


@pytest.mark.unit
@pytest.mark.parametrize(
    "node, expected",
    [
        ({"quoteTime": 1783362215367}, 1783362215367),
        ({"quoteTimeInLong": 1783362215367}, 1783362215367),
        ({"quoteTime": None, "quoteTimeInLong": 5}, 5),
        ({"quoteTimeInLong": 0}, None),  # never quoted
        ({"quoteTime": "soon"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_read_quote_time(node, expected):
    assert read_quote_time_ms(node) == expected
