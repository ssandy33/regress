"""Unit tests for the MCP helpers that need no app or database (issue #480)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app.config import settings
from app.mcp_auth import config
from app.mcp_auth import router as oauth
from app.mcp_server import data, readonly, server
from app.mcp_server.server import RateLimiter, build_server


NOW = datetime(2026, 12, 27, 5, 44, tzinfo=timezone.utc)
QUOTED_MS = int(datetime(2026, 12, 24, 21, 55, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.mark.unit
def test_old_price_is_returned_with_its_real_age():
    fields = data._price_fields("last_price", 13.25, QUOTED_MS, "unused", NOW)
    assert fields == {
        "last_price": 13.25,
        "last_price_as_of": "2026-12-24T21:55:00+00:00",
        "price_status": "last_session",
        "quote_age_minutes": 3349,
        "null_reasons": {},
    }
    stale = data._price_fields("last_price", 13.25, QUOTED_MS, "unused", NOW + timedelta(days=2))
    assert (stale["last_price"], stale["price_status"]) == (13.25, "stale")


@pytest.mark.unit
def test_no_price_is_null_with_a_reason():
    fields = data._price_fields("last_price", None, QUOTED_MS, "quote_unavailable: x", NOW)
    assert fields == {
        "null_reasons": {
            "last_price": "quote_unavailable: x",
            "last_price_as_of": "quote_unavailable: x",
            "price_status": "quote_unavailable: x",
            "quote_age_minutes": "quote_unavailable: x",
        }
    }


@pytest.mark.unit
def test_price_without_a_time_is_kept_and_its_status_is_null():
    fields = data._price_fields("current_price", 1.5, None, "unused", NOW)
    assert (fields["current_price"], fields["price_status"]) == (1.5, None)
    reasons = fields["null_reasons"]
    assert set(reasons) == {"current_price_as_of", "price_status", "quote_age_minutes"}
    assert all(reason.startswith("quote_time_missing") for reason in reasons.values())


@pytest.mark.unit
def test_instructions_do_not_call_null_stale():
    assert "missing or stale" not in build_server().instructions
    assert "price_status" in build_server().instructions


@pytest.mark.unit
@pytest.mark.parametrize(
    "trade_type, closed_at, close_reason, expected",
    [
        ("sell_put", None, None, "opened"),
        ("buy_stock", None, None, "opened"),
        ("sell_put", "2026-01-01", "fifty_pct_target", "closed"),
        ("buy_put_close", None, None, "closed"),
        ("expired", None, None, "closed"),
        ("sell_call", "2026-01-01", "rolled", "rolled"),
        ("assignment", None, None, "assigned"),
        ("sell_call", "2026-01-01", "called_away", "assigned"),
    ],
)
def test_trade_status(trade_type, closed_at, close_reason, expected):
    trade = SimpleNamespace(
        trade_type=trade_type, closed_at=closed_at, close_reason=close_reason
    )
    assert data._trade_status(trade) == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_tool_annotations_match_their_side_effects():
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    read_only = {
        "get_positions",
        "get_open_options",
        "get_cash",
        "get_trade_history",
        "scan_option_chain",
        "get_rules",
        "get_watchlist",
        "get_connection_status",
        "get_health_status",
        "get_realized_pnl",
    }
    write = {"set_rules", "add_to_watchlist", "remove_from_watchlist"}
    assert set(tools) == read_only | write
    for name in read_only:
        assert tools[name].annotations.readOnlyHint is True, name
    for name in write:
        assert tools[name].annotations.readOnlyHint is False, name
    # No tool may claim it is "destructive" — every write here is reversible
    # (set_rules by applying the opposite update, add/remove_from_watchlist
    # by its inverse), and the reads touch nothing.
    assert not any(tool.annotations.destructiveHint for tool in tools.values())


@pytest.mark.unit
@pytest.mark.parametrize("required", config.WRITE_SCOPES)
def test_require_write_scope_needs_the_exact_scope(monkeypatch, required):
    """Holding every other scope is not enough, and a granted one passes."""
    monkeypatch.setattr(settings, "mcp_writes_enabled", True)
    others = " ".join(scope for scope in config.SUPPORTED_SCOPES if scope != required)
    reset = server._token_scope.set(others)
    try:
        with pytest.raises(ToolError, match=f"'{required}'"):
            server.require_write_scope("some_tool", required)
        server._token_scope.set(f"{config.SCOPE_READ} {required}")
        server.require_write_scope("some_tool", required)
        monkeypatch.setattr(settings, "mcp_writes_enabled", False)
        with pytest.raises(ToolError, match="MCP_WRITES_ENABLED"):
            server.require_write_scope("some_tool", required)
    finally:
        server._token_scope.reset(reset)


@pytest.mark.unit
def test_every_write_scope_is_supported_and_labelled():
    assert set(config.WRITE_SCOPES) == {"rules:write", "watchlist:write"}
    assert set(config.WRITE_SCOPES) <= set(config.SUPPORTED_SCOPES)
    assert set(config.WRITE_SCOPE_LABELS) == set(config.WRITE_SCOPES)


@pytest.mark.unit
@pytest.mark.parametrize(
    "approved, expected",
    [
        (set(), "regress:read"),
        ({"watchlist:write"}, "regress:read watchlist:write"),
        ({"rules:write"}, "regress:read rules:write"),
        ({"rules:write", "watchlist:write"}, "regress:read rules:write watchlist:write"),
    ],
)
@pytest.mark.parametrize(
    "requested", ["regress:read", "regress:read rules:write watchlist:write"]
)
def test_each_write_scope_is_granted_independently(requested, approved, expected):
    """Only the owner's ticks decide the writes, not what the client requested."""
    assert oauth._resolve_granted_scope(requested, approved) == expected
    assert (
        oauth._resolve_granted_scope(f"offline_access {requested}", approved)
        == f"{expected} offline_access"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "requested, expected",
    [
        (None, " ".join(config.SUPPORTED_SCOPES)),
        ("", " ".join(config.SUPPORTED_SCOPES)),
        ("   ", " ".join(config.SUPPORTED_SCOPES)),
        ("regress:read", "regress:read"),
        ("rules:write rules:write", "regress:read rules:write"),
        ("regress:read admin:write", None),
    ],
)
def test_resolve_scope(requested, expected):
    assert oauth._resolve_scope(requested) == expected


