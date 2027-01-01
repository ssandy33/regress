"""Tests for Schwab OAuth setup endpoints in settings router."""

from unittest.mock import patch, MagicMock
import httpx
import pytest
from cryptography.fernet import InvalidToken

from app.auth import get_current_user
from app.main import app
from app.models.database import AppSetting, get_db
from app.services.schwab_auth import (
    _read_setting,
    _upsert_setting,
    get_stored_schwab_credentials,
)


class TestSchwabAuthUrl:
    @pytest.mark.integration
    def test_generates_auth_url(self, client):
        resp = client.post("/api/settings/schwab/auth-url", json={"app_key": "test-key-123"})
        assert resp.status_code == 200
        data = resp.json()
        assert "auth_url" in data
        assert "test-key-123" in data["auth_url"]
        assert "redirect_uri" in data

    @pytest.mark.integration
    def test_empty_app_key_returns_422(self, client):
        resp = client.post("/api/settings/schwab/auth-url", json={"app_key": "  "})
        assert resp.status_code == 422

    @pytest.mark.integration
    def test_auth_url_includes_readonly_scope(self, client):
        # Regression for #125: Schwab's /trader/v1/accounts/{hash}/transactions
        # endpoint silently returns 200 + [] when the OAuth grant lacks scope.
        # Schwab's own Swagger UI documents scope=readonly as required for the
        # transactions endpoint.
        resp = client.post("/api/settings/schwab/auth-url", json={"app_key": "k"})
        assert resp.status_code == 200
        assert "scope=readonly" in resp.json()["auth_url"]


def _mock_token_response():
    mock = MagicMock()
    mock.json.return_value = {
        "access_token": "at-123",
        "refresh_token": "rt-456",
        "expires_in": 1800,
    }
    mock.raise_for_status = MagicMock()
    return mock


class TestSchwabCallback:
    @pytest.mark.integration
    def test_success(self, client):
        with patch("app.routers.settings.httpx.post", return_value=_mock_token_response()):
            resp = client.post("/api/settings/schwab/callback", json={
                "app_key": "key",
                "app_secret": "secret",
                "callback_url": "https://127.0.0.1:8089/callback?code=auth-code-xyz",
            })

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "access_token_expires" in data
        assert "refresh_token_expires" in data

    @pytest.mark.integration
    def test_tokens_persisted_in_db(self, client):
        """Verify tokens are actually stored in the database after successful exchange."""
        with patch("app.routers.settings.httpx.post", return_value=_mock_token_response()):
            resp = client.post("/api/settings/schwab/callback", json={
                "app_key": "my-key",
                "app_secret": "my-secret",
                "callback_url": "https://127.0.0.1:8089/callback?code=xyz",
            })
        assert resp.status_code == 200

        # Query DB directly via an endpoint that reads AppSettings
        # Use the settings health endpoint which calls is_configured()
        # Instead, check the DB through the test client's overridden session
        db_gen = app.dependency_overrides[get_db]()
        db = next(db_gen)
        try:
            access = db.query(AppSetting).filter(AppSetting.key == "schwab_access_token").first()
            refresh = db.query(AppSetting).filter(AppSetting.key == "schwab_refresh_token").first()
            app_key = db.query(AppSetting).filter(AppSetting.key == "schwab_app_key").first()
            assert access is not None and access.value
            assert refresh is not None and refresh.value
            assert app_key is not None and app_key.value == "my-key"
        finally:
            db.close()

    @pytest.mark.integration
    def test_no_code_in_url(self, client):
        resp = client.post("/api/settings/schwab/callback", json={
            "app_key": "key",
            "app_secret": "secret",
            "callback_url": "https://127.0.0.1:8089/callback",
        })
        assert resp.status_code == 422
        assert "authorization code" in resp.json()["detail"].lower()

    @pytest.mark.integration
    def test_token_exchange_http_error(self, client):
        error_resp = httpx.Response(401, request=httpx.Request("POST", "https://example.com"))
        with patch("app.routers.settings.httpx.post", side_effect=httpx.HTTPStatusError("", request=error_resp.request, response=error_resp)):
            resp = client.post("/api/settings/schwab/callback", json={
                "app_key": "key",
                "app_secret": "bad-secret",
                "callback_url": "https://127.0.0.1:8089/callback?code=invalid",
            })
        assert resp.status_code == 502
        assert "App Key and Secret" in resp.json()["detail"]

    @pytest.mark.integration
    def test_token_exchange_network_error(self, client):
        with patch("app.routers.settings.httpx.post", side_effect=httpx.ConnectError("connection refused")):
            resp = client.post("/api/settings/schwab/callback", json={
                "app_key": "key",
                "app_secret": "secret",
                "callback_url": "https://127.0.0.1:8089/callback?code=some-code",
            })
        assert resp.status_code == 502
        assert "Unable to reach Schwab API" in resp.json()["detail"]


