"""The MCP tools end to end: shapes, side-effect guarantees, logs, watchlist (issue #480)."""

import hashlib
import logging
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import jwt
import pytest

from app.config import settings
from app.mcp_server import data
from app.models.database import AppSetting, Position, Trade, WatchlistTicker
from app.services import alpha_vantage_client, schwab_account_value, schwab_auth, schwab_client
from app.services.dashboard import QuoteView, _build_position_rows
from app.services.journal_sync import run_sync
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError
from app.services.schwab_client import SchwabClient, SchwabClientError

from . import mcp_helpers as h

REAL_GET_ACCOUNTS = SchwabClient.get_accounts
REAL_GET_OPTION_CHAIN = SchwabClient.get_option_chain

READ_ONLY_TOOLS = {
    "get_positions": {},
    "get_open_options": {},
    "get_cash": {},
    "get_trade_history": {},
    "scan_option_chain": {"tickers": ["F"]},
    "get_rules": {},
    "get_watchlist": {},
    "get_connection_status": {},
    "get_health_status": {},
    "get_realized_pnl": {},
}
WRITE_TOOLS = {
    # ``set_rules`` runs the same code path as the web Settings page PUT; the
    # dry-run flag keeps each call effect-free so this fixture row can be
    # reused by the shape tests that iterate over every tool.
    "set_rules": {"updates": {"entry.min_monthly_return_pct": 2.0}, "dry_run": True},
    "add_to_watchlist": {"ticker": "TSLA"},
    "remove_from_watchlist": {"ticker": "F"},
}
TOOLS = {**READ_ONLY_TOOLS, **WRITE_TOOLS}


@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    monkeypatch.setattr(SchwabClient, "get_quote", h.fake_quote)
    monkeypatch.setattr(SchwabClient, "get_option_chain", h.fake_chain)
    monkeypatch.setattr(SchwabClient, "get_accounts", h.fake_accounts)
    monkeypatch.setattr(SchwabClient, "get_account_numbers", h.fake_account_numbers)
    monkeypatch.setattr(SchwabClient, "get_transactions", h.fake_transactions)
    monkeypatch.setattr(SchwabClient, "get_account_positions", h.seeded_positions)
    with h.mcp_app(tmp_path, monkeypatch) as (client, sessions):
        # ``set_rules`` requires ``rules:write`` and the watchlist add/remove
        # tools require ``watchlist:write`` — the shared tool fixture therefore
        # issues a token with both so every tool in TOOLS can be exercised
        # through it. Tests that need to confirm a read-only token
        # is refused mint their own token with ``h.issue(..., scope=...)``.
        token = h.issue(
            sessions, scope="regress:read rules:write watchlist:write"
        ).access_token

        def call(name, **arguments):
            return h.call_tool(client, token, name, **arguments)

        call.client, call.sessions, call.token = client, sessions, token
        yield call


def _nulls_without_reason(value, path="") -> list[str]:
    """Find every null whose object has no matching ``null_reasons`` entry."""
    if isinstance(value, list):
        return [p for i, item in enumerate(value) for p in _nulls_without_reason(item, f"{path}[{i}]")]
    if not isinstance(value, dict):
        return []
    reasons = value.get("null_reasons", {})
    missing = []
    for key, item in value.items():
        if key == "rules":
            continue  # covered by its own test: reasons are keyed by dotted path
        if item is None and not reasons.get(key):
            missing.append(f"{path}.{key}")
        missing += _nulls_without_reason(item, f"{path}.{key}")
    return missing


@pytest.mark.integration
def test_all_tools_listed_with_matching_side_effect_hints(mcp):
    tools = h.rpc(mcp.client, "tools/list", token=mcp.token).json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == set(TOOLS)
    for tool in tools:
        hints = tool["annotations"]
        if tool["name"] in READ_ONLY_TOOLS:
            assert hints["readOnlyHint"] is True, tool["name"]
        else:
            assert hints["readOnlyHint"] is False, tool["name"]
        # Every write tool here is reversible, so none is "destructive" in
        # the MCP sense (which marks irreversible side effects).
        assert hints["destructiveHint"] is False, tool["name"]
        assert tool["outputSchema"]


@pytest.mark.integration
@pytest.mark.parametrize("seeded", [True, False])
@pytest.mark.parametrize("name", TOOLS)
def test_each_tool_response_shape(mcp, name, seeded):
    if seeded:
        h.seed(mcp.sessions)
    elif name in WRITE_TOOLS:
        pytest.skip("write tools need a seeded watchlist / Schwab token")
    result = mcp(name, **TOOLS[name])
    assert not result.get("isError"), result
    body = result["structuredContent"]
    assert body["as_of"]
    assert body["source"]
    assert _nulls_without_reason(body) == []


@pytest.mark.integration
def test_positions_values(mcp):
    h.seed(mcp.sessions)
    aapl, ford = mcp("get_positions")["structuredContent"]["positions"]
    assert (aapl["ticker"], aapl["shares"], aapl["last_price"]) == ("AAPL", 100, 160.0)
    assert aapl["premiums_collected"] == 300.0
    assert aapl["adjusted_cost_basis"] == 14700.0
    assert aapl["current_shares_adjusted_basis"] == 14700.0
    assert ford["null_reasons"]["current_shares_adjusted_basis"].startswith("no_shares")
    assert (ford["ticker"], ford["last_price"]) == ("F", 13.0)


@pytest.mark.integration
def test_open_options_values(mcp):
    h.seed(mcp.sessions)
    options = mcp("get_open_options")["structuredContent"]["options"]
    put = next(option for option in options if option["ticker"] == "F")
    assert (put["put_or_call"], put["strike"], put["contracts"]) == ("put", 12.0, 2)
    assert put["premium_received_total"] == 100.0
    assert put["current_price"] == 0.25
    assert put["percent_of_max_profit_captured"] == 50.0


def _priced_items(mcp) -> dict[str, dict]:
    return {
        "get_positions": mcp("get_positions")["structuredContent"]["positions"][1],
        "get_open_options": next(
            option
            for option in mcp("get_open_options")["structuredContent"]["options"]
            if option["ticker"] == "F"
        ),
        "scan_option_chain": mcp("scan_option_chain", tickers=["F"])["structuredContent"][
            "results"
        ][0],
    }


@pytest.mark.integration
def test_new_quotes_carry_time_age_and_status(mcp):
    h.seed(mcp.sessions)
    for name, item in _priced_items(mcp).items():
        assert item["price_status"] in ("live", "last_session"), name
        assert 0 <= item["quote_age_minutes"] <= 3, name


@pytest.mark.integration
def test_old_quotes_are_returned_as_stale_and_match_the_dashboard(mcp, monkeypatch):
    h.seed(mcp.sessions)
    # Older than the latest session at any hour of any week.
    old = h.ms_ago(days=10)
    real_chain = h.fake_chain

    def old_chain(*args, **kwargs):
        chain = real_chain(*args, **kwargs)
        chain["underlying"]["quoteTime"] = old
        for exp_map in (chain["callExpDateMap"], chain["putExpDateMap"]):
            for strikes in exp_map.values():
                for contracts in strikes.values():
                    contracts[0]["quoteTimeInLong"] = old
        return chain

    monkeypatch.setattr(
        SchwabClient, "get_quote", lambda *_: {"lastPrice": 13.0, "quoteTime": old}
    )
    monkeypatch.setattr(SchwabClient, "get_option_chain", old_chain)
    items = _priced_items(mcp)
    assert items["get_positions"]["last_price"] == 13.0
    assert items["get_open_options"]["current_price"] == 0.25
    assert items["scan_option_chain"]["current_price"] == 13.0
    for name, item in items.items():
        assert item["price_status"] == "stale", name
        assert item["quote_age_minutes"] == pytest.approx(10 * 24 * 60, abs=2), name

    view = QuoteView(last=13.0, quote_time_ms=old)
    position = {
        "id": "p2", "ticker": "F", "shares": 0, "strategy": "csp",
        "adjusted_cost_basis": 0.0, "broker_cost_basis": 0.0,
    }
    (row,) = _build_position_rows([position], {"F": 13.0}, [], rich_quotes={"F": view})
    assert row["price_status"] == items["get_positions"]["price_status"]
    assert row["quote_fetched_at"] == items["get_positions"]["last_price_as_of"]


@pytest.mark.integration
def test_prices_without_a_quote_time_are_kept(mcp, monkeypatch):
    h.seed(mcp.sessions)
    real_chain = h.fake_chain

    def untimed_chain(*args, **kwargs):
        chain = real_chain(*args, **kwargs)
        del chain["underlying"]["quoteTime"]
        for strikes in chain["putExpDateMap"].values():
            for contracts in strikes.values():
                del contracts[0]["quoteTimeInLong"]
        return chain

    monkeypatch.setattr(SchwabClient, "get_quote", lambda *_: {"lastPrice": 13.0})
    monkeypatch.setattr(SchwabClient, "get_option_chain", untimed_chain)
    for name, item in _priced_items(mcp).items():
        assert item.get("last_price", item.get("current_price")) is not None, name
        assert item["price_status"] is None, name
        assert item["null_reasons"]["price_status"].startswith("quote_time_missing"), name


