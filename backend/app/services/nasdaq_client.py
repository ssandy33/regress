"""Next earnings dates from Nasdaq's public website API. Free, and needs no key.

The answer is a sentence. Nasdaq says a company "is expected to report earnings on"
a date it has announced, and "is estimated to report" on one that Nasdaq's vendor
derived from past report dates.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

_URL = "https://api.nasdaq.com/api/analyst/{symbol}/earnings-date"
# Keep this short. Nasdaq never answers a request that sends a full Chrome User-Agent
# without being Chrome; it just times out.
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
_TIMEOUT_SECONDS = 8
_CACHE_TTL = timedelta(hours=12)


@dataclass(frozen=True)
class NasdaqEarnings:
    """Either a ``date`` with its ``status``, or the ``failure`` that left none."""

    date: Optional[str] = None
    status: Optional[Literal["confirmed", "estimated"]] = None
    failure: Optional[str] = None


_NONE_LISTED = NasdaqEarnings(failure="none_listed: Nasdaq gives no upcoming date")

# In memory only: {symbol: (earnings, fetched_at_utc)}. Holds successes only.
_cache: dict[str, tuple[NasdaqEarnings, datetime]] = {}


def clear_cache() -> None:
    """Forget every date (for testing)."""
    _cache.clear()


def parse_report_text(text: str, today: date) -> NasdaqEarnings:
    """Read the first date from ``today`` on, and whether it is only an estimate."""
    upcoming = []
    for match in re.findall(r"\b\d{1,2}/\d{1,2}/\d{4}\b", text):
        try:
            day = datetime.strptime(match, "%m/%d/%Y").date()
        except ValueError:
            continue
        if day >= today:
            upcoming.append(day)
    if not upcoming:
        return _NONE_LISTED
    estimated = re.search(r"\bestimated\b|derived from an algorithm", text, re.I)
    return NasdaqEarnings(min(upcoming).isoformat(), "estimated" if estimated else "confirmed")


def lookup_earnings_date(symbol: str) -> NasdaqEarnings:
    """Return the next earnings date Nasdaq shows for ``symbol``. Never raises."""
    now = datetime.now(timezone.utc)
    if symbol in _cache:
        earnings, fetched_at = _cache[symbol]
        if now - fetched_at < _CACHE_TTL and earnings.date >= now.date().isoformat():
            return earnings

    # Nasdaq writes share classes with a dot: BRK.B.
    url = _URL.format(symbol=quote(re.sub(r"[/-]", ".", symbol), safe=""))
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001
        return _failed(symbol, f"network error {type(e).__name__}")
    if resp.status_code != 200:
        return _failed(symbol, f"HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return _failed(symbol, "malformed response")

    # ``data`` is null for a symbol Nasdaq does not know.
    data = body.get("data")
    text = data.get("reportText") if isinstance(data, dict) else None
    earnings = parse_report_text(text, now.date()) if isinstance(text, str) else _NONE_LISTED
    if earnings.date:
        _cache[symbol] = (earnings, now)
    return earnings


def _failed(symbol: str, detail: str) -> NasdaqEarnings:
    logger.warning("Nasdaq earnings lookup failed for %s: %s", symbol, detail)
    return NasdaqEarnings(failure=f"lookup_failed: {detail}")
