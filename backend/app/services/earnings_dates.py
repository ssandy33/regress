"""The next earnings date an option scan should steer around, and how sure it is.

In order of preference: a date the trader set by hand, the one in Alpha Vantage's
earnings calendar, then an estimate projected from past report dates. The trader's
dates live in ``app_settings``, one row per ticker, so two edits cannot overwrite
each other.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Literal, Optional

from sqlalchemy.orm import Session

from app.models.database import AppSetting
from app.services.alpha_vantage_client import (
    EarningsLookup,
    get_historical_earnings,
    lookup_next_earnings_date,
)

EARNINGS_OVERRIDE_PREFIX = "earnings_override:"

EarningsDateStatus = Literal["confirmed", "estimated", "override", "unknown"]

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
    # What the calendar said. ``None`` when an override made asking unnecessary.
    lookup: Optional[EarningsLookup] = None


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


def resolve_next_earnings(ticker: str, override: Optional[str]) -> NextEarnings:
    """Pick the date to use for ``ticker``. Never writes to the database."""
    today = today_utc()
    if override and override >= today.isoformat():
        return NextEarnings("override", "override: this date was set by hand in Regress.", override)

    lookup = lookup_next_earnings_date(ticker, save=False)
    if lookup.date:
        return NextEarnings(
            "confirmed", "confirmed: listed in Alpha Vantage's earnings calendar.", lookup.date, lookup
        )

    estimate = estimate_next_earnings(get_historical_earnings(ticker, save=False), today)
    if estimate:
        projected, how = estimate
        note = f"estimated: projected from past report dates ({how}); not confirmed."
        return NextEarnings("estimated", note, projected, lookup)
    return NextEarnings(
        "unknown",
        "unknown: no calendar date and not enough report history to estimate one, so strikes "
        "near earnings were not filtered out.",
        lookup=lookup,
    )
