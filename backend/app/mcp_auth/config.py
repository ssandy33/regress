"""Derived MCP settings: whether the server is on, and its public URLs (#480)."""

from urllib.parse import urlsplit

from app.auth import get_effective_allowed_users
from app.config import settings

SCOPE_READ = "regress:read"
SCOPE_WRITE_RULES = "rules:write"
SCOPE_WRITE_WATCHLIST = "watchlist:write"
SCOPE_OFFLINE = "offline_access"

# Every write scope the MCP server knows about. A new write scope only has to be
# registered and labelled here (and the tool wired to require it via
# ``require_write_scope``) to pick up the same consent-screen opt-in,
# re-authorization message and owner-level kill switch that ``rules:write`` and
# ``watchlist:write`` already have. The list order drives the order of
# checkboxes on the consent screen; keep the most sensitive scopes at the top.
WRITE_SCOPES: tuple[str, ...] = (SCOPE_WRITE_RULES, SCOPE_WRITE_WATCHLIST)

SUPPORTED_SCOPES: tuple[str, ...] = (SCOPE_READ, *WRITE_SCOPES, SCOPE_OFFLINE)

# What each write scope says on the approval page. The label is shown verbatim
# next to a checkbox, so phrase it as an action the owner is approving. These
# are the user-facing names — keep them short and specific to one thing that
# can change.
WRITE_SCOPE_LABELS: dict[str, str] = {
    SCOPE_WRITE_RULES: "Change your saved trading rules",
    SCOPE_WRITE_WATCHLIST: "Change the Regress watchlist",
}

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
AUTH_SERVER_PATH = "/.well-known/oauth-authorization-server"

# RFC 8252 §7.3 loopback hosts. ``localhost`` is accepted alongside the IP
# literals so that MCP clients that follow the common Node/Python ecosystem
# convention of listening on ``http://localhost:<port>`` can register and
# complete the OAuth flow without a per-client allowlist entry.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# Grok Bot always registers this app link next to its https and localhost
# callbacks. Any app on a computer can claim a custom scheme, so it is never
# registered or redirected to. It is dropped rather than refused, because
# refusing one URI refuses the whole registration.
_IGNORED_REDIRECT_URIS = frozenset({"cursor://anysphere.cursor-mcp/oauth/callback"})


def public_url() -> str:
    """The externally visible origin, which is also the OAuth issuer."""
    return settings.mcp_public_url.strip().rstrip("/")


def resource_url() -> str:
    """The MCP endpoint URL, exactly as it is entered in Claude."""
    return f"{public_url()}/mcp"


def protected_resource_metadata_url() -> str:
    return f"{public_url()}{PROTECTED_RESOURCE_PATH}/mcp"


def allowed_redirect_uris() -> set[str]:
    """The explicit, exact-match redirect URI allowlist from configuration."""
    return {
        uri.strip()
        for uri in settings.mcp_allowed_redirect_uris.split(",")
        if uri.strip()
    }


def _is_loopback_redirect(uri: str) -> bool:
    """RFC 8252 §7.3 loopback redirect: ``http://<loopback>:<any port>/<path>``.

    Rejects anything with user info or a fragment so a URL like
    ``http://127.0.0.1@evil.example/cb`` cannot masquerade as loopback.
    """
    if not isinstance(uri, str) or not uri:
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    return (
        parts.scheme == "http"
        and (parts.hostname or "").lower() in _LOOPBACK_HOSTS
        and not parts.username
        and not parts.password
        and not parts.fragment
    )


def is_redirect_uri_allowed(uri: str) -> bool:
    """Is ``uri`` acceptable as a registered redirect URI for an MCP client?

    Two paths are allowed:

    1. Exact match against the configured ``MCP_ALLOWED_REDIRECT_URIS`` list
       (used for hosted connectors: Claude and Grok Bot by default).
    2. An RFC 8252 §7.3 loopback URI — ``http://localhost``, ``http://127.0.0.1``
       or ``http://[::1]`` on any port and any path. This is what standards
       compliant MCP clients that run on the user's own machine (Grok Bot,
       MCP Inspector, Claude Desktop local, ...) use.

    Non-loopback ``http://`` URIs are rejected so a plain-HTTP redirect to an
    arbitrary host cannot slip through.
    """
    if not isinstance(uri, str) or not uri:
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or parts.username or parts.password or not parts.hostname:
        return False
    if uri in allowed_redirect_uris():
        return True
    return _is_loopback_redirect(uri)


def without_ignored_redirect_uris(uris: list[str]) -> list[str]:
    """Drop the known app links that are never registered (RFC 7591 §3.2.1)."""
    return [uri for uri in uris if uri not in _IGNORED_REDIRECT_URIS]


def redirect_uri_matches_registered(uri: str, registered: list[str]) -> bool:
    """Does ``uri`` match one of ``registered`` closely enough to authorize?

    Exact string match wins first. When both sides are loopback URIs we apply
    RFC 8252 §7.3's port flexibility: the client may have registered a
    placeholder port (or none) and then bound a different ephemeral port at
    authorize time. Scheme, host and path (and query, if any) must still agree.
    """
    if uri in registered:
        return True
    if not _is_loopback_redirect(uri):
        return False
    try:
        request_parts = urlsplit(uri)
    except ValueError:
        return False
    for reg in registered:
        if not _is_loopback_redirect(reg):
            continue
        try:
            reg_parts = urlsplit(reg)
        except ValueError:
            continue
        if (
            request_parts.scheme == reg_parts.scheme
            and (request_parts.hostname or "").lower()
            == (reg_parts.hostname or "").lower()
            and request_parts.path == reg_parts.path
            and request_parts.query == reg_parts.query
        ):
            return True
    return False


def is_user_allowed(username: str) -> bool:
    """True only for a login in ``ALLOWED_USERS`` or ``READONLY_USERS``.

    Unlike the web app, two empty lists allow nobody here.
    """
    return bool(username) and username.lower() in get_effective_allowed_users()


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
        and get_effective_allowed_users()
    )
