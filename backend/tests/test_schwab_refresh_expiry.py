"""The Schwab refresh-token deadline: when it may move, and that every reader agrees.

Refreshing the access token does not extend Schwab's 7-day refresh token, so the
saved expiry and issue time may only change when the refresh token itself does.
"""

from argparse import Namespace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import cli
from app.config import settings
from app.models import database
from app.models.database import AppSetting
from app.services import dashboard, encryption, schwab_auth
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError, SchwabTokenManager
from app.services.schwab_client import SchwabClient

from . import mcp_helpers as h

EXPIRES = "schwab_refresh_token_expires"
ISSUED = "schwab_refresh_token_issued_at"
OLD_REFRESH = "schwab-secret-refresh"  # what mcp_helpers.seed stores


def ago(**delta) -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(**delta)


def save(sessions, **values):
    """Set app_settings rows; ``None`` deletes the row."""
    with sessions() as db:
        for key, value in values.items():
            db.query(AppSetting).filter(AppSetting.key == key).delete()
            if value is not None:
                db.add(AppSetting(key=key, value=value))
        db.commit()


def saved(sessions) -> dict:
    with sessions() as db:
        return {row.key: row.value for row in db.query(AppSetting)}


def schwab_answers(monkeypatch, **body):
    """Make Schwab's token endpoint return ``body`` and record each request."""
    posts = []

    def post(url, **kwargs):
        posts.append(kwargs["data"])
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(schwab_auth.httpx, "post", post)
    return posts


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    """The real app on its own database, with Schwab's API faked."""
    monkeypatch.setattr(SchwabClient, "get_quote", h.fake_quote)
    monkeypatch.setattr(settings, "schwab_app_key", "key")
    monkeypatch.setattr(settings, "schwab_app_secret", "secret")
    SchwabTokenManager().invalidate_token()
    with h.mcp_app(tmp_path, monkeypatch) as (client, sessions):
        # The token manager opens its own sessions; keep them on this database.
        monkeypatch.setattr(database, "SessionLocal", sessions)
        client.sessions = sessions
        client.mcp_token = h.issue(sessions).access_token
        yield client
    SchwabTokenManager().invalidate_token()


@pytest.fixture()
def due_for_refresh(app_client):
    """Signed in 5 days ago, with an access token that has run out."""
    issued = ago(days=5)
    h.seed(app_client.sessions, token_minutes=-1)
    save(
        app_client.sessions,
        **{ISSUED: issued.isoformat(), EXPIRES: (issued + timedelta(days=7)).isoformat()},
    )
    return app_client.sessions


# --- When the deadline moves ---


@pytest.mark.integration
@pytest.mark.parametrize(
    "extra",
    [{"refresh_token": OLD_REFRESH}, {}, {"refresh_token": None}, {"refresh_token": ""}],
    ids=["same", "omitted", "null", "empty"],
)
def test_refresh_without_a_new_refresh_token_keeps_the_deadline(
    due_for_refresh, monkeypatch, extra
):
    before = saved(due_for_refresh)
    posts = schwab_answers(monkeypatch, access_token="new-access", expires_in=1800, **extra)

    assert SchwabTokenManager().get_access_token() == "new-access"

    after = saved(due_for_refresh)
    assert [post["refresh_token"] for post in posts] == [OLD_REFRESH]
    assert after["schwab_refresh_token"] == OLD_REFRESH
    assert (after[EXPIRES], after[ISSUED]) == (before[EXPIRES], before[ISSUED])
    assert after["schwab_access_token"] == "new-access"
    assert datetime.fromisoformat(after["schwab_access_token_expires"]) > ago(minutes=-25)


@pytest.mark.integration
def test_refresh_with_a_new_refresh_token_restarts_the_deadline(due_for_refresh, monkeypatch):
    schwab_answers(monkeypatch, access_token="new-access", refresh_token="new-refresh")
    start = ago()

    SchwabTokenManager().get_access_token()

    after = saved(due_for_refresh)
    issued = datetime.fromisoformat(after[ISSUED])
    assert after["schwab_refresh_token"] == "new-refresh"
    assert start <= issued <= ago()
    assert datetime.fromisoformat(after[EXPIRES]) == issued + timedelta(days=7)


@pytest.mark.integration
def test_same_refresh_token_is_recognised_when_stored_encrypted(due_for_refresh, monkeypatch):
    """Ciphertext differs on every write, so the comparison must use the real value."""
    monkeypatch.setattr(schwab_auth, "get_encryption_key", lambda: "on")
    monkeypatch.setattr(schwab_auth, "encrypt_value", lambda value: f"ENC:{value}")
    monkeypatch.setattr(
        schwab_auth, "decrypt_value", lambda value: value.removeprefix("ENC:")
    )
    assert "schwab_refresh_token" in encryption.ENCRYPTED_SETTING_KEYS
    before = saved(due_for_refresh)
    schwab_answers(monkeypatch, access_token="new-access", refresh_token=OLD_REFRESH)

    SchwabTokenManager().get_access_token()

    after = saved(due_for_refresh)
    # A legacy plaintext row is still upgraded to ciphertext.
    assert after["schwab_refresh_token"] == f"ENC:{OLD_REFRESH}"
    assert (after[EXPIRES], after[ISSUED]) == (before[EXPIRES], before[ISSUED])


