"""Read-only test account (issue #510).

Creating the GitHub account, editing the server's ``.env`` and setting GitHub Actions
secrets are manual steps, documented in ``deploy/RUNBOOK.md``.
"""

import base64
import json
import time
from pathlib import Path

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives import hashes, hmac, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from starlette.requests import Request

from app import auth
from app.auth import get_current_user
from app.config import settings
from app.mcp_auth import config as mcp_config
from app.models.database import McpOAuthToken
from scripts import mint_readonly_test_tokens as mint
from tests import mcp_helpers as mcp

SECRET = "test-secret-that-is-long-enough-for-hs256"
READONLY_DETAIL = "Read-only account cannot modify data"
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def users(monkeypatch):
    """``owner`` can write, ``bot`` is read-only, ``both`` is in both lists."""
    monkeypatch.setattr(settings, "nextauth_secret", SECRET)
    monkeypatch.setattr(settings, "allowed_users", "Owner, both")
    monkeypatch.setattr(settings, "readonly_users", " Bot ,BOTH,, ")


@pytest.fixture()
def api(client, users):
    """The real app with real auth (the shared fixture bypasses it)."""
    del client.app.dependency_overrides[get_current_user]
    return client


def bearer(username):
    claims = {"sub": "1", "username": username, "exp": int(time.time()) + 300}
    return {"Authorization": f"Bearer {jwt.encode(claims, SECRET, algorithm='HS256')}"}


def make_request(method, path, host="testserver"):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": [(b"host", host.encode())],
            "scheme": "https",
        }
    )


def protected_mutations():
    """Every non-GET ``/api`` route in the real app, minus the compute allowlist."""
    from app.main import app

    compute = {
        "/api/options/scan",
        "/api/options/scan/relax",
        "/api/regression/linear",
        "/api/regression/multi-factor",
        "/api/regression/rolling",
        "/api/regression/compare",
        "/api/positions/{position_id}/recovery-plan",
        "/api/journal/import/csv/preview",
    }
    return [
        (method, route.path)
        for route in app.routes
        if route.path.startswith("/api/") and route.path not in compute
        for method in sorted(route.methods - {"GET", "HEAD", "OPTIONS"})
    ]


# --- Lists ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("username", "expected"),
    [("bot", True), ("BOT", True), (" bot ", True), ("both", True), ("owner", False), ("", False)],
)
def test_is_readonly_user(users, username, expected):
    assert auth.is_readonly_user(username) is expected


@pytest.mark.unit
def test_nobody_is_readonly_when_unset(monkeypatch):
    monkeypatch.setattr(settings, "readonly_users", "")
    monkeypatch.setattr(settings, "allowed_users", "Owner")
    assert not auth.is_readonly_user("owner")
    assert not auth.is_readonly_user("")
    assert auth.get_effective_allowed_users() == ["owner"]


@pytest.mark.unit
def test_mcp_allows_both_lists(users):
    assert mcp_config.is_user_allowed("OWNER")
    assert mcp_config.is_user_allowed("Bot")
    assert not mcp_config.is_user_allowed("stranger")


# --- Request rule ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/api/settings", True),
        ("HEAD", "/api/settings", True),
        ("OPTIONS", "/api/settings", True),
        ("POST", "/api/options/scan", True),
        ("POST", "/api/options/scan/relax", True),
        ("POST", "/api/regression/linear", True),
        ("POST", "/api/positions/abc-1/recovery-plan", True),
        ("POST", "/api/journal/import/csv/preview", True),
        ("PUT", "/api/options/scan", False),
        ("DELETE", "/api/regression/linear", False),
        ("PATCH", "/api/settings", False),
        ("PURGE", "/api/settings", False),
        ("POST", "/api/options/scanner", False),
        ("POST", "/api/options/scan/other", False),
        ("POST", "/api/regression", False),
        ("POST", "/api/positions/a/b/recovery-plan", False),
        ("POST", "/api/journal/import/csv", False),
        ("POST", "/x/api/options/scan", False),
    ],
)
def test_readonly_request_rule(method, path, expected):
    assert auth._is_readonly_request(make_request(method, path)) is expected


