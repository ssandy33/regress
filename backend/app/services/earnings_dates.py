"""The next earnings date an option scan should steer around, and how sure it is.

In order of preference: a date the trader set by hand, the one in Alpha Vantage's
earnings calendar, the one Nasdaq shows, then an estimate projected from past report
dates. The trader's dates live in ``app_settings``, one row per ticker, so two edits cannot overwrite
each other.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Literal, Optional

from sqlalchemy.orm import Session

from app.models.database import AppSetting
from app.services.alpha_vantage_client import (
    lookup_historical_earnings,
    lookup_next_earnings_date,
)
from app.services.nasdaq_client import lookup_earnings_date as lookup_nasdaq

EARNINGS_OVERRIDE_PREFIX = "earnings_override:"

EarningsDateStatus = Literal["confirmed", "estimated", "override", "unknown"]
EarningsDateSource = Literal[
    "override", "alpha_vantage_calendar", "nasdaq", "projected_from_history"
]

_REPORTS_PER_YEAR = 4
# 52 weeks, not a calendar year, because companies tend to report on the same weekday.
_SAME_QUARTER_DAYS = 364
# The gap between two reports of a company that reports every quarter.
_QUARTER_GAP_DAYS = range(60, 125)
_RECENT_GAPS = 8
# With nothing reported for this long, the history says nothing about the next report.
_MAX_HISTORY_AGE = timedelta(days=400)


@dataclass(frozen=True)
class NextEarnings:
    status: EarningsDateStatus
    note: str
    date: Optional[str] = None
    source: Optional[EarningsDateSource] = None
    # Why each source asked before ``source`` gave no date, in order.
    misses: dict[EarningsDateSource, str] = field(default_factory=dict)

    @property
    def sources_tried(self) -> list[EarningsDateSource]:
        """Every outside source asked. An override is not one."""
        found = [self.source] if self.source not in (None, "override") else []
        return [*self.misses, *found]


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


# --- Overrides ---


def list_overrides(db: Session) -> dict[str, str]:
    """Every saved override by ticker, including dates that have passed."""
    rows = (
        db.query(AppSetting)
        .filter(AppSetting.key.startswith(EARNINGS_OVERRIDE_PREFIX, autoescape=True))
        .order_by(AppSetting.key)
    )
    overrides = {}
    for row in rows:
        try:
            saved = date.fromisoformat(row.value)
        except ValueError:
            continue  # The generic settings endpoint can store anything under this key.
        overrides[row.key.removeprefix(EARNINGS_OVERRIDE_PREFIX)] = saved.isoformat()
    return overrides


def set_override(db: Session, ticker: str, earnings_date: date) -> None:
    db.merge(
        AppSetting(key=f"{EARNINGS_OVERRIDE_PREFIX}{ticker}", value=earnings_date.isoformat())
    )
    db.commit()


def delete_override(db: Session, ticker: str) -> None:
    """Remove an override. Does nothing if there is none."""
    db.query(AppSetting).filter(AppSetting.key == f"{EARNINGS_OVERRIDE_PREFIX}{ticker}").delete()
    db.commit()


# --- Estimate ---


def estimate_next_earnings(history: list[str], today: date) -> Optional[tuple[str, str]]:
    """Project the next report from past ones. Returns ``(date, how)`` or ``None``.

    The report four back is the same fiscal quarter a year before the next one. That
    only holds for an unbroken run of quarterly reports, so an irregular history, or a
    projection already in the past, uses the typical gap between reports instead.
    """
    past = [day for day in sorted({date.fromisoformat(day) for day in history}) if day <= today]
    if len(past) < 2 or today - past[-1] > _MAX_HISTORY_AGE:
        return None
    gaps = [(later - earlier).days for earlier, later in zip(past, past[1:])]

    last_year = gaps[-(_REPORTS_PER_YEAR - 1):]
    if len(past) >= _REPORTS_PER_YEAR and all(gap in _QUARTER_GAP_DAYS for gap in last_year):
        projected = past[-_REPORTS_PER_YEAR] + timedelta(days=_SAME_QUARTER_DAYS)
        if projected >= today:
            return projected.isoformat(), f"same quarter last year + {_SAME_QUARTER_DAYS} days"

    gap = round(median(gaps[-_RECENT_GAPS:]))
    projected = past[-1] + timedelta(days=gap)
    while projected < today:
        projected += timedelta(days=gap)
    return projected.isoformat(), f"last report + the usual {gap} days between reports"


# --- Resolution ---


_NO_CALENDAR_DATE = {
    "none_scheduled": "none_scheduled: Alpha Vantage lists no earnings date in the next 3 months",
    "no_api_key": "no_api_key: no Alpha Vantage key is set in Regress",
    "lookup_failed": "lookup_failed: {detail}",
}
_NASDAQ_NOTES = {
    "confirmed": "confirmed: Nasdaq shows it as the expected report date.",
    "estimated": "estimated: Nasdaq derived it from past report dates; not confirmed.",
}


def resolve_next_earnings(
    ticker: str, override: Optional[str], *, asked_at: Optional[datetime] = None
) -> NextEarnings:
    """Pick the date to use for ``ticker``. Never writes to the database.

    Tickers resolved with the same ``asked_at`` share one calendar request, even if it
    fails.
    """
    today = today_utc()
    if override and override >= today.isoformat():
        note = "override: this date was set by hand in Regress."
        return NextEarnings("override", note, override, "override")

    misses: dict[EarningsDateSource, str] = {}
    calendar = lookup_next_earnings_date(ticker, save=False, asked_at=asked_at)
    if calendar.date:
        note = "confirmed: listed in Alpha Vantage's earnings calendar."
        return NextEarnings("confirmed", note, calendar.date, "alpha_vantage_calendar")
    misses["alpha_vantage_calendar"] = _NO_CALENDAR_DATE[calendar.status].format(
        detail=calendar.detail
    )

    # Asked even when the calendar worked, because it leaves some companies out.
    nasdaq = lookup_nasdaq(ticker)
    if nasdaq.date:
        return NextEarnings(
            nasdaq.status, _NASDAQ_NOTES[nasdaq.status], nasdaq.date, "nasdaq", misses
        )
    misses["nasdaq"] = nasdaq.failure

    history = lookup_historical_earnings(ticker, save=False)
    if estimate := estimate_next_earnings(history.dates, today):
        projected, how = estimate
        note = f"estimated: projected from past report dates ({how}); not confirmed."
        return NextEarnings("estimated", note, projected, "projected_from_history", misses)
    misses["projected_from_history"] = (
        history.failure or "not_enough_history: too few recent reports to project from"
    )
    return NextEarnings(
        "unknown",
        "unknown: no source gave a date, so strikes near earnings were not filtered out.",
        misses=misses,
    )
