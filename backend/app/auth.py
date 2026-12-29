import logging
import re

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)

_auth_warning_logged = False

READONLY_DETAIL = "Read-only account cannot modify data"

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# POST endpoints that only compute a result, so a read-only account may call them
# (issue #510). Matched against the whole path. Everything not listed is refused,
# so a new mutating route is covered without touching this file.
_READONLY_POST_PATHS = re.compile(
    r"/api/options/scan"
    r"|/api/options/scan/relax"
    r"|/api/regression/.+"
    r"|/api/positions/[^/]+/recovery-plan"
    r"|/api/journal/import/csv/preview"
)


def _parse_users(value: str) -> list[str]:
    """Parse a comma-separated login list into lowercase, filtering blanks."""
    if not value:
        return []
    return [u for u in (u.strip().lower() for u in value.split(",")) if u]


def get_effective_allowed_users() -> list[str]:
    """Every login that may sign in: ``ALLOWED_USERS`` plus ``READONLY_USERS``."""
    return _parse_users(settings.allowed_users) + _parse_users(settings.readonly_users)


def is_readonly_user(username: str) -> bool:
    """True when the login is in ``READONLY_USERS``, even if also in ``ALLOWED_USERS``."""
    return username.strip().lower() in _parse_users(settings.readonly_users)


def _is_readonly_request(request: Request) -> bool:
    """True when the request cannot change data."""
    if request.method in _SAFE_METHODS:
        return True
    # ``scope["path"]`` is what the router matched. ``request.url`` is rebuilt from
    # the client's Host header, so it must not decide access.
    return request.method == "POST" and bool(
        _READONLY_POST_PATHS.fullmatch(request.scope["path"])
    )


def is_auth_configured() -> bool:
    """Return True when NEXTAUTH_SECRET is set.

    The backend only needs NEXTAUTH_SECRET to verify JWTs issued by NextAuth.
    GitHub OAuth credentials (GITHUB_ID/GITHUB_SECRET) are only needed by
    the frontend and should not be exposed to the backend container.
    """
    return bool(settings.nextauth_secret)



async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> dict:
    """Validate the JWT from the Authorization header.

    Returns a dict with user info (sub, username).
    Raises 401 if the token is missing, expired, or invalid.
    Raises 403 if the user is not allowed, or is read-only and the request could
    change data. Every protected router uses this dependency, so all are covered.

    Auth is opt-in: requires NEXTAUTH_SECRET to be set. When not set,
    anonymous access is allowed.
    """
    global _auth_warning_logged
    if not is_auth_configured():
        if not _auth_warning_logged:
            logger.info(
                "Auth env vars not set — auth disabled, allowing anonymous access"
            )
            _auth_warning_logged = True
        return {"sub": "anonymous", "username": "anonymous"}

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.nextauth_secret,
            algorithms=["HS256"],
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    username = payload.get("username", "")
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token: missing username",
            headers={"WWW-Authenticate": "Bearer"},
        )

    allowed = get_effective_allowed_users()
    if allowed and username.lower() not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User not authorized",
        )

    if is_readonly_user(username) and not _is_readonly_request(request):
        logger.warning(
            "auth.readonly_denied",
            extra={
                "event": "auth.readonly_denied",
                "outcome": "failed",
                "status_code": status.HTTP_403_FORBIDDEN,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=READONLY_DETAIL,
        )

    return {
        "sub": payload.get("sub", ""),
        "username": username,
    }