@pytest.mark.unit
def test_host_header_cannot_spoof_an_allowlisted_path():
    request = make_request("POST", "/api/journal/trades", host="x/api/options/scan?")
    assert not auth._is_readonly_request(request)


# --- API ---


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/api/settings", "/api/journal/positions", "/api/watchlist"])
def test_readonly_user_can_get(api, path):
    assert api.get(path, headers=bearer("bot")).status_code == 200


@pytest.mark.integration
def test_readonly_user_can_scan(api):
    # An empty watchlist gives a 200 with a reason, without calling Schwab.
    body = {"ticker": "AAPL", "strategy": "cash_secured_put"}
    response = api.post("/api/options/scan", json=body, headers=bearer("bot"))
    assert response.status_code == 200, response.text


@pytest.mark.integration
@pytest.mark.parametrize(
    "path",
    [
        "/api/options/scan/relax",
        "/api/regression/linear",
        "/api/regression/multi-factor",
        "/api/regression/rolling",
        "/api/regression/compare",
        "/api/positions/missing/recovery-plan",
        "/api/journal/import/csv/preview",
    ],
)
def test_readonly_user_reaches_other_compute_endpoints(api, path):
    # The empty request gets past auth and fails in the route itself.
    assert api.post(path, headers=bearer("bot")).status_code in (404, 422)


@pytest.mark.integration
@pytest.mark.parametrize("username", ["bot", "BOTH"])
def test_readonly_user_is_refused_on_every_mutating_route(api, username):
    routes = protected_mutations()
    assert ("PUT", "/api/settings/rules") in routes
    assert ("DELETE", "/api/journal/all") in routes
    assert len(routes) >= 20
    for method, path in routes:
        response = api.request(method, path, headers=bearer(username))
        assert response.status_code == 403, (method, path)
        assert response.json() == {"detail": READONLY_DETAIL}


@pytest.mark.integration
@pytest.mark.parametrize("username", ["bot", "both"])
def test_refused_write_changes_nothing(api, username):
    body = {"ticker": "AAPL", "shares": 100, "broker_cost_basis": 15000, "strategy": "wheel",
            "opened_at": "2026-01-02"}
    refused = api.post("/api/journal/positions", json=body, headers=bearer(username))
    assert refused.status_code == 403
    listed = api.get("/api/journal/positions", headers=bearer("owner")).json()
    assert listed["positions"] == []
    # The same request is valid, so only the account made the difference.
    created = api.post("/api/journal/positions", json=body, headers=bearer("owner"))
    assert created.status_code == 201, created.text


@pytest.mark.integration
def test_allowed_user_keeps_write_access(api):
    rules = api.get("/api/settings/rules", headers=bearer("owner")).json()
    del rules["migration"]  # Response-only field.
    response = api.put("/api/settings/rules", json=rules, headers=bearer("owner"))
    assert response.status_code == 200, response.text


@pytest.mark.integration
def test_unlisted_user_is_still_refused(api):
    response = api.get("/api/settings", headers=bearer("stranger"))
    assert response.status_code == 403
    assert response.json() == {"detail": "User not authorized"}


@pytest.mark.integration
def test_unset_readonly_list_changes_nothing(api, monkeypatch):
    monkeypatch.setattr(settings, "readonly_users", "")
    monkeypatch.setattr(settings, "allowed_users", "")
    response = api.delete("/api/settings/cache", headers=bearer("anyone"))
    assert response.status_code == 200


# --- MCP ---


@pytest.fixture()
def mcp_client(tmp_path, monkeypatch):
    with mcp.mcp_app(tmp_path, monkeypatch) as (client, sessions):
        monkeypatch.setattr(settings, "nextauth_secret", SECRET)
        monkeypatch.setattr(settings, "allowed_users", "Owner,both")
        monkeypatch.setattr(settings, "readonly_users", "bot,both")
        mcp.seed(sessions)
        yield client, sessions