@pytest.mark.integration
def test_open_option_chain_failure_and_expiry(mcp, monkeypatch):
    h.seed(mcp.sessions)
    with mcp.sessions() as db:
        db.get(Trade, "t1").expiration = h.day(-3)
        db.commit()

    def fail(*_args, **_kwargs):
        raise SchwabClientError("boom")

    monkeypatch.setattr(SchwabClient, "get_option_chain", fail)
    options = mcp("get_open_options")["structuredContent"]["options"]
    reasons = {
        o["ticker"]: o["null_reasons"]["current_price"].split(":")[0]
        for o in options
        if o["source"] == "journal"
    }
    assert reasons == {"AAPL": "expired", "F": "chain_unavailable"}


@pytest.mark.integration
def test_cash_values(mcp):
    h.seed(mcp.sessions)
    cash = mcp("get_cash")["structuredContent"]
    assert cash["total_cash_balance"] == 10000.0
    assert cash["total_cash_securing_puts"] == 2400.0
    assert cash["total_free_cash"] == 7600.0
    (account,) = cash["accounts"]
    assert (account["account"], account["cash_balance"]) == ("Account 1", 10000.0)
    assert (account["cash_securing_puts"], account["free_cash"]) == (2400.0, 7600.0)
    assert cash["cash_securing_puts_source"] == "schwab_positions"


@pytest.mark.integration
def test_cash_is_read_live_and_not_saved(mcp, monkeypatch):
    h.seed(mcp.sessions)
    calls = []

    def accounts(client):
        calls.append(1)
        return h.fake_accounts(client)

    monkeypatch.setattr(SchwabClient, "get_accounts", accounts)
    mcp("get_cash")
    mcp("get_cash")
    assert len(calls) == 2
    assert schwab_account_value._cache == {}
    with mcp.sessions() as db:
        rows = db.query(AppSetting).filter(AppSetting.key.like("schwab_account_value%"))
        assert rows.count() == 0


@pytest.mark.integration
def test_cash_missing_for_one_account_makes_totals_null(mcp, monkeypatch):
    h.seed(mcp.sessions)
    extra = {"securitiesAccount": {"accountNumber": "1", "type": "CASH"}}
    monkeypatch.setattr(SchwabClient, "get_accounts", lambda c: [*h.fake_accounts(c), extra])
    cash = mcp("get_cash")["structuredContent"]
    assert [a["cash_balance"] for a in cash["accounts"]] == [10000.0, None]
    assert cash["total_cash_balance"] is None
    assert cash["total_free_cash"] is None


@pytest.mark.integration
def test_cash_failure_is_null_and_logs_no_response_body(mcp, monkeypatch, caplog):
    h.seed(mcp.sessions)
    monkeypatch.setattr(SchwabClient, "get_accounts", REAL_GET_ACCOUNTS)

    def bad_request(url, **_kwargs):
        body = {"accountNumber": h.ACCOUNT_NUMBER}
        return httpx.Response(400, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(schwab_client.httpx, "get", bad_request)
    cash = mcp("get_cash")["structuredContent"]
    assert cash["total_free_cash"] is None
    assert cash["null_reasons"]["total_free_cash"].startswith("balances_unavailable")
    assert cash["total_cash_securing_puts"] == 2400.0
    assert h.ACCOUNT_NUMBER not in caplog.text


@pytest.mark.integration
def test_trade_history_filters(mcp):
    h.seed(mcp.sessions)

    def types(**arguments):
        trades = mcp("get_trade_history", **arguments)["structuredContent"]["trades"]
        return [(t["ticker"], t["trade_type"], t["status"]) for t in trades]

    assert len(types()) == 4
    # t3 opened before this range but was rolled inside it.
    assert types(start_date=h.day(-35), end_date=h.day(-25)) == [("AAPL", "sell_call", "rolled")]
    assert types(status="rolled") == [("AAPL", "sell_call", "rolled")]
    backwards = mcp("get_trade_history", start_date=h.day(0), end_date=h.day(-5))
    assert backwards["isError"]


@pytest.mark.integration
def test_scan_values(mcp):
    h.seed(mcp.sessions)
    body = mcp(
        "scan_option_chain", tickers=["f", "TSLA"], min_monthly_return_percent=1, max_delta=0.4
    )["structuredContent"]
    ford, tesla = body["results"]
    assert ford["status"] == "scanned"
    assert ford["candidates"][0]["strike"] == 12.0
    assert ford["candidates"][0]["return_percent"] == pytest.approx(2.0833)
    assert body["filters"]["entry.delta_range_csp.max"] == 0.4
    assert tesla["status"] == "not_scanned"
    assert tesla["null_reasons"]["current_price"].startswith("not_on_watchlist")

    strict = mcp("scan_option_chain", tickers=["F"], min_open_interest=9999)
    (ford,) = strict["structuredContent"]["results"]
    assert ford["candidates"] == []
    assert ford["rejection_counts"] == {"low_open_interest": 1}


@pytest.mark.integration
def test_scan_covered_call_uses_held_basis(mcp):
    h.seed(mcp.sessions)
    body = mcp(
        "scan_option_chain", tickers=["AAPL", "F"], strategy="covered_call", min_monthly_return_percent=0
    )["structuredContent"]
    apple, ford = body["results"]
    assert apple["candidates"][0]["strike"] == 170.0
    # F is on the watchlist and has an open put, but no shares.
    assert ford["null_reasons"]["current_price"].startswith("not_held")


def _hold(mcp, *holdings):
    """Add open positions as ``(ticker, shares)``, each share costing $10."""
    with mcp.sessions() as db:
        db.add_all(
            Position(
                id=f"h{index}", ticker=ticker, shares=shares, broker_cost_basis=shares * 10.0,
                strategy="wheel", opened_at=h.iso(days=-60),
            )
            for index, (ticker, shares) in enumerate(holdings)
        )
        db.commit()


def _scan_calls(mcp, **arguments):
    result = mcp("scan_option_chain", strategy="covered_call", **arguments)
    assert not result.get("isError"), result
    body = result["structuredContent"]
    assert _nulls_without_reason(body) == []
    return body, {item["ticker"]: item for item in body["results"]}


@pytest.mark.integration
@pytest.mark.parametrize("arguments", [{}, {"tickers": []}, {"tickers": None}])
def test_covered_calls_scan_everything_held_off_the_watchlist(mcp, arguments):
    h.seed(mcp.sessions)
    _hold(mcp, ("BB", 100), ("PLUG", 60), ("PLUG", 60), ("SOFI", 50))
    body, results = _scan_calls(mcp, **arguments)
    assert {ticker: item["scan_reason"] for ticker, item in results.items()} == {
        "AAPL": "held_shares: 100 shares held",
        "BB": "held_shares: 100 shares held",
        "PLUG": "held_shares: 120 shares held",
    }
    assert {item["status"] for item in results.values()} == {"scanned"}
    assert results["BB"]["cost_basis_per_share"] == 10.0
    assert "the watchlist is only for put candidates" in body["notes"][0]
    assert "watchlist" not in body["source"]


@pytest.mark.integration
def test_covered_calls_for_named_tickers_need_100_shares(mcp):
    h.seed(mcp.sessions)
    _hold(mcp, ("BB", 100), ("SOFI", 50))
    _body, results = _scan_calls(mcp, tickers=["bb", "SOFI", "TSLA"])
    assert (results["BB"]["status"], results["SOFI"]["status"]) == ("scanned", "not_scanned")
    assert results["SOFI"]["scan_reason"] is None
    assert results["SOFI"]["null_reasons"]["scan_reason"] == (
        "insufficient_shares: you hold 50 shares; a covered call needs 100."
    )
    assert results["TSLA"]["null_reasons"]["current_price"].startswith("not_held")


@pytest.mark.integration
def test_covered_calls_stop_at_the_scan_limit_and_say_so(mcp, monkeypatch):
    monkeypatch.setattr(data, "MAX_SCAN_TICKERS", 2)
    h.seed(mcp.sessions)
    _hold(mcp, ("SOFI", 100), ("BB", 100))
    body, results = _scan_calls(mcp)
    assert list(results) == ["AAPL", "BB"]
    assert "Only the first 2 alphabetically were scanned" in body["notes"][1]
    assert "SOFI" in body["notes"][1]


@pytest.mark.integration
def test_covered_calls_with_nothing_held(mcp):
    body, results = _scan_calls(mcp)
    assert results == {}
    assert "nothing was scanned" in body["notes"][1]


@pytest.mark.integration
def test_puts_still_need_tickers_on_the_watchlist(mcp):
    h.seed(mcp.sessions)
    _hold(mcp, ("BB", 100))
    body = mcp("scan_option_chain", tickers=["F", "BB"])["structuredContent"]
    ford, blackberry = body["results"]
    assert (ford["status"], ford["scan_reason"]) == ("scanned", "watchlist")
    assert blackberry["null_reasons"]["scan_reason"].startswith("not_on_watchlist")
    missing = mcp("scan_option_chain")
    assert missing["isError"]
    assert "Give at least one ticker" in missing["content"][0]["text"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "arguments",
    [
        {"tickers": []},
        {"tickers": ["F"] * 21},
        {"tickers": ["../etc"]},
        {"tickers": ["F"], "min_delta": 0.9, "max_delta": 0.1},
    ],
)
def test_scan_rejects_bad_input(mcp, arguments):
    assert mcp("scan_option_chain", **arguments)["isError"]


@pytest.mark.integration
def test_scanner_rate_limited(mcp, monkeypatch):
    h.seed(mcp.sessions)
    monkeypatch.setattr(settings, "mcp_scan_calls_per_minute", 2)
    for _ in range(2):
        assert not mcp("scan_option_chain", tickers=["F"]).get("isError")
    blocked = mcp("scan_option_chain", tickers=["F"])
    assert blocked["isError"]
    assert "Scan limit reached" in blocked["content"][0]["text"]
    assert not mcp("get_rules").get("isError")


@pytest.mark.integration
def test_rules_are_current(mcp):
    before = mcp("get_rules")["structuredContent"]
    with mcp.sessions() as db:
        db.add(AppSetting(key="rules_config", value='{"entry": {"earnings_buffer_days": 9}}'))
        db.commit()
    after = mcp("get_rules")["structuredContent"]
    assert before["rules"]["entry"]["earnings_buffer_days"] != 9
    assert after["rules"]["entry"]["earnings_buffer_days"] == 9
    for group, fields in after["rules"].items():
        for name, value in fields.items() if isinstance(fields, dict) else ():
            assert value is not None or f"rules.{group}.{name}" in after["null_reasons"]


# --- Read-only guarantees ---


@pytest.mark.integration
def test_read_only_tools_make_no_db_writes(mcp):
    h.seed(mcp.sessions)
    with mcp.sessions() as db:
        # An old rules row, which the app would normally migrate and save on read.
        db.add(
            AppSetting(key="rules_config", value='{"position": {"sizing_cap_dollars": 5000}}')
        )
        db.commit()

    def snapshot():
        with mcp.sessions() as db:
            dump = "\n".join(db.connection().connection.driver_connection.iterdump())
        return hashlib.sha256(dump.encode()).hexdigest()

    before = snapshot()
    # Only read-only tools here — the write tools (set_rules, add_to_watchlist,
    # remove_from_watchlist) have their own dedicated tests below.
    for name, arguments in READ_ONLY_TOOLS.items():
        assert not mcp(name, **arguments).get("isError"), name
    assert snapshot() == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "name", ["get_positions", "get_open_options", "get_cash", "scan_option_chain"]
)
def test_expired_schwab_token_is_refreshed_and_nothing_else_changes(mcp, monkeypatch, name):
    h.seed(mcp.sessions, token_minutes=-1)
    monkeypatch.setattr(settings, "schwab_app_key", "key")
    monkeypatch.setattr(settings, "schwab_app_secret", "secret")
    posts = []

    def refresh(url, **kwargs):
        posts.append(url)
        body = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 1800}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(schwab_auth.httpx, "post", refresh)

    def snapshot():
        with mcp.sessions() as db:
            dump = list(db.connection().connection.driver_connection.iterdump())
            saved = {row.key: row.value for row in db.query(AppSetting)}
        return [line for line in dump if "'schwab_access_" not in line
                and "'schwab_refresh_" not in line], saved

    before, _ = snapshot()
    result = mcp(name, **TOOLS[name])
    after, saved = snapshot()

    # No null_reason naming a schwab failure mode; the schwab_connection block
    # is an expected successful-response field and is excluded.
    rendered = str(result["structuredContent"])
    for failure in ("schwab_not_connected", "schwab_sign_in_expired", "schwab_refresh_failed"):
        assert failure not in rendered
    assert "new-access" not in str(result)
    assert posts == [schwab_auth.SCHWAB_TOKEN_URL]
    assert saved["schwab_access_token"] == "new-access"
    assert after == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "code, reason",
    [
        (SchwabAuthCode.TOKEN_MISSING, "schwab_not_connected"),
        (SchwabAuthCode.TOKEN_EXPIRED, "schwab_sign_in_expired"),
        (SchwabAuthCode.REFRESH_FAILED_401, "schwab_sign_in_expired"),
        (SchwabAuthCode.NETWORK_ERROR, "schwab_refresh_failed"),
    ],
)
def test_failed_schwab_refresh_gives_null_with_reason(mcp, monkeypatch, code, reason):
    h.seed(mcp.sessions, token_minutes=-1)

    def fail(_self, _db):
        raise SchwabAuthError("detail", code=code)

    monkeypatch.setattr(schwab_auth.SchwabTokenManager, "_refresh_tokens", fail)
    position = mcp("get_positions")["structuredContent"]["positions"][0]
    option = mcp("get_open_options")["structuredContent"]["options"][0]
    scan = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"][0]
    for item, field in ((position, "last_price"), (option, "current_price"), (scan, "current_price")):
        assert item[field] is None
        assert item["null_reasons"][field].startswith(reason)


