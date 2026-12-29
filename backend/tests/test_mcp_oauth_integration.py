"""OAuth and access control for the MCP endpoint (issue #480).

Manual steps that are not automatable: creating the GitHub OAuth App, and adding
the connector in Claude. See "Connect Claude" in the README.
"""

import importlib.util
import re
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.mcp_auth import router as oauth
from app.mcp_auth import store
from app.mcp_auth.config import SUPPORTED_SCOPES, WRITE_SCOPES
from app.models.database import McpOAuthClient, McpOAuthPending, McpOAuthToken, get_db

from . import mcp_helpers as h


@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    with h.mcp_app(tmp_path, monkeypatch) as pair:
        yield pair


def _assert_challenge(response):
    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    assert challenge.startswith("Bearer ")
    expected = f'{h.BASE_URL}/.well-known/oauth-protected-resource/mcp'
    assert f'resource_metadata="{expected}"' in challenge
    # Clients request exactly what this names, so it must list every scope.
    assert 'scope="regress:read rules:write watchlist:write offline_access"' in challenge
    assert f'scope="{" ".join(SUPPORTED_SCOPES)}"' in challenge


# --- /mcp access ---


@pytest.mark.integration
def test_mcp_no_token_401_www_authenticate(mcp):
    client, _ = mcp
    _assert_challenge(h.rpc(client, "tools/list"))
    _assert_challenge(client.get("/mcp"))


@pytest.mark.integration
def test_mcp_expired_token_401(mcp):
    client, sessions = mcp
    token = h.issue(sessions).access_token
    assert h.rpc(client, "tools/list", token=token).status_code == 200
    with sessions() as db:
        db.query(McpOAuthToken).update({"expires_at": int(time.time()) - 1})
        db.commit()
    _assert_challenge(h.rpc(client, "tools/list", token=token))


@pytest.mark.integration
def test_mcp_rejects_unknown_and_refresh_tokens(mcp):
    client, sessions = mcp
    pair = h.issue(sessions)
    _assert_challenge(h.rpc(client, "tools/list", token="nope"))
    _assert_challenge(h.rpc(client, "tools/list", token=pair.refresh_token))


@pytest.mark.integration
def test_mcp_query_token_rejected(mcp):
    client, sessions = mcp
    token = h.issue(sessions).access_token
    url = f"/mcp?access_token={token}"
    _assert_challenge(h.rpc(client, "tools/list", url=url))
    # Still refused when a valid header is sent as well.
    _assert_challenge(h.rpc(client, "tools/list", token=token, url=url))


@pytest.mark.integration
def test_mcp_token_of_other_github_user_rejected(mcp):
    client, sessions = mcp
    token = h.issue(sessions, username="someone-else").access_token
    _assert_challenge(h.rpc(client, "tools/list", token=token))


@pytest.mark.integration
def test_mcp_removing_user_cuts_off_issued_tokens(mcp, monkeypatch):
    client, sessions = mcp
    token = h.issue(sessions).access_token
    monkeypatch.setattr(settings, "allowed_users", "another")
    _assert_challenge(h.rpc(client, "tools/list", token=token))


@pytest.mark.integration
@pytest.mark.parametrize(
    "name", ["allowed_users", "mcp_public_url", "mcp_github_client_id", "mcp_github_client_secret"]
)
def test_mcp_is_off_unless_fully_configured(mcp, monkeypatch, name):
    client, sessions = mcp
    token = h.issue(sessions).access_token
    monkeypatch.setattr(settings, name, "")
    assert h.rpc(client, "tools/list", token=token).status_code == 404
    assert client.get("/.well-known/oauth-authorization-server").status_code == 404
    assert h.register(client).status_code == 404


