"""OAuth and access control for the MCP endpoint (issue #480).

Manual steps that are not automatable: creating the GitHub OAuth App, and adding
the connector in Claude. See "Connect Claude" in the README.
"""

import time

import pytest

from app.config import settings
from app.mcp_auth import store
from app.models.database import McpOAuthClient, McpOAuthToken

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
def test_read_only_sign_in_has_no_write_checkbox(mcp):
    """When a client asks for reading only, the approval page offers no writes."""
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client, h.authorize(client, client_id, scope="regress:read offline_access")
    )
    assert "grant_scope" not in page.text
    assert "Change your saved trading rules" not in page.text


@pytest.mark.integration
def test_default_approval_grants_read_only_even_when_write_requested(mcp):
    """Approving without ticking the box issues a read-only token."""
    client, sessions = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client, h.authorize(client, client_id, scope="regress:read rules:write")
    )
    # Approve, but do not tick the write box.
    approved = h.approve(client, page)
    code = h.query_of(approved)["code"]
    tokens = h.exchange(client, client_id, code).json()
    assert "rules:write" not in tokens["scope"].split()
    assert "regress:read" in tokens["scope"].split()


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
def test_approve_cannot_grant_a_scope_the_client_did_not_request(mcp):
    """A smuggled grant_scope field for an un-requested write is ignored."""
    client, _ = mcp
    client_id = h.register(client).json()["client_id"]
    page = h.github_callback(
        client, h.authorize(client, client_id, scope="regress:read")
    )
    import re as _re

    form_token = _re.search(r'name="token" value="([^"]+)"', page.text).group(1)
    approved = client.post(
        "/oauth/approve",
        data={
            "token": form_token,
            "decision": "approve",
            "grant_scope": ["rules:write", "watchlist:write"],
        },
    )
    code = h.query_of(approved)["code"]
    tokens = h.exchange(client, client_id, code).json()
    assert "rules:write" not in tokens["scope"].split()
    assert "watchlist:write" not in tokens["scope"].split()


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
