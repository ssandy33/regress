"""The MCP server: tool definitions and the authenticated ``/mcp`` endpoint (#480)."""

import contextlib
import contextvars
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import date
from typing import Annotated, Any, Optional
from urllib.parse import parse_qsl, urlsplit

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from app.auth import READONLY_DETAIL, is_readonly_user
from app.config import settings
from app.mcp_auth import store
from app.mcp_auth.config import (
    SCOPE_WRITE_RULES,
    SCOPE_WRITE_WATCHLIST,
    SUPPORTED_SCOPES,
    is_mcp_enabled,
    protected_resource_metadata_url,
    public_url,
)
from app.mcp_server import data, readonly
from app.mcp_server.schemas import (
    CashResponse,
    ConnectionStatusResponse,
    OpenOptionsResponse,
    PositionsResponse,
    RulesResponse,
    ScanResponse,
    SetRulesResponse,
    TradeHistoryResponse,
    TradeStatus,
    WatchlistResponse,
)
from app.models import database
from app.models.schemas import RealizedPnlResponse, TradingReadinessResponse

logger = logging.getLogger(__name__)

_INSTRUCTIONS = (
    "Access to one trader's wheel-strategy data in Regress. Ten tools read live and journal "
    "data (positions, open options, cash, trade history, realized gains by tax year, option scans, saved trading rules, "
    "watchlist, Schwab connection status, trading health); three tools, set_rules, add_to_watchlist and remove_from_watchlist, edit the "
    "saved trading rules or the watchlist only. Nothing here can place, change or cancel an "
    "order, touch Schwab beyond quotes and chain lookups, or change journal or trade data. A "
    "null value means the data is missing: report the matching null_reasons entry and never "
    "estimate it. Prices are returned even when they are old, so check price_status: live, "
    "last_session (the market is closed and the price is from the most recent session) or "
    "stale (older). Give the quote time with any price that is not live. Before issuing a "
    "trade ticket, call get_health_status: if safe_to_issue_tickets is not true, or the call "
    "fails, issue no ticket and report the reasons."
)
_TOKEN_QUERY_KEYS = {"access_token", "token", "bearer", "authorization", "api_key", "apikey"}

_username: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_username", default="")
_token_scope: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mcp_token_scope", default=""
)


# --- Rate limit ---