@pytest.fixture()
def env_settings():
    """Env-level Schwab credentials, blank unless a test sets them."""
    with patch("app.services.schwab_auth.settings") as mock_settings:
        mock_settings.schwab_app_key = ""
        mock_settings.schwab_app_secret = ""
        yield mock_settings


_CALLBACK_URL = "https://127.0.0.1:8089/callback?code=auth-code-xyz"


def _seed_stored(**values):
    """Write app_settings rows through the client's in-memory DB."""
    db = next(app.dependency_overrides[get_db]())
    try:
        for key, value in values.items():
            _upsert_setting(db, key, value)
        db.commit()
    finally:
        db.close()


def _read_stored(key):
    db = next(app.dependency_overrides[get_db]())
    try:
        return _read_setting(db, key)
    finally:
        db.close()


@pytest.mark.usefixtures("env_settings")
class TestReconnectWithStoredCredentials:
    """Reconnecting falls back to the App Key / Secret saved in app_settings."""

    @pytest.mark.integration
    @pytest.mark.parametrize("body", [{}, {"app_key": None}, {"app_key": "  "}])
    def test_auth_url_blank_key_uses_stored_key(self, client, body):
        _seed_stored(schwab_app_key="stored-key", schwab_app_secret="stored-secret")
        resp = client.post("/api/settings/schwab/auth-url", json=body)
        assert resp.status_code == 200
        assert "client_id=stored-key&" in resp.json()["auth_url"]
        assert resp.json()["using_stored_credentials"] is True
        assert "stored-secret" not in resp.text

    @pytest.mark.integration
    def test_auth_url_supplied_key_wins_over_stored(self, client):
        _seed_stored(schwab_app_key="stored-key")
        resp = client.post("/api/settings/schwab/auth-url", json={"app_key": "typed-key"})
        assert "client_id=typed-key&" in resp.json()["auth_url"]
        assert resp.json()["using_stored_credentials"] is False

    @pytest.mark.integration
    def test_auth_url_nothing_stored_returns_422(self, client):
        resp = client.post("/api/settings/schwab/auth-url", json={})
        assert resp.status_code == 422
        assert "No stored Schwab App Key" in resp.json()["detail"]

    @pytest.mark.integration
    def test_callback_uses_stored_key_and_secret(self, client, caplog):
        _seed_stored(schwab_app_key="stored-key", schwab_app_secret="stored-secret")
        with caplog.at_level("DEBUG"), patch(
            "app.routers.settings.httpx.post", return_value=_mock_token_response()
        ) as post:
            resp = client.post(
                "/api/settings/schwab/callback", json={"callback_url": _CALLBACK_URL}
            )
        assert resp.status_code == 200
        assert post.call_args.kwargs["auth"] == ("stored-key", "stored-secret")
        assert "stored-secret" not in resp.text
        assert "stored-key" not in resp.text
        assert "stored-secret" not in caplog.text
        assert "stored-key" not in caplog.text
        # The credentials survive, so the next reconnect works too.
        assert _read_stored("schwab_app_key") == "stored-key"
        assert _read_stored("schwab_app_secret") == "stored-secret"
        assert _read_stored("schwab_refresh_token") == "rt-456"

    @pytest.mark.integration
    @pytest.mark.parametrize(
        "typed, expected_auth",
        [
            ({"app_key": "typed-key"}, ("typed-key", "stored-secret")),
            ({"app_secret": "typed-secret"}, ("stored-key", "typed-secret")),
            (
                {"app_key": "typed-key", "app_secret": "typed-secret"},
                ("typed-key", "typed-secret"),
            ),
        ],
    )
    def test_callback_key_and_secret_fall_back_independently(
        self, client, typed, expected_auth
    ):
        _seed_stored(schwab_app_key="stored-key", schwab_app_secret="stored-secret")
        with patch(
            "app.routers.settings.httpx.post", return_value=_mock_token_response()
        ) as post:
            resp = client.post(
                "/api/settings/schwab/callback",
                json={**typed, "callback_url": _CALLBACK_URL},
            )
        assert resp.status_code == 200
        assert post.call_args.kwargs["auth"] == expected_auth

    @pytest.mark.integration
    @pytest.mark.parametrize(
        "stored, missing",
        [({}, "App Key"), ({"schwab_app_key": "stored-key"}, "App Secret")],
    )
    def test_callback_missing_credentials_returns_422(self, client, stored, missing):
        _seed_stored(**stored)
        with patch("app.routers.settings.httpx.post") as post:
            resp = client.post(
                "/api/settings/schwab/callback", json={"callback_url": _CALLBACK_URL}
            )
        assert resp.status_code == 422
        assert f"No stored Schwab {missing};" in resp.json()["detail"]
        post.assert_not_called()

    @pytest.mark.integration
    def test_env_credentials_win_over_stored(self, client, env_settings):
        env_settings.schwab_app_key = "env-key"
        env_settings.schwab_app_secret = "env-secret"
        _seed_stored(schwab_app_key="stored-key", schwab_app_secret="stored-secret")
        auth_url = client.post("/api/settings/schwab/auth-url", json={})
        with patch(
            "app.routers.settings.httpx.post", return_value=_mock_token_response()
        ) as post:
            callback = client.post(
                "/api/settings/schwab/callback", json={"callback_url": _CALLBACK_URL}
            )
        assert "client_id=env-key&" in auth_url.json()["auth_url"]
        assert callback.status_code == 200
        assert post.call_args.kwargs["auth"] == ("env-key", "env-secret")
        assert "env-secret" not in auth_url.text + callback.text

    @pytest.mark.integration
    def test_exchange_failure_does_not_leak_secret(self, client, caplog):
        _seed_stored(schwab_app_key="stored-key", schwab_app_secret="stored-secret")
        request = httpx.Request("POST", "https://example.com")
        error = httpx.HTTPStatusError(
            "401", request=request, response=httpx.Response(401, request=request)
        )
        with patch("app.routers.settings.httpx.post", side_effect=error):
            resp = client.post(
                "/api/settings/schwab/callback", json={"callback_url": _CALLBACK_URL}
            )
        assert resp.status_code == 502
        assert "stored-secret" not in resp.text + caplog.text

    @pytest.mark.integration
    def test_routes_still_require_a_session(self, client):
        del app.dependency_overrides[get_current_user]
        with patch("app.auth.is_auth_configured", return_value=True):
            auth_url = client.post("/api/settings/schwab/auth-url", json={})
            callback = client.post(
                "/api/settings/schwab/callback", json={"callback_url": _CALLBACK_URL}
            )
        assert auth_url.status_code == 401
        assert callback.status_code == 401


