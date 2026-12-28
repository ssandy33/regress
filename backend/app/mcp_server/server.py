"""The MCP server: tool definitions and the authenticated ``/mcp`` endpoint (#480)."""

import contextlib
import contextvars
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import date
from typing import Annotated, Optional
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

from app.config import settings
from app.mcp_auth import store
from app.mcp_auth.config import (
    SCOPE_READ,
    is_mcp_enabled,
    protected_resource_metadata_url,
    public_url,
)
from app.mcp_server import data, readonly
from app.mcp_server.schemas import (
    CashResponse,
    OpenOptionsResponse,
    PositionsResponse,
    RulesResponse,
    ScanResponse,
    TradeHistoryResponse,
    TradeStatus,
    WatchlistResponse,
)
from app.models import database as db_module

logger = logging.getLogger(__name__)

_INSTRUCTIONS = (
    "Read-only access to one trader's wheel-strategy data in Regress, plus the watchlist "
    "add/remove tools. Nothing here can place, change or cancel an order, or change saved data "
    "other than the watchlist. A null value means the data is missing: report the matching "
    "null_reasons entry and never estimate it. Prices are returned even when they are old, so "
    "check price_status: live, last_session (the market is closed and the price is from the "
    "most recent session) or stale (older). Give the quote time with any price that is not live."
)
_TOKEN_QUERY_KEYS = {"access_token", "token", "bearer", "authorization", "api_key", "apikey"}

_username: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_username", default="")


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


async def _run_write(name: str, build: Callable):
    """Like ``_run``, but opens a writable session for watchlist mutations.

    The only tools that take this path are the watchlist add/remove tools. The
    normal read-only session uses SQLite's ``query_only`` pragma, which blocks
    every write; a watchlist mutation needs a plain session instead.
    """
    logger.info("mcp.tool_call", extra={"event": "mcp.tool_call", "tool": name})

    def work():
        with db_module.SessionLocal() as db:
            return build(db)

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
    """Create the server with its six read-only tools."""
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

    @read_only("Get positions", live=True)
    async def get_positions() -> PositionsResponse:
        """List open positions: shares, cost basis, premiums collected, and last price with its age."""
        return await _run("get_positions", data.get_positions)

    @read_only("Get open options", live=True)
    async def get_open_options() -> OpenOptionsResponse:
        """List open short puts and calls: premium, last price with its age, percent of max profit."""
        return await _run("get_open_options", data.get_open_options)

    @read_only("Get cash", live=True)
    async def get_cash() -> CashResponse:
        """Get cash by account, plus the total cash securing puts and the total free cash."""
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

    @read_only("Scan option chains", live=True)
    async def scan_option_chain(
        tickers: Annotated[
            list[str],
            Field(
                min_length=1,
                max_length=data.MAX_SCAN_TICKERS,
                description="Tickers on the Regress watchlist.",
            ),
        ],
        strategy: Annotated[
            data.Strategy,
            Field(description="covered_call uses the broker cost basis of shares already held."),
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
        """Find put or call strikes that fit the wheel rules. Unset filters use the saved rules."""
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

    @server.tool(
        title="Add to watchlist",
        annotations=ToolAnnotations(
            title="Add to watchlist",
            readOnlyHint=False,
            destructiveHint=False,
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
        """
        del note  # The watchlist row has no note column; see the tool description.
        return await _run_write("add_to_watchlist", lambda db: data.add_to_watchlist(db, ticker))

    @server.tool(
        title="Remove from watchlist",
        annotations=ToolAnnotations(
            title="Remove from watchlist",
            readOnlyHint=False,
            destructiveHint=True,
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
        """
        return await _run_write(
            "remove_from_watchlist", lambda db: data.remove_from_watchlist(db, ticker)
        )

    return server


# --- Endpoint ---


def _has_token_in_query(scope: Scope) -> bool:
    query = scope.get("query_string", b"").decode("latin-1")
    return any(
        key.lower() in _TOKEN_QUERY_KEYS
        for key, _value in parse_qsl(query, keep_blank_values=True)
    )


def _unauthorized(description: str, *, token_sent: bool) -> Response:
    challenge = (
        f'Bearer resource_metadata="{protected_resource_metadata_url()}", scope="{SCOPE_READ}"'
    )
    if token_sent:
        challenge += f', error="invalid_token", error_description="{description}"'
    return JSONResponse(
        {"error": "invalid_token" if token_sent else "unauthorized", "message": description},
        status_code=401,
        headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
    )


def _verify(token: str) -> str | None:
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
        username = await anyio.to_thread.run_sync(_verify, token.strip())
        if username is None:
            return _unauthorized("The token is invalid or expired.", token_sent=True)
        if scope["method"] != "POST":
            # No server-initiated messages, so no GET stream and no sessions to delete.
            return Response(status_code=405, headers={"Allow": "POST"})
        if self._manager is None:
            return JSONResponse({"detail": "MCP is not running."}, status_code=503)
        _username.set(username)
        return None


mcp_endpoint = McpEndpoint()
