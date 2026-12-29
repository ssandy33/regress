"""Market-data provider seam for QA-gated deterministic stub pricing (issue #349).

The dashboard and BTC-detail services need live quotes, option mids, and deltas
to compute assignment-risk depth (#318) and the buy-to-close decision panel
(#319). QA has no Schwab feed, so those surfaces collapse to their degraded
states there — which means the v1.7 acceptance criteria cannot be validated on
QA before promoting to prod.

This module introduces a thin provider seam: :func:`get_market_client` returns
the real :class:`app.services.schwab_client.SchwabClient` when
``settings.pricing_mode == "live"`` (the default, and the only value prod ever
runs with), or a :class:`StubSchwabClient` reading deterministic values from the
``quote_stubs`` / ``option_mark_stubs`` tables when ``pricing_mode == "stub"``.

**Prod-safety invariant:** prod compose never sets ``PRICING_MODE``, so
``settings.pricing_mode`` stays ``"live"`` and :class:`StubSchwabClient` is never
constructed on production. The stub path is unreachable on prod by configuration,
not by a runtime check — the seam simply hands back the real client.

The stub client returns Schwab-shaped dicts: ``get_quote`` mirrors
:meth:`SchwabClient.get_quote` (a ``quote``-node dict with ``lastPrice``), and
``get_option_chain`` mirrors :meth:`SchwabClient.get_option_chain` (nested
``callExpDateMap`` / ``putExpDateMap`` with ``mark`` / ``delta`` / ``strikePrice``
keys). This means every downstream consumer — ``dashboard.py``,
``dashboard_legs.build_option_leg_index``, ``btc_detail.py`` — is unchanged.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session as DBSession

from app.config import settings
from app.models.database import OptionMarkStub, QuoteStub
from app.services import realized_pnl_demo
from app.services.realized_pnl import Holding
from app.services.schwab_client import SchwabClient, SchwabClientError

logger = logging.getLogger(__name__)


def _iso_to_epoch_millis(iso: str | None) -> int | None:
    """Convert a stub ISO ``quote_time`` to epoch millis (Schwab ``quoteTime``).

    Returns ``None`` when the value is absent or unparseable so a malformed
    seed row degrades that field rather than raising in the fetch worker.
    """
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


class StubSchwabClient:
    """Deterministic, in-DB stand-in for :class:`SchwabClient` (QA only).

    Reads the synthetic ``quote_stubs`` / ``option_mark_stubs`` rows seeded by
    ``seed-qa`` and returns Schwab-shaped dicts so the dashboard / BTC-detail
    code paths run identically to the live feed. Constructed only when
    ``settings.pricing_mode == "stub"`` (never on prod — see module docstring).

    Implements the subset of the :class:`SchwabClient` surface the
    dashboard/BTC paths call: :meth:`get_quote` and :meth:`get_option_chain`.
    """

    def __init__(self, db: DBSession) -> None:
        """Snapshot the stub tables into memory up-front (issue #349).

        The dashboard fetches quotes and option chains concurrently via a
        ``ThreadPoolExecutor`` (``dashboard._fetch_quotes_parallel`` /
        ``_fetch_option_chains_parallel``). A SQLAlchemy ``Session`` and its
        underlying SQLite connection are NOT thread-safe — querying ``db`` from
        those worker threads raises ``sqlite3.InterfaceError: bad parameter or
        other API misuse``, which silently degrades every leg to the no-data
        path (assignment-risk collapses to ``"low"``). We therefore read every
        stub row ONCE here, in the constructing thread, into plain in-memory
        dicts; :meth:`get_quote` / :meth:`get_option_chain` then serve from
        memory and never touch the session (or ORM-managed objects) again.
        """
        self._quotes: dict[str, dict] = {
            row.ticker: {
                "last_price": row.last_price,
                # v1.9.0 (#421/#417) — day-change + freshness fields. Nullable;
                # an archetype that omits them models the "no prior close" (R3)
                # degrade path. ``quote_time`` is stored ISO and emitted as epoch
                # millis (Schwab's ``quoteTime`` shape) by :meth:`get_quote`.
                # ``getattr`` defaults keep the snapshot tolerant of rows that
                # predate these columns (idempotent ``create_all``, no Alembic).
                "close_price": getattr(row, "close_price", None),
                "net_change": getattr(row, "net_change", None),
                "net_pct": getattr(row, "net_pct", None),
                "quote_time": getattr(row, "quote_time", None),
            }
            for row in db.query(QuoteStub).all()
        }
        self._marks: dict[str, list[dict]] = {}
        for row in db.query(OptionMarkStub).all():
            self._marks.setdefault(row.ticker, []).append(
                {
                    "option_type": row.option_type,
                    "expiration": row.expiration,
                    "strike": row.strike,
                    "mid": row.mid,
                    "delta": row.delta,
                }
            )

    def get_quote(self, ticker: str) -> dict:
        """Return a Schwab-shaped quote dict for ``ticker`` from the snapshot.

        Mirrors :meth:`SchwabClient.get_quote`: returns a ``quote``-node dict
        carrying ``lastPrice`` / ``mark``, plus the day-change / freshness fields
        (``closePrice`` / ``netChange`` / ``netPercentChange`` / ``quoteTime``)
        when the seeded stub row supplies them (#421 R3 / #417 R5). ``quoteTime``
        is emitted as epoch **millis** (Schwab's shape) derived from the stub's
        ISO ``quote_time``. Fields absent from the stub row are omitted so an
        archetype can model the "no prior close" degrade path.

        Raises :class:`SchwabClientError` when no stub row exists (same contract
        as the live client's no-data case), so the dashboard's per-ticker guard
        degrades that ticker. Reads only the in-memory snapshot — thread-safe
        under the parallel fetch fan-out.
        """
        row = self._quotes.get(ticker)
        if row is None:
            raise SchwabClientError(f"No stub quote for '{ticker}'")
        last_price = row["last_price"]
        quote: dict = {"lastPrice": last_price, "mark": last_price}
        if row.get("close_price") is not None:
            quote["closePrice"] = row["close_price"]
        if row.get("net_change") is not None:
            quote["netChange"] = row["net_change"]
        if row.get("net_pct") is not None:
            quote["netPercentChange"] = row["net_pct"]
        quote_time_ms = _iso_to_epoch_millis(row.get("quote_time"))
        if quote_time_ms is not None:
            quote["quoteTime"] = quote_time_ms
        return quote

    def get_option_chain(
        self,
        ticker: str,
        contract_type: str = "ALL",  # noqa: ARG002 — signature parity with SchwabClient
        from_date: str | None = None,  # noqa: ARG002
        to_date: str | None = None,  # noqa: ARG002
        strike_count: int | None = None,  # noqa: ARG002
    ) -> dict:
        """Return a Schwab-shaped option chain dict from the stub marks table.

        Reassembles ``option_mark_stubs`` rows into the nested
        ``callExpDateMap`` / ``putExpDateMap`` structure that
        :func:`app.services.dashboard_legs.build_option_leg_index` parses. The
        ``contract_type`` / ``*_date`` / ``strike_count`` args are accepted for
        signature parity with the live client and ignored — the stub returns
        every seeded leg for the ticker.

        Returns a valid chain with **empty** maps when the ticker has no seeded
        marks (the "no live option mark" archetype). A real Schwab chain for a
        tradable ticker still returns a payload — the specific illiquid strike
        is simply absent — so the leg degrades to ``current_mid=None`` and the
        BTC panel renders its ``"—"`` sentinel rather than 500-ing the page.

        Reads only the in-memory snapshot taken in :meth:`__init__` — safe to
        call from the parallel-fetch worker threads.
        """
        rows = self._marks.get(ticker, [])
        call_map: dict[str, dict] = {}
        put_map: dict[str, dict] = {}
        for row in rows:
            target = call_map if row["option_type"] == "call" else put_map
            # Schwab keys expirations as "YYYY-MM-DD:DTE"; build_option_leg_index
            # only reads the date prefix, so a ":0" DTE suffix is a harmless,
            # parser-compatible filler.
            exp_key = f"{row['expiration']}:0"
            strike_key = f"{row['strike']:.1f}"
            contract: dict = {
                "strikePrice": row["strike"],
                "mark": row["mid"],
                "bid": row["mid"],
                "ask": row["mid"],
            }
            if row["delta"] is not None:
                contract["delta"] = row["delta"]
            target.setdefault(exp_key, {})[strike_key] = [contract]

        return {
            "symbol": ticker,
            "callExpDateMap": call_map,
            "putExpDateMap": put_map,
        }

    # Synthetic transactions, so the Realized P&L card can be tried in QA.

    def get_account_hashes(self) -> list[str]:
        return ["demo"]

    def get_transactions(self, _account_hash: str, start: str, end: str) -> list[dict]:
        return [t for t in realized_pnl_demo.transactions() if start <= t["tradeDate"] <= end]

    def get_holdings(self, _account_hash: str) -> dict[str, Holding]:
        return realized_pnl_demo.HOLDINGS


def get_market_client(db: DBSession) -> SchwabClient | StubSchwabClient:
    """Return the live or stub market-data client based on ``pricing_mode``.

    ``settings.pricing_mode == "stub"`` yields a :class:`StubSchwabClient`
    bound to ``db`` (QA only); any other value (including the prod default
    ``"live"``) yields the real :class:`SchwabClient`. ``db`` is accepted
    unconditionally so call sites are uniform; the live client ignores it.

    **Prod-safety guard (defense-in-depth):** stub construction is refused
    outright when ``app_env == "production"``, regardless of ``pricing_mode``.
    The configuration invariant (prod never sets ``PRICING_MODE``) is the first
    line of defense; this guard ensures a single stray prod env override cannot
    swap real market data for synthetic stub rows. Mirrors the ``seed-qa`` prod
    guard so the safety is by design, not by convention.
    """
    if settings.pricing_mode == "stub" and settings.app_env != "production":
        logger.info(
            "market_client.select",
            extra={"event": "market_client.select", "outcome": "success"},
        )
        return StubSchwabClient(db)
    if settings.pricing_mode == "stub":
        # pricing_mode=stub requested on production — refuse and fall back to
        # the live client so prod can never serve synthetic data.
        logger.warning(
            "market_client.select",
            extra={"event": "market_client.select", "outcome": "degraded"},
        )
    return SchwabClient()


__all__ = ["StubSchwabClient", "get_market_client"]
