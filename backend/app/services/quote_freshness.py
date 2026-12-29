"""How old a price is and whether it can be relied on (#417, #487).

The dashboard and the MCP connector both call :func:`assess_quote`, so they
always agree about the same quote. Sessions come from the NYSE calendar, which
covers holidays and early closes as well as weekends.
"""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import Literal, Optional

import exchange_calendars

PriceStatus = Literal["live", "last_session", "stale"]

# While the market is open, a quote older than this is stale.
QUOTE_FRESH_BUDGET_SECONDS = 15 * 60

# Quote and chain-underlying nodes use the first name, option contracts the second.
_QUOTE_TIME_KEYS = ("quoteTime", "quoteTimeInLong")


@dataclass(frozen=True)
class QuoteFreshness:
    """All ``None`` when the quote has no timestamp, so nothing can be said about it."""

    quoted_at: Optional[str] = None
    # Real elapsed time, whether or not the market is open.
    age_seconds: Optional[int] = None
    price_status: Optional[PriceStatus] = None


@lru_cache(maxsize=4)
def _sessions(year: int) -> tuple[list[datetime], list[datetime]]:
    """Return the opens and closes of every NYSE session needed during ``year``."""
    # Starting in the previous December covers the first days of January.
    calendar = exchange_calendars.get_calendar(
        "XNYS", start=f"{year - 1}-12-01", end=f"{year}-12-31"
    )
    return (
        [moment.to_pydatetime() for moment in calendar.opens],
        [moment.to_pydatetime() for moment in calendar.closes],
    )


def read_quote_time_ms(node: object) -> Optional[int]:
    """Return the quote time (epoch millis) from a Schwab node, or ``None``.

    Schwab sends 0 for a contract that has never been quoted.
    """
    if not isinstance(node, dict):
        return None
    for key in _QUOTE_TIME_KEYS:
        try:
            value = int(node.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def is_market_open(now: Optional[datetime] = None) -> bool:
    """Say whether the NYSE regular session is open. The close itself counts as closed."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    opens, closes = _sessions(now.year)
    return now < closes[bisect_right(opens, now) - 1]


def assess_quote(quote_time_ms: Optional[int], now: Optional[datetime] = None) -> QuoteFreshness:
    """Return a quote's time, real age and status.

    - ``live``: the market is open and the quote is within the freshness budget.
    - ``last_session``: the market is closed and the quote is from the most recent
      session. That includes quotes from after its close, or before the next open.
    - ``stale``: anything older.
    """
    if quote_time_ms is None:
        return QuoteFreshness()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    quoted = datetime.fromtimestamp(quote_time_ms / 1000, tz=timezone.utc)
    age_seconds = max(0, int((now - quoted).total_seconds()))

    opens, _closes = _sessions(now.year)
    latest = bisect_right(opens, now) - 1
    status: PriceStatus = "stale"
    if is_market_open(now):
        if age_seconds <= QUOTE_FRESH_BUDGET_SECONDS:
            status = "live"
    elif quoted >= opens[latest]:
        status = "last_session"
    return QuoteFreshness(quoted.isoformat(), age_seconds, status)
