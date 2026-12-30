"""Response shapes for the MCP tools (issue #480).

These are not HTTP route responses, so they live here and not in
``app/models/schemas.py``. A missing value is ``None``, and
``null_reasons`` on the same object says why, keyed by field name. An old price is
not missing: it is returned with a ``price_status``.
"""

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from app.services.earnings_dates import EarningsDateSource, EarningsDateStatus
from app.services.quote_freshness import PriceStatus
from app.services.rules_config import RulesConfig

TradeStatus = Literal["opened", "closed", "rolled", "assigned"]
SchwabConnectionState = Literal["ok", "expiring_soon", "expired", "not_connected"]


class WithReasons(BaseModel):
    null_reasons: dict[str, str] = Field(
        default_factory=dict, description="Why each null field on this object is null."
    )


class WithPriceStatus(WithReasons):
    price_status: Optional[PriceStatus] = Field(
        default=None,
        description=(
            "live: the market is open and the quote is at most 15 minutes old. last_session: "
            "the market is closed and the quote is from the most recent session. stale: older."
        ),
    )
    quote_age_minutes: Optional[int] = Field(
        default=None, description="Real minutes since the quote, including closed hours."
    )


class ToolResponse(WithReasons):
    as_of: str = Field(description="When this response was built (UTC, ISO 8601).")
    source: str = Field(description="Where the data came from.")
    notes: list[str] = Field(default_factory=list, description="Limits to keep in mind.")


class PositionItem(WithPriceStatus):
    ticker: str
    shares: int
    broker_cost_basis: float = Field(description="Total dollars, not per share.")
    premiums_collected: float = Field(
        description="Net option premium in dollars: credits received minus debits paid."
    )
    adjusted_cost_basis: float = Field(
        description=(
            "Total dollars: broker cost basis less every premium in the position's history that "
            "it does not already include, even premiums from earlier shares since sold."
        )
    )
    current_shares_adjusted_basis: Optional[float] = Field(
        default=None,
        description=(
            "Total dollars: broker cost basis less only the net premiums received since the "
            "current shares were acquired."
        ),
    )
    last_price: Optional[float] = None
    last_price_as_of: Optional[str] = Field(
        default=None, description="When the price was quoted (UTC)."
    )


class SchwabConnectionSummary(WithReasons):
    """A compact Schwab-connection snapshot embedded in other responses.

    The full picture (reconnect URL, hours remaining, issued_at) lives on
    ``get_connection_status``; this block is here so a caller can see expiry
    without an extra call.
    """

    status: SchwabConnectionState = Field(
        description=(
            "ok: more than 2 days left or expiry unknown. expiring_soon: 2 days or less. "
            "expired: past expiry, reconnect in Regress settings. not_connected: never set up."
        ),
    )
    expires_at: Optional[str] = Field(
        default=None,
        description=(
            "When the Schwab refresh token expires (UTC, ISO 8601). Same value as "
            "expires_at on get_connection_status."
        ),
    )


class PositionsResponse(ToolResponse):
    positions: list[PositionItem]
    schwab_connection: Optional[SchwabConnectionSummary] = Field(
        default=None,
        description=(
            "Schwab refresh-token status. When status is expired or not_connected the caller "
            "should surface the reconnect step; see get_connection_status for the full picture."
        ),
    )


class OpenOptionItem(WithPriceStatus):
    source: Literal["journal", "schwab_position"] = Field(
        default="journal",
        description=(
            "journal: recorded in Regress. schwab_position: Schwab shows this short option but "
            "the journal does not have it yet; it is just as real."
        ),
    )
    at_schwab: Optional[bool] = Field(
        default=None,
        description=(
            "Whether Schwab shows these contracts short right now. False on a journal row "
            "means the journal is out of date: the option is probably closed."
        ),
    )
    opened_at: Optional[str] = Field(
        default=None, description="When it was sold, from the journal."
    )
    ticker: str
    put_or_call: Literal["put", "call"]
    strike: float
    expiration: str
    contracts: int
    premium_received_per_share: Optional[float] = Field(
        default=None,
        description="On a schwab_position row, Schwab's average price for the position.",
    )
    premium_received_total: Optional[float] = Field(
        default=None, description="Dollars, before fees."
    )
    current_price: Optional[float] = Field(default=None, description="Option mark, per share.")
    current_price_as_of: Optional[str] = Field(
        default=None, description="When this contract was last quoted (UTC)."
    )
    percent_of_max_profit_captured: Optional[float] = Field(
        default=None, description="50 means half the premium is captured. Negative is a loss."
    )


class OpenOptionsResponse(ToolResponse):
    options: list[OpenOptionItem]


