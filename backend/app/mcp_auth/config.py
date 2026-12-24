"""Derived MCP settings: whether the server is on, and its public URLs (#480)."""

from urllib.parse import urlsplit

from app.auth import _get_allowed_users
from app.config import settings

SCOPE_READ = "regress:read"
SCOPE_OFFLINE = "offline_access"
SUPPORTED_SCOPES = (SCOPE_READ, SCOPE_OFFLINE)

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
AUTH_SERVER_PATH = "/.well-known/oauth-authorization-server"


def public_url() -> str:
    """The externally visible origin, which is also the OAuth issuer."""
    return settings.mcp_public_url.strip().rstrip("/")


def resource_url() -> str:
    """The MCP endpoint URL, exactly as it is entered in Claude."""
    return f"{public_url()}/mcp"


def protected_resource_metadata_url() -> str:
    return f"{public_url()}{PROTECTED_RESOURCE_PATH}/mcp"


def allowed_redirect_uris() -> set[str]:
    return {
        uri.strip()
        for uri in settings.mcp_allowed_redirect_uris.split(",")
        if uri.strip()
    }


def is_user_allowed(username: str) -> bool:
    """True only for a listed login.

    Unlike the web app, an empty ``ALLOWED_USERS`` allows nobody here.
    """
    return bool(username) and username.lower() in _get_allowed_users()


def is_mcp_enabled() -> bool:
    """True when everything needed to run MCP safely is configured."""
    parts = urlsplit(public_url())
    is_local = parts.hostname in ("localhost", "127.0.0.1")
    is_secure = parts.scheme == "https" or (parts.scheme == "http" and is_local)
    return bool(
        is_secure
        and parts.hostname
        and not parts.path
        and settings.mcp_github_client_id
        and settings.mcp_github_client_secret
        and _get_allowed_users()
    )