@pytest.mark.integration
def test_mcp_foreign_origin_rejected(mcp):
    client, sessions = mcp
    token = h.issue(sessions).access_token
    response = h.rpc(
        client, "tools/list", token=token, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403


# --- Metadata and registration ---


@pytest.mark.integration
def test_metadata_documents(mcp):
    client, _ = mcp
    for path in ("", "/mcp"):
        resource = client.get(f"/.well-known/oauth-protected-resource{path}").json()
        assert resource["resource"] == f"{h.BASE_URL}/mcp"
        assert resource["authorization_servers"] == [h.BASE_URL]
    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == h.BASE_URL
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    assert server["registration_endpoint"] == f"{h.BASE_URL}/oauth/register"


@pytest.mark.integration
def test_dcr_registers_claude_redirect(mcp):
    client, _ = mcp
    response = h.register(client, token_endpoint_auth_method="client_secret_post")
    assert response.status_code == 201
    body = response.json()
    assert body["redirect_uris"] == [h.CLAUDE_CALLBACK]
    assert body["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in body


@pytest.mark.integration
@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/cb",
        h.CLAUDE_CALLBACK + "/",
        h.CLAUDE_CALLBACK + "?next=https://evil.example",
        "http://claude.ai/api/mcp/auth_callback",
    ],
)
def test_dcr_rejects_other_redirects(mcp, uri):
    client, _ = mcp
    response = h.register(client, redirect_uris=[h.CLAUDE_CALLBACK, uri])
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.integration
@pytest.mark.parametrize(
    "uri",
    [
        # RFC 8252 §7.3 loopback URIs that standards-compliant MCP clients use.
        "http://localhost:8787/callback",
        "http://127.0.0.1:8787/callback",
        "http://localhost:54321/oauth/callback",
        "http://127.0.0.1:54321/oauth/callback",
        "http://[::1]:8787/callback",
        # Port is optional per RFC 8252.
        "http://localhost/callback",
        "http://127.0.0.1/callback",
        # Any path is fine on loopback.
        "http://localhost:8787/",
        "http://127.0.0.1:8787/some/nested/path",
    ],
)
def test_dcr_accepts_loopback_redirects(mcp, uri):
    """RFC 8252 §7.3: a local MCP client can register any loopback redirect."""
    client, _ = mcp
    response = h.register(client, redirect_uris=[uri])
    assert response.status_code == 201, response.text
    assert response.json()["redirect_uris"] == [uri]


@pytest.mark.integration
@pytest.mark.parametrize(
    "uri",
    [
        # Non-loopback http is still forbidden.
        "http://example.com:8787/callback",
        "http://evil.example/callback",
        # Hostnames that merely contain a loopback token must not pass.
        "http://localhost.evil.example/callback",
        "http://127.0.0.1.evil.example/callback",
        # Userinfo trick: "127.0.0.1" is the username, host is evil.example.
        "http://127.0.0.1@evil.example/callback",
        # Fragments are not allowed on an OAuth redirect URI (RFC 6749 §3.1.2).
        "http://localhost:8787/callback#frag",
    ],
)
def test_dcr_rejects_non_loopback_http_and_tricks(mcp, uri):
    client, _ = mcp
    response = h.register(client, redirect_uris=[uri])
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.integration
def test_https_allowlist_entries_still_accepted(mcp):
    """The explicit allowlist (e.g. the hosted Claude connector) still works."""
    client, _ = mcp
    response = h.register(client, redirect_uris=[h.CLAUDE_CALLBACK])
    assert response.status_code == 201
    assert response.json()["redirect_uris"] == [h.CLAUDE_CALLBACK]


@pytest.mark.integration
def test_grok_bot_can_sign_in_with_its_real_registration(mcp):
    """Grok Bot sends three redirect URIs at once. Its app link is dropped."""
    client, _ = mcp
    loopback = "http://localhost:8787/callback"
    registered = h.register(client, redirect_uris=[h.GROK_APP_LINK, h.GROK_CALLBACK, loopback])
    assert registered.status_code == 201, registered.text
    assert registered.json()["redirect_uris"] == [h.GROK_CALLBACK, loopback]
    client_id = registered.json()["client_id"]
    page = h.github_callback(
        client, h.authorize(client, client_id, redirect_uri=h.GROK_CALLBACK)
    )
    assert "Approving sends you to <strong>www.cursor.com</strong>." in page.text
    approved = h.approve(client, page)
    assert approved.headers["location"].startswith(f"{h.GROK_CALLBACK}?code=")
    code = h.query_of(approved)["code"]
    tokens = h.exchange(client, client_id, code, redirect_uri=h.GROK_CALLBACK).json()
    assert h.rpc(client, "tools/list", token=tokens["access_token"]).status_code == 200


