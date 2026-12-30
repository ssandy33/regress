"""Trading readiness: the red light checked before a trade ticket is issued (issue #507).

The unit tests pin real dates on purpose: NYSE sessions for a published date do not
change, and every call passes its own ``now``.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import jwt
import pytest
import requests

from app.config import settings
from app.models.database import AppSetting, Position
from app.models.schemas import TradingHealthChecks
from app.services import alpha_vantage_client, provider_status, trading_health
from app.services.dashboard import QuoteView
from app.services.dashboard_legs import MARKET_TZ
from app.services.provider_status import ALPHA_VANTAGE, ProviderRecord
from app.services.quote_freshness import is_market_open
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError, SchwabTokenManager
from app.services.schwab_client import SchwabClient, SchwabClientError

from . import mcp_helpers as h

OPEN = datetime(2026, 7, 8, 14, tzinfo=MARKET_TZ)  # Wednesday
WEEKEND = datetime(2026, 7, 11, 12, tzinfo=MARKET_TZ)  # Saturday
FRIDAY_QUOTE = datetime(2026, 7, 10, 15, 58, tzinfo=MARKET_TZ)
SECRET = "test-secret-that-is-long-enough-for-hs256"


def facts(hours_left, now):
    expires = now + timedelta(hours=hours_left)
    issued = expires - timedelta(days=7)
    return {
        "configured": True,
        "issued_at": issued.isoformat(),
        "expires_at": expires.isoformat(),
    }


def view(quoted):
    return QuoteView(last=10.0, quote_time_ms=int(quoted.timestamp() * 1000))


def evaluate(
    now=OPEN, *, schwab=None, client_error=None, views=None, configured=True, record=None
):
    """Run the three pure checks and combine them. Defaults to all green."""
    if views is None:
        views = {"AAPL": view(now - timedelta(minutes=1))}
    schwab_check, r1 = trading_health.check_schwab(
        schwab or facts(144, now), client_error, now
    )
    quotes_check, r2 = trading_health.check_quotes(sorted(views), views, now)
    providers_check, r3 = trading_health.check_providers(
        configured, record or ProviderRecord(last_success_at=now), now
    )
    checks = TradingHealthChecks(
        schwab=schwab_check, quotes=quotes_check, providers=providers_check
    )
    return trading_health.build_readiness(checks, r1 + r2 + r3, now)


def assert_result(result, status, *codes):
    assert result.status == status
    assert result.safe_to_issue_tickets is (status != "red")
    assert [reason.code for reason in result.reasons] == list(codes)
    assert all(reason.message for reason in result.reasons)


# --- Unit: overall ---


@pytest.mark.unit
def test_green_when_market_open_and_quotes_live():
    result = evaluate()
    assert_result(result, "green")
    assert result.market_open is True
    assert result.checks.quotes.live == 1


@pytest.mark.unit
def test_green_on_weekend_with_last_session_quotes():
    result = evaluate(WEEKEND, views={"AAPL": view(FRIDAY_QUOTE)})
    assert_result(result, "green")
    assert result.market_open is False
    assert result.checks.quotes.last_session == 1


@pytest.mark.unit
def test_red_wins_over_yellow_and_is_listed_first():
    result = evaluate(schwab=facts(24, OPEN), views={"AAPL": view(OPEN - timedelta(hours=1))})
    assert_result(result, "red", "quotes_stale", "schwab_expiring_soon")


@pytest.mark.unit
@pytest.mark.parametrize(
    "now, expected",
    [
        (OPEN, True),
        (WEEKEND, False),
        (datetime(2026, 7, 8, 9, 29, tzinfo=MARKET_TZ), False),
        (datetime(2026, 7, 8, 9, 30, tzinfo=MARKET_TZ), True),
        (datetime(2026, 7, 8, 16, tzinfo=MARKET_TZ), False),
        (datetime(2026, 12, 24, 13, tzinfo=MARKET_TZ), False),  # early close
        (datetime(2026, 12, 25, 12, tzinfo=MARKET_TZ), False),  # holiday
        (datetime(2027, 1, 1, 12, tzinfo=MARKET_TZ), False),  # no session yet this year
    ],
)
def test_is_market_open(now, expected):
    assert is_market_open(now) is expected


# --- Unit: Schwab ---


@pytest.mark.unit
@pytest.mark.parametrize(
    "hours, status, codes",
    [
        (48.1, "green", []),
        (48, "yellow", ["schwab_expiring_soon"]),
        (6.1, "yellow", ["schwab_expiring_soon"]),
        (6, "red", ["schwab_expiring_now"]),
        (0.5, "red", ["schwab_expiring_now"]),
        (0, "red", ["schwab_sign_in_expired"]),
        (-5, "red", ["schwab_sign_in_expired"]),
    ],
)
def test_schwab_time_left(hours, status, codes):
    result = evaluate(schwab=facts(hours, OPEN))
    assert_result(result, status, *codes)
    assert result.checks.schwab.hours_remaining == pytest.approx(hours)


@pytest.mark.unit
def test_schwab_not_connected_is_red():
    result = evaluate(schwab={"configured": False, "issued_at": None, "expires_at": None})
    assert_result(result, "red", "schwab_not_connected")
    assert result.checks.schwab.connection == "not_connected"
    assert set(result.checks.schwab.null_reasons) == {"expires_at", "hours_remaining"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "error, code, connection",
    [
        ("schwab_refresh_failed: x", "schwab_refresh_failed", "refresh_failed"),
        ("schwab_sign_in_expired: x", "schwab_sign_in_expired", "expired"),
        ("schwab_not_connected: x", "schwab_not_connected", "not_connected"),
    ],
)
def test_schwab_token_that_does_not_work_is_red_despite_time_left(error, code, connection):
    result = evaluate(client_error=error)
    assert_result(result, "red", code)
    assert result.checks.schwab.connection == connection


@pytest.mark.unit
def test_schwab_expiry_without_issued_at_is_used_and_unknown_expiry_is_yellow():
    saved = (OPEN + timedelta(hours=100)).isoformat()
    result = evaluate(schwab={"configured": True, "issued_at": None, "expires_at": saved})
    assert_result(result, "green")
    result = evaluate(schwab={"configured": True, "issued_at": None, "expires_at": None})
    assert_result(result, "yellow", "schwab_expiry_unknown")
    assert set(result.checks.schwab.null_reasons) == {"expires_at", "hours_remaining"}


# --- Unit: quotes ---


@pytest.mark.unit
@pytest.mark.parametrize(
    "now, quoted",
    [
        (OPEN, OPEN - timedelta(minutes=16)),
        (WEEKEND, FRIDAY_QUOTE - timedelta(days=1)),
    ],
)
def test_one_stale_quote_is_red(now, quoted):
    views = {"AAPL": view(now if now is OPEN else FRIDAY_QUOTE), "F": view(quoted)}
    result = evaluate(now, views=views)
    assert_result(result, "red", "quotes_stale")
    assert result.checks.quotes.stale_tickers == ["F"]
    assert "F" in result.reasons[0].message


@pytest.mark.unit
def test_missing_and_untimed_quotes_are_red():
    result = evaluate(views={"AAPL": QuoteView(), "F": QuoteView(last=10.0)})
    assert_result(result, "red", "quotes_unavailable", "quote_time_missing")
    assert result.checks.quotes.unavailable_tickers == ["AAPL"]
    assert result.checks.quotes.unknown_age_tickers == ["F"]


@pytest.mark.unit
def test_no_open_positions_is_green():
    result = evaluate(views={})
    assert_result(result, "green")
    assert result.checks.quotes.tickers_checked == 0


# --- Unit: providers ---


def failed(count, kind="unreachable", ago=timedelta(minutes=1)):
    return ProviderRecord(
        last_failure_at=OPEN - ago, failure=kind, consecutive_unreachable=count
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "configured, record, status, state, codes",
    [
        (True, ProviderRecord(), "green", "no_record", []),
        (True, failed(1), "yellow", "degraded", ["provider_degraded"]),
        (True, failed(2), "red", "outage", ["provider_outage"]),
        # Nothing may retry while tickets are halted, so red must not last forever.
        (True, failed(2, ago=timedelta(minutes=61)), "yellow", "degraded", ["provider_degraded"]),
        (True, failed(0, "refused"), "yellow", "degraded", ["provider_degraded"]),
        (False, ProviderRecord(), "yellow", "not_configured", ["provider_not_configured"]),
    ],
)
def test_provider_states(configured, record, status, state, codes):
    result = evaluate(configured=configured, record=record)
    assert_result(result, status, *codes)
    assert result.checks.providers.providers[0].state == state


@pytest.mark.unit
def test_provider_record_counts_only_unreachable_in_a_row():
    provider_status.clear()
    try:
        provider_status.record_failure("p", "unreachable")
        provider_status.record_failure("p", "unreachable")
        assert provider_status.get_record("p").consecutive_unreachable == 2
        provider_status.record_failure("p", "refused")
        assert provider_status.get_record("p").consecutive_unreachable == 0
        provider_status.record_success("p")
        record = provider_status.get_record("p")
        assert record.failure is None
        assert record.last_success_at and record.last_failure_at
    finally:
        provider_status.clear()


# --- Integration ---


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    """The real app, seeded and healthy, with Alpha Vantage calls trapped."""
    monkeypatch.setattr(SchwabClient, "get_quote", h.fake_quote)
    monkeypatch.setattr(settings, "alpha_vantage_api_key", "av-key")
    monkeypatch.setattr(settings, "nextauth_secret", SECRET)
    av_get = Mock(side_effect=requests.ConnectionError("down"))
    monkeypatch.setattr(alpha_vantage_client.requests, "get", av_get)
    with h.mcp_app(tmp_path, monkeypatch) as (client, sessions):
        client.sessions, client.av_get = sessions, av_get
        client.mcp_token = h.issue(sessions).access_token  # regress:read only
        yield client


def by_mcp(client) -> dict:
    result = h.call_tool(client, client.mcp_token, "get_health_status")
    assert not result.get("isError"), result
    return result["structuredContent"]


def by_rest(client) -> dict:
    claims = {
        "sub": "1",
        "username": "Owner",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    response = client.get(
        "/api/health/trading-readiness", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200, response.text
    return response.json()


def codes(body) -> list[str]:
    return [reason["code"] for reason in body["reasons"]]


@pytest.mark.integration
def test_tool_is_registered_read_only_and_documented(app_client):
    listed = h.rpc(app_client, "tools/list", token=app_client.mcp_token).json()
    (tool,) = [t for t in listed["result"]["tools"] if t["name"] == "get_health_status"]
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["annotations"]["destructiveHint"] is False
    fields = {
        "as_of", "source", "notes", "null_reasons", "status",
        "safe_to_issue_tickets", "market_open", "reasons", "checks",
    }
    assert set(tool["outputSchema"]["properties"]) == fields
    for field in fields:
        assert field in tool["description"], field


@pytest.mark.integration
def test_green_over_mcp_and_rest_with_the_same_payload(app_client):
    h.seed(app_client.sessions)
    mcp, rest = by_mcp(app_client), by_rest(app_client)
    assert (mcp["status"], mcp["safe_to_issue_tickets"], mcp["reasons"]) == ("green", True, [])
    assert set(mcp["checks"]) == {"schwab", "quotes", "providers"}
    assert mcp["checks"]["quotes"]["tickers_checked"] == 2
    for body in (mcp, rest):
        body.pop("as_of")
        body["checks"]["schwab"].pop("hours_remaining")
    assert mcp == rest


@pytest.mark.integration
def test_rest_endpoint_requires_sign_in(app_client):
    assert app_client.get("/api/health/trading-readiness").status_code == 401
    # The liveness probe on the same router stays public.
    assert app_client.get("/api/health").status_code == 200


@pytest.mark.integration
def test_red_when_schwab_is_not_connected(app_client):
    body = by_mcp(app_client)
    assert (body["status"], body["safe_to_issue_tickets"]) == ("red", False)
    assert codes(body) == ["schwab_not_connected"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "hours, status, code",
    [
        (36, "yellow", "schwab_expiring_soon"),
        (5, "red", "schwab_expiring_now"),
        (-5, "red", "schwab_sign_in_expired"),
    ],
)
def test_schwab_expiry_end_to_end(app_client, hours, status, code):
    h.seed(app_client.sessions, refresh_hours_remaining=hours)
    body = by_mcp(app_client)
    assert (body["status"], body["safe_to_issue_tickets"]) == (status, status != "red")
    assert codes(body) == [code]


@pytest.mark.integration
@pytest.mark.parametrize(
    "error",
    [
        SchwabAuthError("secret detail", code=SchwabAuthCode.REFRESH_FAILED),
        RuntimeError("secret detail"),  # e.g. saved tokens that cannot be decrypted
    ],
)
def test_failing_refresh_is_red_and_leaks_nothing(app_client, monkeypatch, error):
    h.seed(app_client.sessions)
    monkeypatch.setattr(SchwabTokenManager, "get_access_token", Mock(side_effect=error))
    body = by_mcp(app_client)
    assert body["safe_to_issue_tickets"] is False
    assert codes(body) == ["schwab_refresh_failed", "quotes_unavailable"]
    assert "secret detail" not in str(body)


@pytest.mark.integration
def test_stale_and_failed_quotes_are_red(app_client, monkeypatch):
    h.seed(app_client.sessions)

    def quote(_self, ticker):
        if ticker == "F":
            raise SchwabClientError("boom")
        return {"lastPrice": 160.0, "quoteTime": h.ms_ago(days=10)}

    monkeypatch.setattr(SchwabClient, "get_quote", quote)
    body = by_mcp(app_client)
    assert body["safe_to_issue_tickets"] is False
    assert codes(body) == ["quotes_unavailable", "quotes_stale"]
    assert body["checks"]["quotes"]["stale_tickers"] == ["AAPL"]
    assert body["checks"]["quotes"]["unavailable_tickers"] == ["F"]


@pytest.mark.integration
def test_closed_positions_are_not_checked(app_client, monkeypatch):
    h.seed(app_client.sessions)
    with app_client.sessions() as db:
        db.query(Position).update({"status": "closed"})
        db.commit()
    quote = Mock(side_effect=SchwabClientError("boom"))
    monkeypatch.setattr(SchwabClient, "get_quote", quote)
    body = by_mcp(app_client)
    assert body["status"] == "green"
    assert quote.call_count == 0


@pytest.mark.integration
@pytest.mark.parametrize(
    "lookup",
    [
        alpha_vantage_client.lookup_next_earnings_date,
        alpha_vantage_client.get_income_statement,
        alpha_vantage_client.get_historical_earnings,
    ],
)
def test_real_alpha_vantage_failures_turn_the_light_red(app_client, lookup):
    h.seed(app_client.sessions)
    lookup("F")
    assert by_mcp(app_client)["status"] == "yellow"
    lookup("F")
    body = by_mcp(app_client)
    assert (body["status"], body["safe_to_issue_tickets"]) == ("red", False)
    assert codes(body) == ["provider_outage"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "answer, failure",
    [
        ({"Information": "daily limit"}, "refused"),
        ({"Note": "slow down"}, "refused"),
        ({"Error Message": "bad symbol"}, None),  # says nothing about the provider
    ],
)
def test_alpha_vantage_error_bodies(app_client, answer, failure):
    response = Mock(headers={"content-type": "application/json"}, text="")
    response.json.return_value = answer
    app_client.av_get.side_effect = None
    app_client.av_get.return_value = response
    for lookup in (
        alpha_vantage_client.lookup_next_earnings_date,
        alpha_vantage_client.get_income_statement,
        alpha_vantage_client.get_historical_earnings,
    ):
        alpha_vantage_client.clear_cache()  # also ends the backoff after a refusal
        lookup("F")
        assert provider_status.get_record(ALPHA_VANTAGE).failure == failure, lookup.__name__


@pytest.mark.integration
def test_a_successful_lookup_clears_an_outage(app_client):
    h.seed(app_client.sessions)
    for _ in range(2):
        alpha_vantage_client.lookup_next_earnings_date("F", save=False)
    app_client.av_get.side_effect = None
    app_client.av_get.return_value = Mock(
        headers={"content-type": "text/csv"}, text=f"symbol,reportDate\nF,{h.day(20)}\n"
    )
    alpha_vantage_client.lookup_next_earnings_date("F", save=False)
    body = by_mcp(app_client)
    assert body["status"] == "green"
    assert body["checks"]["providers"]["providers"][0]["state"] == "ok"


@pytest.mark.integration
def test_polling_never_calls_alpha_vantage_or_changes_the_database(app_client):
    h.seed(app_client.sessions)

    def snapshot():
        with app_client.sessions() as db:
            return (
                sorted((row.key, row.value) for row in db.query(AppSetting)),
                sorted((p.id, p.ticker, p.status, p.shares) for p in db.query(Position)),
            )

    before = snapshot()
    for _ in range(3):
        by_mcp(app_client)
        by_rest(app_client)
    assert app_client.av_get.call_count == 0
    assert snapshot() == before
