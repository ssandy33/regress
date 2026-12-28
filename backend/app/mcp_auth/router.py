"""OAuth authorization server for the MCP endpoint (issue #480).

Flow: the client registers itself (RFC 7591), then opens ``/oauth/authorize`` in the
browser with a PKCE S256 challenge. We send the browser to GitHub to find out who
it is, check the login against ``ALLOWED_USERS`` and ``READONLY_USERS``, ask for approval, and return a
one-time code that the client swaps for tokens at ``/oauth/token``.

Sign-ins in progress are kept in SQLite (see ``store.put_pending``), so they
survive a restart and any worker can handle the next step.
"""

import base64
import hashlib
import html
import json
import logging
import re
import secrets
from dataclasses import asdict, dataclass
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import is_readonly_user
from app.config import settings
from app.mcp_auth import store
from app.mcp_auth.config import (
    AUTH_SERVER_PATH,
    PROTECTED_RESOURCE_PATH,
    SCOPE_OFFLINE,
    SCOPE_READ,
    SUPPORTED_SCOPES,
    WRITE_SCOPE_LABELS,
    WRITE_SCOPES,
    is_mcp_enabled,
    is_redirect_uri_allowed,
    is_user_allowed,
    public_url,
    redirect_uri_matches_registered,
    resource_url,
    without_ignored_redirect_uris,
)
from app.models.database import get_db

logger = logging.getLogger(__name__)

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_TIMEOUT_SECONDS = 8

SIGN_IN_TTL_SECONDS = 10 * 60
CODE_TTL_SECONDS = 60
BROWSER_COOKIE = "__Host-regress-mcp"

# ``McpOAuthPending.kind`` values.
_AT_GITHUB = "github_state"
_AWAITING_APPROVAL = "approval"
_CODE = "code"

_SIGN_IN_EXPIRED = "This sign-in has expired. Please start the connection again from your app."

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_BROWSER_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")
_VERIFIER_RE = re.compile(r"[A-Za-z0-9._~-]{43,128}")


def _require_enabled() -> None:
    if not is_mcp_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(
    tags=["mcp-oauth"], include_in_schema=False, dependencies=[Depends(_require_enabled)]
)


# --- Sign-ins and codes in progress ---


@dataclass
class _SignIn:
    """One browser sign-in, from ``/oauth/authorize`` to the approval click."""

    client_id: str
    client_name: str
    redirect_uri: str
    client_state: str | None
    code_challenge: str
    # The scopes the client asked for, deduplicated and always including
    # ``regress:read``. Every requested write scope is kept here so the
    # approval page can show it, but a write scope only becomes part of the
    # issued token's scope when the owner ticks its checkbox. Granting is done
    # in ``approve``, not here.
    requested_scope: str
    browser: str  # must match the browser's cookie on every later step
    username: str = ""
    # Set by ``approve`` from ``requested_scope`` and the write-scope
    # checkboxes. Falls back to ``requested_scope`` only on paths that bypass
    # the owner's approval (today only tests that call ``issue_tokens``
    # directly).
    granted_scope: str = ""


# --- Metadata ---


@router.get(PROTECTED_RESOURCE_PATH)
@router.get(PROTECTED_RESOURCE_PATH + "/mcp")
def protected_resource_metadata() -> dict:
    """RFC 9728."""
    return {
        "resource": resource_url(),
        "authorization_servers": [public_url()],
        "scopes_supported": list(SUPPORTED_SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "Regress (read-only)",
    }


@router.get(AUTH_SERVER_PATH)
def authorization_server_metadata() -> dict:
    """RFC 8414."""
    base = public_url()
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": list(SUPPORTED_SCOPES),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
    }


# --- Helpers ---


def _oauth_error(error: str, description: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status_code,
        headers=_NO_STORE,
    )


def _page(title: str, body: str, status_code: int = 200, form_target: str = "") -> HTMLResponse:
    """Render a small standalone page. ``body`` must already be escaped."""
    content = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)}</title><style>"
        "body{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem}"
        "button{font:inherit;padding:.5rem 1rem;margin-right:.5rem}"
        f"</style></head><body><h1>{html.escape(title)}</h1>{body}</body></html>"
    )
    csp = (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
        f"base-uri 'none'; form-action 'self' {form_target}".strip()
    )
    return HTMLResponse(
        content,
        status_code=status_code,
        headers={
            **_NO_STORE,
            "Content-Security-Policy": csp,
            "Referrer-Policy": "no-referrer",
        },
    )


