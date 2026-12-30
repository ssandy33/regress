"""Shared setup for the MCP tests (issue #480)."""

import base64
import hashlib
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.mcp_auth import router as oauth
from app.mcp_auth import store
from app.mcp_server import readonly
from app.mcp_server.server import scan_limiter
from app.models import database
from app.models.database import AppSetting, Base, Position, Trade, WatchlistTicker
from app.services import (
    alpha_vantage_client,
    nasdaq_client,
    realized_pnl_demo,
    realized_pnl_schwab,
    schwab_account_value,
)
from app.services.schwab_auth import SchwabTokenManager

BASE_URL = "https://testserver"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
GROK_CALLBACK = "https://www.cursor.com/agents/mcp/oauth/callback"
GROK_APP_LINK = "cursor://anysphere.cursor-mcp/oauth/callback"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
# Letters, so that no timestamp or duration can contain its last four by chance.
ACCOUNT_NUMBER = "9876WXYZ"
SCHWAB_TOKEN = "schwab-secret-access-token"


def iso(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def day(offset: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset)).strftime("%Y-%m-%d")


def calendar_csv(dates: dict[str, str]) -> str:
    """An Alpha Vantage earnings calendar listing ``dates`` among 60 other companies."""
    others = {f"ZZ{n}": day(40) for n in range(60)}
    return "\n".join(["symbol,reportDate", *(f"{s},{d}" for s, d in (others | dates).items())])


@contextmanager
def mcp_app(tmp_path, monkeypatch):
    """Yield ``(client, Session)`` for the real app on a file-backed database.

    A file, not ``:memory:``, so the tools' read-only connections are the real ones.
    """
    url = f"sqlite:///{tmp_path}/mcp.db"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    readonly_engine = readonly.make_readonly_engine(url)
    monkeypatch.setattr(database, "SessionLocal", session_factory)
    monkeypatch.setattr(readonly, "ReadOnlySession", sessionmaker(bind=readonly_engine))
    for name, value in {
        "mcp_public_url": BASE_URL,
        "mcp_github_client_id": "gh-id",
        "mcp_github_client_secret": "gh-secret",
        "allowed_users": "Owner",
        "pricing_mode": "live",
        "schwab_encryption_key": "",
    }.items():
        monkeypatch.setattr(settings, name, value)
    if not isinstance(requests.get, Mock):
        # The earnings lookups use this. Tests replace it to supply answers.
        monkeypatch.setattr(requests, "get", Mock(side_effect=requests.ConnectionError))
    SchwabTokenManager().invalidate_token()
    schwab_account_value.clear_cache()
    realized_pnl_schwab.clear_cache()
    alpha_vantage_client.clear_cache()
    nasdaq_client.clear_cache()
    scan_limiter._buckets.clear()

    from app.main import app

    with (
        patch("app.main.init_db"),
        patch("app.main.setup_logging"),
        patch("app.main.create_backup", return_value=""),
        patch("app.main._run_security_checks"),
        TestClient(app, base_url=BASE_URL, follow_redirects=False) as client,
    ):
        yield client, session_factory
    SchwabTokenManager().invalidate_token()
    schwab_account_value.clear_cache()
    realized_pnl_schwab.clear_cache()
    alpha_vantage_client.clear_cache()
    nasdaq_client.clear_cache()
    engine.dispose()
    readonly_engine.dispose()


def issue(
    session_factory, username="Owner", scope="regress:read"
) -> store.TokenPair:
    with session_factory() as db:
        return store.issue_tokens(
            db, client_id="c1", username=username, scope=scope, family_id="f1"
        )


def rpc(client, method, params=None, token=None, url="/mcp", headers=None):
    sent = {"Accept": "application/json, text/event-stream", **(headers or {})}
    if token:
        sent["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(url, json=body, headers=sent)


def call_tool(client, token, name, **arguments) -> dict:
    response = rpc(client, "tools/call", {"name": name, "arguments": arguments}, token)
    assert response.status_code == 200, response.text
    return response.json()["result"]


# --- OAuth steps ---


def register(client, redirect_uris=(CLAUDE_CALLBACK,), **extra):
    body = {"client_name": "Claude", "redirect_uris": list(redirect_uris), **extra}
    return client.post("/oauth/register", json=body)


def authorize(client, client_id, **overrides):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "claude-state",
        "scope": "regress:read offline_access",
        "resource": f"{BASE_URL}/mcp",
        **overrides,
    }
    return client.get(
        "/oauth/authorize", params={k: v for k, v in params.items() if v is not None}
    )


def github_callback(client, authorize_response, login="owner"):
    state = query_of(authorize_response)["state"]
    with patch.object(oauth, "_fetch_github_login", AsyncMock(return_value=login)):
        return client.get("/oauth/github/callback", params={"state": state, "code": "gh"})


def approve(client, page, decision="approve", grant_scope=()):
    form_token = re.search(r'name="token" value="([^"]+)"', page.text).group(1)
    data = {"token": form_token, "decision": decision, "grant_scope": list(grant_scope)}
    return client.post("/oauth/approve", data=data)


def query_of(response) -> dict[str, str]:
    query = urlsplit(response.headers["location"]).query
    return {key: values[0] for key, values in parse_qs(query).items()}


def exchange(client, client_id, code, **overrides):
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_verifier": VERIFIER,
        **overrides,
    }
    return client.post("/oauth/token", data=data)


def refresh(client, client_id, refresh_token):
    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    }
    return client.post("/oauth/token", data=data)