class RateLimiter:
    """A token bucket per user, held in memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}

    def retry_after(self, user: str, per_minute: int) -> float:
        """Take one call. Returns 0 if allowed, else seconds until the next one."""
        now = time.monotonic()
        with self._lock:
            remaining, updated = self._buckets.get(user, (float(per_minute), now))
            remaining = min(per_minute, remaining + (now - updated) * per_minute / 60)
            allowed = remaining >= 1
            self._buckets[user] = (remaining - 1 if allowed else remaining, now)
        return 0.0 if allowed else (1 - remaining) * 60 / per_minute


scan_limiter = RateLimiter()


# --- Tools ---


async def _run(name: str, build: Callable):
    """Log the call, then build the response in a worker thread.

    The log line holds the tool name; the time comes from the log formatter.
    Arguments, results and the user are deliberately left out.
    """
    logger.info("mcp.tool_call", extra={"event": "mcp.tool_call", "tool": name})

    def work():
        with readonly.ReadOnlySession() as db:
            return build(db)

    return await _dispatch(name, work)


def require_write_scope(tool: str, required_scope: str) -> None:
    """Refuse the call when the user, token or settings do not permit the write.

    Raises :class:`ToolError` with a client-friendly message. A login in
    ``READONLY_USERS`` is refused first, whatever scope its token carries
    (issue #510). Two more gates run in
    order so the owner-level kill switch cannot be mistaken for a missing
    scope: the token scope is checked first (so a client that was never
    approved for writing sees the re-authorization message), and the kill
    switch is checked second (so an already-approved client sees the correct
    reason when writes are temporarily disabled on the server).

    Each write tool calls this helper with its own ``required_scope`` value
    (``rules:write`` or ``watchlist:write``), so one grant never implies another.
    """
    if is_readonly_user(_username.get()):
        logger.warning(
            "mcp.write_scope_denied",
            extra={
                "event": "mcp.write_scope_denied",
                "tool": tool,
                "outcome": "failed",
                "reason": "readonly_user",
                "required_scope": required_scope,
            },
        )
        raise ToolError(f"{READONLY_DETAIL}. '{tool}' is not available to it.")
    present = set(_token_scope.get().split())
    if required_scope not in present:
        logger.warning(
            "mcp.write_scope_denied",
            extra={
                "event": "mcp.write_scope_denied",
                "tool": tool,
                "outcome": "failed",
                "reason": "missing_scope",
                "required_scope": required_scope,
            },
        )
        raise ToolError(
            f"This token does not have the '{required_scope}' scope, which is "
            f"required to use '{tool}'. Disconnect the MCP connector and "
            "reconnect it, and on the Regress approval screen tick the box "
            "that grants this permission."
        )
    if not settings.mcp_writes_enabled:
        logger.warning(
            "mcp.write_scope_denied",
            extra={
                "event": "mcp.write_scope_denied",
                "tool": tool,
                "outcome": "failed",
                "reason": "writes_disabled",
                "required_scope": required_scope,
            },
        )
        raise ToolError(
            "MCP write tools are turned off on this server. Ask the Regress "
            "owner to set MCP_WRITES_ENABLED=true and try again. No "
            "re-authorization is needed."
        )


async def _write(name: str, build: Callable):
    """Log the call, then run a writable build in a worker thread.

    Used only by tools that persist a change (``set_rules``,
    ``add_to_watchlist`` and ``remove_from_watchlist``). The session is rolled back on any error so a partial edit cannot leak into the
    database.
    """
    logger.info("mcp.tool_call", extra={"event": "mcp.tool_call", "tool": name})

    def work():
        # Looked up dynamically so test monkeypatches of ``SessionLocal``
        # (see ``tests/mcp_helpers.py``) are picked up.
        db = database.SessionLocal()
        try:
            return build(db)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    return await _dispatch(name, work)


async def _dispatch(name: str, work: Callable):
    """Run ``work`` in a worker thread and map exceptions to MCP errors."""
    try:
        return await anyio.to_thread.run_sync(work)
    except data.InvalidInputError as exc:
        raise ToolError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 — never pass raw exception text to the client.
        logger.error(
            "mcp.tool_failed",
            extra={
                "event": "mcp.tool_failed",
                "tool": name,
                "error_class": type(exc).__name__,
            },
        )
        raise ToolError("Regress could not complete this request.") from None


def build_server() -> FastMCP:
    """Create the server with its ten read-only tools and three write tools."""
    server = FastMCP("regress", instructions=_INSTRUCTIONS)

    def read_only(title: str, live: bool = False):
        return server.tool(
            title=title,
            annotations=ToolAnnotations(
                title=title,
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=live,
            ),
        )

    def writer(title: str):
        return server.tool(
            title=title,
            annotations=ToolAnnotations(
                title=title,
                readOnlyHint=False,
                # The write touches saved settings only; it can be reversed by
                # applying the opposite update, so it is not "destructive" in
                # the MCP sense (which marks irreversible side effects).
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        )

    @read_only("Get positions", live=True)
    async def get_positions() -> PositionsResponse:
        """List open positions: shares, cost basis, premiums collected, and last price with its age."""
        return await _run("get_positions", data.get_positions)

    @read_only("Get open options", live=True)
    async def get_open_options() -> OpenOptionsResponse:
        """List open short puts and calls: premium, last price with its age, percent of max profit.

        Checked against Schwab's live positions. source schwab_position marks an option Schwab
        has and the journal lacks; at_schwab false marks a journal row Schwab no longer shows.
        """
        return await _run("get_open_options", data.get_open_options)

    @read_only("Get cash", live=True)
    async def get_cash() -> CashResponse:
        """Get cash, cash securing puts and free cash, by account and in total.

        The puts come from Schwab's live positions. When cash_securing_puts_source is journal
        they could not be read, and free cash can be too high.
        """
        return await _run("get_cash", data.get_cash)

    @read_only("Get trade history")
    async def get_trade_history(
        start_date: Annotated[
            Optional[date], Field(description="First day to include, YYYY-MM-DD.")
        ] = None,
        end_date: Annotated[
            Optional[date], Field(description="Last day to include, YYYY-MM-DD.")
        ] = None,
        status: Annotated[
            Optional[TradeStatus], Field(description="Only trades with this status.")
        ] = None,
    ) -> TradeHistoryResponse:
        """List opened, closed, rolled and assigned trades, newest first."""
        return await _run(
            "get_trade_history",
            lambda db: data.get_trade_history(db, start_date, end_date, status),
        )

    @read_only("Get realized gains and losses", live=True)
    async def get_realized_pnl(
        year: Annotated[
            Optional[int],
            Field(description="Tax year, e.g. 2026. Defaults to the current year (Arizona time)."),
        ] = None,
    ) -> RealizedPnlResponse:
        """Get estimated realized gains and losses for a tax year.

        Computed from Schwab transactions. Closes Schwab does not have, such as those from
        before the account was opened, come from the Regress journal (source: journal) and are
        part of the totals; totals.journal_realized_pnl is their share.

        Split into short-term and long-term, and within each into stock and options, with
        one row per closed lot, plus totals and a per-ticker summary. This is an estimate
        (first in, first out), not Schwab's 1099-B: say so when reporting it, and read notes.

        - Check complete first. When it is false the totals are partial: never report them as
          the year's result, and pass on the warnings, which name what is missing.
        - transferred_in means the position was moved in from another account, which is not a
          purchase or a sale. basis_source says where its cost comes from.
        - diagnostics is for debugging: what Schwab sent per year, what was skipped, the
          positions moved in, and raw_samples of transactions Schwab left unclear.
        - Rows with an unknown cost have a null realized_pnl, are left out of the totals and
          are counted in excluded_rows. Mention them whenever excluded_rows is not 0.
        - wash_sale true means the same stock was bought within 30 days of a loss. Null means
          possible or not yet known: its null_reasons entry says which. Basis is never adjusted.
        - Open positions and unrealized gains are not included.
        """
        return await _run("get_realized_pnl", lambda db: data.get_realized_pnl(db, year))

    @read_only("Scan option chains", live=True)
    async def scan_option_chain(
        tickers: Annotated[
            Optional[list[str]],
            Field(
                max_length=data.MAX_SCAN_TICKERS,
                description=(
                    "cash_secured_put: required, and only tickers on the Regress watchlist are "
                    "scanned. covered_call: leave out to scan every stock held with 100+ shares, "
                    "or name some of them. The watchlist does not matter for covered calls."
                ),
            ),
        ] = None,
        strategy: Annotated[
            data.Strategy,
            Field(
                description=(
                    "cash_secured_put looks for puts on watchlist tickers. covered_call looks for "
                    "calls on stock already held (100+ shares), measured from its broker cost basis."
                )
            ),
        ] = "cash_secured_put",
        min_days_to_expiration: Annotated[Optional[int], Field(ge=0, le=1000)] = None,
        max_days_to_expiration: Annotated[Optional[int], Field(ge=0, le=1000)] = None,
        min_delta: Annotated[
            Optional[float], Field(ge=0, le=1, description="Absolute value, for puts too.")
        ] = None,
        max_delta: Annotated[
            Optional[float], Field(ge=0, le=1, description="Absolute value, for puts too.")
        ] = None,
        min_monthly_return_percent: Annotated[
            Optional[float], Field(ge=0, le=100, description="Return on capital per 30 days.")
        ] = None,
        min_open_interest: Annotated[Optional[int], Field(ge=0)] = None,
        max_spread_percent: Annotated[
            Optional[float], Field(gt=0, le=200, description="Bid/ask spread over the mid.")
        ] = None,
    ) -> ScanResponse:
        """Find put or call strikes that fit the wheel rules. Unset filters use the saved rules.

        - To find covered calls, use strategy covered_call without tickers: it scans every stock
          held with 100+ shares. scan_reason says why each ticker qualified.
        - Expirations within the earnings buffer of next_earnings_date, before or after it, are
          left out and listed in expirations_near_earnings.
        - Check next_earnings_date_status. confirmed is from an earnings calendar and override
          was set by the owner. estimated is worked out from past reports: say so when giving it.
          unknown means no strike was filtered for earnings; null_reasons says why.
        - next_earnings_date_source names where the date came from. Alpha Vantage's calendar is
          asked first, then Nasdaq, then past report dates. If an earlier one failed,
          null_reasons.next_earnings_date says why.
        - not_scanned with no_expirations_in_window means the ticker has options, only not in
          the date window. nearest_expirations lists the closest ones.
        """
        user = _username.get()
        filters = data.ScanFilters(
            min_dte=min_days_to_expiration,
            max_dte=max_days_to_expiration,
            min_delta=min_delta,
            max_delta=max_delta,
            min_return_pct=min_monthly_return_percent,
            min_open_interest=min_open_interest,
            max_bid_ask_spread_pct=max_spread_percent,
        )

        def scan(db):
            wait = scan_limiter.retry_after(user, settings.mcp_scan_calls_per_minute)
            if wait:
                raise data.InvalidInputError(
                    f"Scan limit reached. Try again in {int(wait) + 1} seconds."
                )
            return data.scan_option_chain(db, tickers, strategy, filters)

        return await _run("scan_option_chain", scan)

    @read_only("Get trading rules")
    async def get_rules() -> RulesResponse:
        """Get the wheel rules currently saved in Regress."""
        return await _run("get_rules", data.get_rules)

    @read_only("Get watchlist")
    async def get_watchlist() -> WatchlistResponse:
        """List the tickers on the Regress watchlist, with when each was added, plus the count."""
        return await _run("get_watchlist", data.get_watchlist)

    @writer("Set trading rules")
    async def set_rules(
        updates: Annotated[
            dict[str, Any],
            Field(
                min_length=1,
                description=(
                    "Partial update as dotted-path keys, e.g. "
                    "{'entry.min_monthly_return_pct': 2.5, 'risk.hard_max_loss_pct': -25}. "
                    "Paths start with one of: universe, entry, position, risk, management. "
                    "Set an optional limit to null to turn it off "
                    "(universe.min_iv_percentile, position.max_open_positions, "
                    "risk.hard_max_loss_pct, risk.max_consecutive_rolls). Every other "
                    "field is required and null is rejected. Values are validated by "
                    "the same rules the web settings page uses, so nothing is saved "
                    "that the UI would reject."
                ),
            ),
        ],
        dry_run: Annotated[
            bool,
            Field(
                description=(
                    "If true, validate and return the diff without saving. "
                    "Defaults to false."
                ),
            ),
        ] = False,
    ) -> SetRulesResponse:
        """Edit the wheel rules saved in Regress.

        Accepts only the fields to change. Leaves everything else untouched.
        Returns the old and new value of each change, plus the full resulting
        rules in the same shape as get_rules. On invalid input, nothing is
        saved and a field-level error is returned. Does not touch Schwab,
        trades, positions or the journal.

        Requires the ``rules:write`` scope. A read-only token refuses with a
        message telling the owner to reconnect the MCP client and tick the
        new "Change your saved trading rules" checkbox on the approval
        screen.
        """
        require_write_scope("set_rules", SCOPE_WRITE_RULES)
        return await _write(
            "set_rules",
            lambda db: data.set_rules(db, dict(updates), dry_run=bool(dry_run)),
        )

    @server.tool(
        title="Add to watchlist",
        annotations=ToolAnnotations(
            title="Add to watchlist",
            readOnlyHint=False,
            # Reversible by remove_from_watchlist, so not "destructive" in the
            # MCP sense (which marks irreversible side effects).
            destructiveHint=False,
            # Second call on the same ticker is refused with a clear error, so
            # calls are not idempotent.
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def add_to_watchlist(
        ticker: Annotated[
            str,
            Field(
                min_length=1,
                max_length=10,
                description="The ticker to add. Normalized to uppercase.",
            ),
        ],
        note: Annotated[
            Optional[str],
            Field(
                default=None,
                description=(
                    "Ignored: the watchlist data model has no note field, so notes are not saved."
                ),
            ),
        ] = None,
    ) -> WatchlistResponse:
        """Add a ticker to the Regress watchlist after checking it is a real, optionable symbol on Schwab.

        Refuses duplicates, and refuses when the watchlist already has the scan cap of tickers.
        Refuses when Schwab is not connected, with a clear reason. Touches only the watchlist:
        positions, trades and journal entries are never read or changed.

        Requires the ``watchlist:write`` scope. A read-only token refuses with a
        message telling the owner to reconnect the MCP client and tick the
        "Change the Regress watchlist" checkbox on the approval screen.
        """
        require_write_scope("add_to_watchlist", SCOPE_WRITE_WATCHLIST)
        del note  # The watchlist row has no note column; see the tool description.
        return await _write("add_to_watchlist", lambda db: data.add_to_watchlist(db, ticker))

    @server.tool(
        title="Remove from watchlist",
        annotations=ToolAnnotations(
            title="Remove from watchlist",
            readOnlyHint=False,
            # Reversible by add_to_watchlist, so not "destructive" in the MCP
            # sense. Only the watchlist row is removed; positions, trades and
            # journal rows for the ticker are untouched.
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    async def remove_from_watchlist(
        ticker: Annotated[
            str,
            Field(
                min_length=1,
                max_length=10,
                description="The ticker to remove. Normalized to uppercase.",
            ),
        ],
    ) -> WatchlistResponse:
        """Remove a ticker from the Regress watchlist. Clear error if it is not there.

        Touches only the watchlist row: positions, trades and journal entries for the ticker are
        never read or changed.

        Requires the ``watchlist:write`` scope. A read-only token refuses with a
        message telling the owner to reconnect the MCP client and tick the
        "Change the Regress watchlist" checkbox on the approval screen.
        """
        require_write_scope("remove_from_watchlist", SCOPE_WRITE_WATCHLIST)
        return await _write(
            "remove_from_watchlist", lambda db: data.remove_from_watchlist(db, ticker)
        )

    @read_only("Get connection status")
    async def get_connection_status() -> ConnectionStatusResponse:
        """Get the Schwab sign-in status and how long it has left.

        Schwab refresh tokens last 7 days per Schwab policy. When this one is
        expired or close to it, prices and cash balances return null in the
        other tools until the owner reconnects at reconnect_url.
        """
        return await _run("get_connection_status", data.get_connection_status)

    @read_only("Get health status", live=True)
    async def get_health_status() -> TradingReadinessResponse:
        """Red-light check: call this before issuing any trade ticket.

        Issue no ticket unless safe_to_issue_tickets is true. If this call fails,
        treat that as red.

        Returns:
        - status: red if any check is red, else yellow if any is yellow, else green.
        - safe_to_issue_tickets: false when status is red, true on yellow or green.
        - market_open: whether the NYSE regular session is open now.
        - reasons: one {code, severity, message} or more for every check that is not green.
        - checks.schwab: the sign-in. Red when not connected, expired, failing to refresh
          or with 6 hours or less left; yellow with 48 hours or less, or unknown expiry.
        - checks.quotes: the stock quote for each open position. Red when any is stale,
          missing or has no quote time. Option contract quotes are not checked.
        - checks.providers: Alpha Vantage, from calls Regress already made. This never
          calls Alpha Vantage, so polling uses none of its daily quota.
        - as_of, source, notes, null_reasons: as in every other tool.
        """
        return await _run("get_health_status", data.get_health_status)

    return server


# --- Endpoint ---


def _has_token_in_query(scope: Scope) -> bool:
    query = scope.get("query_string", b"").decode("latin-1")
    return any(
        key.lower() in _TOKEN_QUERY_KEYS
        for key, _value in parse_qsl(query, keep_blank_values=True)
    )


def _unauthorized(description: str, *, token_sent: bool) -> Response:
    # Clients request exactly the scopes named here, so name every supported one.
    # Write scopes still need the owner's tick on the approval page.
    challenge = (
        f'Bearer resource_metadata="{protected_resource_metadata_url()}", '
        f'scope="{" ".join(SUPPORTED_SCOPES)}"'
    )
    if token_sent:
        challenge += f', error="invalid_token", error_description="{description}"'
    return JSONResponse(
        {"error": "invalid_token" if token_sent else "unauthorized", "message": description},
        status_code=401,
        headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
    )


def _verify(token: str) -> tuple[str, str] | None:
    with readonly.ReadOnlySession() as db:
        return store.verify_access_token(db, token)


class McpEndpoint:
    """ASGI app for ``/mcp``: checks the bearer token, then hands over to the SDK."""

    def __init__(self) -> None:
        self._manager: StreamableHTTPSessionManager | None = None

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """Run for one app lifespan. The SDK's session manager is single-use."""
        origin = public_url()
        manager = StreamableHTTPSessionManager(
            app=build_server()._mcp_server,
            json_response=True,
            stateless=True,
            security_settings=TransportSecuritySettings(
                allowed_hosts=[urlsplit(origin).netloc],
                allowed_origins=[origin, "https://claude.ai"],
            ),
            max_request_body_size=64 * 1024,
        )
        async with manager.run():
            self._manager = manager
            try:
                yield
            finally:
                self._manager = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = await self._reject(scope)
        if response is not None:
            await response(scope, receive, send)
            return
        await self._manager.handle_request(scope, receive, send)

    async def _reject(self, scope: Scope) -> Response | None:
        """Return the refusal to send, or ``None`` once the caller is authenticated."""
        if not is_mcp_enabled():
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        if _has_token_in_query(scope):
            return _unauthorized(
                "Send the token in the Authorization header, never in the URL.", token_sent=True
            )
        scheme, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return _unauthorized("Authentication required.", token_sent=False)
        verified = await anyio.to_thread.run_sync(_verify, token.strip())
        if verified is None:
            return _unauthorized("The token is invalid or expired.", token_sent=True)
        username, token_scope = verified
        if scope["method"] != "POST":
            # No server-initiated messages, so no GET stream and no sessions to delete.
            return Response(status_code=405, headers={"Allow": "POST"})
        if self._manager is None:
            return JSONResponse({"detail": "MCP is not running."}, status_code=503)
        _username.set(username)
        _token_scope.set(token_scope)
        return None


mcp_endpoint = McpEndpoint()