@pytest.mark.integration
def test_app_link_is_never_a_sign_in_target(mcp):
    client, _ = mcp
    assert h.register(client, redirect_uris=[h.GROK_APP_LINK]).status_code == 400
    client_id = h.register(
        client, redirect_uris=[h.GROK_APP_LINK, h.GROK_CALLBACK]
    ).json()["client_id"]
    response = h.authorize(client, client_id, redirect_uri=h.GROK_APP_LINK)
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.integration
@pytest.mark.parametrize(
    "uri",
    [
        "cursor://evil/oauth/callback",
        "https://cursor.com/agents/mcp/oauth/callback",
        "http://www.cursor.com/agents/mcp/oauth/callback",
        h.GROK_CALLBACK + "?next=https://evil.example",
        "https://www.cursor.com.evil.example/agents/mcp/oauth/callback",
    ],
)
def test_dcr_rejects_grok_lookalikes(mcp, uri):
    client, _ = mcp
    response = h.register(client, redirect_uris=[h.GROK_CALLBACK, uri])
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.integration
def test_full_sign_in_works_over_loopback_redirect(mcp):
    """A standards-compliant local MCP client can register, authorize and exchange."""
    client, sessions = mcp
    loopback = "http://localhost:8787/callback"
    client_id = h.register(client, redirect_uris=[loopback]).json()["client_id"]
    started = h.authorize(client, client_id, redirect_uri=loopback)
    assert started.status_code == 302
    assert started.headers["location"].startswith("https://github.com/login/oauth/authorize")
    page = h.github_callback(client, started)
    code = h.query_of(h.approve(client, page))["code"]
    tokens = h.exchange(client, client_id, code, redirect_uri=loopback).json()
    assert "access_token" in tokens
    assert h.rpc(client, "tools/list", token=tokens["access_token"]).status_code == 200


@pytest.mark.integration
def test_authorize_accepts_different_loopback_port_than_registered(mcp):
    """RFC 8252 §7.3: the ephemeral port chosen at authorize time may differ."""
    client, _ = mcp
    client_id = h.register(
        client, redirect_uris=["http://127.0.0.1:8787/callback"]
    ).json()["client_id"]
    # Client bound a different ephemeral port after registration.
    response = h.authorize(
        client, client_id, redirect_uri="http://127.0.0.1:54321/callback"
    )
    assert response.status_code == 302
    assert response.headers["location"].startswith("https://github.com/login/oauth/authorize")


@pytest.mark.integration
def test_authorize_rejects_loopback_with_different_path_than_registered(mcp):
    """Port flexibility is only about the port — path and host must still match."""
    client, _ = mcp
    client_id = h.register(
        client, redirect_uris=["http://127.0.0.1:8787/callback"]
    ).json()["client_id"]
    for other in (
        "http://127.0.0.1:8787/other",
        "http://localhost:8787/callback",
    ):
        response = h.authorize(client, client_id, redirect_uri=other)
        assert response.status_code == 400
        assert "location" not in response.headers


@pytest.mark.integration
def test_abandoned_registrations_are_bounded(mcp, monkeypatch):
    client, sessions = mcp
    monkeypatch.setattr(store, "MAX_UNUSED_CLIENTS", 3)
    with sessions() as db:
        db.add(McpOAuthClient(client_id="c1", client_name="x", redirect_uris="[]", created_at=1))
        db.commit()
    h.issue(sessions)  # c1 holds tokens, so it must survive despite its age
    for _ in range(6):
        h.register(client)
    with sessions() as db:
        ids = {row.client_id for row in db.query(McpOAuthClient)}
    assert "c1" in ids
    assert len(ids) == 4


# --- Authorize ---


@pytest.mark.integration
@pytest.mark.parametrize(
    "overrides",
    [
        {"code_challenge_method": "plain"},
        {"code_challenge_method": None},
        {"code_challenge": None},
        {"code_challenge": "short"},
    ],
)
def test_pkce_s256_required(mcp, overrides):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    response = h.authorize(client, client_id, **overrides)
    assert response.headers["location"].startswith(h.CLAUDE_CALLBACK)
    assert h.query_of(response)["error"] == "invalid_request"


@pytest.mark.integration
def test_authorize_never_redirects_to_an_untrusted_address(mcp):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    for response in (
        h.authorize(client, client_id, redirect_uri="https://evil.example"),
        h.authorize(client, "unknown"),
    ):
        assert response.status_code == 400
        assert "location" not in response.headers


@pytest.mark.integration
@pytest.mark.parametrize(
    "overrides, error",
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"resource": "https://other.example/mcp"}, "invalid_target"),
        ({"scope": "admin"}, "invalid_scope"),
    ],
)
def test_authorize_errors_go_back_to_the_client(mcp, overrides, error):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    query = h.query_of(h.authorize(client, client_id, **overrides))
    assert query["error"] == error
    assert query["state"] == "claude-state"


@pytest.mark.integration
@pytest.mark.parametrize("login, status", [("intruder", 403), (None, 502)])
def test_github_callback_other_user_denied(mcp, login, status):
    client, sessions = mcp
    client_id = h.register(client).json()["client_id"]
    response = h.github_callback(client, h.authorize(client, client_id), login=login)
    assert response.status_code == status
    assert "<form" not in response.text
    with sessions() as db:
        assert db.query(McpOAuthToken).count() == 0