WRITE_SCOPES = "regress:read rules:write watchlist:write"
RULE_UPDATE = {"updates": {"entry.min_monthly_return_pct": 2.5}}


@pytest.mark.integration
@pytest.mark.parametrize("username", ["Bot", "both"])
def test_mcp_readonly_user_reads_but_never_writes(mcp_client, username):
    client, sessions = mcp_client
    token = mcp.issue(sessions, username=username, scope=WRITE_SCOPES).access_token
    before = mcp.call_tool(client, token, "get_rules")
    assert not before["isError"]
    for tool, arguments in [
        ("set_rules", RULE_UPDATE),
        ("set_rules", {**RULE_UPDATE, "dry_run": True}),
        ("add_to_watchlist", {"ticker": "MSFT"}),
        ("remove_from_watchlist", {"ticker": "AAPL"}),
    ]:
        result = mcp.call_tool(client, token, tool, **arguments)
        assert result["isError"], tool
        assert READONLY_DETAIL in result["content"][0]["text"]
    after = mcp.call_tool(client, token, "get_rules")
    assert after["structuredContent"]["rules"] == before["structuredContent"]["rules"]


@pytest.mark.integration
def test_mcp_allowed_user_can_still_write(mcp_client):
    client, sessions = mcp_client
    token = mcp.issue(sessions, scope=WRITE_SCOPES).access_token
    assert not mcp.call_tool(client, token, "set_rules", **RULE_UPDATE)["isError"]


@pytest.mark.integration
@pytest.mark.parametrize("login", ["bot", "Both"])
@pytest.mark.parametrize(
    "scope", [None, "regress:read offline_access", f"{WRITE_SCOPES} offline_access"]
)
def test_mcp_sign_in_never_offers_or_grants_writes_to_readonly_user(
    mcp_client, login, scope
):
    client, _ = mcp_client
    client_id = mcp.register(client).json()["client_id"]
    started = mcp.authorize(client, client_id, scope=scope)
    page = mcp.github_callback(client, started, login=login)
    assert page.status_code == 200
    assert 'name="grant_scope"' not in page.text
    # A crafted form still cannot add one.
    approved = mcp.approve(client, page, grant_scope=["rules:write", "watchlist:write"])
    tokens = mcp.exchange(client, client_id, mcp.query_of(approved)["code"]).json()
    assert tokens["scope"] == "regress:read offline_access"


@pytest.mark.integration
def test_mcp_user_made_readonly_before_approving_gets_no_writes(mcp_client, monkeypatch):
    """The approve step checks again, not just the page that offered the boxes."""
    client, _ = mcp_client
    client_id = mcp.register(client).json()["client_id"]
    page = mcp.github_callback(client, mcp.authorize(client, client_id), login="owner")
    assert 'name="grant_scope"' in page.text
    monkeypatch.setattr(settings, "readonly_users", "owner")
    approved = mcp.approve(client, page, grant_scope=["rules:write"])
    tokens = mcp.exchange(client, client_id, mcp.query_of(approved)["code"]).json()
    assert tokens["scope"] == "regress:read offline_access"


# --- Minting ---