@pytest.mark.integration
def test_no_account_numbers_or_tokens_returned_or_logged(mcp, caplog):
    h.seed(mcp.sessions)
    with mcp.sessions() as db:
        # The one rule that can name an account.
        rule = f'{{"position": {{"sizing_cap_account": "****{h.ACCOUNT_NUMBER[-4:]}"}}}}'
        db.add(AppSetting(key="rules_config", value=rule))
        db.commit()
    hidden = mcp("get_rules")["structuredContent"]["null_reasons"]
    assert hidden["rules.position.sizing_cap_account"].startswith("hidden")
    caplog.set_level(logging.DEBUG)
    output = "".join(str(mcp(name, **arguments)) for name, arguments in READ_ONLY_TOOLS.items())
    logged = "\n".join(str(vars(record)) for record in caplog.records)
    for secret in (h.ACCOUNT_NUMBER[-4:], h.SCHWAB_TOKEN, "schwab-secret-refresh", "gh-secret"):
        assert secret not in output
    for secret in (h.ACCOUNT_NUMBER[-4:], h.SCHWAB_TOKEN, "schwab-secret-refresh", mcp.token):
        assert secret not in logged


@pytest.mark.integration
def test_tool_log_has_name_and_time_only(mcp, caplog):
    h.seed(mcp.sessions)
    caplog.set_level(logging.INFO)
    mcp("scan_option_chain", tickers=["F"])
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "mcp.tool_call"]
    standard = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "request_id"}
    assert set(vars(record)) - standard == {"event", "tool"}
    assert record.tool == "scan_option_chain"
    assert record.getMessage() == "mcp.tool_call"


@pytest.mark.integration
def test_internal_errors_are_generic(mcp, monkeypatch):
    def boom(_db):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(data, "get_rules", boom)
    result = mcp("get_rules")
    assert result["isError"]
    assert "secret detail" not in str(result)


def _save_rules(mcp, value):
    with mcp.sessions() as db:
        db.add(AppSetting(key="rules_config", value=value))
        db.commit()


@pytest.mark.integration
def test_covered_call_scan_uses_the_saved_call_distance(mcp):
    h.seed(mcp.sessions)

    def scan():
        body = mcp(
            "scan_option_chain", tickers=["AAPL"], strategy="covered_call",
            min_monthly_return_percent=0,
        )["structuredContent"]
        return body["filters"]["entry.min_call_distance_pct"], body["results"][0]

    # AAPL's one call is at $170, 13.3% above its $150 broker basis.
    distance, result = scan()
    assert (distance, len(result["candidates"])) == (10.0, 1)
    assert result["cost_basis_per_share"] == 150.0

    _save_rules(mcp, '{"entry": {"min_call_distance_pct": 15}}')
    distance, result = scan()
    assert (distance, result["candidates"]) == (15.0, [])
    assert result["rejection_counts"] == {"below_min_call_distance": 1}


@pytest.mark.integration
@pytest.mark.parametrize("strategy", ["cash_secured_put", "covered_call"])
def test_get_rules_lists_every_rule_a_scan_applies(mcp, strategy):
    h.seed(mcp.sessions)
    scan = mcp("scan_option_chain", tickers=["F"], strategy=strategy)["structuredContent"]
    rules = mcp("get_rules")["structuredContent"]
    for name, applied in scan["filters"].items():
        saved = rules["rules"]
        for part in name.split("."):
            saved = saved[part]
        assert saved == applied, name
    assert {check.split(":")[0] for check in rules["built_in_scan_checks"]} == {
        "watchlist", "itm_put", "zero_bid",
    }


@pytest.mark.integration
def test_iv_rank_is_reported_as_not_applied(mcp):
    h.seed(mcp.sessions)
    scan = mcp("scan_option_chain", tickers=["F"])["structuredContent"]
    rules = mcp("get_rules")["structuredContent"]
    assert "no source for IV rank" in scan["rules_not_applied"]["universe.min_iv_rank"]
    assert rules["rules_not_applied"] == scan["rules_not_applied"]
    assert "universe.min_iv_rank" not in scan["filters"]


@pytest.mark.integration
def test_scan_fetches_a_missing_earnings_date_without_saving_it(mcp, monkeypatch):
    h.seed(mcp.sessions)
    monkeypatch.setattr(alpha_vantage_client, "get_alpha_vantage_api_key", lambda: "key")
    csv = h.calendar_csv({"F": h.day(25)})
    response = Mock(status_code=200, text=csv, headers={"content-type": "text/csv"})
    fetch = Mock(return_value=response)
    monkeypatch.setattr(alpha_vantage_client.requests, "get", fetch)

    for _ in range(2):
        body = mcp("scan_option_chain", tickers=["F"])["structuredContent"]
        assert body["results"][0]["next_earnings_date"] == h.day(25)
    fetch.assert_called_once()
    with mcp.sessions() as db:
        saved = [key for (key,) in db.query(AppSetting.key)]
    assert not [key for key in saved if key.startswith("av_")]