@pytest.mark.integration
def test_callback_is_bound_to_the_browser_and_single_use(mcp):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    client.cookies.clear()
    assert h.github_callback(client, started).status_code == 400

    started = h.authorize(client, client_id)
    assert h.github_callback(client, started).status_code == 200
    assert h.github_callback(client, started).status_code == 400


@pytest.mark.integration
def test_approval_page_and_cancel(mcp):
    client, _ = mcp
    client_id = h.register(client, client_name="<b>Claude</b>").json()["client_id"]
    page = h.github_callback(client, h.authorize(client, client_id))
    assert "claude.ai" in page.text
    assert "<b>Claude</b>" not in page.text
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    query = h.query_of(h.approve(client, page, decision="deny"))
    assert query == {"error": "access_denied", "state": "claude-state"}


# --- Tokens ---


@pytest.mark.integration
def test_full_sign_in_gives_a_working_token(mcp):
    client, sessions = mcp
    client_id, code = h.get_code(client)
    response = h.exchange(client, client_id, code)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert h.rpc(client, "tools/list", token=body["access_token"]).status_code == 200
    with sessions() as db:
        hashes = {row.token_hash for row in db.query(McpOAuthToken)}
    assert not hashes & {body["access_token"], body["refresh_token"]}


@pytest.mark.integration
@pytest.mark.parametrize(
    "overrides",
    [
        {"code_verifier": "w" * 64},
        {"code_verifier": ""},
        {"redirect_uri": "https://claude.ai/other"},
        {"code": "wrong"},
    ],
)
def test_code_exchange_rejects_mismatches(mcp, overrides):
    client, _ = mcp
    client_id, code = h.get_code(client)
    response = h.exchange(client, client_id, **{"code": code, **overrides})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


@pytest.mark.integration
def test_code_cannot_be_used_by_another_client(mcp):
    client, _ = mcp
    _, code = h.get_code(client)
    other = h.register(client).json()["client_id"]
    assert h.exchange(client, other, code).json()["error"] == "invalid_grant"


@pytest.mark.integration
def test_code_replay_revokes_its_tokens(mcp):
    client, _ = mcp
    client_id, code = h.get_code(client)
    token = h.exchange(client, client_id, code).json()["access_token"]
    assert h.exchange(client, client_id, code).json()["error"] == "invalid_grant"
    _assert_challenge(h.rpc(client, "tools/list", token=token))


@pytest.mark.integration
def test_refresh_rotation_and_reuse_revokes(mcp):
    client, _ = mcp
    client_id, code = h.get_code(client)
    first = h.exchange(client, client_id, code).json()
    second = h.refresh(client, client_id, first["refresh_token"]).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert h.rpc(client, "tools/list", token=second["access_token"]).status_code == 200

    replay = h.refresh(client, client_id, first["refresh_token"])
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert h.refresh(client, client_id, second["refresh_token"]).status_code == 400
    _assert_challenge(h.rpc(client, "tools/list", token=second["access_token"]))


@pytest.mark.integration
def test_refresh_refused_for_removed_user(mcp, monkeypatch):
    client, _ = mcp
    client_id, code = h.get_code(client)
    tokens = h.exchange(client, client_id, code).json()
    monkeypatch.setattr(settings, "allowed_users", "another")
    response = h.refresh(client, client_id, tokens["refresh_token"])
    assert response.json()["error"] == "invalid_grant"


@pytest.mark.integration
def test_revoke_endpoint_ends_the_grant(mcp):
    client, _ = mcp
    client_id, code = h.get_code(client)
    tokens = h.exchange(client, client_id, code).json()
    form = {"token": tokens["refresh_token"], "client_id": client_id}
    assert client.post("/oauth/revoke", data=form).status_code == 200
    _assert_challenge(h.rpc(client, "tools/list", token=tokens["access_token"]))
    assert client.post("/oauth/revoke", data={"token": "unknown"}).status_code == 200


@pytest.mark.integration
def test_cli_revoke_all(mcp, monkeypatch, capsys):
    client, sessions = mcp
    token = h.issue(sessions).access_token
    from app import cli
    from app.models import database

    monkeypatch.setattr(database, "init_db", lambda: None)
    monkeypatch.setattr("sys.argv", ["app.cli", "mcp-revoke"])
    cli.main()
    assert "Revoked 2 MCP token(s)" in capsys.readouterr().out
    _assert_challenge(h.rpc(client, "tools/list", token=token))


