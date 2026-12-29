"""Is it safe to issue trade tickets right now? (#507)

Three checks: the Schwab sign-in, the age of the quote behind each open position, and
recorded provider outages. Any red check means no tickets.

Anything that cannot be confirmed counts against readiness rather than for it. Alpha
Vantage is never called from here: its state comes from calls the app already made
(see :mod:`app.services.provider_status`).

This changes no journal data or settings. Reading quotes needs a valid Schwab access
token, so an expired one is refreshed and saved by ``SchwabTokenManager``, exactly as
for every other tool that reads prices.
"""

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.mcp_server.readonly import get_readonly_client, market_source
from app.models.database import Position
from app.models.schemas import (
    HealthLevel,
    HealthReason,
    ProviderHealth,
    ProvidersHealthCheck,
    QuotesHealthCheck,
    SchwabHealthCheck,
    TradingHealthChecks,
    TradingReadinessResponse,
)
from app.services.dashboard import QuoteView, _fetch_quotes_parallel
from app.services.provider_status import ALPHA_VANTAGE, ProviderRecord, get_record
from app.services.quote_freshness import assess_quote, is_market_open
from app.services.schwab_connection import (
    EXPIRING_SOON_HOURS,
    REFRESH_TOKEN_LIFETIME,
    parse_iso,
    read_connection_facts,
    read_setting,
)

logger = logging.getLogger(__name__)

SCHWAB_RED_HOURS = 6
# One failed request is a blip; two in a row is an outage.
OUTAGE_MIN_FAILURES = 2
# Halted tickets mean nothing may call the provider again, so an outage must not stay
# red forever. After this long it is only "last known down", which is yellow.
OUTAGE_MAX_AGE = timedelta(hours=1)

_NOTES = [
    "Only the stock quote of each open position is checked. An option contract's own quote "
    "can be older: see price_status in get_open_options.",
    "Provider state comes from calls Regress already made, and is forgotten on restart.",
]


def _red(code: str, message: str) -> HealthReason:
    return HealthReason(code=code, severity="red", message=message)


def _yellow(code: str, message: str) -> HealthReason:
    return HealthReason(code=code, severity="yellow", message=message)


def _worst(levels: Iterable[HealthLevel]) -> HealthLevel:
    found = set(levels)
    if "red" in found:
        return "red"
    return "yellow" if "yellow" in found else "green"


def _level(reasons: list[HealthReason]) -> HealthLevel:
    return _worst(reason.severity for reason in reasons)


# --- Schwab sign-in ---


def check_schwab(
    facts: dict, client_error: Optional[str], now: datetime
) -> tuple[SchwabHealthCheck, list[HealthReason]]:
    """Judge the sign-in from its saved timestamps and from trying to use it.

    ``client_error`` is the reason :func:`get_readonly_client` gave for having no
    client, as ``"code: message"``, or ``None`` when the token works.
    """
    error_code = (client_error or "").partition(":")[0]
    if not facts["configured"] or error_code == "schwab_not_connected":
        why = "not_connected: Schwab is not set up in Regress."
        reason = _red(
            "schwab_not_connected", "Schwab is not connected. Connect it in Regress settings."
        )
        check = SchwabHealthCheck(
            status="red",
            connection="not_connected",
            null_reasons={"expires_at": why, "hours_remaining": why},
        )
        return check, [reason]

    issued_at = parse_iso(facts["issued_at"])
    expires_at = (
        issued_at + REFRESH_TOKEN_LIFETIME if issued_at else parse_iso(facts["expires_at"])
    )
    remaining = expires_at - now if expires_at else None

    connection, reasons = "connected", []
    if error_code == "schwab_sign_in_expired" or (
        remaining is not None and remaining <= timedelta(0)
    ):
        connection = "expired"
        reasons = [
            _red(
                "schwab_sign_in_expired",
                "The Schwab sign-in has expired. Reconnect it in Regress settings.",
            )
        ]
    elif client_error:
        connection = "refresh_failed"
        reasons = [_red("schwab_refresh_failed", "The Schwab token could not be refreshed.")]
    elif remaining is None:
        reasons = [
            _yellow(
                "schwab_expiry_unknown",
                "Schwab is connected, but when the sign-in expires was never recorded.",
            )
        ]
    elif remaining <= timedelta(hours=SCHWAB_RED_HOURS):
        reasons = [
            _red(
                "schwab_expiring_now",
                f"The Schwab sign-in expires within {SCHWAB_RED_HOURS} hours. "
                "Reconnect it in Regress settings.",
            )
        ]
    elif remaining <= timedelta(hours=EXPIRING_SOON_HOURS):
        reasons = [
            _yellow(
                "schwab_expiring_soon",
                f"The Schwab sign-in expires within {EXPIRING_SOON_HOURS} hours. "
                "Reconnect it in Regress settings soon.",
            )
        ]

    nulls = {}
    if expires_at is None:
        nulls = dict.fromkeys(
            ("expires_at", "hours_remaining"),
            "not_recorded: reconnect Schwab in Regress settings to record it.",
        )
    check = SchwabHealthCheck(
        status=_level(reasons),
        connection=connection,
        expires_at=expires_at.isoformat() if expires_at else None,
        hours_remaining=round(remaining.total_seconds() / 3600, 1) if expires_at else None,
        null_reasons=nulls,
    )
    return check, reasons


# --- Quotes ---


