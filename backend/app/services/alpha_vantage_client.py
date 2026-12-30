import csv
import io
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from typing import Literal, Optional, TypeVar

import requests
from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.services import provider_status

logger = logging.getLogger(__name__)

# In-memory hot cache: {symbol: (earnings_date_str_or_None, fetched_at_utc)}
_cache: dict[str, tuple[Optional[str], datetime]] = {}
_CACHE_TTL = timedelta(hours=24)
# "Nothing scheduled" is rechecked sooner, so a newly announced date is not missed for a day.
_NONE_SCHEDULED_TTL = timedelta(hours=6)

# SQLite table key prefix for earnings cache. "v2" leaves behind the rows written when a
# refused request was still saved as "none scheduled".
_DB_KEY_PREFIX = "av_earnings_v2:"

_API_URL = "https://www.alphavantage.co/query"
_REQUEST_ERROR_DETAIL = "Alpha Vantage returned an error for this symbol"
_MALFORMED_DETAIL = "malformed response"

# After a refusal, how long to leave Alpha Vantage alone.
_REFUSAL_BACKOFF = timedelta(minutes=15)

RefusalKind = Literal["rate_limited", "invalid_key", "premium_only", "refused"]
T = TypeVar("T")


def get_alpha_vantage_api_key() -> str:
    """Get Alpha Vantage API key from settings or DB fallback."""
    if settings.alpha_vantage_api_key:
        return settings.alpha_vantage_api_key
    try:
        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            entry = db.query(AppSetting).filter(AppSetting.key == "alpha_vantage_api_key").first()
            if entry:
                return entry.value
        finally:
            db.close()
    except (ImportError, SQLAlchemyError):
        logger.exception("Failed to read alpha_vantage_api_key from DB")
    return ""


def _read_db_cache(symbol: str) -> Optional[tuple[Optional[str], datetime]]:
    """Read cached earnings date from SQLite."""
    try:
        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            entry = db.query(AppSetting).filter(
                AppSetting.key == f"{_DB_KEY_PREFIX}{symbol}"
            ).first()
            if entry:
                parts = entry.value.split("|", 1)
                fetched_at = datetime.fromisoformat(parts[0])
                earnings_date = parts[1] if len(parts) > 1 and parts[1] else None
                return (earnings_date, fetched_at)
        finally:
            db.close()
    except (ImportError, SQLAlchemyError) as e:
        logger.debug("Failed to read earnings cache from DB for %s: %s", symbol, e)
    return None


def _write_db_cache(symbol: str, earnings_date: Optional[str], fetched_at: datetime) -> None:
    """Persist cached earnings date to SQLite."""
    try:
        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            key = f"{_DB_KEY_PREFIX}{symbol}"
            value = f"{fetched_at.isoformat()}|{earnings_date or ''}"
            entry = db.query(AppSetting).filter(AppSetting.key == key).first()
            if entry:
                entry.value = value
            else:
                db.add(AppSetting(key=key, value=value))
            db.commit()
        finally:
            db.close()
    except (ImportError, SQLAlchemyError) as e:
        logger.debug("Failed to write earnings cache to DB for %s: %s", symbol, e)


# --- Requests and refusals ---