@pytest.mark.skip(reason="Manual: create the GitHub OAuth App (see README, Connect Claude).")
@pytest.mark.integration
def test_github_oauth_app_exists():
    """Not automatable."""


@pytest.mark.skip(reason="Manual: add the connector in Claude (see README, Connect Claude).")
@pytest.mark.integration
def test_connector_works_in_claude():
    """Not automatable."""


# --- Write scopes (rules:write / watchlist:write) ---


def _tokens_for(client, sessions, scope):
    """Complete a full sign-in with ``scope`` and return the token pair.

    Ticks the checkbox for every requested write scope so the resulting token
    reflects "the owner approved every write it was asked for" — the inverse,
    where no checkbox is ticked, is exercised by its own test below.
    """
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client, h.authorize(client, client_id, scope=scope)
    )
    import re as _re

    form_token = _re.search(r'name="token" value="([^"]+)"', page.text).group(1)
    data = {"token": form_token, "decision": "approve"}
    for write_scope in ("rules:write", "watchlist:write"):
        if write_scope in scope.split():
            data.setdefault("grant_scope", [])
            data["grant_scope"].append(write_scope)
    # ``TestClient`` encodes a list value as repeated form fields.
    approved = client.post("/oauth/approve", data=data)
    code = h.query_of(approved)["code"]
    return client_id, h.exchange(client, client_id, code).json()


def _granted(client, scope, ticked) -> str:
    """Sign in asking for ``scope``, submit ``ticked``, return the token's scope."""
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(client, h.authorize(client, client_id, scope=scope))
    code = h.query_of(h.approve(client, page, grant_scope=ticked))["code"]
    return h.exchange(client, client_id, code).json()["scope"]


@pytest.mark.integration
def test_metadata_advertises_every_supported_scope(mcp):
    client, _ = mcp
    server = client.get("/.well-known/oauth-authorization-server").json()
    scopes = set(server["scopes_supported"])
    assert {"regress:read", "rules:write", "watchlist:write", "offline_access"} <= scopes
    resource = client.get("/.well-known/oauth-protected-resource").json()
    assert {"rules:write", "watchlist:write"} <= set(resource["scopes_supported"])


@pytest.mark.integration
def test_consent_shows_write_scope_as_unchecked_checkbox(mcp):
    """rules:write is shown separately from reading and starts off."""
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client, h.authorize(client, client_id, scope="regress:read rules:write")
    )
    assert page.status_code == 200
    assert "Change your saved trading rules" in page.text
    assert 'name="grant_scope"' in page.text
    assert 'value="rules:write"' in page.text
    # The box is listed, but unchecked — no ``checked`` attribute next to it.
    checkbox_html = page.text.split('value="rules:write"', 1)[0].rsplit("<input", 1)[1]
    assert "checked" not in checkbox_html


@pytest.mark.integration
@pytest.mark.parametrize(
    "scope", [None, "", "regress:read", "regress:read offline_access", "rules:write"]
)
def test_consent_offers_every_write_scope_whatever_was_requested(mcp, scope):
    """The owner can always opt in, even when the client asked only to read."""
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(client, h.authorize(client, client_id, scope=scope))
    assert page.status_code == 200
    boxes = re.findall(r'<input type="checkbox"[^>]*>', page.text)
    values = [re.search(r'value="([^"]+)"', box).group(1) for box in boxes]
    assert values == list(WRITE_SCOPES)
    assert not any("checked" in box for box in boxes)


@pytest.mark.integration
@pytest.mark.parametrize(
    "scope, expected",
    [
        (None, "regress:read offline_access"),
        ("regress:read", "regress:read"),
        (" ".join(SUPPORTED_SCOPES), "regress:read offline_access"),
    ],
)
def test_approval_without_ticking_grants_read_only(mcp, scope, expected):
    """Whatever the client asked for, no tick means no write scope."""
    client, _ = mcp
    assert _granted(client, scope, []) == expected


@pytest.mark.integration
def test_ticking_write_box_grants_write_scope(mcp):
    client, sessions = mcp
    _, tokens = _tokens_for(client, sessions, "regress:read rules:write")
    assert "rules:write" in tokens["scope"].split()
    assert "regress:read" in tokens["scope"].split()
    with sessions() as db:
        row = db.query(McpOAuthToken).filter_by(kind="access").one()
        assert "rules:write" in row.scope.split()