@pytest.mark.integration
def test_scan_ignores_an_empty_answer_saved_under_the_old_cache_key(mcp, monkeypatch):
    h.seed(mcp.sessions)
    with mcp.sessions() as db:
        db.add(AppSetting(key="av_earnings:F", value=f"{h.iso()}|"))
        db.commit()
    monkeypatch.setattr(alpha_vantage_client, "get_alpha_vantage_api_key", lambda: "key")
    response = Mock(text=h.calendar_csv({"F": h.day(25)}), headers={})
    monkeypatch.setattr(alpha_vantage_client.requests, "get", Mock(return_value=response))
    (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
    assert ford["next_earnings_date"] == h.day(25)


@pytest.mark.integration
@pytest.mark.parametrize(
    "key,fetch,reason",
    [
        ("", {}, "no_api_key"),
        ("key", {"side_effect": httpx.ConnectError("down")}, "lookup_failed: network error ConnectError"),
        (
            "key",
            {
                "return_value": Mock(
                    text="symbol,name,reportDate\nI,n,f", headers={"content-type": "application/x-download"}
                )
            },
            "lookup_failed: Alpha Vantage refused the request",
        ),
        (
            "key",
            {"return_value": Mock(text=h.calendar_csv({}), headers={"content-type": "text/csv"})},
            "none_scheduled",
        ),
    ],
)
def test_scan_says_why_there_is_no_earnings_date(mcp, monkeypatch, key, fetch, reason):
    h.seed(mcp.sessions)
    monkeypatch.setattr(alpha_vantage_client, "get_alpha_vantage_api_key", lambda: key)
    monkeypatch.setattr(alpha_vantage_client.requests, "get", Mock(**fetch))
    (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
    assert ford["status"] == "scanned"
    assert ford["null_reasons"]["next_earnings_date"].startswith(reason)
    assert ford["next_earnings_date_status"] == "unknown"


def _fake_sources(monkeypatch, calendar: str | Exception, reported=(), nasdaq: str | None = None):
    """Answer Alpha Vantage's calendar and EARNINGS (``reported`` dates), and Nasdaq."""

    def get(url, params=None, **_kwargs):
        if "nasdaq.com" in url:
            if nasdaq is None:
                return Mock(status_code=403)
            return Mock(status_code=200, json=lambda: {"data": {"reportText": nasdaq}})
        if params["function"] == "EARNINGS_CALENDAR":
            if isinstance(calendar, Exception):
                raise calendar
            return Mock(text=calendar, headers={"content-type": "application/x-download"})
        rows = [{"reportedDate": day} for day in reported]
        return Mock(json=lambda: {"quarterlyEarnings": rows})

    fetch = Mock(side_effect=get)
    monkeypatch.setattr(alpha_vantage_client, "get_alpha_vantage_api_key", lambda: "av-secret")
    monkeypatch.setattr(alpha_vantage_client.requests, "get", fetch)
    return fetch


def _alpha_vantage_calls(fetch) -> list[str]:
    params = [call.kwargs.get("params") for call in fetch.call_args_list]
    return [each["function"] for each in params if each]


@pytest.mark.integration
def test_scan_estimates_earnings_when_the_calendar_and_nasdaq_fail(mcp, monkeypatch):
    h.seed(mcp.sessions)
    # 364 days after the oldest report is day 32, two days after the only expiration.
    reported = [h.day(offset) for offset in (-332, -241, -150, -59)]
    fetch = _fake_sources(monkeypatch, TimeoutError(), reported)
    (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
    assert ford["next_earnings_date"] == h.day(32)
    assert ford["next_earnings_date_status"] == "estimated"
    assert ford["next_earnings_date_source"] == "projected_from_history"
    assert "same quarter last year + 364 days" in ford["next_earnings_date_note"]
    assert ford["null_reasons"]["next_earnings_date"] == (
        "lookup_failed: network error TimeoutError. Nasdaq: lookup_failed: HTTP 403. "
        "The date shown is from: Alpha Vantage report history."
    )
    assert ford["candidates"] == []
    assert ford["expirations_near_earnings"] == [h.day(30)]

    mcp("scan_option_chain", tickers=["F"])
    assert _alpha_vantage_calls(fetch).count("EARNINGS") == 1  # kept in memory
    with mcp.sessions() as db:
        assert not [key for (key,) in db.query(AppSetting.key) if key.startswith("av_")]


@pytest.mark.integration
@pytest.mark.parametrize("wording, status", [("estimated", "estimated"), ("expected*", "confirmed")])
def test_scan_uses_nasdaq_when_alpha_vantage_refuses(mcp, monkeypatch, caplog, wording, status):
    h.seed(mcp.sessions)
    day = datetime.fromisoformat(h.day(34))
    refusal = '{"Information": "Your API key av-secret: the rate limit is 25 requests per day"}'
    fetch = _fake_sources(
        monkeypatch, refusal, nasdaq=f"Ford is {wording} to report earnings on  {day:%m/%d/%Y}."
    )
    for _ in range(2):
        response = mcp("scan_option_chain", tickers=["F"])
    (ford,) = response["structuredContent"]["results"]
    assert _nulls_without_reason(ford) == []
    assert (
        ford["next_earnings_date"],
        ford["next_earnings_date_status"],
        ford["next_earnings_date_source"],
        ford["earnings_sources_tried"],
    ) == (h.day(34), status, "nasdaq", ["alpha_vantage_calendar", "nasdaq"])
    # Day 30 is within 7 days of the report, whatever the source of the date.
    assert (ford["candidates"], ford["expirations_near_earnings"]) == ([], [h.day(30)])
    assert ford["null_reasons"]["next_earnings_date"] == (
        "lookup_failed: Alpha Vantage refused the request (rate_limited). "
        "The date shown is from: Nasdaq."
    )
    assert _alpha_vantage_calls(fetch) == ["EARNINGS_CALENDAR"]  # the second scan backed off
    assert "av-secret" not in str(response) + caplog.text


@pytest.mark.integration
@pytest.mark.parametrize("works", [True, False])
def test_scanning_seven_tickers_asks_for_the_calendar_once(mcp, monkeypatch, caplog, works):
    h.seed(mcp.sessions)
    tickers = ["F", "AAL", "VALE", "HBAN", "T", "SOFI", "NOK"]
    with mcp.sessions() as db:
        db.add_all(WatchlistTicker(ticker=t, added_at=h.iso()) for t in tickers[1:])
        db.commit()
    calendar = h.calendar_csv({ticker: h.day(60) for ticker in tickers})
    fetch = _fake_sources(monkeypatch, calendar if works else "symbol,reportDate\nI,n")
    with caplog.at_level("DEBUG", logger="app.mcp_server.data"):
        results = mcp("scan_option_chain", tickers=tickers)["structuredContent"]["results"]
    assert {r["status"] for r in results} == {"scanned"}
    assert {r["next_earnings_date"] for r in results} == {h.day(60) if works else None}
    assert _alpha_vantage_calls(fetch) == ["EARNINGS_CALENDAR"]
    assert "Alpha Vantage HTTP calls in this scan: 1" in caplog.text
    if works:
        fetch.assert_called_once()
    else:
        assert all(_nulls_without_reason(r) == [] for r in results)


@pytest.mark.integration
def test_scan_confirmed_and_overridden_earnings_dates(mcp, overrides, monkeypatch):
    h.seed(mcp.sessions)
    _fake_sources(monkeypatch, h.calendar_csv({"F": h.day(60)}))

    def scan():
        (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
        assert _nulls_without_reason(ford) == []
        assert "next_earnings_date" not in ford["null_reasons"]
        return ford["next_earnings_date_status"], ford["next_earnings_date"], len(ford["candidates"])

    def override(offset):
        assert overrides("PUT", "/f", json={"date": h.day(offset)}).status_code == 200

    assert scan() == ("confirmed", h.day(60), 1)
    override(33)
    assert scan() == ("override", h.day(33), 0)
    override(-1)
    assert scan() == ("confirmed", h.day(60), 1)


# --- The REST API that sets the overrides ---


@pytest.fixture()
def overrides(mcp, monkeypatch):
    """Call ``/api/settings/earnings-overrides`` on the same app, signed in."""
    secret = "a-secret-for-this-test-of-32-bytes"
    monkeypatch.setattr(settings, "nextauth_secret", secret)
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = jwt.encode({"sub": "1", "username": "Owner", "exp": expires}, secret)

    def call(method, path="", signed_in=True, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if signed_in else {}
        url = f"/api/settings/earnings-overrides{path}"
        return mcp.client.request(method, url, headers=headers, **kwargs)

    return call


@pytest.mark.integration
def test_overrides_set_replace_list_and_delete(overrides):
    assert overrides("GET").json() == {"overrides": []}
    overrides("PUT", "/aal", json={"date": h.day(5)})
    overrides("PUT", "/BRK.B", json={"date": h.day(-1)})
    response = overrides("PUT", "/AAL", json={"date": h.day(20)})
    saved = [
        {"ticker": "AAL", "date": h.day(20), "active": True},
        {"ticker": "BRK.B", "date": h.day(-1), "active": False},
    ]
    assert response.status_code == 200
    assert response.json() == overrides("GET").json() == {"overrides": saved}

    for _ in range(2):  # deleting again changes nothing
        response = overrides("DELETE", "/aal")
        assert (response.status_code, response.json()) == (200, {"overrides": saved[1:]})


@pytest.mark.integration
@pytest.mark.parametrize(
    "ticker, body",
    [
        ("AAL", {"date": "01/26/2027"}),
        ("AAL", {"date": "2027-02-30"}),
        ("AAL", {"date": "20270126"}),
        ("AAL", {"date": "2027-W04-2"}),
        ("AAL", {"date": 1800000000}),
        ("AAL", {}),
        ("A$L", {"date": "2027-01-26"}),
        ("TOOLONGTICKER", {"date": "2027-01-26"}),
    ],
)
def test_overrides_refuse_bad_input(overrides, ticker, body):
    assert overrides("PUT", f"/{ticker}", json=body).status_code == 422
    assert overrides("GET").json() == {"overrides": []}


@pytest.mark.integration
def test_overrides_skip_an_unreadable_saved_value(mcp, overrides):
    with mcp.sessions() as db:
        db.add(AppSetting(key="earnings_override:AAL", value="soon"))
        db.commit()
    assert overrides("GET").json() == {"overrides": []}


@pytest.mark.integration
def test_overrides_need_a_sign_in_that_can_write(overrides, monkeypatch):
    body = {"date": h.day(5)}
    for method, path in (("GET", ""), ("PUT", "/AAL"), ("DELETE", "/AAL")):
        assert overrides(method, path, signed_in=False, json=body).status_code == 401
    monkeypatch.setattr(settings, "readonly_users", "Owner")
    assert overrides("PUT", "/AAL", json=body).status_code == 403
    assert overrides("GET").status_code == 200


def _out(days: int) -> str:
    """A date ``days`` from today by the local clock, which is what the scanner counts from."""
    return (date.today() + timedelta(days=days)).isoformat()


def _put_chain(*days_out):
    contract = {"strikePrice": 12.0, "mark": 0.25, "bid": 0.24, "ask": 0.26, "delta": -0.25,
                "openInterest": 5000, "totalVolume": 100}
    return {
        "status": "SUCCESS",
        "underlying": {"last": 13.0, "quoteTime": h.ms_ago(minutes=1)},
        "callExpDateMap": {},
        "putExpDateMap": {f"{_out(d)}:{d}": {"12.0": [dict(contract)]} for d in days_out},
    }


@pytest.fixture()
def monthly_expirations(monkeypatch):
    """Schwab's HTTP chain endpoint for a stock with expirations 16, 51 and 79 days out."""
    requests_made = []

    def get(_url, params, **_kwargs):
        requests_made.append(params)
        chain = _put_chain(
            *(d for d in (16, 51, 79) if params["fromDate"] <= _out(d) <= params["toDate"])
        )
        return Mock(json=lambda: chain, raise_for_status=lambda: None)

    monkeypatch.setattr(SchwabClient, "get_option_chain", REAL_GET_OPTION_CHAIN)
    monkeypatch.setattr(schwab_client.httpx, "get", get)
    return requests_made


@pytest.mark.integration
def test_scan_without_expirations_in_the_window_lists_the_nearest(mcp, monthly_expirations):
    h.seed(mcp.sessions)
    (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
    assert ford["status"] == "not_scanned"
    assert ford["null_reasons"]["current_price"] == (
        "no_expirations_in_window: no expirations between 21 and 45 days out. "
        f"Nearest: {_out(16)} (16 DTE), {_out(51)} (51 DTE)."
    )
    assert ford["nearest_expirations"] == [
        {"expiration": _out(16), "days_to_expiration": 16},
        {"expiration": _out(51), "days_to_expiration": 51},
    ]
    assert len(monthly_expirations) == 2  # an empty window is an answer, so it is not retried

    wider = mcp("scan_option_chain", tickers=["F"], min_days_to_expiration=0,
                max_days_to_expiration=120)["structuredContent"]["results"][0]
    assert (wider["status"], wider["nearest_expirations"]) == ("scanned", [])


@pytest.mark.integration
def test_scan_with_only_out_of_window_expirations_returned(mcp, monkeypatch):
    """A feed that ignores the requested dates, like the QA one, gives the same answer."""
    h.seed(mcp.sessions)
    monkeypatch.setattr(SchwabClient, "get_option_chain", lambda *_a, **_k: _put_chain(16, 51))
    (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
    assert ford["null_reasons"]["scanned_at"].startswith("no_expirations_in_window")
    assert [e["days_to_expiration"] for e in ford["nearest_expirations"]] == [16, 51]


@pytest.mark.integration
@pytest.mark.parametrize(
    "error", [SchwabClientError("secret detail"), SchwabAuthError("secret detail")]
)
def test_failed_scan_names_the_error_class_only(mcp, monkeypatch, caplog, error):
    h.seed(mcp.sessions)
    monkeypatch.setattr(SchwabClient, "get_option_chain", Mock(side_effect=error))
    (ford,) = mcp("scan_option_chain", tickers=["F"])["structuredContent"]["results"]
    assert ford["null_reasons"]["current_price"] == (
        f"scan_failed: {type(error).__name__} while loading the option chain."
    )
    assert ford["nearest_expirations"] == []
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "mcp.scan_ticker"]
    assert record.error_class == "OptionScannerError"


# --- Watchlist tools (get / add / remove) ---


@pytest.mark.integration
def test_get_watchlist_returns_tickers_and_count(mcp):
    h.seed(mcp.sessions)
    body = mcp("get_watchlist")["structuredContent"]
    tickers = [row["ticker"] for row in body["tickers"]]
    assert sorted(tickers) == ["AAPL", "F"]
    assert body["count"] == 2
    assert body["max_tickers"] == data.MAX_WATCHLIST_TICKERS
    for row in body["tickers"]:
        assert row["added_at"]


@pytest.mark.integration
def test_get_watchlist_is_empty_by_default(mcp):
    body = mcp("get_watchlist")["structuredContent"]
    assert body == {
        "as_of": body["as_of"],
        "source": body["source"],
        "notes": [],
        "count": 0,
        "max_tickers": data.MAX_WATCHLIST_TICKERS,
        "tickers": [],
        "null_reasons": {},
    }


@pytest.mark.integration
def test_add_to_watchlist_normalizes_and_persists(mcp):
    h.seed(mcp.sessions)
    body = mcp("add_to_watchlist", ticker="tsla")["structuredContent"]
    tickers = [row["ticker"] for row in body["tickers"]]
    assert "TSLA" in tickers
    assert body["count"] == 3
    with mcp.sessions() as db:
        saved = {row.ticker for row in db.query(WatchlistTicker)}
    assert saved == {"AAPL", "F", "TSLA"}


@pytest.mark.integration
def test_add_to_watchlist_ignores_note_without_crashing(mcp):
    h.seed(mcp.sessions)
    # ``note`` is accepted at the schema level but ignored: no note column exists.
    result = mcp("add_to_watchlist", ticker="TSLA", note="earnings next week")
    assert not result.get("isError"), result
    assert "note" not in result["structuredContent"]["tickers"][0]


@pytest.mark.integration
def test_add_to_watchlist_refuses_duplicate(mcp):
    h.seed(mcp.sessions)
    result = mcp("add_to_watchlist", ticker="aapl")
    assert result["isError"]
    assert "already on the watchlist" in result["content"][0]["text"]
    with mcp.sessions() as db:
        assert db.query(WatchlistTicker).filter_by(ticker="AAPL").count() == 1


@pytest.mark.integration
def test_add_to_watchlist_refuses_when_full(mcp):
    h.seed(mcp.sessions)
    with mcp.sessions() as db:
        # Fill the watchlist up to the cap. Seed already added F + AAPL (2).
        for offset in range(data.MAX_WATCHLIST_TICKERS - 2):
            db.add(WatchlistTicker(ticker=f"SYM{offset}", added_at=h.iso()))
        db.commit()
        assert db.query(WatchlistTicker).count() == data.MAX_WATCHLIST_TICKERS
    result = mcp("add_to_watchlist", ticker="TSLA")
    assert result["isError"]
    text = result["content"][0]["text"]
    assert str(data.MAX_WATCHLIST_TICKERS) in text
    assert "remove one" in text.lower()


@pytest.mark.integration
def test_add_to_watchlist_refuses_when_schwab_is_disconnected(mcp, monkeypatch):
    # No seed → no Schwab token saved, so get_readonly_client returns schwab_not_connected.
    result = mcp("add_to_watchlist", ticker="TSLA")
    assert result["isError"]
    assert "schwab_not_connected" in result["content"][0]["text"]
    with mcp.sessions() as db:
        assert db.query(WatchlistTicker).count() == 0


@pytest.mark.integration
def test_add_to_watchlist_refuses_when_ticker_has_no_option_chain(mcp, monkeypatch):
    h.seed(mcp.sessions)

    def no_chain(*_args, **_kwargs):
        raise SchwabClientError("No option chain data returned for 'JUNK'")

    monkeypatch.setattr(SchwabClient, "get_option_chain", no_chain)
    result = mcp("add_to_watchlist", ticker="JUNK")
    assert result["isError"]
    assert "not a tradable optionable symbol" in result["content"][0]["text"]
    with mcp.sessions() as db:
        assert db.query(WatchlistTicker).filter_by(ticker="JUNK").count() == 0


@pytest.mark.integration
@pytest.mark.parametrize("ticker", ["", "   ", "../etc", "NOTATICKERSYMBOLBECAUSETOOLONG"])
def test_add_to_watchlist_rejects_bad_input(mcp, ticker):
    h.seed(mcp.sessions)
    result = mcp("add_to_watchlist", ticker=ticker)
    assert result["isError"]


@pytest.mark.integration
def test_remove_from_watchlist_removes_ticker(mcp):
    h.seed(mcp.sessions)
    body = mcp("remove_from_watchlist", ticker="f")["structuredContent"]
    tickers = [row["ticker"] for row in body["tickers"]]
    assert tickers == ["AAPL"]
    assert body["count"] == 1
    with mcp.sessions() as db:
        assert db.query(WatchlistTicker).filter_by(ticker="F").count() == 0


@pytest.mark.integration
def test_remove_from_watchlist_refuses_when_missing(mcp):
    h.seed(mcp.sessions)
    result = mcp("remove_from_watchlist", ticker="TSLA")
    assert result["isError"]
    assert "not on the watchlist" in result["content"][0]["text"]


@pytest.mark.integration
def test_remove_from_watchlist_leaves_positions_and_trades_alone(mcp):
    h.seed(mcp.sessions)
    with mcp.sessions() as db:
        before_positions = db.query(Position).filter_by(ticker="F").count()
        before_trades = (
            db.query(Trade)
            .join(Position, Trade.position_id == Position.id)
            .filter(Position.ticker == "F")
            .count()
        )
    assert before_positions == 1 and before_trades >= 1

    result = mcp("remove_from_watchlist", ticker="F")
    assert not result.get("isError"), result

    with mcp.sessions() as db:
        assert db.query(Position).filter_by(ticker="F").count() == before_positions
        after_trades = (
            db.query(Trade)
            .join(Position, Trade.position_id == Position.id)
            .filter(Position.ticker == "F")
            .count()
        )
        assert after_trades == before_trades
        assert db.query(WatchlistTicker).filter_by(ticker="F").count() == 0


@pytest.mark.integration
def test_watchlist_tool_descriptions_are_present(mcp):
    tools = h.rpc(mcp.client, "tools/list", token=mcp.token).json()["result"]["tools"]
    by_name = {tool["name"]: tool for tool in tools}
    get = by_name["get_watchlist"]
    add = by_name["add_to_watchlist"]
    remove = by_name["remove_from_watchlist"]
    assert "watchlist" in get["description"].lower()
    # The add-tool description says notes are ignored, per the plan.
    note_input = add["inputSchema"]["properties"]["note"]
    assert "ignored" in note_input["description"].lower()
    assert "optionable" in add["description"].lower()
    assert "clear error" in remove["description"].lower()


# --- set_rules ---


def _read_rules_row(mcp):
    """Read the raw rules_config value off the test DB."""
    with mcp.sessions() as db:
        row = db.query(AppSetting).filter(AppSetting.key == "rules_config").first()
        return row.value if row else None


@pytest.mark.integration
def test_set_rules_saves_a_partial_update_and_leaves_everything_else(mcp):
    before = mcp("get_rules")["structuredContent"]["rules"]
    result = mcp(
        "set_rules",
        updates={
            "entry.min_monthly_return_pct": 2.5,
            "universe.min_open_interest": 750,
        },
    )
    body = result["structuredContent"]
    assert body["saved"] is True
    assert body["dry_run"] is False
    changes = {change["path"]: (change["old_value"], change["new_value"]) for change in body["changes"]}
    assert changes == {
        "entry.min_monthly_return_pct": (before["entry"]["min_monthly_return_pct"], 2.5),
        "universe.min_open_interest": (before["universe"]["min_open_interest"], 750),
    }
    rules = body["rules"]
    assert rules["entry"]["min_monthly_return_pct"] == 2.5
    assert rules["universe"]["min_open_interest"] == 750
    # Nothing else moved.
    assert rules["entry"]["dte_range"] == before["entry"]["dte_range"]
    assert rules["management"] == before["management"]
    assert rules["risk"] == before["risk"]

    # And the next get_rules reflects the write.
    after = mcp("get_rules")["structuredContent"]["rules"]
    assert after == rules


@pytest.mark.integration
def test_set_rules_dry_run_validates_without_saving(mcp):
    before = _read_rules_row(mcp)
    result = mcp(
        "set_rules",
        updates={"entry.min_monthly_return_pct": 4.0},
        dry_run=True,
    )
    body = result["structuredContent"]
    assert body["dry_run"] is True
    assert body["saved"] is False
    assert any(note.startswith("dry_run") for note in body["notes"])
    assert body["rules"]["entry"]["min_monthly_return_pct"] == 4.0
    assert body["changes"][0]["new_value"] == 4.0
    # The DB row was not written.
    assert _read_rules_row(mcp) == before
    saved_rules = mcp("get_rules")["structuredContent"]["rules"]
    assert saved_rules["entry"]["min_monthly_return_pct"] != 4.0


@pytest.mark.integration
def test_set_rules_accepts_nested_range_fields(mcp):
    result = mcp("set_rules", updates={"entry.dte_range.min": 28})
    body = result["structuredContent"]
    assert body["saved"] is True
    assert body["rules"]["entry"]["dte_range"]["min"] == 28
    assert body["rules"]["entry"]["dte_range"]["max"] == 45
    assert body["changes"] == [
        {"path": "entry.dte_range.min", "old_value": 21, "new_value": 28}
    ]


@pytest.mark.integration
def test_set_rules_turns_off_an_optional_limit_with_null(mcp):
    _save_rules(mcp, '{"risk": {"hard_max_loss_pct": -40.0}}')
    result = mcp("set_rules", updates={"risk.hard_max_loss_pct": None})
    body = result["structuredContent"]
    assert body["saved"] is True
    assert body["rules"]["risk"]["hard_max_loss_pct"] is None
    assert body["null_reasons"]["rules.risk.hard_max_loss_pct"].startswith("not_set")
    assert body["changes"] == [
        {"path": "risk.hard_max_loss_pct", "old_value": -40.0, "new_value": None}
    ]


@pytest.mark.integration
def test_set_rules_no_change_returns_empty_diff_and_writes_nothing(mcp):
    current = mcp("get_rules")["structuredContent"]["rules"]
    before = _read_rules_row(mcp)
    result = mcp(
        "set_rules",
        updates={"entry.min_monthly_return_pct": current["entry"]["min_monthly_return_pct"]},
    )
    body = result["structuredContent"]
    assert body["saved"] is False
    assert body["changes"] == []
    assert any(note.startswith("no_change") for note in body["notes"])
    assert _read_rules_row(mcp) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "updates",
    [
        # Required field cannot be nulled.
        {"universe.min_open_interest": None},
        # Delta outside the unit interval.
        {"entry.delta_range_cc.max": 1.5},
        # Inverted range.
        {"entry.dte_range.min": 60, "entry.dte_range.max": 30},
        # Negative loss threshold constraint (positive value is rejected).
        {"risk.loss_review_threshold_pct": 15.0},
        # Open-interest floor cannot be negative.
        {"universe.min_open_interest": -1},
    ],
)
def test_set_rules_rejects_invalid_values_and_writes_nothing(mcp, updates):
    before = _read_rules_row(mcp)
    result = mcp("set_rules", updates=updates)
    assert result["isError"], result
    assert _read_rules_row(mcp) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "updates",
    [
        {},
        {"schema_version": 999},
        {"nonsense.min_open_interest": 100},
        {"entry.unknown_field": 5},
        {"": 1},
    ],
)
def test_set_rules_rejects_bad_input_shape(mcp, updates):
    before = _read_rules_row(mcp)
    result = mcp("set_rules", updates=updates)
    assert result["isError"]
    assert _read_rules_row(mcp) == before


@pytest.mark.integration
def test_set_rules_restamps_schema_version_from_old_row(mcp):
    # An old v1 row that the reader has to migrate first.
    _save_rules(mcp, '{"position": {"sizing_cap_dollars": 5000}}')
    result = mcp("set_rules", updates={"entry.earnings_buffer_days": 9})
    body = result["structuredContent"]
    assert body["saved"] is True
    raw = _read_rules_row(mcp)
    import json as _json
    parsed = _json.loads(raw)
    assert parsed["schema_version"] == 2
    assert parsed["entry"]["earnings_buffer_days"] == 9


@pytest.mark.integration
def test_set_rules_masks_sizing_cap_account_in_response(mcp):
    _save_rules(mcp, f'{{"position": {{"sizing_cap_account": "****{h.ACCOUNT_NUMBER[-4:]}"}}}}')
    result = mcp("set_rules", updates={"entry.earnings_buffer_days": 11})
    body = result["structuredContent"]
    assert body["rules"]["position"]["sizing_cap_account"] is None
    assert body["null_reasons"]["rules.position.sizing_cap_account"].startswith("hidden")
    # The account tail is not leaked in the body text either.
    assert h.ACCOUNT_NUMBER[-4:] not in str(body)


@pytest.mark.integration
def test_set_rules_persistence_matches_web_settings_put(mcp):
    """The MCP tool writes the same JSON payload the web Settings PUT would."""
    mcp("set_rules", updates={"entry.min_monthly_return_pct": 3.25})
    # The row is one RulesConfig JSON document, same as PUT /api/settings/rules writes.
    import json as _json
    parsed = _json.loads(_read_rules_row(mcp))
    assert set(parsed) == {
        "schema_version", "universe", "entry", "position", "risk", "management",
    }
    assert parsed["entry"]["min_monthly_return_pct"] == 3.25


@pytest.mark.integration
def test_set_rules_logs_an_audit_event_with_only_paths(mcp, caplog):
    caplog.set_level(logging.INFO)
    mcp(
        "set_rules",
        updates={
            "entry.min_monthly_return_pct": 2.5,
            "risk.max_consecutive_rolls": 3,
        },
    )
    audit = [r for r in caplog.records if getattr(r, "event", "") == "mcp.rules_updated"]
    assert len(audit) == 1
    record = audit[0]
    assert record.tool == "set_rules"
    assert sorted(record.changed_paths) == [
        "entry.min_monthly_return_pct",
        "risk.max_consecutive_rolls",
    ]
    # The audit line never carries the actual values.
    # Only look at custom attributes: standard ones (msecs, thread, ...) can match by chance.
    standard = set(vars(logging.LogRecord("x", 0, "", 0, "", (), None))) | {"message", "asctime"}
    text = str({k: v for k, v in vars(record).items() if k not in standard})
    assert "2.5" not in text
    assert ": 3" not in text
    assert record.getMessage() == "mcp.rules_updated"


@pytest.mark.integration
def test_set_rules_does_not_log_an_audit_event_on_dry_run(mcp, caplog):
    caplog.set_level(logging.INFO)
    mcp("set_rules", updates={"entry.min_monthly_return_pct": 2.5}, dry_run=True)
    audit = [r for r in caplog.records if getattr(r, "event", "") == "mcp.rules_updated"]
    assert audit == []


@pytest.mark.integration
def test_set_rules_touches_only_rules_config_row(mcp):
    h.seed(mcp.sessions)

    def snapshot(exclude):
        with mcp.sessions() as db:
            return {
                row.key: row.value
                for row in db.query(AppSetting).all()
                if row.key not in exclude
            }

    before = snapshot({"rules_config"})
    mcp("set_rules", updates={"entry.min_monthly_return_pct": 2.75})
    # Every other app_settings row (Schwab tokens, etc.) is unchanged.
    assert snapshot({"rules_config"}) == before
    # No trade/position row changed either.
    with mcp.sessions() as db:
        trade_count = db.query(Trade).count()
        assert trade_count == 4


# --- Write-scope gate on set_rules ---


def _call_with_token(client, token, name, **arguments):
    """Like ``h.call_tool`` but returns the raw ``result`` even on errors."""
    response = h.rpc(
        client,
        "tools/call",
        {"name": name, "arguments": arguments},
        token,
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


@pytest.mark.integration
def test_set_rules_rejects_read_only_token_without_writing(mcp):
    """A regress:read-only token can call every read tool but not set_rules."""
    before = _read_rules_row(mcp)
    read_token = h.issue(mcp.sessions, scope="regress:read").access_token
    for read_only in ("get_positions", "get_rules", "get_trade_history"):
        assert not _call_with_token(mcp.client, read_token, read_only).get("isError")
    result = _call_with_token(
        mcp.client,
        read_token,
        "set_rules",
        updates={"entry.min_monthly_return_pct": 2.5},
    )
    assert result["isError"], result
    message = "".join(block.get("text", "") for block in result["content"])
    assert "rules:write" in message
    assert "reconnect" in message.lower() or "re-authorize" in message.lower()
    assert "tick" in message.lower() or "approval" in message.lower()
    assert _read_rules_row(mcp) == before


@pytest.mark.integration
def test_set_rules_accepts_write_scoped_token(mcp):
    write_token = h.issue(
        mcp.sessions, scope="regress:read rules:write"
    ).access_token
    result = _call_with_token(
        mcp.client,
        write_token,
        "set_rules",
        updates={"entry.min_monthly_return_pct": 3.5},
    )
    assert not result.get("isError"), result
    assert result["structuredContent"]["saved"] is True
    assert (
        result["structuredContent"]["rules"]["entry"]["min_monthly_return_pct"] == 3.5
    )


@pytest.mark.integration
def test_set_rules_refused_when_writes_disabled_even_with_scope(mcp, monkeypatch):
    """The owner-level kill switch overrides a correctly scoped token."""
    monkeypatch.setattr(settings, "mcp_writes_enabled", False)
    before = _read_rules_row(mcp)
    result = mcp("set_rules", updates={"entry.min_monthly_return_pct": 2.5})
    assert result["isError"], result
    message = "".join(block.get("text", "") for block in result["content"])
    assert "turned off" in message.lower()
    assert "MCP_WRITES_ENABLED" in message
    # Reads keep working.
    assert not mcp("get_rules").get("isError")
    assert _read_rules_row(mcp) == before


@pytest.mark.integration
def test_set_rules_writes_disabled_does_not_touch_other_tools(mcp, monkeypatch):
    """Reads still work and set_rules refuses before any DB write happens."""
    h.seed(mcp.sessions)
    monkeypatch.setattr(settings, "mcp_writes_enabled", False)
    for read_only in ("get_positions", "get_open_options", "get_cash", "get_rules"):
        assert not mcp(read_only).get("isError"), read_only


@pytest.mark.integration
def test_write_scope_denial_logs_an_audit_event(mcp, caplog):
    caplog.set_level(logging.WARNING)
    read_token = h.issue(mcp.sessions, scope="regress:read").access_token
    _call_with_token(
        mcp.client,
        read_token,
        "set_rules",
        updates={"entry.min_monthly_return_pct": 2.0},
    )
    (record,) = [
        r for r in caplog.records if getattr(r, "event", "") == "mcp.write_scope_denied"
    ]
    assert record.tool == "set_rules"
    assert record.required_scope == "rules:write"
    assert record.reason == "missing_scope"
    assert record.outcome == "failed"


@pytest.mark.integration
def test_tools_list_works_with_a_read_only_token(mcp):
    """Discovery is still allowed on a read-only token (the write refusal is per-call)."""
    read_token = h.issue(mcp.sessions, scope="regress:read").access_token
    response = h.rpc(mcp.client, "tools/list", token=read_token)
    assert response.status_code == 200
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert {"set_rules", "add_to_watchlist", "remove_from_watchlist"} <= names


# --- Write-scope gate on the watchlist tools ---

WATCHLIST_WRITES = [("add_to_watchlist", "TSLA"), ("remove_from_watchlist", "F")]


def _watchlist_rows(mcp):
    with mcp.sessions() as db:
        return {row.ticker for row in db.query(WatchlistTicker)}


@pytest.mark.integration
@pytest.mark.parametrize("scope", ["regress:read", "regress:read watchlist:write"])
def test_get_watchlist_needs_only_the_read_scope(mcp, scope):
    h.seed(mcp.sessions)
    token = h.issue(mcp.sessions, scope=scope).access_token
    result = _call_with_token(mcp.client, token, "get_watchlist")
    assert not result.get("isError"), result
    assert result["structuredContent"]["count"] == 2


@pytest.mark.integration
@pytest.mark.parametrize("scope", ["regress:read", "regress:read rules:write"])
@pytest.mark.parametrize("tool, ticker", WATCHLIST_WRITES)
def test_watchlist_writes_refused_without_watchlist_scope(mcp, caplog, tool, ticker, scope):
    """Neither a read-only token nor a rules-only token can edit the watchlist."""
    h.seed(mcp.sessions)
    caplog.set_level(logging.WARNING)
    token = h.issue(mcp.sessions, scope=scope).access_token
    result = _call_with_token(mcp.client, token, tool, ticker=ticker)
    assert result["isError"], result
    message = result["content"][0]["text"]
    assert "'watchlist:write'" in message
    assert tool in message
    assert "reconnect" in message
    assert _watchlist_rows(mcp) == {"AAPL", "F"}
    (record,) = [
        r for r in caplog.records if getattr(r, "event", "") == "mcp.write_scope_denied"
    ]
    assert (record.tool, record.required_scope) == (tool, "watchlist:write")
    assert (record.reason, record.outcome) == ("missing_scope", "failed")


@pytest.mark.integration
def test_watchlist_scoped_token_can_add_and_remove_but_not_set_rules(mcp):
    h.seed(mcp.sessions)
    token = h.issue(mcp.sessions, scope="regress:read watchlist:write").access_token
    added = _call_with_token(mcp.client, token, "add_to_watchlist", ticker="TSLA")
    assert not added.get("isError"), added
    assert _watchlist_rows(mcp) == {"AAPL", "F", "TSLA"}
    removed = _call_with_token(mcp.client, token, "remove_from_watchlist", ticker="TSLA")
    assert not removed.get("isError"), removed
    assert _watchlist_rows(mcp) == {"AAPL", "F"}

    before = _read_rules_row(mcp)
    refused = _call_with_token(
        mcp.client, token, "set_rules", updates={"entry.min_monthly_return_pct": 2.5}
    )
    assert refused["isError"], refused
    assert "'rules:write'" in refused["content"][0]["text"]
    assert _read_rules_row(mcp) == before


@pytest.mark.integration
@pytest.mark.parametrize("tool, ticker", WATCHLIST_WRITES)
def test_watchlist_writes_refused_when_writes_disabled(mcp, monkeypatch, tool, ticker):
    """The owner-level kill switch overrides a correctly scoped token."""
    h.seed(mcp.sessions)
    monkeypatch.setattr(settings, "mcp_writes_enabled", False)
    result = mcp(tool, ticker=ticker)
    assert result["isError"], result
    assert "MCP_WRITES_ENABLED" in result["content"][0]["text"]
    assert _watchlist_rows(mcp) == {"AAPL", "F"}
    assert not mcp("get_watchlist").get("isError")


# --- get_connection_status + embedded schwab_connection block ---


@pytest.mark.integration
def test_connection_status_ok_with_time_left(mcp):
    h.seed(mcp.sessions)  # default: ~6 days left
    body = mcp("get_connection_status")["structuredContent"]
    (schwab,) = body["connections"]
    assert (schwab["name"], schwab["connected"], schwab["status"]) == (
        "Schwab", True, "ok",
    )
    assert schwab["issued_at"] and schwab["expires_at"]
    assert schwab["hours_remaining"] == pytest.approx(6 * 24, abs=1)
    assert schwab["reconnect_url"] == f"{h.BASE_URL}/settings"
    assert schwab["null_reasons"] == {}


@pytest.mark.integration
@pytest.mark.parametrize(
    "hours_left, expected",
    [(36.0, "expiring_soon"), (-5.0, "expired")],
)
def test_connection_status_warns_and_expires(mcp, hours_left, expected):
    h.seed(mcp.sessions, refresh_hours_remaining=hours_left)
    (schwab,) = mcp("get_connection_status")["structuredContent"]["connections"]
    assert schwab["status"] == expected
    assert schwab["connected"] is True
    assert schwab["hours_remaining"] == pytest.approx(hours_left, abs=1)


@pytest.mark.integration
def test_connection_status_not_connected(mcp):
    (schwab,) = mcp("get_connection_status")["structuredContent"]["connections"]
    assert (schwab["connected"], schwab["status"]) == (False, "not_connected")
    assert schwab["issued_at"] is None
    assert schwab["expires_at"] is None
    assert schwab["hours_remaining"] is None
    for field in ("issued_at", "expires_at", "hours_remaining"):
        assert schwab["null_reasons"][field].startswith("not_connected")
    assert schwab["reconnect_url"].endswith("/settings")


@pytest.mark.integration
def test_connection_status_issued_at_missing_on_legacy_db(mcp):
    """A DB that predates issued_at persistence: connected but expiry unknown."""
    h.seed(mcp.sessions, refresh_hours_remaining=None)
    (schwab,) = mcp("get_connection_status")["structuredContent"]["connections"]
    assert (schwab["connected"], schwab["status"]) == (True, "ok")
    assert schwab["issued_at"] is None
    assert schwab["expires_at"] is None
    assert schwab["hours_remaining"] is None
    assert schwab["null_reasons"]["issued_at"].startswith("not_recorded")


@pytest.mark.integration
def test_connection_status_never_exposes_tokens(mcp, caplog):
    h.seed(mcp.sessions)
    caplog.set_level(logging.DEBUG)
    result = mcp("get_connection_status")
    serialized = str(result)
    for secret in (h.SCHWAB_TOKEN, "schwab-secret-refresh"):
        assert secret not in serialized
    logged = "\n".join(str(vars(record)) for record in caplog.records)
    for secret in (h.SCHWAB_TOKEN, "schwab-secret-refresh"):
        assert secret not in logged


@pytest.mark.integration
@pytest.mark.parametrize("tool", ["get_positions", "get_cash"])
def test_schwab_connection_block_on_cash_and_positions(mcp, tool):
    h.seed(mcp.sessions, refresh_hours_remaining=12.0)
    body = mcp(tool)["structuredContent"]
    assert body["schwab_connection"]["status"] == "expiring_soon"
    assert body["schwab_connection"]["expires_at"]


@pytest.mark.integration
def test_schwab_connection_block_signals_not_connected(mcp):
    body = mcp("get_cash")["structuredContent"]
    assert body["schwab_connection"]["status"] == "not_connected"
    assert body["schwab_connection"]["expires_at"] is None
    assert (
        body["schwab_connection"]["null_reasons"]["expires_at"].startswith("not_connected")
    )


# --- Schwab positions against the journal ---


def _schwab_shows(monkeypatch, by_account: dict[str, list[dict] | Exception]):
    """Link the given accounts, each holding these raw positions."""
    numbers = [{"accountNumber": f"N{n}", "hashValue": n} for n in by_account]
    accounts = [
        {
            "securitiesAccount": {
                "accountNumber": f"N{n}", "type": "CASH",
                "currentBalances": {"cashBalance": 5000.0},
            }
        }
        for n in by_account
    ]

    def positions(_self, account_hash):
        held = by_account[account_hash]
        if isinstance(held, Exception):
            raise held
        return held

    monkeypatch.setattr(SchwabClient, "get_account_numbers", lambda _self: numbers)
    # Another order than the numbers: they are matched, not zipped.
    monkeypatch.setattr(SchwabClient, "get_accounts", lambda _self: accounts[::-1])
    monkeypatch.setattr(SchwabClient, "get_account_positions", positions)


def _out_of_sync(body) -> list[str]:
    return [note for note in body["notes"] if note.startswith("journal_out_of_sync")]


@pytest.mark.integration
def test_options_only_schwab_has_are_listed(mcp, monkeypatch):
    """The Dec 30 bug: two fills the journal had not imported."""
    h.seed(mcp.sessions)
    _schwab_shows(
        monkeypatch,
        {
            "A": [
                h.short_option("F", "PUT", 12.0, h.day(30), 3, 0.4),
                h.short_option("AAPL", "CALL", 170.0, h.day(30), 1, 2.0),
            ],
            "B": [h.short_option("VALE", "PUT", 9.0, h.day(30), 1, 0.18)],
        },
    )
    body = mcp("get_open_options")["structuredContent"]
    assert _nulls_without_reason(body) == []
    rows = {
        (o["ticker"], o["source"]): (o["contracts"], o["at_schwab"], o["premium_received_total"])
        for o in body["options"]
    }
    assert rows == {
        ("AAPL", "journal"): (1, True, 200.0),
        ("F", "journal"): (2, True, 100.0),
        ("F", "schwab_position"): (1, True, 40.0),
        ("VALE", "schwab_position"): (1, True, 18.0),
    }
    vale = next(o for o in body["options"] if o["ticker"] == "VALE")
    assert vale["null_reasons"]["opened_at"].startswith("not_in_journal")
    (note,) = _out_of_sync(body)
    assert "Schwab shows 2 short option(s)" in note
    assert "Last journal sync: never." in note


@pytest.mark.integration
def test_journal_options_schwab_no_longer_shows_are_flagged(mcp, monkeypatch):
    h.seed(mcp.sessions)
    _schwab_shows(monkeypatch, {"A": [h.short_option("AAPL", "CALL", 170.0, h.day(30), 1, 2.0)]})
    body = mcp("get_open_options")["structuredContent"]
    assert {o["ticker"]: o["at_schwab"] for o in body["options"]} == {"AAPL": True, "F": False}
    assert "Schwab does not" in _out_of_sync(body)[0]


@pytest.mark.integration
def test_open_options_fall_back_to_the_journal(mcp, monkeypatch):
    h.seed(mcp.sessions)
    _schwab_shows(monkeypatch, {"A": SchwabClientError("boom")})
    body = mcp("get_open_options")["structuredContent"]
    assert _nulls_without_reason(body) == []
    assert [o["at_schwab"] for o in body["options"]] == [None, None]
    assert any(note.startswith("journal_only") for note in body["notes"])


@pytest.mark.integration
def test_cash_securing_puts_come_from_schwab_by_account(mcp, monkeypatch):
    h.seed(mcp.sessions)
    _schwab_shows(
        monkeypatch,
        {
            "A": [
                h.short_option("VALE", "PUT", 9.0, h.day(30), 2, 0.18),
                h.short_option("F", "CALL", 14.0, h.day(30), 1, 0.17),
                h.short_option("F", "PUT", 11.0, h.day(-2), 1, 0.1),
            ],
            "B": [],
        },
    )
    cash = mcp("get_cash")["structuredContent"]
    assert _nulls_without_reason(cash) == []
    accounts = [(a["cash_securing_puts"], a["free_cash"]) for a in cash["accounts"]]
    assert accounts == [(0.0, 5000.0), (1800.0, 3200.0)]
    assert (cash["total_cash_securing_puts"], cash["total_free_cash"]) == (1800.0, 8200.0)
    assert any("Left out 1 expired put(s) still open at Schwab" in n for n in cash["notes"])
    assert _out_of_sync(cash)


@pytest.mark.integration
@pytest.mark.parametrize("unreadable", [True, False])
def test_cash_securing_puts_fall_back_to_the_journal(mcp, monkeypatch, unreadable):
    h.seed(mcp.sessions)
    broken = h.short_option("X", "PUT", 1.0, h.day(30), 1, 0.1)
    broken["instrument"] = {"assetType": "OPTION", "symbol": "???"}
    _schwab_shows(
        monkeypatch, {"A": [], "B": [broken] if unreadable else SchwabClientError("boom")}
    )
    cash = mcp("get_cash")["structuredContent"]
    assert _nulls_without_reason(cash) == []
    assert cash["cash_securing_puts_source"] == "journal"
    assert (cash["total_cash_securing_puts"], cash["total_free_cash"]) == (2400.0, 7600.0)
    assert [a["cash_securing_puts"] for a in cash["accounts"]] == [None, 0.0]
    assert any(note.startswith("journal_only") for note in cash["notes"])


@pytest.mark.integration
def test_connection_status_shows_the_journal_sync(mcp, monkeypatch):
    never = mcp("get_connection_status")["structuredContent"]["journal_sync"]
    assert never["null_reasons"]["last_success_at"].startswith("never_run")
    h.seed(mcp.sessions)
    # The importer asks for the default transaction types.
    monkeypatch.setattr(SchwabClient, "get_transactions", lambda *_args: [])
    with mcp.sessions() as db:
        assert run_sync(db)["status"] == "success"
    body = mcp("get_connection_status")["structuredContent"]
    assert _nulls_without_reason(body) == []
    synced = body["journal_sync"]
    assert synced["last_success_at"]
    assert synced["null_reasons"]["last_error"].startswith("no_error")