class AlphaVantageError(Exception):
    """A request that gave no usable answer. ``detail`` is safe to log and to show."""

    def __init__(
        self,
        detail: str,
        *,
        refusal: Optional[RefusalKind] = None,
        provider_at_fault: bool = True,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.refusal = refusal
        # False when only this request was wrong, usually because of a bad symbol.
        self.provider_at_fault = provider_at_fault


def _refused(kind: RefusalKind) -> AlphaVantageError:
    return AlphaVantageError(f"Alpha Vantage refused the request ({kind})", refusal=kind)


def classify_refusal(message: str) -> RefusalKind:
    """Name the reason behind a refusal, so the message itself never has to be shown.

    The message can quote the API key back. The order matters: the rate limit message
    also mentions the API key and advertises the premium endpoints.
    """
    if re.search(r"rate limit|requests? per|25 requests|call frequency", message, re.I):
        return "rate_limited"
    if re.search(r"premium endpoint", message, re.I):
        return "premium_only"
    if re.search(r"api[ _-]?key", message, re.I):
        return "invalid_key"
    return "refused"


def _raise_for_error_body(body: dict) -> None:
    """Raise if an HTTP 200 body is really an error.

    ``Note`` and ``Information`` mean the key or the quota was refused. ``Error
    Message`` is usually about one request, but is also how a bad key is reported.
    """
    if message := body.get("Note") or body.get("Information"):
        raise _refused(classify_refusal(str(message)))
    if message := body.get("Error Message"):
        kind = classify_refusal(str(message))
        if kind != "refused":
            raise _refused(kind)
        raise AlphaVantageError(_REQUEST_ERROR_DETAIL, provider_at_fault=False)


@dataclass(frozen=True)
class _Refusal:
    kind: RefusalKind
    at: datetime
    # A new key is tried straight away.
    api_key: str


_last_refusal: Optional[_Refusal] = None


def _request(
    function: str, api_key: str, parse: Callable[[requests.Response], T], **params: str
) -> T:
    """Call Alpha Vantage and return ``parse(response)``, or raise :class:`AlphaVantageError`.

    For a while after a refusal nothing is sent, and the refusal is raised again. The
    outcome of a real call is recorded for the trading-readiness check (#507).
    """
    global _last_refusal
    last = _last_refusal
    if last and last.api_key == api_key:
        if datetime.now(timezone.utc) - last.at < _REFUSAL_BACKOFF:
            raise _refused(last.kind)

    try:
        resp = requests.get(
            _API_URL, params={"function": function, **params, "apikey": api_key}, timeout=10
        )
        if resp.status_code != 429:
            resp.raise_for_status()
    except Exception as e:  # noqa: BLE001
        if isinstance(e, requests.RequestException):
            provider_status.record_failure(provider_status.ALPHA_VANTAGE, "unreachable")
        # Not chained: the original message holds the URL, and so the API key.
        raise AlphaVantageError(f"network error {type(e).__name__}") from None

    try:
        if resp.status_code == 429:
            raise _refused("rate_limited")
        try:
            result = parse(resp)
        except (AttributeError, TypeError, ValueError):
            raise AlphaVantageError(_MALFORMED_DETAIL) from None
    except AlphaVantageError as e:
        if e.refusal:
            _last_refusal = _Refusal(e.refusal, datetime.now(timezone.utc), api_key)
        if e.provider_at_fault:
            provider_status.record_failure(provider_status.ALPHA_VANTAGE, "refused")
        raise
    provider_status.record_success(provider_status.ALPHA_VANTAGE)
    return result


def _json_body(resp: requests.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise AlphaVantageError(_MALFORMED_DETAIL)
    _raise_for_error_body(body)
    return body


# --- Next earnings date ---


@dataclass(frozen=True)
class EarningsLookup:
    """``lookup_failed`` carries a ``detail`` that is safe to show to the caller."""

    status: Literal["found", "none_scheduled", "no_api_key", "lookup_failed"]
    date: Optional[str] = None
    detail: Optional[str] = None


def _known(earnings_date: Optional[str]) -> EarningsLookup:
    """Wrap a definite answer from Alpha Vantage, where ``None`` means none scheduled."""
    return EarningsLookup("found" if earnings_date else "none_scheduled", earnings_date)


def _is_fresh(earnings_date: Optional[str], fetched_at: datetime, now: datetime) -> bool:
    """Whether a cached calendar answer can still be used."""
    return now - fetched_at < (_CACHE_TTL if earnings_date else _NONE_SCHEDULED_TTL)


def _same_symbol(left: str, right: str) -> bool:
    """Compare tickers, treating share-class separators (BRK.B, BRK-B) as equal."""
    return re.sub(r"[./]", "-", left.strip().upper()) == re.sub(
        r"[./]", "-", right.strip().upper()
    )


def parse_earnings_calendar(resp: requests.Response, symbol: str) -> list[date]:
    """Return every report date in an ``EARNINGS_CALENDAR`` response.

    Alpha Vantage answers HTTP 200 even when it refuses, either with a JSON error
    body or with the usual CSV header over a row that spells out the error key one
    letter per column (``I,n,f,o,r,m,a``). Both, and anything else that is not a
    calendar for ``symbol``, raise :class:`AlphaVantageError`. An empty list
    therefore always means that nothing is listed.
    """
    # The content type cannot be trusted: this endpoint labels everything a download.
    content_type = resp.headers.get("content-type", "")
    if "json" in content_type or resp.text.lstrip().startswith("{"):
        try:
            body = resp.json() if "json" in content_type else json.loads(resp.text)
        except ValueError:
            body = None
        if isinstance(body, dict):
            _raise_for_error_body(body)

    reader = csv.DictReader(io.StringIO(resp.text))
    dates = []
    try:
        if "reportDate" not in (reader.fieldnames or []):
            raise AlphaVantageError(_MALFORMED_DETAIL)
        for row in reader:
            # Values missing from a short row are None; extra ones are a list under None.
            values = [value or "" for key, value in row.items() if key is not None]
            if any(values) and all(len(value) <= 1 for value in values):
                # Only the key's first letters survive, so there is nothing to classify.
                raise _refused("refused")
            if not _same_symbol(row.get("symbol") or "", symbol):
                raise AlphaVantageError(_MALFORMED_DETAIL)
            report_date = (row["reportDate"] or "").strip()
            if report_date:
                dates.append(datetime.strptime(report_date, "%Y-%m-%d").date())
    except (csv.Error, ValueError):
        raise AlphaVantageError(_MALFORMED_DETAIL) from None
    return dates


def get_next_earnings_date(symbol: str) -> Optional[str]:
    """Fetch the next earnings date for a symbol via Alpha Vantage.

    Returns an ISO date string (YYYY-MM-DD) or None if unavailable.
    Uses a two-tier cache: in-memory hot cache backed by SQLite persistence.
    """
    return lookup_next_earnings_date(symbol).date


def lookup_next_earnings_date(symbol: str, *, save: bool = True) -> EarningsLookup:
    """Like :func:`get_next_earnings_date`, but also says why there is no date.

    With ``save=False`` a fetched date is kept in memory only and never written to
    the database, which is what the read-only MCP connector needs.
    """
    now = datetime.now(timezone.utc)

    def usable(cached_date: Optional[str], fetched_at: datetime) -> bool:
        # Once a report is out, its date is no longer the next one.
        has_passed = bool(cached_date) and cached_date < now.date().isoformat()
        return _is_fresh(cached_date, fetched_at, now) and not has_passed

    # Tier 1: in-memory hot cache
    if symbol in _cache:
        cached_date, fetched_at = _cache[symbol]
        if usable(cached_date, fetched_at):
            return _known(cached_date)

    # Tier 2: SQLite durable cache
    db_entry = _read_db_cache(symbol)
    if db_entry:
        cached_date, fetched_at = db_entry
        if usable(cached_date, fetched_at):
            _cache[symbol] = (cached_date, fetched_at)
            return _known(cached_date)

    api_key = get_alpha_vantage_api_key()
    if not api_key:
        logger.warning("Alpha Vantage API key not configured; skipping earnings lookup for %s", symbol)
        return EarningsLookup("no_api_key")

    # Failures are never cached, so the next call tries again.
    try:
        report_dates = _request(
            "EARNINGS_CALENDAR",
            api_key,
            lambda resp: parse_earnings_calendar(resp, symbol),
            symbol=symbol,
            horizon="3month",
        )
    except AlphaVantageError as e:
        logger.warning("Alpha Vantage earnings lookup failed for %s: %s", symbol, e.detail)
        return EarningsLookup("lookup_failed", detail=e.detail)

    upcoming = [day for day in report_dates if day >= now.date()]
    result = min(upcoming).isoformat() if upcoming else None
    _cache[symbol] = (result, now)
    if save:
        _write_db_cache(symbol, result, now)
    return _known(result)


def probe() -> Optional[str]:
    """Ask Alpha Vantage for one symbol. Returns what went wrong, or ``None``."""
    api_key = get_alpha_vantage_api_key()
    if not api_key:
        return "API key not configured"
    try:
        _request(
            "EARNINGS_CALENDAR",
            api_key,
            lambda resp: parse_earnings_calendar(resp, "AAPL"),
            symbol="AAPL",
            horizon="3month",
        )
    except AlphaVantageError as e:
        return e.detail
    return None


def get_cached_next_earnings_date(symbol: str) -> Optional[str]:
    """Return a cached earnings date for ``symbol`` without making a network call.

    Looks at the in-memory hot cache first, then the SQLite durable cache.
    Returns ``None`` when no fresh cache entry exists. By contract this
    function NEVER triggers a network round-trip — callers (e.g. the
    dashboard composition path) rely on cache-hit-only semantics so the
    request path is not blocked on Alpha Vantage rate limits.

    See ``frontend/design-specs/decision-dashboard-v05.md`` §14.5: the
    dashboard surfaces ``earnings_in_window`` only when a fresh cache hit
    is available; otherwise the field defaults to ``false`` and the
    earnings glyph is suppressed.
    """
    now = datetime.now(timezone.utc)

    if symbol in _cache:
        cached_date, fetched_at = _cache[symbol]
        if _is_fresh(cached_date, fetched_at, now):
            return cached_date

    db_entry = _read_db_cache(symbol)
    if db_entry:
        cached_date, fetched_at = db_entry
        if _is_fresh(cached_date, fetched_at, now):
            # Backfill the hot cache so subsequent lookups in the same
            # process skip the DB hit.
            _cache[symbol] = (cached_date, fetched_at)
            return cached_date

    return None


def clear_cache() -> None:
    """Clear the in-memory earnings caches (for testing).

    Clears the next-earnings hot cache, the income-statement hot cache,
    and the historical-earnings hot cache. Both worker A (income
    statement) and worker B (historical earnings) attached their own
    in-memory caches to this module; ``clear_cache`` is the single test
    entry point for resetting them all between tests. The recorded provider
    status (#507) and the last refusal are reset too, so one test's failure
    cannot leak into another.
    """
    global _last_refusal
    _last_refusal = None
    _cache.clear()
    _income_cache.clear()
    _earnings_history_cache.clear()
    provider_status.clear()


# ---------------------------------------------------------------------------
# INCOME_STATEMENT (issue #280, plan §3.1 + §4.6) — Worker A
# ---------------------------------------------------------------------------
#
# The financial-scorecard endpoint uses Alpha Vantage's ``INCOME_STATEMENT``
# function as its primary source, with yfinance as a fallback when AV
# rate-limits or errors. This block mirrors the two-tier cache pattern
# above (in-memory hot cache + ``app_settings`` durable cache) so a
# server restart does not burn the 25-calls/day free-tier quota. Cache
# key prefix: ``av_financials:`` (frozen in plan §4.6).
#
# Append-only per the W-A worker contract — existing earnings functions
# above are untouched.

_income_cache: dict[str, tuple[Optional[list[dict]], datetime]] = {}
_INCOME_DB_KEY_PREFIX = "av_financials:"


def _read_income_db_cache(
    symbol: str,
) -> Optional[tuple[Optional[list[dict]], datetime]]:
    """Read cached quarterly income statement from SQLite. ``None`` on miss."""
    try:
        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            entry = db.query(AppSetting).filter(
                AppSetting.key == f"{_INCOME_DB_KEY_PREFIX}{symbol}"
            ).first()
            if entry:
                # Payload format: ``<iso>|<json-payload>``. ``json-payload``
                # is either a JSON list of quarter dicts, or the literal
                # ``null`` for a known-empty/upstream-fail cached result.
                ts_part, _, json_part = entry.value.partition("|")
                fetched_at = datetime.fromisoformat(ts_part)
                payload = json.loads(json_part) if json_part else None
                return (payload, fetched_at)
        finally:
            db.close()
    except (ImportError, SQLAlchemyError, ValueError) as e:
        logger.debug(
            "Failed to read AV income cache from DB for %s: %s", symbol, e
        )
    return None


def _write_income_db_cache(
    symbol: str, payload: Optional[list[dict]], fetched_at: datetime
) -> None:
    """Persist cached quarterly income statement to SQLite."""
    try:
        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            key = f"{_INCOME_DB_KEY_PREFIX}{symbol}"
            value = f"{fetched_at.isoformat()}|{json.dumps(payload)}"
            entry = db.query(AppSetting).filter(AppSetting.key == key).first()
            if entry:
                entry.value = value
            else:
                db.add(AppSetting(key=key, value=value))
            db.commit()
        finally:
            db.close()
    except (ImportError, SQLAlchemyError) as e:
        logger.debug(
            "Failed to write AV income cache to DB for %s: %s", symbol, e
        )


def get_income_statement(symbol: str, n: int = 8) -> Optional[list[dict]]:
    """Fetch the most recent ``n`` quarters of income statement data.

    Mirrors :func:`get_next_earnings_date` two-tier cache pattern (in-
    memory hot + SQLite durable; 24h TTL). Returns:

    - ``list[dict]`` (length up to ``n``, newest first) on success — each
      dict contains the raw AV fields the caller needs to compute
      gross_margin and operating_margin: ``fiscalDateEnding``,
      ``totalRevenue``, ``grossProfit``, ``operatingIncome``,
      ``netIncome``, ``reportedEPS`` (best-effort).
    - ``None`` on any of: missing API key, AV rate-limit / error response,
      network failure, malformed JSON. The caller is expected to fall
      back to yfinance per plan §3.1.

    Cache key: ``av_financials:{symbol}`` per plan §4.6 (frozen).
    """
    now = datetime.now(timezone.utc)

    # Tier 1: in-memory hot cache. We cache the FULL upstream payload (not
    # the [:n] slice) and re-slice on read so a prior small-n call never
    # poisons a later larger-n call (CR #2).
    if symbol in _income_cache:
        cached, fetched_at = _income_cache[symbol]
        if now - fetched_at < _CACHE_TTL:
            return cached[:n] if cached is not None else None

    # Tier 2: SQLite durable cache (also stores the full payload).
    db_entry = _read_income_db_cache(symbol)
    if db_entry:
        cached, fetched_at = db_entry
        if now - fetched_at < _CACHE_TTL:
            _income_cache[symbol] = (cached, fetched_at)
            return cached[:n] if cached is not None else None

    api_key = get_alpha_vantage_api_key()
    if not api_key:
        logger.warning(
            "Alpha Vantage API key not configured; "
            "skipping income statement lookup for %s",
            symbol,
        )
        return None

    def parse(resp: requests.Response) -> list[dict]:
        quarterly = _json_body(resp).get("quarterlyReports")
        if not isinstance(quarterly, list) or not quarterly:
            raise AlphaVantageError("no quarterlyReports", provider_at_fault=False)
        return quarterly

    try:
        quarterly = _request("INCOME_STATEMENT", api_key, parse, symbol=symbol)
    except AlphaVantageError as e:
        # Failures are not cached — the caller falls back to yfinance and the
        # next request gets a fresh attempt.
        logger.warning(
            "Alpha Vantage INCOME_STATEMENT lookup failed for %s: %s", symbol, e.detail
        )
        return None

    # AV returns quarters newest-first. Cache the FULL list (not the [:n]
    # slice) so a later request with a larger ``n`` can still satisfy from
    # cache without re-fetching (CR #2).
    _income_cache[symbol] = (quarterly, now)
    _write_income_db_cache(symbol, quarterly, now)
    return quarterly[:n]


def clear_income_cache() -> None:
    """Clear the in-memory income statement cache (for testing)."""
    _income_cache.clear()


# ---------------------------------------------------------------------------
# Historical earnings (issue #280 / v1.1.0 — Worker B)
#
# The forward-looking ``EARNINGS_CALENDAR`` endpoint above answers "when is
# the *next* earnings event?" — the research price-history endpoint
# (``/api/positions/{id}/research/price-history``) needs the complement:
# the *past* earnings dates within a charting window so Section C can
# annotate them on the price line.
#
# Alpha Vantage exposes this via the ``EARNINGS`` function (JSON) which
# returns both ``annualEarnings`` and ``quarterlyEarnings``. We only use
# the quarterly array; each row carries ``reportedDate`` (the date the
# report was released — the date that actually shows up as a vertical
# line on the price chart) and ``fiscalDateEnding`` (the quarter end).
# The two are often, but not always, the same.
#
# Two-tier cache mirrors :func:`get_next_earnings_date` exactly: in-memory
# hot cache keyed by symbol, with SQLite ``AppSetting`` durable backing
# under the ``av_earnings_history:`` prefix.
# ---------------------------------------------------------------------------

_EARNINGS_HISTORY_DB_KEY_PREFIX = "av_earnings_history:"

# In-memory hot cache: {symbol: (list[ISO date strings], fetched_at_utc)}
_earnings_history_cache: dict[str, tuple[list[str], datetime]] = {}


def _read_earnings_history_db_cache(
    symbol: str,
) -> Optional[tuple[list[str], datetime]]:
    """Read cached historical earnings dates from SQLite.

    Returns ``(dates, fetched_at)`` on cache hit; ``None`` on miss or
    on any persistence error (callers fall through to a fresh fetch).
    """
    try:
        import json as _json

        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            entry = db.query(AppSetting).filter(
                AppSetting.key == f"{_EARNINGS_HISTORY_DB_KEY_PREFIX}{symbol}"
            ).first()
            if entry:
                parts = entry.value.split("|", 1)
                fetched_at = datetime.fromisoformat(parts[0])
                payload = parts[1] if len(parts) > 1 and parts[1] else "[]"
                dates: list[str] = _json.loads(payload)
                return (dates, fetched_at)
        finally:
            db.close()
    except (ImportError, SQLAlchemyError, ValueError) as e:
        logger.debug(
            "Failed to read earnings-history cache from DB for %s: %s", symbol, e
        )
    return None


def _write_earnings_history_db_cache(
    symbol: str, dates: list[str], fetched_at: datetime
) -> None:
    """Persist cached historical earnings dates to SQLite."""
    try:
        import json as _json

        from app.models.database import SessionLocal, AppSetting
        db = SessionLocal()
        try:
            key = f"{_EARNINGS_HISTORY_DB_KEY_PREFIX}{symbol}"
            value = f"{fetched_at.isoformat()}|{_json.dumps(dates)}"
            entry = db.query(AppSetting).filter(AppSetting.key == key).first()
            if entry:
                entry.value = value
            else:
                db.add(AppSetting(key=key, value=value))
            db.commit()
        finally:
            db.close()
    except (ImportError, SQLAlchemyError) as e:
        logger.debug(
            "Failed to write earnings-history cache to DB for %s: %s", symbol, e
        )


def _parse_reported_dates(resp: requests.Response) -> list[str]:
    """Return the report dates in an ``EARNINGS`` response, oldest first."""
    quarterly = _json_body(resp).get("quarterlyEarnings") or []
    if not isinstance(quarterly, list):
        raise AlphaVantageError(_MALFORMED_DETAIL, provider_at_fault=False)
    dates = []
    for row in quarterly:
        if not isinstance(row, dict):
            continue
        # Prefer reportedDate (the release date — that's what plots on the
        # price chart). Fall back to fiscalDateEnding because some
        # thinly-covered tickers omit reportedDate.
        raw = row.get("reportedDate") or row.get("fiscalDateEnding")
        try:
            datetime.strptime(raw or "", "%Y-%m-%d")
        except ValueError:
            continue
        dates.append(raw)
    return sorted(dates)


def get_historical_earnings(
    symbol: str, since: Optional[str] = None, *, save: bool = True
) -> list[str]:
    """Fetch historical earnings reporting dates for a symbol via Alpha Vantage.

    Calls Alpha Vantage's ``EARNINGS`` function (JSON) and returns the
    ``reportedDate`` of each quarterly earnings row, sorted ascending.
    When ``since`` (ISO ``YYYY-MM-DD``) is provided, dates strictly older
    than ``since`` are dropped so callers can request a windowed slice.

    Two-tier cache (24h TTL) mirrors :func:`get_next_earnings_date`:
    in-memory hot cache backed by SQLite ``AppSetting`` rows under the
    ``av_earnings_history:`` key prefix. With ``save=False`` a fetched
    history is kept in memory only, for the read-only MCP connector.

    On any failure (network error, AV rate-limit signature, malformed
    JSON, missing API key) returns ``[]`` and logs at WARNING. The
    research/price-history endpoint depends on this: an AV outage must
    degrade to an empty ``earnings_events`` list, not fail the whole
    payload (NFR-3).
    """
    now = datetime.now(timezone.utc)

    # Tier 1: in-memory hot cache
    if symbol in _earnings_history_cache:
        cached_dates, fetched_at = _earnings_history_cache[symbol]
        if now - fetched_at < _CACHE_TTL:
            return _filter_since(cached_dates, since)

    # Tier 2: SQLite durable cache
    db_entry = _read_earnings_history_db_cache(symbol)
    if db_entry:
        cached_dates, fetched_at = db_entry
        if now - fetched_at < _CACHE_TTL:
            _earnings_history_cache[symbol] = (cached_dates, fetched_at)
            return _filter_since(cached_dates, since)

    api_key = get_alpha_vantage_api_key()
    if not api_key:
        logger.warning(
            "Alpha Vantage API key not configured; "
            "skipping earnings-history lookup for %s",
            symbol,
        )
        return []

    try:
        dates = _request("EARNINGS", api_key, _parse_reported_dates, symbol=symbol)
    except AlphaVantageError as e:
        logger.warning("Alpha Vantage EARNINGS lookup failed for %s: %s", symbol, e.detail)
        return []
    _earnings_history_cache[symbol] = (dates, now)
    if save:
        _write_earnings_history_db_cache(symbol, dates, now)
    return _filter_since(dates, since)


def _filter_since(dates: list[str], since: Optional[str]) -> list[str]:
    """Return ``dates`` filtered to entries on or after ``since``.

    ``since`` is an ISO ``YYYY-MM-DD`` string. When falsy or invalid the
    input is returned unchanged so callers don't double-validate.
    """
    if not since:
        return list(dates)
    try:
        cutoff = datetime.strptime(since, "%Y-%m-%d").date()
    except ValueError:
        return list(dates)
    out: list[str] = []
    for d in dates:
        try:
            if datetime.strptime(d, "%Y-%m-%d").date() >= cutoff:
                out.append(d)
        except ValueError:
            continue
    return out