def unb64(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def decrypt_session(token, cookie_name):
    """Decrypt an Auth.js v5 session cookie, checking its tag."""
    protected, encrypted_key, iv, ciphertext, tag = token.split(".")
    assert encrypted_key == ""
    header = json.loads(unb64(protected))
    assert (header["alg"], header["enc"]) == ("dir", "A256CBC-HS512")
    key = HKDF(
        hashes.SHA256(), 64, cookie_name.encode(),
        f"Auth.js Generated Encryption Key ({cookie_name})".encode(),
    ).derive(SECRET.encode())
    mac = hmac.HMAC(key[:32], hashes.SHA512())
    mac.update(protected.encode() + unb64(iv) + unb64(ciphertext))
    mac.update((len(protected) * 8).to_bytes(8, "big"))
    assert mac.finalize()[:32] == unb64(tag)
    decryptor = Cipher(algorithms.AES(key[32:]), modes.CBC(unb64(iv))).decryptor()
    padded = decryptor.update(unb64(ciphertext)) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return json.loads(unpadder.update(padded) + unpadder.finalize())


MINTERS = [mint.mint_session_cookie, mint.mint_api_token, mint.mint_mcp_token]


@pytest.mark.unit
@pytest.mark.parametrize("minter", MINTERS)
@pytest.mark.parametrize("username", ["owner", "stranger", ""])
def test_mint_refuses_non_readonly_user(users, minter, username):
    with pytest.raises(mint.MintError, match="READONLY_USERS"):
        minter(username)


@pytest.mark.unit
@pytest.mark.parametrize("minter", MINTERS)
@pytest.mark.parametrize("ttl", [-1, 0, 61, 1440])
def test_mint_enforces_ttl_limits(users, minter, ttl):
    with pytest.raises(mint.MintError, match="1 to 60"):
        minter("bot", ttl)


@pytest.mark.unit
@pytest.mark.parametrize(("args", "minutes"), [((), 15), ((60,), 60)])
def test_session_cookie_expires_on_time(users, args, minutes):
    claims = decrypt_session(mint.mint_session_cookie("Bot", *args), mint.SECURE_COOKIE)
    assert claims["username"] == "bot"
    assert claims["exp"] - claims["iat"] == minutes * 60
    assert claims["hardExp"] == claims["exp"]


@pytest.mark.unit
def test_mint_needs_the_secret(users, monkeypatch):
    monkeypatch.setattr(settings, "nextauth_secret", None)
    with pytest.raises(mint.MintError, match="NEXTAUTH_SECRET"):
        mint.mint_api_token("bot")


@pytest.mark.unit
def test_cli_prints_only_the_token_to_stdout(users, capsys):
    assert mint.main(["--username", "bot", "--type", "api"]) == 0
    out, err = capsys.readouterr()
    claims = jwt.decode(out.strip(), SECRET, algorithms=["HS256"])
    assert claims["exp"] - claims["iat"] == 15 * 60
    assert out.strip() not in err


@pytest.mark.unit
def test_cli_refuses_and_prints_no_token(users, capsys):
    assert mint.main(["--username", "owner", "--type", "session"]) == 1
    assert mint.main(["--username", "bot", "--type", "api", "--ttl-minutes", "61"]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.integration
def test_minted_api_token_reads_but_cannot_write(api):
    headers = {"Authorization": f"Bearer {mint.mint_api_token('bot')}"}
    assert api.get("/api/settings", headers=headers).status_code == 200
    assert api.delete("/api/settings/cache", headers=headers).status_code == 403


@pytest.mark.integration
def test_minted_mcp_token_is_read_only_and_short_lived(mcp_client):
    client, sessions = mcp_client
    token = mint.mint_mcp_token("bot", 5)
    assert not mcp.call_tool(client, token, "get_rules")["isError"]
    assert mcp.call_tool(client, token, "set_rules", **RULE_UPDATE)["isError"]
    with sessions() as db:
        row = db.query(McpOAuthToken).one()  # No refresh token beside it.
        assert (row.kind, row.scope) == ("access", "regress:read")
        assert 0 < row.expires_at - time.time() <= 5 * 60


@pytest.mark.integration
def test_mcp_mint_refuses_when_mcp_is_off(mcp_client, monkeypatch):
    monkeypatch.setattr(settings, "mcp_github_client_id", "")
    with pytest.raises(mint.MintError, match="not configured"):
        mint.mint_mcp_token("bot")


# --- Deploy config ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("compose", "services"),
    [
        ("docker-compose.yml", ["frontend"]),  # The backend reads backend/.env.
        ("docker-compose.qa.yml", ["qa-backend", "qa-frontend"]),
        ("docker-compose.prod.yml", ["backend", "frontend"]),
    ],
)
def test_compose_passes_readonly_users(compose, services):
    config = yaml.safe_load((REPO_ROOT / compose).read_text())
    for service in services:
        environment = config["services"][service]["environment"]
        assert "READONLY_USERS=${READONLY_USERS:-}" in environment