class CashAccountItem(WithReasons):
    account: str = Field(description="A label, not an account number.")
    account_type: Optional[str] = None
    cash_balance: Optional[float] = Field(
        default=None, description="Cash and money market, including cash securing puts."
    )
    cash_securing_puts: Optional[float] = Field(
        default=None, description="Strike x 100 x contracts over this account's short puts."
    )
    free_cash: Optional[float] = Field(
        default=None, description="Cash balance less cash securing puts."
    )


class CashResponse(ToolResponse):
    cash_securing_puts_source: Literal["schwab_positions", "journal"] = Field(
        default="journal",
        description=(
            "Where the short puts come from. journal is the fallback when Schwab's positions "
            "cannot be read: it can miss a new put, which overstates free cash."
        ),
    )
    balances_as_of: Optional[str] = None
    accounts: list[CashAccountItem]
    total_cash_balance: Optional[float] = None
    total_cash_securing_puts: Optional[float] = Field(
        default=None, description="Strike x 100 x contracts over all open short puts."
    )
    total_free_cash: Optional[float] = Field(
        default=None, description="Total cash balance less cash securing puts."
    )
    schwab_connection: Optional[SchwabConnectionSummary] = Field(
        default=None,
        description=(
            "Schwab refresh-token status. When status is expired or not_connected the caller "
            "should surface the reconnect step; see get_connection_status for the full picture."
        ),
    )


class TradeItem(WithReasons):
    ticker: str
    trade_type: str
    status: TradeStatus = Field(description="The trade's status now, not on a past date.")
    strike: Optional[float] = None
    expiration: Optional[str] = None
    quantity: int = Field(description="Contracts for options, shares for stock.")
    premium_per_share: Optional[float] = Field(
        default=None, description="Options only. Positive is a credit, negative a debit."
    )
    share_price: Optional[float] = Field(default=None, description="Stock trades only.")
    fees: float
    opened_at: str
    closed_at: Optional[str] = None
    close_reason: Optional[str] = None


class TradeHistoryResponse(ToolResponse):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    total_matching: int
    truncated: bool
    trades: list[TradeItem]


class ScanCandidate(WithReasons):
    rank: int
    strike: float
    expiration: str
    days_to_expiration: int
    bid: float
    ask: float
    mid: float
    spread_percent: Optional[float] = None
    delta: Optional[float] = None
    delta_source: Optional[Literal["market", "calculated"]] = None
    open_interest: int
    volume: int
    premium_per_contract: float
    return_percent: float = Field(description="Premium over capital at risk, to expiration.")
    monthly_return_percent: float = Field(
        description="return_percent over 30 days. The minimum return rule checks this."
    )
    annualized_return_percent: float
    distance_from_price_percent: float
    breakeven: Optional[float] = None


class ScanExpiration(BaseModel):
    expiration: str
    days_to_expiration: int


class ScanTickerResult(WithPriceStatus):
    ticker: str
    status: Literal["scanned", "not_scanned"]
    scan_reason: Optional[str] = Field(
        default=None,
        description=(
            "Why this ticker qualified: 'watchlist' for puts, 'held_shares: N shares held' for "
            "covered calls. Null when it did not qualify; null_reasons says why."
        ),
    )
    current_price: Optional[float] = Field(
        default=None, description="The stock price. price_status describes this price."
    )
    current_price_as_of: Optional[str] = Field(
        default=None, description="When the stock price was quoted (UTC)."
    )
    scanned_at: Optional[str] = None
    next_earnings_date: Optional[str] = Field(
        default=None,
        description=(
            "The date the earnings buffer was measured from. Check next_earnings_date_status: "
            "it can be an estimate. When Alpha Vantage's calendar gave no date, null_reasons "
            "says why for each source that failed, even if another one supplied this date."
        ),
    )
    next_earnings_date_status: EarningsDateStatus = Field(
        default="unknown",
        description=(
            "confirmed: listed in Alpha Vantage's earnings calendar, or expected by Nasdaq. "
            "override: set by hand in Regress. estimated: worked out from past report dates, by "
            "Nasdaq or by Regress, not announced. unknown: no date, so no strike was filtered "
            "for earnings."
        ),
    )
    next_earnings_date_source: Optional[EarningsDateSource] = Field(
        default=None,
        description=(
            "Which source gave next_earnings_date, best first: override, "
            "alpha_vantage_calendar, nasdaq, projected_from_history. Null when none did."
        ),
    )
    earnings_sources_tried: list[EarningsDateSource] = Field(
        default_factory=list,
        description=(
            "The outside sources asked for the date, in order, including answers from a cache. "
            "Empty when an override was used."
        ),
    )
    next_earnings_date_note: Optional[str] = Field(
        default=None, description="Where the earnings date comes from, or why there is none."
    )
    expirations_near_earnings: list[str] = Field(
        default_factory=list,
        description=(
            "Expirations left out because they fall within entry.earnings_buffer_days of "
            "next_earnings_date, before or after it."
        ),
    )
    cost_basis_per_share: Optional[float] = Field(
        default=None,
        description=(
            "Covered calls only: the broker cost basis per share that strikes and returns are "
            "measured from. Later premiums are not subtracted."
        ),
    )
    candidates: list[ScanCandidate] = Field(default_factory=list)
    rejection_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Why strikes were rejected, from the first 50 rejected strikes.",
    )
    nearest_expirations: list[ScanExpiration] = Field(
        default_factory=list,
        description=(
            "The closest expirations outside the date window. Filled only when the reason is "
            "no_expirations_in_window; to scan one, widen the days-to-expiration limits."
        ),
    )