def check_quotes(
    tickers: list[str], views: dict[str, QuoteView], now: datetime
) -> tuple[QuotesHealthCheck, list[HealthReason]]:
    """Judge the stock quote behind each open position."""
    groups: dict[str, list[str]] = {
        key: [] for key in ("live", "last_session", "stale", "unavailable", "unknown_age")
    }
    for ticker in tickers:
        view = views.get(ticker, QuoteView())
        if view.last is None:
            groups["unavailable"].append(ticker)
        else:
            status = assess_quote(view.quote_time_ms, now).price_status
            groups[status or "unknown_age"].append(ticker)

    reasons = []
    for group, code, problem in (
        ("unavailable", "quotes_unavailable", "No quote is available for"),
        ("stale", "quotes_stale", "The quote is stale for"),
        ("unknown_age", "quote_time_missing", "The quote has no time, so may be old, for"),
    ):
        if groups[group]:
            reasons.append(_red(code, f"{problem}: {', '.join(groups[group])}."))
    check = QuotesHealthCheck(
        status=_level(reasons),
        tickers_checked=len(tickers),
        live=len(groups["live"]),
        last_session=len(groups["last_session"]),
        stale_tickers=groups["stale"],
        unavailable_tickers=groups["unavailable"],
        unknown_age_tickers=groups["unknown_age"],
    )
    return check, reasons


# --- Providers ---


def check_providers(
    alpha_vantage_configured: bool, record: ProviderRecord, now: datetime
) -> tuple[ProvidersHealthCheck, list[HealthReason]]:
    """Judge Alpha Vantage, the source of earnings dates, from its recorded state."""
    state, reasons = "ok", []
    if not alpha_vantage_configured:
        state = "not_configured"
        reasons = [
            _yellow(
                "provider_not_configured",
                "Alpha Vantage has no API key, so earnings dates are not available.",
            )
        ]
    elif record.failure is not None:
        if (
            record.consecutive_unreachable >= OUTAGE_MIN_FAILURES
            and now - record.last_failure_at <= OUTAGE_MAX_AGE
        ):
            state = "outage"
            reasons = [
                _red(
                    "provider_outage",
                    "Alpha Vantage is not reachable, so earnings dates cannot be checked.",
                )
            ]
        else:
            state = "degraded"
            reasons = [
                _yellow(
                    "provider_degraded",
                    "The latest Alpha Vantage call failed (its daily quota may be used up), "
                    "so earnings dates may be missing.",
                )
            ]
    elif record.last_success_at is None:
        state = "no_record"

    nulls = {}
    if record.last_success_at is None:
        nulls["last_success_at"] = "none_recorded: no successful call since Regress started."
    if record.last_failure_at is None:
        nulls["last_failure_at"] = "none_recorded: no failed call since Regress started."
    status = _level(reasons)
    provider = ProviderHealth(
        name=ALPHA_VANTAGE,
        status=status,
        state=state,
        last_success_at=record.last_success_at and record.last_success_at.isoformat(),
        last_failure_at=record.last_failure_at and record.last_failure_at.isoformat(),
        null_reasons=nulls,
    )
    return ProvidersHealthCheck(status=status, providers=[provider]), reasons


# --- Overall ---


def build_readiness(
    checks: TradingHealthChecks, reasons: list[HealthReason], now: datetime
) -> TradingReadinessResponse:
    status = _worst((checks.schwab.status, checks.quotes.status, checks.providers.status))
    return TradingReadinessResponse(
        as_of=now.isoformat(),
        source=f"Regress Schwab connection and provider records; quotes: {market_source()}",
        notes=list(_NOTES),
        status=status,
        safe_to_issue_tickets=status != "red",
        market_open=is_market_open(now),
        reasons=sorted(reasons, key=lambda reason: reason.severity != "red"),
        checks=checks,
    )


def _open_client(db: Session):
    """Like :func:`get_readonly_client`, but any failure is a reason, never an error."""
    try:
        return get_readonly_client(db)
    except Exception as exc:  # noqa: BLE001 — e.g. saved tokens that cannot be decrypted.
        logger.warning(
            "trading_health.schwab",
            extra={
                "event": "trading_health.schwab",
                "outcome": "failed",
                "error_class": type(exc).__name__,
            },
        )
        return None, "schwab_refresh_failed: the Schwab token could not be read."


def get_trading_readiness(db: Session, now: Optional[datetime] = None) -> TradingReadinessResponse:
    """Run every check. ``now`` is for tests; it defaults to the time quotes arrived."""
    client, client_error = _open_client(db)
    rows = db.query(Position.ticker).filter(Position.status == "open").distinct()
    tickers = sorted(row.ticker for row in rows)
    views: dict[str, QuoteView] = {}
    if client is not None:
        _prices, views, _failed = _fetch_quotes_parallel(
            tickers, schwab_configured=True, db=db, client=client
        )
    now = now or datetime.now(timezone.utc)

    # Read after the client is opened, because opening it can renew the sign-in.
    schwab, schwab_reasons = check_schwab(read_connection_facts(db), client_error, now)
    quotes, quote_reasons = check_quotes(tickers, views, now)
    has_key = bool(settings.alpha_vantage_api_key or read_setting(db, "alpha_vantage_api_key"))
    providers, provider_reasons = check_providers(has_key, get_record(ALPHA_VANTAGE), now)
    return build_readiness(
        TradingHealthChecks(schwab=schwab, quotes=quotes, providers=providers),
        schwab_reasons + quote_reasons + provider_reasons,
        now,
    )