@pytest.mark.integration
@pytest.mark.parametrize(
    "ticked, expected",
    [
        (["rules:write"], "regress:read rules:write"),
        (["watchlist:write", "rules:write"], "regress:read rules:write watchlist:write"),
    ],
)
def test_ticked_write_is_granted_when_client_asked_only_to_read(mcp, ticked, expected):
    client, _ = mcp
    assert _granted(client, "regress:read", ticked) == expected


@pytest.mark.integration
def test_smuggled_grant_scope_values_are_ignored(mcp):
    """Only known write scopes can be granted through the form."""
    client, _ = mcp
    smuggled = ["admin:write", "offline_access", "rules:write watchlist:write", ""]
    assert _granted(client, "regress:read", smuggled) == "regress:read"
    assert (
        _granted(client, "regress:read", [*smuggled, "rules:write"])
        == "regress:read rules:write"
    )


@pytest.mark.integration
def test_unknown_scope_still_rejected(mcp):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    response = h.authorize(client, client_id, scope="regress:read admin:write")
    assert h.query_of(response)["error"] == "invalid_scope"


@pytest.mark.integration
def test_consent_shows_watchlist_write_as_unchecked_checkbox(mcp):
    """``watchlist:write`` gets its own opt-in checkbox, separate from the rules one."""
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client,
        h.authorize(
            client, client_id, scope="regress:read rules:write watchlist:write"
        ),
    )
    assert 'value="watchlist:write"' in page.text
    assert "Change the Regress watchlist" in page.text
    checkbox_html = page.text.split('value="watchlist:write"', 1)[0].rsplit("<input", 1)[1]
    assert "checked" not in checkbox_html


@pytest.mark.integration
@pytest.mark.parametrize(
    "ticked, other",
    [("watchlist:write", "rules:write"), ("rules:write", "watchlist:write")],
)
def test_ticking_one_write_box_does_not_grant_the_other(mcp, ticked, other):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client,
        h.authorize(client, client_id, scope="regress:read rules:write watchlist:write"),
    )
    approved = h.approve(client, page, grant_scope=[ticked])
    code = h.query_of(approved)["code"]
    granted = h.exchange(client, client_id, code).json()["scope"].split()
    assert ticked in granted
    assert other not in granted


@pytest.mark.integration
def test_watchlist_scope_from_sign_in_works_on_the_tool_and_survives_refresh(mcp):
    """Consent through to the tool call: the ticked scope is what the gate reads."""
    client, sessions = mcp
    h.seed(sessions)
    client_id, tokens = _tokens_for(client, sessions, "regress:read watchlist:write")
    refreshed = h.refresh(client, client_id, tokens["refresh_token"]).json()
    assert "watchlist:write" in refreshed["scope"].split()
    result = h.call_tool(
        client, refreshed["access_token"], "remove_from_watchlist", ticker="F"
    )
    assert not result.get("isError"), result
    assert result["structuredContent"]["count"] == 1


# --- Sign-ins in progress: persistence, browser cookie and rejections ---

EXPIRED_COPY = "This sign-in has expired. Please start the connection again from your app."


def _form_token(page) -> str:
    return re.search(r'name="token" value="([^"]+)"', page.text).group(1)


def _rejections(caplog) -> list[tuple[str, str]]:
    return [
        (record.step, record.reason)
        for record in caplog.records
        if getattr(record, "event", None) == "mcp_auth.sign_in_expired"
    ]


def _assert_expired(response):
    assert response.status_code == 400
    assert EXPIRED_COPY in response.text
    assert "Claude" not in response.text


