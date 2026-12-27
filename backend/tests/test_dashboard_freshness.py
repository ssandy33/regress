"""Unit tests for the honest quote-freshness signal (issue #417, PRD #415 R5).

Covers:
- ``_build_quote_freshness_signal`` — the aggregate displayed-quote pill signal
  (``displayed_total`` / ``displayed_stale`` / ``stalest_symbol`` /
  ``stalest_age_seconds``) driven by the OLDEST displayed quote.
- ``_build_position_rows`` — stamps the freshness fields on each row.

The age and status rules themselves are tested in ``test_quote_freshness.py``.

All timestamps are derived from an explicit reference instant (no pinned ISO
literals, per CLAUDE.md) so the assertions stay valid as wall-clock advances.
All are pure-function tests (no DB session, no TestClient) → ``@pytest.mark.unit``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.dashboard import (
    QuoteView,
    _build_position_rows,
    _build_quote_freshness_signal,
)
from app.services.dashboard_legs import MARKET_TZ
from app.services.market_client import _iso_to_epoch_millis
from app.services.quote_freshness import assess_quote
from app.services.seed_qa import build_archetypes


def _et(year, month, day, hour, minute=0) -> datetime:
    """An Eastern-tz aware datetime (the market calendar the reference uses)."""
    return datetime(year, month, day, hour, minute, tzinfo=MARKET_TZ)


def _quote_time_ms(dt: datetime) -> int:
    """Epoch millis for ``dt`` — the shape Schwab's ``quoteTime`` (and QuoteView) uses."""
    return int(dt.timestamp() * 1000)


# --- aggregate pill signal --------------------------------------------------


def _row(ticker, age, stale, status=None):
    return {
        "ticker": ticker,
        "quote_age_seconds": age,
        "quote_stale": stale,
        "price_status": status,
    }


@pytest.mark.unit
def test_last_session_quotes_are_counted_and_not_stale():
    rows = [_row("NOK", 90000, False, "last_session"), _row("BB", 400000, True, "stale")]
    signal = _build_quote_freshness_signal(rows)
    assert signal["displayed_last_session"] == 1
    assert signal["displayed_stale"] == 1


@pytest.mark.unit
def test_no_stale_flag_when_all_fresh():
    rows = [_row("NOK", 60, False), _row("BB", 120, False)]
    signal = _build_quote_freshness_signal(rows)
    assert signal["displayed_total"] == 2
    assert signal["displayed_stale"] == 0


@pytest.mark.unit
def test_displayed_stale_count():
    rows = [
        _row("NOK", 60, False),
        _row("BB", 4000, True),
        _row("SOFI", 5000, True),
    ]
    signal = _build_quote_freshness_signal(rows)
    assert signal["displayed_total"] == 3
    assert signal["displayed_stale"] == 2


@pytest.mark.unit
def test_freshness_driven_by_stalest_quote():
    """The reported staleness reflects the OLDEST displayed quote, not an
    aggregate/average — this is the #417 bug fix."""
    rows = [
        _row("NOK", 200, False),
        _row("BB", 10800, True),  # 3h — the stalest
        _row("SOFI", 900, False),
    ]
    signal = _build_quote_freshness_signal(rows)
    assert signal["stalest_symbol"] == "BB"
    assert signal["stalest_age_seconds"] == 10800


@pytest.mark.unit
def test_stalest_symbol_and_age_reported():
    rows = [_row("F", 30, False), _row("PLTR", 45, False)]
    signal = _build_quote_freshness_signal(rows)
    # Even when nothing is stale, the oldest quote is named for the hover.
    assert signal["stalest_symbol"] == "PLTR"
    assert signal["stalest_age_seconds"] == 45


@pytest.mark.unit
def test_stalest_ties_broken_alphabetically():
    rows = [_row("ZM", 500, False), _row("AA", 500, False)]
    signal = _build_quote_freshness_signal(rows)
    assert signal["stalest_symbol"] == "AA"