class ScanResponse(ToolResponse):
    strategy: Literal["cash_secured_put", "covered_call"]
    filters: dict[str, float] = Field(
        description="Every limit applied, by its get_rules name: saved rules plus any you passed."
    )
    rules_not_applied: dict[str, str] = Field(
        description="Saved rules this scan could not apply, and why."
    )
    results: list[ScanTickerResult]


class SchwabConnection(WithReasons):
    """Schwab connection status: what get_connection_status returns per connection."""

    name: str = Field(description="A stable label, not an account number.")
    connected: bool = Field(
        description="True when Schwab tokens are stored; False means set up Schwab in Regress."
    )
    status: SchwabConnectionState = Field(
        description=(
            "ok: more than 2 days left or expiry unknown. expiring_soon: 2 days or less. "
            "expired: past expiry, reconnect in Regress settings. not_connected: never set up."
        ),
    )
    issued_at: Optional[str] = Field(
        default=None,
        description=(
            "When the current refresh token was issued, i.e. the last real Schwab login "
            "(UTC, ISO 8601). Refreshing the access token does not change it."
        ),
    )
    expires_at: Optional[str] = Field(
        default=None,
        description=(
            "When the current refresh token expires, 7 days after it was issued "
            "(UTC, ISO 8601). Only a new Schwab login moves it."
        ),
    )
    hours_remaining: Optional[float] = Field(
        default=None,
        description="Hours until expires_at; negative when already expired.",
    )
    reconnect_url: str = Field(
        description=(
            "Absolute URL of the Regress settings page where the owner reconnects Schwab. "
            "An MCP tool never reconnects on their behalf."
        ),
    )


class JournalSync(WithReasons):
    """The background job that copies new Schwab option trades into the journal."""

    enabled: bool = Field(description="False when the background job is turned off.")
    last_run_at: Optional[str] = Field(default=None, description="UTC, ISO 8601.")
    last_success_at: Optional[str] = Field(default=None, description="UTC, ISO 8601.")
    last_error: Optional[str] = Field(
        default=None, description="Why the last run failed. Null when it worked."
    )
    cursor_date: Optional[str] = Field(
        default=None, description="Schwab trades are read up to and including this day."
    )
    last_imported: Optional[int] = Field(
        default=None, description="Trades the last successful run added."
    )
    last_duplicates: Optional[int] = Field(
        default=None, description="Trades the last successful run found already journaled."
    )
    last_skip_reasons: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Schwab records the last successful run left out, by reason. The sync copies "
            "short options only; stock counts share trades it did not copy."
        ),
    )


class ConnectionStatusResponse(ToolResponse):
    connections: list[SchwabConnection]
    journal_sync: JournalSync


class RulesResponse(ToolResponse):
    rules: RulesConfig
    rules_not_applied: dict[str, str] = Field(
        description="Saved rules that scans do not apply, and why."
    )
    built_in_scan_checks: list[str] = Field(
        description="Checks every scan makes that are not saved settings."
    )


class RuleChange(BaseModel):
    """One leaf-level change applied by ``set_rules``."""

    path: str = Field(
        description="Dotted rule path, e.g. 'entry.min_monthly_return_pct'."
    )
    old_value: Optional[Any] = Field(
        default=None, description="The value before the update. Null means the limit was off."
    )
    new_value: Optional[Any] = Field(
        default=None, description="The value after the update. Null means the limit is now off."
    )


class SetRulesResponse(ToolResponse):
    dry_run: bool = Field(
        description="True when the update was validated but not saved."
    )
    saved: bool = Field(
        description=(
            "True when a change was actually written. False on a dry run, and false when "
            "every value in updates already matched the saved rules (nothing to write)."
        )
    )
    changes: list[RuleChange] = Field(
        default_factory=list,
        description="Each leaf-level change, with the old and new value.",
    )
    rules: RulesConfig = Field(
        description="The full resulting rules, in the same shape as get_rules."
    )


class WatchlistItem(BaseModel):
    ticker: str
    added_at: str = Field(description="When the ticker was added (UTC, ISO 8601).")


class WatchlistResponse(ToolResponse):
    count: int = Field(description="How many tickers the watchlist has now.")
    max_tickers: int = Field(
        description="The cap: the watchlist can hold this many tickers, no more."
    )
    tickers: list[WatchlistItem]