@pytest.mark.usefixtures("env_settings")
class TestGetStoredSchwabCredentials:
    @pytest.mark.unit
    def test_returns_stripped_values(self):
        values = {"schwab_app_key": " k ", "schwab_app_secret": "s"}
        with patch(
            "app.services.schwab_auth._read_setting", side_effect=lambda _db, k: values[k]
        ):
            assert get_stored_schwab_credentials(None) == ("k", "s")

    @pytest.mark.unit
    def test_missing_values_are_blank(self):
        with patch("app.services.schwab_auth._read_setting", return_value=None):
            assert get_stored_schwab_credentials(None) == ("", "")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "read", [{"side_effect": InvalidToken}, {"return_value": "ENC:ciphertext"}]
    )
    def test_undecryptable_values_count_as_missing(self, read):
        with patch("app.services.schwab_auth._read_setting", **read):
            assert get_stored_schwab_credentials(None) == ("", "")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "env_key, env_secret, expected",
        [
            ("env-key", "env-secret", ("env-key", "env-secret")),
            ("env-key", "", ("env-key", "db-secret")),
            ("", "env-secret", ("db-key", "env-secret")),
        ],
    )
    def test_env_value_wins_per_field(self, env_settings, env_key, env_secret, expected):
        env_settings.schwab_app_key = env_key
        env_settings.schwab_app_secret = env_secret
        values = {"schwab_app_key": "db-key", "schwab_app_secret": "db-secret"}
        with patch(
            "app.services.schwab_auth._read_setting", side_effect=lambda _db, k: values[k]
        ):
            assert get_stored_schwab_credentials(None) == expected

    @pytest.mark.unit
    def test_env_values_used_when_stored_ones_are_undecryptable(self, env_settings):
        env_settings.schwab_app_key = "env-key"
        env_settings.schwab_app_secret = "env-secret"
        with patch("app.services.schwab_auth._read_setting", side_effect=InvalidToken):
            assert get_stored_schwab_credentials(None) == ("env-key", "env-secret")