@pytest.mark.unit
def test_unassessable_rows_excluded_from_displayed_total():
    """Rows whose quote carried no timestamp are not counted as displayed quotes."""
    rows = [_row("NOK", None, False), _row("BB", 4000, True)]
    signal = _build_quote_freshness_signal(rows)
    assert signal["displayed_total"] == 1
    assert signal["displayed_stale"] == 1
    assert signal["stalest_symbol"] == "BB"


@pytest.mark.unit
def test_empty_rows_yield_null_stalest():
    signal = _build_quote_freshness_signal([])
    assert signal["displayed_total"] == 0
    assert signal["displayed_stale"] == 0
    assert signal["stalest_symbol"] is None
    assert signal["stalest_age_seconds"] is None


# --- row stamping -----------------------------------------------------------


@pytest.mark.unit
def test_build_position_rows_stamps_freshness_fields():
    """``_build_position_rows`` stamps age/stale/fetched_at from the rich quote
    as of the injected ``now``."""
    now = _et(2026, 7, 8, 14, 0).astimezone(timezone.utc)  # Wednesday RTH
    stale_dt = now - timedelta(hours=3)
    positions = [
        {
            "id": "p-1",
            "ticker": "NOK",
            "shares": 100,
            "adjusted_cost_basis": 1200.0,
            "strategy": "holding",
            "broker_cost_basis": 1200.0,
        }
    ]
    rich = {"NOK": QuoteView(last=12.5, quote_time_ms=_quote_time_ms(stale_dt))}
    rows = _build_position_rows(
        positions, {"NOK": 12.5}, [], rich_quotes=rich, now=now
    )
    row = rows[0]
    assert row["quote_age_seconds"] == pytest.approx(3 * 3600, abs=2)
    assert row["quote_stale"] is True
    assert row["price_status"] == "stale"
    assert row["quote_fetched_at"] == stale_dt.astimezone(timezone.utc).isoformat()


# --- QA seed archetype (#417 QA-demoable data) ------------------------------


@pytest.mark.unit
def test_qa_stale_archetype_flags_stale_during_market_hours():
    """The QA seed's stale archetype (SEEDH, ~3h-old quote) renders the amber
    stale flag when viewed during regular trading hours — the normal QA demo
    window. Ties the seed_qa fixture to the #417 rendered state."""
    # Seed at a Wednesday 14:00 ET instant, while the market is open.
    seed_now = _et(2026, 7, 8, 14, 0).astimezone(timezone.utc)
    archetypes = build_archetypes(now=seed_now)
    stale_arch = next(a for a in archetypes if a.ticker == "SEEDH")
    assert stale_arch.quote_time is not None

    view = QuoteView(
        last=stale_arch.quote_price,
        quote_time_ms=_iso_to_epoch_millis(stale_arch.quote_time),
    )
    assert assess_quote(view.quote_time_ms, seed_now).price_status == "stale"


@pytest.mark.unit
def test_qa_fresh_archetype_is_not_stale():
    """The QA seed's fresh archetype (SEEDA, ~2m-old quote) carries no stale flag."""
    seed_now = _et(2026, 7, 8, 14, 0).astimezone(timezone.utc)
    archetypes = build_archetypes(now=seed_now)
    fresh_arch = next(a for a in archetypes if a.ticker == "SEEDA")
    view = QuoteView(
        last=fresh_arch.quote_price,
        quote_time_ms=_iso_to_epoch_millis(fresh_arch.quote_time),
    )
    assert assess_quote(view.quote_time_ms, seed_now).price_status == "live"


@pytest.mark.unit
def test_build_position_rows_freshness_null_without_rich_quote():
    """A row with no rich quote gets null age + not-stale (legacy callers)."""
    positions = [
        {
            "id": "p-1",
            "ticker": "NOK",
            "shares": 100,
            "adjusted_cost_basis": 1200.0,
            "strategy": "holding",
            "broker_cost_basis": 1200.0,
        }
    ]
    rows = _build_position_rows(positions, {"NOK": 12.5}, [])
    assert rows[0]["quote_age_seconds"] is None
    assert rows[0]["quote_stale"] is False
    assert rows[0]["quote_fetched_at"] is None