def get_code(client) -> tuple[str, str]:
    client_id = register(client).json()["client_id"]
    page = github_callback(client, authorize(client, client_id))
    return client_id, query_of(approve(client, page))["code"]


# --- Seed data ---


def seed(
    session_factory, *, token_minutes=20, refresh_hours_remaining: float | None = 6 * 24
) -> None:
    """One wheel position with an open call, one open put, and a mix of trades."""
    with session_factory() as db:
        db.add_all(
            [
                Position(
                    id="p1", ticker="AAPL", shares=100, broker_cost_basis=15000.0,
                    strategy="wheel", opened_at=iso(days=-60),
                ),
                Position(
                    id="p2", ticker="F", shares=0, broker_cost_basis=0.0,
                    strategy="csp", opened_at=iso(days=-10),
                ),
                Trade(
                    id="t1", position_id="p1", trade_type="sell_call", strike=170.0,
                    expiration=day(30), premium=2.0, quantity=1, opened_at=iso(days=-5),
                ),
                Trade(
                    id="t2", position_id="p2", trade_type="sell_put", strike=12.0,
                    expiration=day(30), premium=0.5, quantity=2, opened_at=iso(days=-10),
                ),
                Trade(
                    id="t3", position_id="p1", trade_type="sell_call", strike=165.0,
                    expiration=day(-20), premium=1.0, quantity=1, opened_at=iso(days=-50),
                    closed_at=iso(days=-30), close_reason="rolled",
                ),
                Trade(
                    id="t4", position_id="p1", trade_type="buy_stock", premium=0.0,
                    unit_amount=150.0, quantity=100, opened_at=iso(days=-60),
                ),
                WatchlistTicker(ticker="F", added_at=iso()),
                WatchlistTicker(ticker="AAPL", added_at=iso()),
                AppSetting(key="schwab_access_token", value=SCHWAB_TOKEN),
                AppSetting(key="schwab_refresh_token", value="schwab-secret-refresh"),
                AppSetting(
                    key="schwab_access_token_expires", value=iso(minutes=token_minutes)
                ),
            ]
        )
        if refresh_hours_remaining is not None:
            issued_hours_ago = 7 * 24 - refresh_hours_remaining
            db.add(
                AppSetting(
                    key="schwab_refresh_token_issued_at",
                    value=iso(hours=-issued_hours_ago),
                )
            )
        db.commit()


def ms_ago(**delta) -> int:
    return int((datetime.now(timezone.utc) - timedelta(**delta)).timestamp() * 1000)


def fake_quote(_self, ticker):
    now_ms = ms_ago()
    return {"lastPrice": {"AAPL": 160.0, "F": 13.0}.get(ticker, 20.0), "quoteTime": now_ms}


def fake_chain(_self, ticker, contract_type="ALL", from_date=None, to_date=None, **_kwargs):
    def contract(strike, mark, delta):
        return {
            f"{strike}": [
                {
                    "strikePrice": strike, "mark": mark, "bid": mark - 0.01, "ask": mark + 0.01,
                    "delta": delta, "openInterest": 5000, "totalVolume": 100,
                    "quoteTimeInLong": ms_ago(minutes=2),
                }
            ]
        }

    expiration = f"{day(30)}:30"
    if ticker == "AAPL":
        return {
            "underlying": {"last": 160.0, "quoteTime": ms_ago(minutes=1)},
            "callExpDateMap": {expiration: contract(170.0, 1.0, 0.25)},
            "putExpDateMap": {},
        }
    return {
        "underlying": {"last": 13.0, "quoteTime": ms_ago(minutes=1)},
        "callExpDateMap": {},
        "putExpDateMap": {expiration: contract(12.0, 0.25, -0.25)},
    }


def fake_accounts(_self):
    """Schwab's raw shape, real account number included."""
    return [
        {
            "securitiesAccount": {
                "accountNumber": ACCOUNT_NUMBER,
                "type": "MARGIN",
                "currentBalances": {"liquidationValue": 30000.0, "cashBalance": 10000.0},
            }
        }
    ]


def fake_account_numbers(_self):
    return [{"accountNumber": ACCOUNT_NUMBER, "hashValue": "HASH1"}]


def fake_transactions(_self, _account_hash, start, end, _types):
    """The QA transactions in Schwab's raw shape, real account number included."""
    return [
        {**raw, "accountNumber": ACCOUNT_NUMBER}
        for raw in realized_pnl_demo.transactions()
        if start <= raw["tradeDate"] <= end
    ]


def fake_positions(_self, _account_hash):
    return [
        {"longQuantity": float(holding.quantity), "shortQuantity": 0,
         "averagePrice": float(holding.average_price),
         "instrument": {"assetType": "EQUITY", "symbol": symbol}}
        for symbol, holding in realized_pnl_demo.HOLDINGS.items()
    ]


def short_option(ticker, put_call, strike, expiration, contracts, price) -> dict:
    """A short option in Schwab's raw position shape. It has no strike or expiration field."""
    code = f"{expiration[2:].replace('-', '')}{put_call[0]}{round(strike * 1000):08d}"
    return {
        "longQuantity": 0.0, "shortQuantity": float(contracts), "averagePrice": price,
        "instrument": {
            "assetType": "OPTION", "symbol": f"{ticker:<6}{code}", "putCall": put_call,
            "underlyingSymbol": ticker,
        },
    }


def seeded_positions(client, account_hash):
    """What Schwab shows when it agrees with :func:`seed`."""
    return [
        *fake_positions(client, account_hash),
        short_option("AAPL", "CALL", 170.0, day(30), 1, 2.0),
        short_option("F", "PUT", 12.0, day(30), 2, 0.5),
    ]
