"""Pure helpers for dashboard option-leg derivations.

These functions are intentionally side-effect-free so they can be unit tested
without touching the database or any external service. They power the
"Open option legs" and "Upcoming expirations" cards on the dashboard.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Iterable, Literal
from zoneinfo import ZoneInfo

from app.services.greeks import calculate_greeks
from app.services.quote_freshness import read_quote_time_ms
from app.services.rule_monitor import evaluate_leg_rules
from app.utils.parsing import to_float

# A "leg-opening" trade type implies the leg is currently open *unless* the
# trade row has a non-null closed_at. Exit trades (buy-to-close, assignment,
# called_away) are not legs themselves — they close prior open legs.
LEG_OPENING_TRADE_TYPES: frozenset[str] = frozenset({"sell_put", "sell_call"})

# Maps an opening trade_type to the option_type carried on the leg.
TRADE_TYPE_TO_OPTION_TYPE: dict[str, Literal["put", "call"]] = {
    "sell_put": "put",
    "sell_call": "call",
}

MoneynessState = Literal["ITM", "ATM", "OTM"]
DecisionTag = Literal["roll-or-assign", "manage", "watch", "hold"]
AssignmentRisk = Literal["high", "watch", "low"]
SuggestedAction = Literal["roll", "close", "hold", "manage"]
ProfitTargetState = Literal["captured_50", "in_progress", "underwater", "unknown"]

# Depth-of-ITM signal for assignment risk (issue #318). A separate axis from the
# acute-timing (DTE) floor — see compute_assignment_risk.
AssignmentDepth = Literal["deep", "moderate", "shallow", "unknown"]
DeltaSource = Literal["market", "calculated"]

# Schwab uses a |value| >= 999 sentinel to mean "greek not available". Mirrors
# the null-out pattern in app.services.options_scanner.
_DELTA_SENTINEL = 999.0

# Depth thresholds (frozen — issue #318 contract freeze). Delta is the primary
# signal; moneyness-% (distance_pct) is the degrade when delta is null.
_DEPTH_DELTA_DEEP = 0.80
_DEPTH_DELTA_MODERATE = 0.60
_DEPTH_MONEYNESS_DEEP = 0.10
_DEPTH_MONEYNESS_MODERATE = 0.05

# Risk-bucket severity ordering for the independent-max combine (Decision 2).
_RISK_SEVERITY: dict[AssignmentRisk, int] = {"low": 0, "watch": 1, "high": 2}

# Maps the four existing decision-tag buckets to the V0.5 suggested-action
# vocabulary. Spec §14.5 locks this mapping; "close" is intentionally absent
# because emitting it as the styled ACTION verdict is still design-gated
# (issue #240). The 50%-profit signal itself is now live — see
# build_profit_target_status — but the verdict column that consumes it is not.
_DECISION_TAG_TO_SUGGESTED_ACTION: dict[DecisionTag, SuggestedAction] = {
    "roll-or-assign": "roll",
    "manage": "manage",
    "watch": "hold",
    "hold": "hold",
}

# The trader is US-based and every leg is a US-listed option, so "today" for
# DTE is the US market (Eastern) calendar date, NOT the server's clock. Prod
# containers run on UTC — a bare ``date.today()`` rolls over to tomorrow after
# 20:00 ET (00:00 UTC), which knocked DTE one day low for evening captures
# (issue #418: a 2026-07-17 expiry read ``12d`` on the evening of 2026-07-04
# instead of ``13d``). Anchoring to America/New_York keeps DTE on the trader's
# calendar regardless of where the server runs. Mirrors the market-tz anchor
# already used in ``schwab_client.py`` for history windows.
MARKET_TZ = ZoneInfo("America/New_York")


def market_today() -> date:
    """Return today's date on the US market (Eastern) calendar.

    Use this instead of ``date.today()`` for any DTE / expiration-relative
    day count so a UTC server clock cannot shift the count off the trader's
    local calendar (issue #418).
    """
    return datetime.now(MARKET_TZ).date()


def compute_dte(expiration_iso: str, today: date | None = None) -> int:
    """Return whole calendar days from `today` to the option's expiration.

    Negative values mean the option has already expired. The expiration is
    parsed leniently — accepts `YYYY-MM-DD` or any ISO date prefix.
    Returns 9999 if parsing fails so the row sorts to the bottom and is not
    flagged for action.

    ``today`` defaults to the US market (Eastern) date via :func:`market_today`
    so the count matches the trader's calendar even when the server runs on UTC
    (issue #418).
    """
    today = today or market_today()
    try:
        # Accept "2026-05-08" or "2026-05-08T..." (Schwab payloads sometimes
        # include time on expiration timestamps).
        exp = date.fromisoformat(expiration_iso[:10])
    except (TypeError, ValueError):
        return 9999
    return (exp - today).days


def compute_moneyness(
    option_type: Literal["put", "call"],
    strike: float,
    current_price: float | None,
) -> dict | None:
    """Return moneyness state, signed-distance fraction, and dollar distance.

    For the *option seller* perspective (the only one this app supports):
    - A short put is ITM when `current_price < strike` (assignment risk).
    - A short call is ITM when `current_price > strike` (called-away risk).

    `distance_pct` and `distance_dollars` are absolute (unsigned) — the
    frontend formats the leading "ITM by $X.XX" / "OTM 4.1%" label using
    the `state` field. Strikes equal to price are treated as ATM.

    Returns None when no live price is available so the caller can render `—`.
    """
    if current_price is None:
        return None

    if option_type == "put":
        if current_price < strike:
            state: MoneynessState = "ITM"
        elif current_price == strike:
            state = "ATM"
        else:
            state = "OTM"
    else:  # call
        if current_price > strike:
            state = "ITM"
        elif current_price == strike:
            state = "ATM"
        else:
            state = "OTM"

    distance_dollars = abs(current_price - strike)
    distance_pct = distance_dollars / strike if strike else 0.0
    return {
        "state": state,
        "distance_pct": distance_pct,
        "distance_dollars": distance_dollars,
    }


def compute_decision_tag(
    dte: int,
    moneyness_state: str | None,
) -> DecisionTag:
    """Map (DTE, moneyness) to one of four action buckets.

    Heuristic per spec §5.3 / Q5:
    - dte <= 7 AND ITM       -> "roll-or-assign" (red, highest priority)
    - dte <= 7 AND not ITM   -> "manage"        (yellow)
    - dte <= 14 AND ITM      -> "watch"         (yellow)
    - everything else        -> "hold"          (neutral)

    ATM is treated as "not ITM" — the close call goes the safer way; the
    frontend can still surface the strike's proximity via the moneyness
    distance fields. When moneyness is unknown (no live price), we fall back
    to "hold" so the dashboard never recommends an action it can't justify.
    """
    if moneyness_state is None:
        return "hold"
    is_itm = moneyness_state == "ITM"
    if dte <= 7 and is_itm:
        return "roll-or-assign"
    if dte <= 7:
        return "manage"
    if dte <= 14 and is_itm:
        return "watch"
    return "hold"


def resolve_leg_delta(
    raw_delta: float | None,
    spot: float | None,
    strike: float,
    dte: int,
    iv: float | None,
    option_type: Literal["put", "call"],
) -> tuple[float | None, DeltaSource | None]:
    """Resolve a leg's signed option delta and its provenance.

    Single source of truth for delta on the shared leg path (issue #318 / #319),
    mirroring the sentinel + Black-Scholes fallback in
    :mod:`app.services.options_scanner`.

    Resolution order:

    - A Schwab ``|delta| >= 999`` sentinel is treated as missing.
    - A present, non-sentinel delta is returned with ``source="market"``.
    - A missing delta with a usable IV and a positive spot is computed via
      :func:`app.services.greeks.calculate_greeks` (``source="calculated"``).
    - Otherwise ``(None, None)`` — the caller degrades to the moneyness-%
      depth fallback.

    Args:
        raw_delta: ``contract.get("delta")`` off the Schwab chain node.
        spot: Underlying price; required for the Black-Scholes fallback.
        strike: Option strike.
        dte: Days to expiration.
        iv: Implied volatility as a decimal (``contract.volatility / 100``).
        option_type: ``"put"`` or ``"call"``.

    Returns:
        ``(delta, source)`` where ``source ∈ {"market", "calculated", None}``.
        Put delta is negative — callers compare on ``abs(delta)``.
    """
    if raw_delta is not None and abs(raw_delta) >= _DELTA_SENTINEL:
        raw_delta = None
    if raw_delta is not None:
        return raw_delta, "market"
    if iv and spot and spot > 0:
        calc = calculate_greeks(
            spot=spot,
            strike=strike,
            dte=dte,
            iv=iv,
            contract_type="CALL" if option_type == "call" else "PUT",
        )
        if calc["delta"] is not None:
            return calc["delta"], "calculated"
    return None, None


def classify_depth(
    delta: float | None,
    distance_pct: float | None,
) -> AssignmentDepth:
    """Classify depth-of-ITM from delta (primary) or moneyness-% (fallback).

    Delta is the market's own probability-of-finishing-ITM estimate, so it is
    the precise depth signal; moneyness-% is the coarser degrade when delta is
    null. Thresholds are frozen by the issue #318 contract:

    - ``abs(delta) >= 0.80`` → ``"deep"``
    - ``abs(delta) >= 0.60`` → ``"moderate"``
    - ``delta`` present and ``< 0.60`` → ``"shallow"``
    - ``delta`` null, ``distance_pct >= 0.10`` → ``"deep"`` (fallback)
    - ``delta`` null, ``distance_pct >= 0.05`` → ``"moderate"`` (fallback)
    - ``delta`` null, ``distance_pct < 0.05`` → ``"shallow"`` (fallback)
    - both null (no live signal at all) → ``"unknown"``

    ``abs(delta)`` is used because short puts carry a negative delta; depth is
    direction-agnostic ("how far ITM"). This is a pure classifier — moneyness
    state (ITM/OTM) gating happens upstream in :func:`compute_assignment_risk`.
    """
    if delta is not None:
        magnitude = abs(delta)
        if magnitude >= _DEPTH_DELTA_DEEP:
            return "deep"
        if magnitude >= _DEPTH_DELTA_MODERATE:
            return "moderate"
        return "shallow"
    if distance_pct is not None:
        if distance_pct >= _DEPTH_MONEYNESS_DEEP:
            return "deep"
        if distance_pct >= _DEPTH_MONEYNESS_MODERATE:
            return "moderate"
        return "shallow"
    return "unknown"


def compute_assignment_risk(
    dte: int,
    moneyness_state: str | None,
    depth: AssignmentDepth = "unknown",
) -> AssignmentRisk:
    """Classify the short option's assignment risk into three buckets.

    Two independent escalation axes are combined by "take the higher risk"
    (issue #318, Decision 2):

    **Acute-timing axis** (preserves the original spec §14.5 behavior):

    - ``dte <= 7 AND ITM``  → ``"high"`` (review today)
    - ``dte <= 14 AND ITM`` → ``"watch"`` (watch the next 1–2 sessions)
    - otherwise             → ``"low"``

    **Depth axis** (new — escalates a deep-ITM leg regardless of DTE):

    - ``depth == "deep"``     → ``"high"``
    - ``depth == "moderate"`` → ``"watch"``
    - ``depth in {"shallow", "unknown"}`` → ``"low"``

    The final bucket is ``max(timing, depth)`` on ``high > watch > low``.
    ``depth`` defaults to ``"unknown"`` so every legacy caller stays
    behavior-identical (the result collapses to the timing axis).

    Non-ITM legs and legs with unknown moneyness (no live price) collapse to
    ``"low"`` — both axes are gated on ITM so the dashboard never flags a risk
    it cannot justify.
    """
    if moneyness_state != "ITM":
        return "low"

    if dte <= 7:
        timing_bucket: AssignmentRisk = "high"
    elif dte <= 14:
        timing_bucket = "watch"
    else:
        timing_bucket = "low"

    if depth == "deep":
        depth_bucket: AssignmentRisk = "high"
    elif depth == "moderate":
        depth_bucket = "watch"
    else:
        depth_bucket = "low"

    return max(timing_bucket, depth_bucket, key=_RISK_SEVERITY.__getitem__)


def compute_suggested_action(decision_tag: DecisionTag) -> SuggestedAction:
    """Map an existing decision tag to a V0.5 suggested-action label.

    Per spec §14.5 the V0.5 vocabulary is ``"roll" | "hold" | "manage"``.
    The ``"close"`` value is intentionally never emitted here because the
    styled ACTION verdict that would surface a 50%-profit-target hit is
    still design-gated (issue #240).
    """
    return _DECISION_TAG_TO_SUGGESTED_ACTION.get(decision_tag, "hold")


def build_profit_target_status(
    premium: float | None,
    current_mid: float | None,
    dte: int = 9999,
    profit_review_pct: float = 50.0,
) -> dict:
    """Return the per-leg profit-target status payload (the ``% CAPT`` signal).

    Computes ``captured_pct = (premium - current_mid) / premium`` — the
    fraction of the credit a short option seller has already captured by
    the option decaying toward zero. The ratio is per-share and therefore
    quantity-invariant, so ``quantity`` is deliberately not a parameter.

    Args:
        premium: The credit received per share when the leg was opened
            (``Trade.premium``). Must be a positive credit to be meaningful.
        current_mid: The current option mid price per share, from a live
            Schwab option chain. ``None`` when no live mark is available.
        dte: Days to expiration. An expired leg (``dte < 0``) yields
            ``unknown`` — there is no live management decision once expired.
        profit_review_pct: The user's profit-target threshold as a percent
            (``rules.management.profit_review_pct``, default 50).

    Returns:
        ``{"captured_pct": float | None, "state": ProfitTargetState}``.
        Degrades to ``{"captured_pct": None, "state": "unknown"}`` when an
        input is missing or non-credit so the dashboard never shows a
        signal it cannot justify.
    """
    if premium is None or current_mid is None or premium <= 0 or dte < 0:
        return {"captured_pct": None, "state": "unknown"}
    captured_pct = round((premium - current_mid) / premium, 4)
    if captured_pct >= profit_review_pct / 100:
        state: ProfitTargetState = "captured_50"
    elif captured_pct < 0:
        state = "underwater"
    else:
        state = "in_progress"
    return {"captured_pct": captured_pct, "state": state}


# Standard equity-option contract multiplier — one contract is 100 shares.
OPTION_MULTIPLIER = 100


def derive_leg_economics(
    option_type: Literal["put", "call"],
    position_shares: int,
    premium: float | None,
    current_mid: float | None,
    dte: int = 9999,
    quantity: int | None = 1,
) -> dict:
    """Return the coverage + dollar-economics payload for one open leg (#246).

    ``coverage`` is derived from the ``shares`` key on the position dict and
    the ``quantity`` of contracts on the leg, not from any live option quote,
    so it survives the degraded path. The tri-state (V1.0.8 / #251) is:

    - short call & ``position_shares >= quantity * 100`` → ``"covered"``
    - short call & ``0 < position_shares < quantity * 100`` → ``"partial"``
    - short call & ``position_shares == 0`` → ``"naked"``
    - a short put → ``None``

    ``quantity`` missing / ``0`` / ``None`` degrades the tri-state to the
    pre-#251 binary behavior (``"covered"`` if shares > 0, ``"naked"`` if
    shares == 0) — preserves the v1.0.6 contract for legs that pre-date the
    ``quantity`` field.

    ``pnl_dollars`` and ``cost_to_close`` are whole-position dollars
    (per-share value × :data:`OPTION_MULTIPLIER` × quantity) — the figures that
    reconcile with broker account numbers. They are **newly derived** here:
    :func:`build_profit_target_status` works entirely in per-share ratios and
    never holds a dollar value. Both degrade to ``None`` whenever ``% CAPT``
    would be unavailable — mirroring :func:`build_profit_target_status`'s full
    guard set (``current_mid``/``premium`` missing, ``premium <= 0``,
    ``dte < 0``) — so the InspectPanel can never show a contradictory
    ``P&L +$X (—%)``. A malformed ``quantity`` of ``0``/``None`` also degrades
    the dollar figures to ``None`` rather than fabricating a quantity-1 value.

    ``premium`` is echoed through for the InspectPanel "Credit received" line;
    it is independent of the economics guard — it is the booked credit, always
    known when the trade carries one.

    Args:
        option_type: ``"put"`` or ``"call"`` for this leg.
        position_shares: Share count on the linked position (the ``shares``
            key on the position dict).
        premium: Per-share credit received at open (``Trade.premium``).
        current_mid: Current per-share option mid; ``None`` with no live mark.
        dte: Days to expiration. ``dte < 0`` (expired) degrades the economics.
        quantity: Contract count (``Trade.quantity``). ``0``/``None`` degrades
            the economics.

    Returns:
        ``{"coverage", "premium", "pnl_dollars", "cost_to_close"}``.
    """
    if option_type == "call":
        # Tri-state coverage (#251). ``quantity`` missing/0/None degrades to
        # the pre-#251 binary fallback so legs that pre-date the quantity
        # field still classify cleanly.
        if position_shares <= 0:
            coverage: Literal["covered", "partial", "naked"] | None = "naked"
        elif quantity and quantity > 0:
            underlying_needed = quantity * OPTION_MULTIPLIER
            if position_shares >= underlying_needed:
                coverage = "covered"
            else:
                coverage = "partial"
        else:
            coverage = "covered"
    else:
        coverage = None

    qty = quantity if (quantity and quantity > 0) else None
    economics_unavailable = (
        current_mid is None
        or premium is None
        or premium <= 0
        or dte < 0
        or qty is None
    )
    if economics_unavailable:
        cost_to_close: float | None = None
        pnl_dollars: float | None = None
    else:
        cost_to_close = round(current_mid * OPTION_MULTIPLIER * qty, 2)
        pnl_dollars = round((premium - current_mid) * OPTION_MULTIPLIER * qty, 2)

    return {
        "coverage": coverage,
        "premium": premium,
        "pnl_dollars": pnl_dollars,
        "cost_to_close": cost_to_close,
    }


def build_option_leg_index(
    chains_by_ticker: dict[str, dict],
    spots_by_ticker: dict[str, float | None] | None = None,
) -> dict[tuple, dict]:
    """Flatten raw Schwab option chains into a per-leg ``{mid, delta}`` index.

    This is the richer sibling of :func:`build_option_mark_index` — the
    **shared, reusable** leg index consumed by the dashboard and BTC-detail
    paths (issue #318) and by the BTC decision math (issue #319). Schwab
    ``callExpDateMap`` / ``putExpDateMap`` are nested two levels deep:
    ``{exp_key: {strike_str: [contract, ...]}}`` where ``exp_key`` looks like
    ``"2026-06-26:38"`` (expiration date plus DTE). Each entry is flattened to
    ``{(ticker, type, round(strike, 4), exp_date): {"mid", "delta", ...}}`` so a
    leg matches with a single dict lookup.

    Value shape (frozen — issue #318 contract):

    - ``mid``: ``contract["mark"]`` when present, else ``(bid + ask) / 2``
      (mirrors :mod:`app.services.options_scanner`). Falsy mids are skipped.
    - ``delta``: signed live delta with the Schwab ``>= 999`` sentinel nulled
      and a Black-Scholes fallback when the chain omits it but IV + spot are
      present (see :func:`resolve_leg_delta`). ``None`` when unresolvable.
    - ``delta_source``: ``"market"`` | ``"calculated"`` | ``None``.
    - ``quote_time_ms``: the contract's own quote time, ``None`` when not sent.

    ``spots_by_ticker`` supplies the per-ticker underlying price needed for the
    Black-Scholes delta fallback (the chain node does not carry spot). When a
    spot is missing the fallback simply cannot run → delta stays ``None``.

    The function is tolerant of malformed nodes: a single bad contract,
    missing key, or non-dict entry is skipped and never aborts the index.
    """
    spots_by_ticker = spots_by_ticker or {}
    index: dict[tuple, dict] = {}
    for ticker, chain in (chains_by_ticker or {}).items():
        if not isinstance(chain, dict):
            continue
        spot = spots_by_ticker.get(ticker)
        for option_type, map_key in (("call", "callExpDateMap"), ("put", "putExpDateMap")):
            exp_date_map = chain.get(map_key)
            if not isinstance(exp_date_map, dict):
                continue
            for exp_key, strikes_map in exp_date_map.items():
                if not isinstance(strikes_map, dict):
                    continue
                # exp_key is "YYYY-MM-DD:DTE"; the prefix is the expiration.
                exp_date = str(exp_key).split(":")[0][:10]
                for contracts in strikes_map.values():
                    if not contracts:
                        continue
                    contract = contracts[0]
                    if not isinstance(contract, dict):
                        continue
                    strike = to_float(contract.get("strikePrice"), None)
                    if strike is None:
                        continue
                    bid = to_float(contract.get("bid"))
                    ask = to_float(contract.get("ask"))
                    mid = to_float(contract.get("mark")) or round((bid + ask) / 2, 4)
                    if not mid:
                        continue
                    vol_raw = to_float(contract.get("volatility"), None)
                    iv = vol_raw / 100.0 if vol_raw else None
                    dte = compute_dte(exp_date)
                    delta, delta_source = resolve_leg_delta(
                        raw_delta=to_float(contract.get("delta"), None),
                        spot=spot,
                        strike=strike,
                        dte=dte,
                        iv=iv,
                        option_type=option_type,  # type: ignore[arg-type]
                    )
                    index[(ticker, option_type, round(strike, 4), exp_date)] = {
                        "mid": mid,
                        "delta": delta,
                        "delta_source": delta_source,
                        "quote_time_ms": read_quote_time_ms(contract),
                    }
    return index


def build_option_mark_index(
    chains_by_ticker: dict[str, dict],
) -> dict[tuple, float]:
    """Flatten raw Schwab option chains into a flat mid-price index.

    Thin, back-compatible wrapper over :func:`build_option_leg_index` that
    projects out the float ``mid`` so the legacy callers
    (:mod:`app.services.covered_call` and the mark-index tests) stay byte
    compatible. New callers that also need delta should use
    :func:`build_option_leg_index` directly.

    Returns ``{(ticker, type, round(strike, 4), exp_date): mid}``.
    """
    return {
        key: entry["mid"]
        for key, entry in build_option_leg_index(chains_by_ticker).items()
    }


def compute_earnings_in_window(
    ticker: str,
    dte: int,
    earnings_lookup,
    today: date | None = None,
) -> bool:
    """Determine whether a cached earnings date falls inside the leg's DTE window.

    ``earnings_lookup`` is a callable ``(ticker: str) -> str | None`` that
    must NEVER make a network call — typically
    :func:`app.services.alpha_vantage_client.get_cached_next_earnings_date`.

    ``today`` is injected so the rest of the dashboard pipeline can stay
    deterministic; when omitted it falls back to :func:`date.today`.

    Returns ``False`` when:
    - the lookup returns ``None`` (cache miss),
    - the cached date cannot be parsed,
    - the DTE is non-positive (the leg has already expired or expires today),
    - the cached earnings date falls outside ``[today, today + dte]``.

    The window is intentionally inclusive on both ends.
    """
    if dte <= 0:
        return False
    earnings_iso = earnings_lookup(ticker)
    if not earnings_iso:
        return False
    try:
        earnings_date = date.fromisoformat(str(earnings_iso)[:10])
    except (TypeError, ValueError):
        return False
    today_d = today or market_today()
    delta_days = (earnings_date - today_d).days
    return 0 <= delta_days <= dte


def derive_open_legs(
    positions: Iterable[dict],
    quotes_by_ticker: dict[str, float | None],
    today: date | None = None,
    earnings_lookup=None,
    option_marks: dict | None = None,
    profit_review_pct: float = 50.0,
    dte_review_days: int = 21,
    expiration_warning_days: int = 7,
) -> list[dict]:
    """Flatten open option legs across the given positions.

    A leg is "open" when it was an opening trade (`sell_put` / `sell_call`)
    AND its `closed_at` is None on the trade row. Each leg is enriched with
    DTE, moneyness, and the per-leg signal fields:
    ``profit_target_status`` (the ``% CAPT`` signal — a real ``captured_pct``
    when a live mark is available, else ``state="unknown"``),
    ``assignment_risk``, ``suggested_action``, ``earnings_in_window``, and the
    §R6 rule-monitor verdict layer (issue #240): ``verdict``,
    ``verdict_label``, ``reasoning``, and ``triggered_rules``.

    ``earnings_lookup`` is an optional callable used to populate
    ``earnings_in_window``. It MUST be cache-hit-only — defaults to a
    sentinel that returns ``None`` so the dashboard never blocks on
    Alpha Vantage in the request path.

    ``option_marks`` is the flat ``{(ticker, type, strike, exp): mid}`` index
    produced by :func:`build_option_mark_index`. It is optional — a missing
    index (or a leg absent from it) degrades that leg's ``profit_target_status``
    to ``state="unknown"``. ``profit_review_pct``, ``dte_review_days``, and
    ``expiration_warning_days`` are the user's ManagementTriggers §R6
    thresholds (``rules.management.*``).

    Returns a list ordered by (dte ASC, ticker ASC) — callers that need
    other orderings should re-sort.
    """
    today = today or market_today()
    if earnings_lookup is None:
        # Defensive default: cache miss-only sentinel. Never trigger network.
        earnings_lookup = lambda _ticker: None  # noqa: E731 — small inline default
    if option_marks is None:
        # Defensive default: no live marks → every leg's % CAPT is unknown.
        option_marks = {}
    legs: list[dict] = []
    for position in positions:
        ticker = position["ticker"]
        position_id = position["id"]
        current_price = quotes_by_ticker.get(ticker)
        for trade in position.get("trades", []):
            if trade.get("trade_type") not in LEG_OPENING_TRADE_TYPES:
                continue
            if trade.get("closed_at"):
                continue
            option_type = TRADE_TYPE_TO_OPTION_TYPE[trade["trade_type"]]
            strike = float(trade["strike"])
            dte = compute_dte(trade["expiration"], today=today)
            moneyness = compute_moneyness(option_type, strike, current_price)
            moneyness_state = moneyness["state"] if moneyness else None
            decision_tag = compute_decision_tag(dte, moneyness_state)
            # Match this leg against the live option-chain mid index. A key
            # absent from the index → current_mid=None → % CAPT "unknown".
            mark_key = (
                ticker,
                option_type,
                round(strike, 4),
                str(trade["expiration"])[:10],
            )
            # The index may be the legacy float-mid map
            # (``build_option_mark_index``) or the richer ``{mid, delta}`` map
            # (``build_option_leg_index``). Normalize both to (mid, delta).
            entry = option_marks.get(mark_key)
            if isinstance(entry, dict):
                current_mid = entry.get("mid")
                current_delta = entry.get("delta")
                delta_source = entry.get("delta_source")
                quote_time_ms = entry.get("quote_time_ms")
            else:
                current_mid = entry
                current_delta = None
                delta_source = None
                quote_time_ms = None
            profit_target_status = build_profit_target_status(
                premium=trade.get("premium"),
                current_mid=current_mid,
                dte=dte,
                profit_review_pct=profit_review_pct,
            )
            distance_pct = moneyness["distance_pct"] if moneyness else None
            assignment_depth = (
                classify_depth(current_delta, distance_pct)
                if moneyness_state == "ITM"
                else "unknown"
            )
            assignment_risk = compute_assignment_risk(
                dte, moneyness_state, depth=assignment_depth
            )
            # §R6 rule-monitor verdict layer (issue #240). Pure — derives the
            # verdict from values already on this leg; no I/O, no DB.
            verdict, verdict_label, reasoning, triggered_rules = evaluate_leg_rules(
                dte=dte,
                moneyness_state=moneyness_state,
                profit_target_status=profit_target_status,
                premium=trade.get("premium"),
                current_mid=current_mid,
                profit_review_pct=profit_review_pct,
                dte_review_days=dte_review_days,
                expiration_warning_days=expiration_warning_days,
                assignment_risk=assignment_risk,
            )
            legs.append(
                {
                    "id": trade["id"],
                    "ticker": ticker,
                    "type": option_type,
                    "strike": strike,
                    "expiration": trade["expiration"],
                    "dte": dte,
                    "moneyness": moneyness,
                    "position_id": position_id,
                    "premium": trade.get("premium"),
                    "quantity": int(trade.get("quantity") or 1),
                    # Raw matched option mid (None when no live mark) — consumed
                    # by the BTC detail endpoint (issue #244). The dashboard
                    # ignores this key, so it cannot regress #240.
                    "current_mid": current_mid,
                    # When that mid was quoted, for the MCP connector.
                    "quote_time_ms": quote_time_ms,
                    # Shared delta interface (issue #318 / #319). `delta` and
                    # `delta_source` are the fields #319's BTC decision math
                    # consumes off this identical leg path; `assignment_depth`
                    # is #318-local metadata behind the risk bucket.
                    "delta": current_delta,
                    "delta_source": delta_source,
                    "assignment_depth": assignment_depth,
                    "profit_target_status": profit_target_status,
                    "assignment_risk": assignment_risk,
                    "suggested_action": compute_suggested_action(decision_tag),
                    "earnings_in_window": compute_earnings_in_window(
                        ticker, dte, earnings_lookup, today=today
                    ),
                    "verdict": verdict,
                    "verdict_label": verdict_label,
                    "reasoning": reasoning,
                    "triggered_rules": triggered_rules,
                    # Coverage severity + dollar economics (#246). Pure —
                    # `shares` is the key on the position dict (a plain dict
                    # here, so `.get`), `quantity` is on the trade dict.
                    **derive_leg_economics(
                        option_type=option_type,
                        position_shares=position.get("shares") or 0,
                        premium=trade.get("premium"),
                        current_mid=current_mid,
                        dte=dte,
                        quantity=trade.get("quantity"),
                    ),
                }
            )
    legs.sort(key=lambda x: (x["dte"], x["ticker"]))
    return legs


def parse_iso_to_utc(value: str | None) -> datetime | None:
    """Best-effort ISO timestamp parser used for activity sort keys.

    Returns a timezone-aware datetime in UTC, or None if parsing fails.
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        from datetime import timezone

        dt = dt.replace(tzinfo=timezone.utc)
    return dt