@pytest.mark.unit
def test_schwab_client_offers_only_reads_the_tools_need():
    client = readonly.ReadOnlySchwabClient()
    public = {name for name in dir(client) if not name.startswith("_")}
    assert public == {
        "get_quote",
        "get_option_chain",
        "get_account_snapshots",
        "get_short_options",
        "get_account_hashes",
        "get_transactions",
        "get_holdings",
    }


@pytest.mark.unit
def test_rate_limiter_is_per_user_and_refills(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("app.mcp_server.server.time.monotonic", lambda: clock.now)
    limiter = RateLimiter()
    assert [limiter.retry_after("a", 2) for _ in range(2)] == [0.0, 0.0]
    assert limiter.retry_after("a", 2) == pytest.approx(30)
    assert limiter.retry_after("b", 2) == 0.0
    clock.now += 30
    assert limiter.retry_after("a", 2) == 0.0


@pytest.mark.unit
@pytest.mark.parametrize(
    "url, enabled",
    [
        ("https://regress.example", True),
        ("https://regress.example/", True),
        ("http://localhost:8000", True),
        ("http://regress.example", False),
        ("https://regress.example/app", False),
        ("", False),
    ],
)
def test_enabled_needs_https_origin(monkeypatch, url, enabled):
    for name, value in {
        "mcp_public_url": url,
        "mcp_github_client_id": "id",
        "mcp_github_client_secret": "secret",
        "allowed_users": "owner",
    }.items():
        monkeypatch.setattr(settings, name, value)
    assert config.is_mcp_enabled() is enabled


@pytest.mark.unit
@pytest.mark.parametrize(
    "uri",
    [
        # Explicit allowlist (the default).
        "https://claude.ai/api/mcp/auth_callback",
        # RFC 8252 §7.3 loopback URIs — any port, any path.
        "http://localhost:8787/callback",
        "http://127.0.0.1:8787/callback",
        "http://[::1]:8787/callback",
        "http://localhost/callback",  # no port
        "http://127.0.0.1:0/callback",  # port 0 (pre-bind)
        "http://localhost:54321/some/nested/path",
    ],
)
def test_is_redirect_uri_allowed_accepts(monkeypatch, uri):
    monkeypatch.setattr(
        settings, "mcp_allowed_redirect_uris", "https://claude.ai/api/mcp/auth_callback"
    )
    assert config.is_redirect_uri_allowed(uri)


@pytest.mark.unit
@pytest.mark.parametrize(
    "uri",
    [
        "",
        None,
        "not a url",
        "https://evil.example/cb",
        # Trailing slash differs from the allowlist entry.
        "https://claude.ai/api/mcp/auth_callback/",
        # Query differs from the allowlist entry.
        "https://claude.ai/api/mcp/auth_callback?next=https://evil.example",
        # Non-loopback http is forbidden.
        "http://evil.example/cb",
        "http://claude.ai/api/mcp/auth_callback",
        # Hostname only superficially looks like loopback.
        "http://localhost.evil.example/cb",
        "http://127.0.0.1.evil.example/cb",
        # Userinfo trick: real host is evil.example.
        "http://127.0.0.1@evil.example/cb",
        "http://user:pass@localhost:8787/cb",
        # OAuth redirect URIs must not carry a fragment (RFC 6749 §3.1.2).
        "http://localhost:8787/cb#frag",
        # Non-http(s) schemes are not allowed here.
        "ftp://localhost/cb",
        "file:///tmp/cb",
    ],
)
def test_is_redirect_uri_allowed_rejects(monkeypatch, uri):
    monkeypatch.setattr(
        settings, "mcp_allowed_redirect_uris", "https://claude.ai/api/mcp/auth_callback"
    )
    assert not config.is_redirect_uri_allowed(uri)


@pytest.mark.unit
def test_redirect_uri_matches_registered_exact():
    assert config.redirect_uri_matches_registered(
        "https://claude.ai/api/mcp/auth_callback",
        ["https://claude.ai/api/mcp/auth_callback"],
    )
    assert not config.redirect_uri_matches_registered(
        "https://claude.ai/api/mcp/auth_callback/",
        ["https://claude.ai/api/mcp/auth_callback"],
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "requested, registered, matches",
    [
        # Same loopback host and path, different port — RFC 8252 §7.3.
        ("http://127.0.0.1:54321/cb", ["http://127.0.0.1:8787/cb"], True),
        ("http://localhost:1/cb", ["http://localhost:65535/cb"], True),
        ("http://[::1]:9/cb", ["http://[::1]:10/cb"], True),
        # Different path is not forgiven.
        ("http://127.0.0.1:8787/other", ["http://127.0.0.1:8787/cb"], False),
        # Different loopback host family is not merged (localhost != 127.0.0.1).
        ("http://localhost:8787/cb", ["http://127.0.0.1:8787/cb"], False),
        # Non-loopback never gets port flexibility.
        ("https://claude.ai/a", ["https://claude.ai/b"], False),
        # Loopback requested, but only a non-loopback was registered.
        ("http://localhost:8787/cb", ["https://claude.ai/api/mcp/auth_callback"], False),
    ],
)
def test_redirect_uri_matches_registered_loopback(requested, registered, matches):
    assert config.redirect_uri_matches_registered(requested, registered) is matches


@pytest.mark.unit
def test_empty_allow_list_allows_nobody(monkeypatch):
    monkeypatch.setattr(settings, "allowed_users", "")
    assert not config.is_user_allowed("owner")
    monkeypatch.setattr(settings, "allowed_users", "Owner")
    assert config.is_user_allowed("oWNER")
    assert not config.is_user_allowed("")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_body, user_status, expected",
    [
        ({"access_token": "gh-token"}, 200, "owner"),
        ({"error": "bad_verification_code"}, 200, None),
        ({"access_token": "gh-token"}, 500, None),
    ],
)
async def test_fetch_github_login(monkeypatch, token_body, user_status, expected):
    def handler(request):
        if str(request.url) == oauth.GITHUB_TOKEN_URL:
            assert b"client_secret" in request.content
            return httpx.Response(200, json=token_body)
        assert request.headers["Authorization"] == "Bearer gh-token"
        return httpx.Response(user_status, json={"login": "owner"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        oauth.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    assert await oauth._fetch_github_login("code") == expected


# --- set_rules helpers ---


@pytest.mark.unit
def test_validate_updates_rejects_empty_payload():
    with pytest.raises(data.InvalidInputError):
        data._validate_updates_shape({})


@pytest.mark.unit
@pytest.mark.parametrize(
    "updates",
    [
        {"": 1},
        {"entry": 1},  # no field segment
        {"nonsense.min_open_interest": 100},
        {"universe.min_open_interest": None},  # not nullable
        {"risk.loss_review_threshold_pct": None},  # not nullable
    ],
)
def test_validate_updates_rejects_bad_shapes(updates):
    with pytest.raises(data.InvalidInputError):
        data._validate_updates_shape(updates)


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "universe.min_iv_percentile",
        "position.sizing_cap_account",
        "position.max_open_positions",
        "risk.hard_max_loss_pct",
        "risk.max_consecutive_rolls",
    ],
)
def test_validate_updates_accepts_null_on_optional_fields(path):
    data._validate_updates_shape({path: None})


@pytest.mark.unit
def test_apply_update_sets_nested_leaf():
    merged = {"entry": {"dte_range": {"min": 21, "max": 45}}}
    data._apply_update(merged, "entry.dte_range.min", 28)
    assert merged["entry"]["dte_range"]["min"] == 28


@pytest.mark.unit
def test_diff_rules_omits_schema_version():
    old = {"schema_version": 1, "entry": {"min_monthly_return_pct": 1.0}}
    new = {"schema_version": 2, "entry": {"min_monthly_return_pct": 2.0}}
    changes = data._diff_rules(old, new)
    assert [change.path for change in changes] == ["entry.min_monthly_return_pct"]