@contextmanager
def _fresh_worker(sessions, cookies):
    """A new process, as far as the OAuth routes can tell.

    It has its own copy of the router module and its own database engine, so
    only what is in the database file carries over from other workers.
    """
    spec = importlib.util.spec_from_file_location("oauth_router_worker", oauth.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._fetch_github_login = AsyncMock(return_value="owner")
    engine = create_engine(
        sessions.kw["bind"].url, connect_args={"check_same_thread": False}
    )
    worker_sessions = sessionmaker(bind=engine)

    def worker_db():
        with worker_sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[get_db] = worker_db
    try:
        with TestClient(
            app, base_url=h.BASE_URL, follow_redirects=False, cookies=cookies
        ) as client:
            yield client
    finally:
        engine.dispose()


@pytest.mark.integration
def test_sign_in_survives_a_new_worker_at_every_step(mcp):
    client, sessions = mcp
    client_id = h.register(client).json()["client_id"]
    with _fresh_worker(sessions, None) as worker:
        started = h.authorize(worker, client_id)
        cookies = worker.cookies
    with _fresh_worker(sessions, cookies) as worker:
        page = worker.get(
            "/oauth/github/callback",
            params={"state": h.query_of(started)["state"], "code": "gh"},
        )
        assert page.status_code == 200
        cookies = worker.cookies
    with _fresh_worker(sessions, cookies) as worker:
        code = h.query_of(h.approve(worker, page))["code"]
    with _fresh_worker(sessions, None) as worker:
        tokens = h.exchange(worker, client_id, code).json()
    assert h.rpc(client, "tools/list", token=tokens["access_token"]).status_code == 200
    # A replay is still recognised by a worker that never saw the first use.
    with _fresh_worker(sessions, None) as worker:
        assert h.exchange(worker, client_id, code).json()["error"] == "invalid_grant"
    _assert_challenge(h.rpc(client, "tools/list", token=tokens["access_token"]))


@pytest.mark.integration
def test_concurrent_tabs_both_complete(mcp):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    started = [h.authorize(client, client_id, state=f"tab-{n}") for n in range(2)]
    pages = [h.github_callback(client, response) for response in started]
    for n, page in enumerate(pages):
        query = h.query_of(h.approve(client, page))
        assert query["state"] == f"tab-{n}"
        tokens = h.exchange(client, client_id, query["code"]).json()
        assert h.rpc(client, "tools/list", token=tokens["access_token"]).status_code == 200


@pytest.mark.integration
def test_browser_cookie_is_reused_and_refreshed_until_it_expires(mcp):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    browser = client.cookies[oauth.BROWSER_COOKIE]
    page = h.github_callback(client, started)
    for response in (started, page, h.authorize(client, client_id)):
        name_value, *attributes = response.headers["set-cookie"].split("; ")
        assert name_value == f"{oauth.BROWSER_COOKIE}={browser}"
        assert set(attributes) == {
            "HttpOnly", "Max-Age=600", "Path=/", "SameSite=lax", "Secure",
        }
    assert "set-cookie" not in h.approve(client, page).headers


@pytest.mark.integration
@pytest.mark.parametrize("bad", ["short", "a" * 129, "a" * 40 + "!"])
def test_malformed_browser_cookie_is_replaced(mcp, bad):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    client.cookies.set(oauth.BROWSER_COOKIE, bad)
    started = h.authorize(client, client_id)
    value = started.headers["set-cookie"].split(";")[0].split("=", 1)[1]
    assert value != bad
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", value)


@pytest.mark.integration
@pytest.mark.parametrize(
    "cookie, reason", [(None, "cookie_missing"), ("x" * 43, "cookie_mismatch")]
)
def test_wrong_browser_does_not_burn_the_sign_in(mcp, caplog, cookie, reason):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    browser = client.cookies[oauth.BROWSER_COOKIE]

    def use_cookie(value):
        client.cookies.clear()
        if value:
            client.cookies.set(oauth.BROWSER_COOKIE, value)

    use_cookie(cookie)
    _assert_expired(h.github_callback(client, started))
    use_cookie(browser)
    page = h.github_callback(client, started)
    assert page.status_code == 200

    use_cookie(cookie)
    _assert_expired(h.approve(client, page))
    use_cookie(browser)
    code = h.query_of(h.approve(client, page))["code"]
    assert h.exchange(client, client_id, code).status_code == 200
    assert _rejections(caplog) == [("github_callback", reason), ("approve", reason)]


@pytest.mark.integration
def test_second_use_of_a_sign_in_is_refused(mcp, caplog):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    page = h.github_callback(client, started)
    assert h.approve(client, page).status_code == 302
    _assert_expired(h.github_callback(client, started))
    _assert_expired(h.approve(client, page))
    assert _rejections(caplog) == [
        ("github_callback", "already_used"),
        ("approve", "already_used"),
    ]


@pytest.mark.integration
def test_losing_a_race_to_consume_is_refused(mcp, monkeypatch, caplog):
    """Another request consumes the row between the check and the update."""
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(client, h.authorize(client, client_id))
    monkeypatch.setattr(store, "consume_pending", lambda db, **_: None)
    _assert_expired(h.approve(client, page))
    assert _rejections(caplog) == [("approve", "already_used")]


@pytest.mark.integration
def test_expired_and_unknown_sign_ins_are_refused(mcp, caplog):
    client, sessions = mcp

    def expire_all():
        with sessions() as db:
            db.query(McpOAuthPending).update({"expires_at": int(time.time())})
            db.commit()

    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    page = h.github_callback(client, h.authorize(client, client_id))
    expire_all()
    _assert_expired(h.github_callback(client, started))
    _assert_expired(h.approve(client, page))
    _assert_expired(client.post("/oauth/approve", data={}))
    assert _rejections(caplog) == [
        ("github_callback", "missing_or_expired"),
        ("approve", "missing_or_expired"),
        ("approve", "missing_or_expired"),
    ]

    client_id, code = h.get_code(client)
    expire_all()
    assert h.exchange(client, client_id, code).json()["error"] == "invalid_grant"


@pytest.mark.integration
def test_rejection_logs_carry_no_secrets(mcp, caplog):
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    page = h.github_callback(client, started)
    browser = client.cookies[oauth.BROWSER_COOKIE]
    client.cookies.clear()
    client.cookies.set(oauth.BROWSER_COOKIE, "x" * 43)
    h.approve(client, page)
    records = [r for r in caplog.records if r.getMessage() == "mcp_auth.sign_in_expired"]
    assert len(records) == 1
    assert (records[0].levelname, records[0].outcome) == ("WARNING", "failed")
    logged = str(records[0].__dict__)
    for secret in (browser, "x" * 43, _form_token(page), h.query_of(started)["state"]):
        assert secret not in logged


@pytest.mark.integration
def test_other_error_pages_use_generic_wording(mcp):
    client, _ = mcp
    unknown = h.authorize(client, "unknown")
    assert "Unknown client. Remove the connector in your app and add it again." in unknown.text
    client_id = h.register(client).json()["client_id"]
    failed = h.github_callback(client, h.authorize(client, client_id), login=None)
    assert (
        "GitHub sign-in did not complete. Please start the connection again from your app."
        in failed.text
    )
    assert "Claude" not in unknown.text + failed.text


@pytest.mark.integration
def test_pending_keys_are_stored_hashed(mcp):
    client, sessions = mcp
    client_id = h.register(client).json()["client_id"]
    started = h.authorize(client, client_id)
    page = h.github_callback(client, started)
    code = h.query_of(h.approve(client, page))["code"]
    raw_keys = {
        "github_state": h.query_of(started)["state"],
        "approval": _form_token(page),
        "code": code,
    }
    with sessions() as db:
        rows = db.query(McpOAuthPending).all()
        assert {row.kind: row.key_hash for row in rows} == {
            kind: store.hash_token(raw) for kind, raw in raw_keys.items()
        }
        for raw in raw_keys.values():
            assert not any(raw in row.payload for row in rows)


# --- Pending store helpers ---


def _put(db, raw_key, kind="code", ttl_seconds=60, **extra):
    store.put_pending(
        db, kind=kind, raw_key=raw_key, payload={"k": raw_key}, ttl_seconds=ttl_seconds, **extra
    )


@pytest.mark.integration
def test_pending_row_is_consumed_once_and_stays_readable(mcp):
    _, sessions = mcp
    with sessions() as one, sessions() as two:
        _put(one, "a")
        assert store.get_pending(two, kind="code", raw_key="a") == ({"k": "a"}, None)
        assert store.consume_pending(two, kind="approval", raw_key="a") is None
        assert store.consume_pending(two, kind="code", raw_key="a") == {"k": "a"}
        assert store.consume_pending(one, kind="code", raw_key="a") is None
        payload, used_at = store.get_pending(one, kind="code", raw_key="a")
        assert payload == {"k": "a"}
        assert abs(used_at - time.time()) < 60
        assert store.get_pending(one, kind="approval", raw_key="a") is None


@pytest.mark.integration
def test_expired_pending_row_is_unusable_and_pruned_by_kind(mcp):
    _, sessions = mcp
    with sessions() as db:
        _put(db, "old", ttl_seconds=0)
        _put(db, "other-kind", kind="approval", ttl_seconds=0)
        assert store.get_pending(db, kind="code", raw_key="old") is None
        assert store.consume_pending(db, kind="code", raw_key="old") is None
        _put(db, "new")
        hashes = {row.key_hash for row in db.query(McpOAuthPending)}
    assert hashes == {store.hash_token("new"), store.hash_token("other-kind")}


@pytest.mark.integration
def test_pending_rows_are_bounded_oldest_first(mcp):
    _, sessions = mcp
    with sessions() as db:
        _put(db, "approval", kind="approval", ttl_seconds=1000)
        for ttl in (500, 100, 400, 200, 300):
            _put(db, str(ttl), ttl_seconds=ttl)
        _put(db, "newest", ttl_seconds=600, max_rows=3)
        hashes = {row.key_hash for row in db.query(McpOAuthPending)}
    assert hashes == {store.hash_token(k) for k in ("approval", "500", "400", "newest")}
