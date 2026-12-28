"""Rule-enforcement fixture tests for every wheel scanner rule (issue #506).

Each rule has a control strike that passes and a bad strike that breaks only
that rule. "Only" is proven by scanning the same chain again with just that
rule loosened: the bad strike must then be accepted.

Everything is fixed. The scanner's clock is pinned to ``TODAY``, the option
chain comes from a fake client, and the earnings date is injected, so results
never depend on live market data or the date the suite runs. Requests leave
rule fields unset, so thresholds come from ``DEFAULT_RULES_CONFIG``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.models.schemas import OptionScanRequest
from app.services import options_scanner
from app.services.options_scanner import OptionScanner, PortfolioContext
from app.services.recovery_engine import compute_recovery_paths
from app.services.rules_config import PositionRules

TODAY = date(2026, 1, 15)
CONTROL_DTE = 30


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(TODAY.year, TODAY.month, TODAY.day, 12, 0, tzinfo=tz)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch):
    monkeypatch.setattr(options_scanner, "datetime", _FixedDatetime)


class _FakeSchwabClient:
    """Serves one fixed chain, ignoring the requested dates.

    Returning out-of-window expirations proves the scanner itself filters them.
    """

    def __init__(self, chain: dict) -> None:
        self._chain = chain

    def get_option_chain(self, _ticker, **_kwargs) -> dict:
        return self._chain

    def get_quote(self, _symbol) -> dict:
        return {"lastPrice": 18.5}


def _contract(strike: float, dte: int = CONTROL_DTE, **overrides) -> dict:
    """A contract that passes every rule for its strategy unless overridden."""
    return {
        "dte": dte,
        "strikePrice": strike,
        "bid": 2.95,
        "ask": 3.05,
        "mark": 3.00,
        "delta": 0.25,
        "openInterest": 1000,
        "totalVolume": 100,
        "volatility": 35.0,
        **overrides,
    }


def _put(strike: float = 95.0, dte: int = CONTROL_DTE, **overrides) -> dict:
    return _contract(strike, dte, **{"delta": -0.25, **overrides})


def _call(strike: float = 112.0, dte: int = CONTROL_DTE, **overrides) -> dict:
    return _contract(strike, dte, **overrides)


def _expiration(dte: int) -> str:
    return (TODAY + timedelta(days=dte)).isoformat()


def _scan(strategy, contracts, *, earnings_date=None, portfolio=None, **rules):
    """Scan ``contracts`` with the underlying at $100 and a $100 cost basis.

    Returns ``(accepted, rejected)``: accepted is a set of ``(strike, dte)``,
    rejected maps ``(strike, dte)`` to its ``RejectedStrike``.
    """
    exp_map: dict = {}
    for contract in contracts:
        exp_key = f"{_expiration(contract['dte'])}:{contract['dte']}"
        exp_map.setdefault(exp_key, {})[str(contract["strikePrice"])] = [contract]
    is_call = strategy == "covered_call"
    chain = {
        "underlying": {"last": 100.0},
        "callExpDateMap" if is_call else "putExpDateMap": exp_map,
    }
    request = OptionScanRequest(
        ticker="TEST",
        strategy=strategy,
        cost_basis=100.0 if is_call else None,
        capital_available=None if is_call else 50_000.0,
        **rules,
    )
    scanner = OptionScanner(
        client=_FakeSchwabClient(chain), earnings_lookup=lambda _ticker: earnings_date
    )
    result = scanner.scan(request, portfolio=portfolio)

    def dte_of(expiration: str) -> int:
        return (date.fromisoformat(expiration) - TODAY).days

    accepted = {(r.strike, r.dte) for r in result["recommendations"]}
    rejected = {(r.strike, dte_of(r.expiration)): r for r in result["rejected"]}
    return accepted, rejected


def _scan_puts(contracts, **kwargs):
    return _scan("cash_secured_put", contracts, **kwargs)


def _scan_calls(contracts, **kwargs):
    return _scan("covered_call", contracts, **kwargs)


def _reasons(rejected: dict) -> dict:
    return {key: strike.rejection_reasons for key, strike in rejected.items()}


# --- 1. entry.dte_range (21-45) ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("good_dte", "bad_dte", "loosened"),
    [(21, 20, {"min_dte": 20}), (45, 46, {"max_dte": 46})],
    ids=["too_short", "too_long"],
)
def test_dte_range(good_dte, bad_dte, loosened):
    """An out-of-range expiration is dropped whole, with no per-strike reason."""
    chain = [_put(dte=good_dte), _put(dte=bad_dte)]

    accepted, rejected = _scan_puts(chain)
    assert accepted == {(95.0, good_dte)}
    assert rejected == {}

    accepted, _ = _scan_puts(chain, **loosened)
    assert accepted == {(95.0, good_dte), (95.0, bad_dte)}


# --- 2 and 3. entry.delta_range_csp (0.20-0.30), entry.delta_range_cc (0.20-0.35) ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("good_delta", "bad_delta", "reason", "loosened"),
    [
        (-0.20, -0.19, "delta_out_of_range: |-0.19| not in [0.2, 0.3]", {"min_delta": 0.19}),
        (-0.30, -0.31, "delta_out_of_range: |-0.31| not in [0.2, 0.3]", {"max_delta": 0.31}),
    ],
    ids=["below_min", "above_max"],
)
def test_put_delta_range(good_delta, bad_delta, reason, loosened):
    chain = [_put(95.0, delta=good_delta), _put(94.0, delta=bad_delta)]

    accepted, rejected = _scan_puts(chain)
    assert accepted == {(95.0, CONTROL_DTE)}
    assert _reasons(rejected) == {(94.0, CONTROL_DTE): [reason]}

    _, rejected = _scan_puts(chain, **loosened)
    assert rejected == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("good_delta", "bad_delta", "reason", "loosened"),
    [
        (0.20, 0.19, "delta_out_of_range: |0.19| not in [0.2, 0.35]", {"min_delta": 0.19}),
        (0.35, 0.36, "delta_out_of_range: |0.36| not in [0.2, 0.35]", {"max_delta": 0.36}),
    ],
    ids=["below_min", "above_max"],
)
def test_call_delta_range(good_delta, bad_delta, reason, loosened):
    chain = [_call(112.0, delta=good_delta), _call(113.0, delta=bad_delta)]

    accepted, rejected = _scan_calls(chain)
    assert accepted == {(112.0, CONTROL_DTE)}
    assert _reasons(rejected) == {(113.0, CONTROL_DTE): [reason]}

    _, rejected = _scan_calls(chain, **loosened)
    assert rejected == {}


# --- 4. entry.min_monthly_return_pct (2%) ---


@pytest.mark.unit
def test_min_monthly_return():
    # 30 DTE, so monthly return is premium / strike: 1.90/95 = 2%, 1.80/94 = 1.91%.
    chain = [
        _put(95.0, bid=1.88, ask=1.92, mark=1.90),
        _put(94.0, bid=1.78, ask=1.82, mark=1.80),
    ]

    accepted, rejected = _scan_puts(chain)
    assert accepted == {(95.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (94.0, CONTROL_DTE): ["return_below_target: 1.91% < 2.0%"]
    }

    _, rejected = _scan_puts(chain, min_return_pct=1.9)
    assert rejected == {}


@pytest.mark.unit
def test_min_monthly_return_is_scaled_to_30_days():
    """The same premium passes at 30 DTE and fails at 45 DTE."""
    prices = {"bid": 2.45, "ask": 2.55, "mark": 2.50}  # 2.63% of a $95 strike
    accepted, rejected = _scan_puts([_put(dte=30, **prices), _put(dte=45, **prices)])
    assert accepted == {(95.0, 30)}
    assert _reasons(rejected) == {(95.0, 45): ["return_below_target: 1.75% < 2.0%"]}


# --- 5. entry.earnings_buffer_days (7) ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("good_dte", "bad_dte"),
    [(25, 26), (41, 40)],
    ids=["expires_before_earnings", "expires_after_earnings"],
)
def test_earnings_buffer(good_dte, bad_dte):
    """Earnings on day 33: 8 days clear passes, 7 days is dropped whole."""
    chain = [_put(dte=good_dte), _put(dte=bad_dte)]
    earnings_date = _expiration(33)

    accepted, rejected = _scan_puts(chain, earnings_date=earnings_date)
    assert accepted == {(95.0, good_dte)}
    assert rejected == {}

    accepted, _ = _scan_puts(chain, earnings_date=earnings_date, exclude_earnings_dte=6)
    assert accepted == {(95.0, good_dte), (95.0, bad_dte)}


# --- 6. entry.min_call_distance_pct (10% above cost basis) ---


@pytest.mark.unit
def test_min_call_distance():
    chain = [_call(110.0), _call(109.0)]

    accepted, rejected = _scan_calls(chain)
    assert accepted == {(110.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (109.0, CONTROL_DTE): [
            "fails_10pct_rule: strike 9.0% above basis, requires 10.0% "
            "(strike $109.00, basis $100.00, min strike $110.00)"
        ]
    }

    _, rejected = _scan_calls(chain, min_call_distance_pct=9.0)
    assert rejected == {}


# --- 7. entry.min_call_distance_from_cost_basis_pct (0%: at or above cost basis) ---


@pytest.mark.unit
def test_cost_basis_floor():
    """``below_cost_basis`` fires alone when the floor is the stricter rule.

    A floor no stricter than the distance rule is folded into
    ``fails_10pct_rule`` (#456), so the floor is raised here to isolate it.
    """
    chain = [_call(105.0), _call(104.0)]
    distance_off = {"min_call_distance_pct": 0.0}

    accepted, rejected = _scan_calls(
        chain, min_call_distance_from_cost_basis_pct=5.0, **distance_off
    )
    assert accepted == {(105.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (104.0, CONTROL_DTE): ["below_cost_basis: strike $104.00 < floor $105.00"]
    }

    # Back at the default 0% floor, 104 is above the $100 basis and passes.
    _, rejected = _scan_calls(chain, **distance_off)
    assert rejected == {}


@pytest.mark.unit
def test_strike_below_cost_basis_is_rejected_at_default_floor():
    """With no distance margin, a strike at basis passes and one below fails.

    The reason is ``fails_10pct_rule``, not ``below_cost_basis``: see #456.
    """
    accepted, rejected = _scan_calls(
        [_call(100.0), _call(99.0)], min_call_distance_pct=0.0
    )
    assert accepted == {(100.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (99.0, CONTROL_DTE): [
            "fails_10pct_rule: strike -1.0% above basis, requires 0.0% "
            "(strike $99.00, basis $100.00, min strike $100.00)"
        ]
    }


# --- 8. universe.min_open_interest (500) ---


@pytest.mark.unit
def test_min_open_interest():
    chain = [_put(95.0, openInterest=500), _put(94.0, openInterest=499)]

    accepted, rejected = _scan_puts(chain)
    assert accepted == {(95.0, CONTROL_DTE)}
    assert _reasons(rejected) == {(94.0, CONTROL_DTE): ["low_open_interest: 499 < 500"]}

    _, rejected = _scan_puts(chain, min_open_interest=499)
    assert rejected == {}


# --- 9. universe.max_bid_ask_spread_pct (10% of mid) ---


@pytest.mark.unit
def test_max_bid_ask_spread():
    chain = [
        _put(95.0, bid=2.375, ask=2.625, mark=2.50),  # exactly 10%
        _put(94.0, bid=2.25, ask=2.75, mark=2.50),
    ]

    accepted, rejected = _scan_puts(chain)
    assert accepted == {(95.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (94.0, CONTROL_DTE): ["wide_bid_ask_spread: 20.0% > 10.0%"]
    }

    _, rejected = _scan_puts(chain, max_bid_ask_spread_pct=20.0)
    assert rejected == {}


# --- 10. position.max_ticker_concentration_pct (25%) ---


@pytest.mark.unit
def test_max_ticker_concentration():
    """$15,500 already held: a 95 put lands on 25% of $100k, a 96 put exceeds it."""
    chain = [_put(95.0), _put(96.0)]

    accepted, rejected = _scan_puts(
        chain, portfolio=PortfolioContext(equity=100_000.0, ticker_exposure=15_500.0)
    )
    assert accepted == {(95.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (96.0, CONTROL_DTE): ["exceeds_ticker_concentration: 25.10% > 25.0%"]
    }
    assert rejected[(96.0, CONTROL_DTE)].human_reasons == [
        "One contract would put 25.10% of your account in this ticker — above "
        "your 25.0% concentration limit."
    ]

    _, rejected = _scan_puts(
        chain,
        portfolio=PortfolioContext(
            equity=100_000.0,
            ticker_exposure=15_500.0,
            rules=PositionRules(max_ticker_concentration_pct=26.0),
        ),
    )
    assert rejected == {}


# --- 11. position.sizing_cap_pct (25%) ---


@pytest.mark.unit
def test_sizing_cap():
    """A 95 put is exactly 25% of $38k; a 96 put exceeds it.

    The concentration cap is raised because a single position over 25% of the
    account is also over 25% in its ticker, so both default caps would fire.
    """
    chain = [_put(95.0), _put(96.0)]

    accepted, rejected = _scan_puts(
        chain,
        portfolio=PortfolioContext(
            equity=38_000.0, rules=PositionRules(max_ticker_concentration_pct=50.0)
        ),
    )
    assert accepted == {(95.0, CONTROL_DTE)}
    assert _reasons(rejected) == {
        (96.0, CONTROL_DTE): ["exceeds_sizing_cap: 25.26% > 25.0%"]
    }
    assert rejected[(96.0, CONTROL_DTE)].human_reasons == [
        "One contract would tie up 25.26% of your account — above your 25.0% "
        "per-position sizing cap."
    ]

    _, rejected = _scan_puts(
        chain,
        portfolio=PortfolioContext(
            equity=38_000.0,
            rules=PositionRules(max_ticker_concentration_pct=50.0, sizing_cap_pct=26.0),
        ),
    )
    assert rejected == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("total_capital", "eligibility"),
    [(20_000.0, "eligible"), (19_000.0, "suppressed")],
    ids=["at_cap", "over_cap"],
)
def test_sizing_cap_in_recovery_engine(total_capital, eligibility):
    """Averaging down ties up $5,000: 25% of $20k passes, 26.3% of $19k does not."""
    paths = compute_recovery_paths(
        position={"shares": 100, "adjusted_cost_basis": 3_000.0},
        current_price=20.0,
        target_yield=0.18,
        sizing_cap_pct=PositionRules().sizing_cap_pct,
        total_capital=total_capital,
    )
    by_id = {path["path_id"]: path for path in paths}
    average_down = by_id.pop("average-down")

    assert average_down["eligibility"] == eligibility
    if eligibility == "suppressed":
        assert average_down["suppression_reason"] == (
            "Exceeds your 25% per-position sizing cap (≈ $4,750)."
        )
    # The cap touches only the path that adds capital.
    assert {path["eligibility"] for path in by_id.values()} == {"eligible"}


# --- Position-rule scope ---


@pytest.mark.unit
def test_oversized_put_reports_both_position_rules_at_defaults():
    _, rejected = _scan_puts([_put(95.0)], portfolio=PortfolioContext(equity=19_000.0))
    assert _reasons(rejected) == {
        (95.0, CONTROL_DTE): [
            "exceeds_ticker_concentration: 50.00% > 25.0%",
            "exceeds_sizing_cap: 50.00% > 25.0%",
        ]
    }


@pytest.mark.unit
def test_position_rules_are_skipped_without_portfolio():
    """Callers that pass no portfolio keep the pre-#506 behavior."""
    accepted, rejected = _scan_puts([_put(95.0)])
    assert accepted == {(95.0, CONTROL_DTE)}
    assert rejected == {}


@pytest.mark.unit
def test_position_rules_do_not_apply_to_covered_calls():
    """A call on shares already held adds no exposure, even when over the cap."""
    accepted, rejected = _scan_calls(
        [_call()], portfolio=PortfolioContext(equity=20_000.0, ticker_exposure=10_000.0)
    )
    assert accepted == {(112.0, CONTROL_DTE)}
    assert rejected == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    "figures",
    [{"equity": 0.0}, {"equity": -1.0}, {"equity": 1.0, "ticker_exposure": -1.0}],
)
def test_portfolio_context_rejects_unusable_figures(figures):
    with pytest.raises(ValueError):
        PortfolioContext(**figures)