def _error_page(message: str, status_code: int = 400) -> HTMLResponse:
    return _page("Sign-in failed", f"<p>{html.escape(message)}</p>", status_code)


def _back_to_client(redirect_uri: str, params: dict[str, str], state: str | None) -> Response:
    if state is not None:
        params = {**params, "state": state}
    separator = "&" if urlsplit(redirect_uri).query else "?"
    return RedirectResponse(
        f"{redirect_uri}{separator}{urlencode(params)}", status_code=302, headers=_NO_STORE
    )


def _same_browser(request: Request, sign_in: _SignIn) -> bool:
    cookie = request.cookies.get(BROWSER_COOKIE, "")
    return secrets.compare_digest(cookie.encode(), sign_in.browser.encode())


def _set_browser_cookie(response: Response, browser: str) -> None:
    """Tie the sign-in to this browser, so its URLs are useless elsewhere."""
    response.set_cookie(
        BROWSER_COOKIE,
        browser,
        max_age=SIGN_IN_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _sign_in_expired(step: str, reason: str) -> HTMLResponse:
    """Log why a sign-in was refused. The page itself does not say."""
    logger.warning(
        "mcp_auth.sign_in_expired",
        extra={
            "event": "mcp_auth.sign_in_expired",
            "outcome": "failed",
            "step": step,
            "reason": reason,
        },
    )
    return _error_page(_SIGN_IN_EXPIRED)


def _take_sign_in(
    request: Request, db: Session, *, kind: str, raw_key: str, step: str
) -> _SignIn | HTMLResponse:
    """Consume a pending sign-in, or return the error page to send instead.

    The browser is checked before anything is consumed, so a request from
    elsewhere cannot use up a sign-in that is still valid.
    """
    found = store.get_pending(db, kind=kind, raw_key=raw_key)
    if found is None:
        return _sign_in_expired(step, "missing_or_expired")
    payload, used_at = found
    if used_at is not None:
        return _sign_in_expired(step, "already_used")
    sign_in = _SignIn(**payload)
    if not _same_browser(request, sign_in):
        has_cookie = bool(request.cookies.get(BROWSER_COOKIE))
        return _sign_in_expired(step, "cookie_mismatch" if has_cookie else "cookie_missing")
    if store.consume_pending(db, kind=kind, raw_key=raw_key) is None:
        # A concurrent request got there first.
        return _sign_in_expired(step, "already_used")
    return sign_in


def _resolve_scope(requested: str | None) -> str | None:
    """Return the requested scope, or ``None`` if an unknown scope was asked for.

    The returned string always includes :data:`SCOPE_READ`; a client that asks
    for no scope at all still gets a read-only sign-in. Write scopes stay in
    the request here but are *not* automatically granted — the consent screen
    makes the owner opt in to each one separately. See
    :func:`_resolve_granted_scope` for the issue-time filtering.
    """
    scopes = (requested or "").split()
    if any(scope not in SUPPORTED_SCOPES for scope in scopes):
        return None
    return " ".join(dict.fromkeys([SCOPE_READ, *scopes]))


def _requested_write_scopes(scope: str) -> list[str]:
    """Return the write scopes present in ``scope``, in :data:`WRITE_SCOPES` order.

    Used to render one checkbox per requested write scope on the approval
    page, and to pick which scopes are eligible for grant after the owner
    submits that form.
    """
    present = set(scope.split())
    return [write_scope for write_scope in WRITE_SCOPES if write_scope in present]


def _resolve_granted_scope(requested: str, approved_writes: set[str]) -> str:
    """Build the scope string actually written into the issued token.

    Always carries :data:`SCOPE_READ`. A write scope is kept only when the
    owner ticked its checkbox on the approval page, so a client that asked for
    ``rules:write`` but was approved only for reading ends up with the same
    read-only token today's ``regress:read`` sign-ins already issue.
    ``offline_access`` passes through unchanged because it is a refresh-token
    hint, not a permission.
    """
    requested_parts = requested.split()
    granted: list[str] = [SCOPE_READ]
    for part in requested_parts:
        if part == SCOPE_READ:
            continue
        if part in WRITE_SCOPES and part in approved_writes:
            granted.append(part)
        elif part == SCOPE_OFFLINE:
            granted.append(part)
    return " ".join(dict.fromkeys(granted))


# --- Registration ---


@router.post("/oauth/register")
async def register(request: Request, db: Session = Depends(get_db)) -> Response:
    """Dynamic Client Registration (RFC 7591). Every client is public."""
    try:
        body = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        body = None
    if not isinstance(body, dict):
        return _oauth_error("invalid_client_metadata", "The body must be a JSON object.")

    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return _oauth_error("invalid_redirect_uri", "redirect_uris is required.")
    uris = without_ignored_redirect_uris(uris)
    if not uris or not all(is_redirect_uri_allowed(uri) for uri in uris):
        return _oauth_error("invalid_redirect_uri", "That redirect URI is not allowed.")

    name = body.get("client_name")
    name = name.strip()[:80] if isinstance(name, str) and name.strip() else "Unnamed client"
    client = store.register_client(db, name, uris)
    return JSONResponse(
        {
            "client_id": client.client_id,
            "client_id_issued_at": client.created_at,
            "client_name": client.client_name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        status_code=201,
        headers=_NO_STORE,
    )


# --- Authorization ---


@router.get("/oauth/authorize")
def authorize(request: Request, db: Session = Depends(get_db)) -> Response:
    """Validate the request, then send the browser to GitHub."""
    query = request.query_params
    client = store.get_client(db, query.get("client_id", ""))
    redirect_uri = query.get("redirect_uri", "")
    # Until both of these check out, never redirect: the target is untrusted.
    if client is None:
        return _error_page("Unknown client. Remove the connector in your app and add it again.")
    if (
        not redirect_uri_matches_registered(redirect_uri, store.client_redirect_uris(client))
        or not is_redirect_uri_allowed(redirect_uri)
    ):
        return _error_page("The redirect address is not registered for this client.")

    state = query.get("state")

    def reject(error: str, description: str) -> Response:
        params = {"error": error, "error_description": description}
        return _back_to_client(redirect_uri, params, state)

    if query.get("response_type") != "code":
        return reject("unsupported_response_type", "Only response_type=code is supported.")
    challenge = query.get("code_challenge", "")
    if query.get("code_challenge_method") != "S256" or not _CHALLENGE_RE.fullmatch(challenge):
        return reject("invalid_request", "PKCE with S256 is required.")
    if query.get("resource", resource_url()).rstrip("/") != resource_url():
        return reject("invalid_target", "Unknown resource.")
    scope = _resolve_scope(query.get("scope"))
    if scope is None:
        return reject("invalid_scope", "Unknown scope.")

    github_state = secrets.token_urlsafe(32)
    # Reuse the browser's value, so a second tab does not invalidate the first.
    browser = request.cookies.get(BROWSER_COOKIE, "")
    if not _BROWSER_RE.fullmatch(browser):
        browser = secrets.token_urlsafe(32)
    sign_in = _SignIn(
        client_id=client.client_id,
        client_name=client.client_name,
        redirect_uri=redirect_uri,
        client_state=state,
        code_challenge=challenge,
        requested_scope=scope,
        browser=browser,
    )
    store.put_pending(
        db,
        kind=_AT_GITHUB,
        raw_key=github_state,
        payload=asdict(sign_in),
        ttl_seconds=SIGN_IN_TTL_SECONDS,
    )
    params = {
        "client_id": settings.mcp_github_client_id,
        "redirect_uri": f"{public_url()}/oauth/github/callback",
        "state": github_state,
        "allow_signup": "false",
    }
    response = RedirectResponse(
        f"{GITHUB_AUTHORIZE_URL}?{urlencode(params)}", status_code=302, headers=_NO_STORE
    )
    _set_browser_cookie(response, browser)
    return response


async def _fetch_github_login(code: str) -> str | None:
    """Swap a GitHub code for the login behind it. The GitHub token is discarded."""
    try:
        async with httpx.AsyncClient(timeout=GITHUB_TIMEOUT_SECONDS) as client:
            token_response = await client.post(
                GITHUB_TOKEN_URL,
                data={
                    "client_id": settings.mcp_github_client_id,
                    "client_secret": settings.mcp_github_client_secret,
                    "code": code,
                    "redirect_uri": f"{public_url()}/oauth/github/callback",
                },
                headers={"Accept": "application/json"},
            )
            token_response.raise_for_status()
            token = token_response.json().get("access_token")
            if not token:
                return None
            user_response = await client.get(
                GITHUB_USER_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            user_response.raise_for_status()
            login = user_response.json().get("login")
            return login if isinstance(login, str) and login else None
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning(
            "mcp_auth.github",
            extra={
                "event": "mcp_auth.github",
                "outcome": "failed",
                "error_class": type(exc).__name__,
            },
        )
        return None


@router.get("/oauth/github/callback")
async def github_callback(request: Request, db: Session = Depends(get_db)) -> Response:
    """GitHub sends the browser back here. Check who it is, then ask for approval."""
    sign_in = _take_sign_in(
        request,
        db,
        kind=_AT_GITHUB,
        raw_key=request.query_params.get("state", ""),
        step="github_callback",
    )
    if isinstance(sign_in, Response):
        return sign_in
    code = request.query_params.get("code")
    if not code:
        return _back_to_client(
            sign_in.redirect_uri, {"error": "access_denied"}, sign_in.client_state
        )
    login = await _fetch_github_login(code)
    if login is None:
        return _error_page(
            "GitHub sign-in did not complete. Please start the connection again from your app.",
            502,
        )
    if not is_user_allowed(login):
        logger.warning(
            "mcp_auth.denied", extra={"event": "mcp_auth.denied", "outcome": "failed"}
        )
        return _error_page("This GitHub account does not have access.", 403)

    sign_in.username = login
    if is_readonly_user(login):
        # Never offer or grant a write scope that every write tool would refuse.
        sign_in.requested_scope = _resolve_granted_scope(sign_in.requested_scope, set())
    form_token = secrets.token_urlsafe(32)
    store.put_pending(
        db,
        kind=_AWAITING_APPROVAL,
        raw_key=form_token,
        payload=asdict(sign_in),
        ttl_seconds=SIGN_IN_TTL_SECONDS,
    )
    target = urlsplit(sign_in.redirect_uri)

    write_section = ""
    requested_writes = _requested_write_scopes(sign_in.requested_scope)
    if requested_writes:
        # Each write scope is its own unchecked checkbox so reading and writing
        # are two independent approvals on the same screen. The scope name is
        # the input value — ``approve`` filters granted writes against the
        # requested set, so a smuggled extra value cannot widen the grant.
        checkboxes = "".join(
            f'<label><input type="checkbox" name="grant_scope" '
            f'value="{html.escape(scope)}"> '
            f'{html.escape(WRITE_SCOPE_LABELS[scope])} '
            f'(<code>{html.escape(scope)}</code>)</label><br>'
            for scope in requested_writes
        )
        write_section = (
            "<p><strong>Also requested:</strong> extra permission to change "
            "what is saved in Regress. These are off by default — tick only the "
            "ones you want to grant.</p>"
            f'<div class="write-scopes">{checkboxes}</div>'
        )

    response = _page(
        "Connect to Regress?",
        f"<p><strong>{html.escape(sign_in.client_name)}</strong> wants read-only access to your "
        "positions, open options, cash, trade history, option scans, trading rules, watchlist "
        "and Schwab sign-in status.</p>"
        f"<p>Signed in to GitHub as <strong>{html.escape(login)}</strong>. Approving sends you to "
        f"<strong>{html.escape(target.netloc)}</strong>.</p>"
        "<p>Only approve this if you just started this connection yourself.</p>"
        '<form method="post" action="/oauth/approve">'
        f'<input type="hidden" name="token" value="{html.escape(form_token)}">'
        f'{write_section}'
        '<button name="decision" value="approve">Approve</button>'
        '<button name="decision" value="deny">Cancel</button></form>',
        form_target=f"{target.scheme}://{target.netloc}",
    )
    # The approval step gets its own full TTL, so the cookie must last as long.
    _set_browser_cookie(response, sign_in.browser)
    return response


@router.post("/oauth/approve")
async def approve(request: Request, db: Session = Depends(get_db)) -> Response:
    """Handle the approval form and return a one-time code to the client."""
    form = await request.form()
    sign_in = _take_sign_in(
        request,
        db,
        kind=_AWAITING_APPROVAL,
        raw_key=str(form.get("token", "")),
        step="approve",
    )
    if isinstance(sign_in, Response):
        return sign_in
    if form.get("decision") != "approve":
        params = {"error": "access_denied"}
    else:
        # Only keep a write scope the owner ticked. The checkbox values are
        # intersected with the requested set so a crafted form submission
        # cannot escalate beyond what the client asked for.
        requested_writes = set(_requested_write_scopes(sign_in.requested_scope))
        approved_writes = {
            value for value in form.getlist("grant_scope") if value in requested_writes
        }
        sign_in.granted_scope = _resolve_granted_scope(
            sign_in.requested_scope, approved_writes
        )
        code = secrets.token_urlsafe(32)
        store.put_pending(
            db,
            kind=_CODE,
            raw_key=code,
            payload={"sign_in": asdict(sign_in), "family_id": secrets.token_hex(16)},
            ttl_seconds=CODE_TTL_SECONDS,
        )
        params = {"code": code}
    # The browser cookie is left to expire: another tab may still need it.
    return _back_to_client(sign_in.redirect_uri, params, sign_in.client_state)


# --- Tokens ---


def _verifier_matches(verifier: str, challenge: str) -> bool:
    if not _VERIFIER_RE.fullmatch(verifier):
        return False
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=")
    return secrets.compare_digest(computed, challenge.encode())


def _redeem_code(db: Session, form: dict[str, str], client_id: str) -> store.TokenPair:
    code = form.get("code", "")
    found = store.get_pending(db, kind=_CODE, raw_key=code)
    if found is None:
        raise store.InvalidGrantError
    payload, used_at = found
    family_id = payload["family_id"]
    if used_at is not None or store.consume_pending(db, kind=_CODE, raw_key=code) is None:
        # A replayed code means it leaked, so kill what it was swapped for.
        store.revoke_family(db, family_id)
        raise store.InvalidGrantError
    sign_in = _SignIn(**payload["sign_in"])
    if (
        sign_in.client_id != client_id
        or sign_in.redirect_uri != form.get("redirect_uri")
        or not _verifier_matches(form.get("code_verifier", ""), sign_in.code_challenge)
        or not is_user_allowed(sign_in.username)
    ):
        raise store.InvalidGrantError
    # ``granted_scope`` was set in ``approve`` from the checkboxes; an older
    # flow that never touched it falls back to read-only, which is the safe
    # default for a token whose write permissions were never confirmed.
    scope = sign_in.granted_scope or SCOPE_READ
    return store.issue_tokens(
        db,
        client_id=client_id,
        username=sign_in.username,
        scope=scope,
        family_id=family_id,
    )


async def _read_form(request: Request) -> dict[str, str]:
    return {key: value for key, value in (await request.form()).items() if isinstance(value, str)}


@router.post("/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)) -> Response:
    """Swap a code or refresh token for a new token pair."""
    form = await _read_form(request)
    client = store.get_client(db, form.get("client_id", ""))
    if client is None:
        return _oauth_error("invalid_client", "Unknown client.", 401)
    if form.get("resource", resource_url()).rstrip("/") != resource_url():
        return _oauth_error("invalid_target", "Unknown resource.")

    grant_type = form.get("grant_type")
    try:
        if grant_type == "authorization_code":
            pair = _redeem_code(db, form, client.client_id)
        elif grant_type == "refresh_token":
            pair = store.rotate_refresh_token(
                db, refresh_token=form.get("refresh_token", ""), client_id=client.client_id
            )
        else:
            return _oauth_error("unsupported_grant_type", "Unsupported grant type.")
    except store.InvalidGrantError:
        return _oauth_error("invalid_grant", "The code or token is not valid. Sign in again.")
    return JSONResponse(
        {
            "access_token": pair.access_token,
            "token_type": "Bearer",
            "expires_in": store.ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": pair.refresh_token,
            "scope": pair.scope,
        },
        headers=_NO_STORE,
    )


@router.post("/oauth/revoke")
async def revoke(request: Request, db: Session = Depends(get_db)) -> Response:
    """Revoke a token and every other token from the same sign-in (RFC 7009)."""
    form = await _read_form(request)
    store.revoke_token(db, token=form.get("token", ""), client_id=form.get("client_id", ""))
    return Response(status_code=200, headers=_NO_STORE)