@pytest.mark.integration
def test_refresh_past_the_deadline_asks_for_a_new_login(due_for_refresh, monkeypatch):
    """The deadline check uses the same fallback (issued_at + 7 days) as the readers."""
    save(due_for_refresh, **{EXPIRES: None, ISSUED: ago(days=8).isoformat()})
    posts = schwab_answers(monkeypatch, access_token="new-access")
    with pytest.raises(SchwabAuthError) as error:
        SchwabTokenManager().get_access_token()
    assert error.value.code == SchwabAuthCode.TOKEN_EXPIRED
    assert posts == []


def assert_fresh_login(values, result=None):
    issued = datetime.fromisoformat(values[ISSUED])
    assert ago(minutes=1) <= issued <= ago()
    assert datetime.fromisoformat(values[EXPIRES]) == issued + timedelta(days=7)
    if result is not None:
        assert result["refresh_token_expires"] == values[EXPIRES]


@pytest.mark.integration
@pytest.mark.parametrize("refresh_token", [OLD_REFRESH, "new-refresh"])
def test_store_schwab_tokens_sets_both(due_for_refresh, refresh_token):
    """A login always restarts the 7 days."""
    with due_for_refresh() as db:
        result = schwab_auth.store_schwab_tokens(
            db, "key", "secret", {"access_token": "a", "refresh_token": refresh_token}
        )
    assert_fresh_login(saved(due_for_refresh), result)


@pytest.mark.integration
def test_cli_login_sets_both(due_for_refresh, monkeypatch, capsys):
    schwab_answers(monkeypatch, access_token="cli-access", refresh_token="cli-refresh")
    monkeypatch.setattr(database, "init_db", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _prompt: "https://127.0.0.1:8089/callback?code=c")

    cli.schwab_auth(Namespace(app_key="cli-key", app_secret="cli-secret"))

    after = saved(due_for_refresh)
    assert after["schwab_app_key"] == "cli-key"
    assert after["schwab_refresh_token"] == "cli-refresh"
    assert_fresh_login(after)
    assert after[EXPIRES] in capsys.readouterr().out


# --- Every reader agrees ---


def reported(client) -> dict:
    """``expires_at`` from every surface that reports it."""

    def tool(name):
        result = h.call_tool(client, client.mcp_token, name)
        assert not result.get("isError"), result
        return result["structuredContent"]

    manager = SchwabTokenManager()
    return {
        "get_connection_status": tool("get_connection_status")["connections"][0]["expires_at"],
        "get_positions": tool("get_positions")["schwab_connection"]["expires_at"],
        "get_cash": tool("get_cash")["schwab_connection"]["expires_at"],
        "get_health_status": tool("get_health_status")["checks"]["schwab"]["expires_at"],
        "dashboard": dashboard._build_schwab_status()[0]["expires_at"],
        "token_manager": manager.get_refresh_token_expiry(),  # routers/settings.py
    }


@pytest.mark.integration
@pytest.mark.parametrize("has_issued_at", [True, False])
def test_every_reader_reports_the_stored_expiry(app_client, has_issued_at):
    """The stored value wins even where it disagrees with issued_at + 7 days."""
    h.seed(app_client.sessions)
    stored = ago(days=-3).isoformat()
    issued = ago(days=1).isoformat() if has_issued_at else None
    save(app_client.sessions, **{EXPIRES: stored, ISSUED: issued})

    values = reported(app_client)
    assert values == dict.fromkeys(values, stored)

    (schwab,) = h.call_tool(app_client, app_client.mcp_token, "get_connection_status")[
        "structuredContent"
    ]["connections"]
    assert schwab["issued_at"] == issued
    assert set(schwab["null_reasons"]) == (set() if has_issued_at else {"issued_at"})


@pytest.mark.integration
def test_every_reader_falls_back_to_issued_at_plus_seven_days(app_client):
    h.seed(app_client.sessions)
    issued = ago(days=2)
    save(app_client.sessions, **{EXPIRES: None, ISSUED: issued.isoformat()})
    values = reported(app_client)
    assert values == dict.fromkeys(values, (issued + timedelta(days=7)).isoformat())


@pytest.mark.integration
def test_every_reader_says_unknown_when_nothing_was_recorded(app_client):
    h.seed(app_client.sessions)
    save(app_client.sessions, **{EXPIRES: None, ISSUED: None})
    values = reported(app_client)
    assert values == dict.fromkeys(values, None)


@pytest.mark.integration
def test_a_tool_call_that_refreshes_does_not_move_the_reported_expiry(
    app_client, due_for_refresh, monkeypatch
):
    """The production symptom: get_positions reported now + 7 days."""
    stored = saved(due_for_refresh)[EXPIRES]
    posts = schwab_answers(monkeypatch, access_token="new-access", refresh_token=OLD_REFRESH)
    values = reported(app_client)
    assert len(posts) == 1
    assert values == dict.fromkeys(values, stored)
