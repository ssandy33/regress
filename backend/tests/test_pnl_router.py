"""GET /api/pnl/realized and the MCP tool get_realized_pnl, with Schwab faked."""

from datetime import date

import pytest

from app.auth import get_current_user
from app.config import settings
from app.main import app
from app.services import realized_pnl_schwab as service
from app.services.realized_pnl_demo import option, stock
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError, SchwabTokenManager
from app.services.schwab_client import SchwabClient, SchwabClientError

from . import mcp_helpers as h

REAL_FACTS = service.read_connection_facts
YEAR = service.current_tax_year()
LAST = YEAR - 1  # a full past year, so that no test depends on today's date
EXPIRES = date(LAST, 6, 20)
RAW = [
    stock(1, date(LAST - 1, 2, 3), "NOK", 100, 4.0),
    stock(2, date(LAST, 5, 1), "NOK", -100, 5.0),
    option(3, date(LAST, 5, 1), "SOFI", "PUT", 20.0, EXPIRES, -1, 2.0),
    option(4, EXPIRES, "SOFI", "PUT", 20.0, EXPIRES, 1, 0, description="Assignment"),
    stock(5, EXPIRES, "SOFI", 100, 20.0),
    stock(6, date(LAST, 8, 3), "SOFI", -100, 17.0),
    stock(7, date(LAST, 8, 10), "SOFI", 100, 16.0),
    stock(8, date(LAST, 9, 1), "NVDA", -10, 180.0),
]


@pytest.fixture()
def schwab(monkeypatch):
    """A connected Schwab account. Yields the list of transaction reads."""
    calls = []

    def transactions(_self, _hash, start, end):
        calls.append(start)
        return [t for t in RAW if start <= t["tradeDate"] <= end]

    def positions(_self, _hash):
        instrument = {"assetType": "EQUITY", "symbol": "SOFI"}
        return [{"longQuantity": 100, "shortQuantity": 0, "instrument": instrument}]

    monkeypatch.setattr(settings, "pricing_mode", "live")
    monkeypatch.setattr(service, "read_connection_facts", lambda _db: {"configured": True})
    monkeypatch.setattr(SchwabTokenManager, "get_access_token", lambda _self: "token")
    monkeypatch.setattr(SchwabClient, "get_account_numbers", h.fake_account_numbers)
    monkeypatch.setattr(SchwabClient, "get_transactions", transactions)
    monkeypatch.setattr(SchwabClient, "get_account_positions", positions)
    service.clear_cache()
    yield calls
    service.clear_cache()


@pytest.mark.integration
def test_year_split_by_term_and_instrument(client, schwab):
    response = client.get("/api/pnl/realized", params={"year": LAST})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["year"], body["estimated"]) == (LAST, True)
    assert body["data_source"] == "schwab_transactions"
    assert body["data_window"]["start"] == f"{LAST - 2}-01-01"
    assert body["long_term"]["stock"]["realized_pnl"] == 100.0
    # 1700 less a basis of 2000 - 199.34.
    assert body["short_term"]["stock"]["realized_pnl"] == -100.66
    assert body["short_term"]["options"]["realized_pnl"] == 0.0
    assert body["short_term"]["stock"]["rows"][0]["wash_sale"] is True
    totals = body["totals"]
    assert (totals["realized_pnl"], totals["gains"], totals["losses"]) == (-0.66, 100.0, -100.66)
    assert totals["excluded_rows"] == 1
    assert [r["symbol"] for r in body["unknown_term"]] == ["NVDA"]
    tickers = {t["underlying"]: t for t in body["by_ticker"]}
    assert tickers["SOFI"]["wash_sale_flags"] == 1
    assert tickers["NVDA"]["total_pnl"] is None
    assert tickers["NVDA"]["null_reasons"]["total_pnl"]
    assert h.ACCOUNT_NUMBER not in response.text


@pytest.mark.integration
def test_defaults_to_this_year_and_rereads_from_memory(client, schwab):
    for _ in range(2):
        body = client.get("/api/pnl/realized").json()
        assert body["year"] == YEAR
        assert body["totals"]["realized_pnl"] == 0.0
    assert len(schwab) == 3  # this year and the two before it, read once


@pytest.mark.integration
def test_error_responses(client, schwab, monkeypatch):
    for year in (YEAR + 1, YEAR - 7, "abc"):
        assert client.get("/api/pnl/realized", params={"year": year}).status_code == 422

    def fail(*_args, **_kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(service, "compute_realized", fail)
    response = client.get("/api/pnl/realized")
    assert response.status_code == 500
    assert "secret detail" not in response.text

    app.dependency_overrides.pop(get_current_user)
    monkeypatch.setattr(settings, "nextauth_secret", "s" * 32)
    assert client.get("/api/pnl/realized").status_code == 401


@pytest.mark.integration
@pytest.mark.parametrize(
    "target, error, reason",
    [
        ("facts", None, "schwab_not_connected"),
        ("token", SchwabAuthError("x", code=SchwabAuthCode.TOKEN_MISSING), "schwab_not_connected"),
        ("token", SchwabAuthError("x", code=SchwabAuthCode.TOKEN_EXPIRED), "schwab_sign_in_expired"),
        ("read", SchwabAuthError("x", code=SchwabAuthCode.API_401), "schwab_refresh_failed"),
        ("read", SchwabClientError("secret detail"), "transactions_unavailable"),
    ],
)
def test_without_schwab_every_figure_is_null_with_a_reason(
    client, schwab, monkeypatch, target, error, reason
):
    def fail(*_args):
        raise error

    if target == "facts":
        monkeypatch.setattr(service, "read_connection_facts", REAL_FACTS)
    elif target == "token":
        monkeypatch.setattr(SchwabTokenManager, "get_access_token", fail)
    else:
        monkeypatch.setattr(SchwabClient, "get_transactions", fail)
    response = client.get("/api/pnl/realized")
    assert response.status_code == 200
    assert "secret detail" not in response.text
    body = response.json()
    for item in (body["totals"], *body["short_term"].values(), *body["long_term"].values()):
        assert item["realized_pnl"] is None
        assert item["null_reasons"]["realized_pnl"].startswith(reason)
    assert body["data_window"] is None
    assert body["null_reasons"]["data_window"].startswith(reason)
    assert schwab == []


# --- MCP tool ---


@pytest.fixture()
def tool(tmp_path, monkeypatch, schwab):
    with h.mcp_app(tmp_path, monkeypatch) as (http, sessions):
        # The read scope only.
        token = h.issue(sessions, scope="regress:read").access_token
        yield lambda **arguments: h.call_tool(http, token, "get_realized_pnl", **arguments)


@pytest.mark.integration
def test_tool_works_with_only_the_read_scope(tool):
    result = tool(year=LAST)
    assert not result.get("isError"), result
    body = result["structuredContent"]
    assert body["source"] == "Schwab transactions"
    assert body["as_of"] and body["notes"]
    assert body["totals"]["realized_pnl"] == -0.66
    assert body["long_term"]["stock"]["realized_pnl"] == 100.0
    assert body["totals"]["excluded_rows"] == 1


@pytest.mark.integration
def test_tool_rejects_a_bad_year(tool):
    result = tool(year=1999)
    assert result["isError"]
    assert "year must be from" in result["content"][0]["text"]
