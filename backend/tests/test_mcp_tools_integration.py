"""The six MCP tools end to end: shapes, read-only guarantees, logs (issue #480)."""

import hashlib
import logging

import httpx
import pytest

from app.config import settings
from app.mcp_server import data
from app.models.database import AppSetting, Trade
from app.services import schwab_account_value, schwab_auth, schwab_client
from app.services.dashboard import QuoteView, _build_position_rows
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError
from app.services.schwab_client import SchwabClient, SchwabClientError

from . import mcp_helpers as h

REAL_GET_ACCOUNTS = SchwabClient.get_accounts

TOOLS = {
    "get_positions": {},
    "get_open_options": {},
    "get_cash": {},
    "get_trade_history": {},
    "scan_option_chain": {"tickers": ["F"]},
    "get_rules": {},
}


@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    monkeypatch.setattr(SchwabClient, "get_quote", h.fake_quote)
    monkeypatch.setattr(SchwabClient, "get_option_chain", h.fake_chain)
    monkeypatch.setattr(SchwabClient, "get_accounts", h.fake_accounts)
    with h.mcp_app(tmp_path, monkeypatch) as (client, sessions):
        token = h.issue(sessions).access_token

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
def test_all_tools_listed_and_read_only(mcp):
    tools = h.rpc(mcp.client, "tools/list", token=mcp.token).json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == set(TOOLS)
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["outputSchema"]


@pytest.mark.integration
@pytest.mark.parametrize("seeded", [True, False])
@pytest.mark.parametrize("name", TOOLS)
def test_each_tool_response_shape(mcp, name, seeded):
    if seeded:
        h.seed(mcp.sessions)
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
    reasons = {o["ticker"]: o["null_reasons"]["current_price"].split(":")[0] for o in options}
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
    assert account["cash_securing_puts"] is None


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
        "scan_option_chain", tickers=["f", "TSLA"], min_return_percent=1, max_delta=0.4
    )["structuredContent"]
    ford, tesla = body["results"]
    assert ford["status"] == "scanned"
    assert ford["candidates"][0]["strike"] == 12.0
    assert ford["candidates"][0]["return_percent"] == pytest.approx(2.0833)
    assert body["filters"]["max_delta"] == 0.4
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
        "scan_option_chain", tickers=["AAPL", "F"], strategy="covered_call", min_return_percent=0
    )["structuredContent"]
    apple, ford = body["results"]
    assert apple["candidates"][0]["strike"] == 170.0
    assert ford["null_reasons"]["current_price"].startswith("no_cost_basis")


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
def test_tools_make_no_db_writes(mcp):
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
    for name, arguments in TOOLS.items():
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

    assert "schwab_" not in str(result["structuredContent"])  # no failure reason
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
    output = "".join(str(mcp(name, **arguments)) for name, arguments in TOOLS.items())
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
