"""Persistence for MCP OAuth clients, tokens and sign-ins in progress (issue #480).

Tokens are random opaque strings. Only their SHA-256 is stored, so a copy of the
database does not yield a usable token.
"""

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.mcp_auth.config import is_user_allowed
from app.models.database import McpOAuthClient, McpOAuthPending, McpOAuthToken

ACCESS_TOKEN_TTL_SECONDS = 60 * 60
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 60 * 60

# Registration is open, so clients that never signed in are dropped after a day,
# and oldest-first beyond this many.
UNUSED_CLIENT_TTL_SECONDS = 24 * 60 * 60
MAX_UNUSED_CLIENTS = 200


class InvalidGrantError(Exception):
    """The refresh token is unknown, expired, revoked, spent or mismatched."""


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    scope: str


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def register_client(db: Session, client_name: str, redirect_uris: list[str]) -> McpOAuthClient:
    """Store a new public client, pruning abandoned registrations first."""
    now = int(time.time())
    _prune_unused_clients(db, now)
    client = McpOAuthClient(
        client_id=f"mcp_{secrets.token_urlsafe(24)}",
        client_name=client_name,
        redirect_uris=json.dumps(redirect_uris),
        created_at=now,
    )
    db.add(client)
    db.commit()
    return client


def _prune_unused_clients(db: Session, now: int) -> None:
    unused = (
        db.query(McpOAuthClient)
        .filter(McpOAuthClient.client_id.not_in(db.query(McpOAuthToken.client_id)))
        .order_by(McpOAuthClient.created_at.desc())
        .all()
    )
    for position, client in enumerate(unused):
        too_old = client.created_at < now - UNUSED_CLIENT_TTL_SECONDS
        if too_old or position >= MAX_UNUSED_CLIENTS - 1:
            db.delete(client)


def get_client(db: Session, client_id: str) -> McpOAuthClient | None:
    return db.get(McpOAuthClient, client_id) if client_id else None


def client_redirect_uris(client: McpOAuthClient) -> list[str]:
    return json.loads(client.redirect_uris)


def put_pending(
    db: Session,
    *,
    kind: str,
    raw_key: str,
    payload: dict[str, Any],
    ttl_seconds: int,
    max_rows: int = 500,
) -> None:
    """Store one step of a sign-in under the hash of ``raw_key``.

    Expired rows of the same ``kind`` are dropped first, then the ones closest
    to expiry until the new row fits within ``max_rows``.
    """
    now = int(time.time())
    of_kind = db.query(McpOAuthPending).filter(McpOAuthPending.kind == kind)
    of_kind.filter(McpOAuthPending.expires_at <= now).delete(synchronize_session=False)
    excess = of_kind.count() - (max_rows - 1)
    if excess > 0:
        oldest = (
            db.query(McpOAuthPending.key_hash)
            .filter(McpOAuthPending.kind == kind)
            .order_by(McpOAuthPending.expires_at)
            .limit(excess)
        )
        of_kind.filter(McpOAuthPending.key_hash.in_(oldest)).delete(synchronize_session=False)
    db.add(
        McpOAuthPending(
            key_hash=hash_token(raw_key),
            kind=kind,
            payload=json.dumps(payload),
            expires_at=now + ttl_seconds,
        )
    )
    db.commit()


def get_pending(
    db: Session, *, kind: str, raw_key: str
) -> tuple[dict[str, Any], int | None] | None:
    """Return ``(payload, used_at)``, or ``None`` if the row is missing or expired."""
    row = (
        db.query(McpOAuthPending.payload, McpOAuthPending.used_at)
        .filter(
            McpOAuthPending.key_hash == hash_token(raw_key),
            McpOAuthPending.kind == kind,
            McpOAuthPending.expires_at > int(time.time()),
        )
        .first()
    )
    return None if row is None else (json.loads(row.payload), row.used_at)


def consume_pending(db: Session, *, kind: str, raw_key: str) -> dict[str, Any] | None:
    """Mark a live, unused row as used and return its payload, else ``None``.

    The conditional update means only one of several concurrent callers wins.
    """
    now = int(time.time())
    row = db.query(McpOAuthPending).filter(
        McpOAuthPending.key_hash == hash_token(raw_key), McpOAuthPending.kind == kind
    )
    consumed = row.filter(
        McpOAuthPending.used_at.is_(None), McpOAuthPending.expires_at > now
    ).update({"used_at": now}, synchronize_session=False)
    if consumed != 1:
        db.rollback()
        return None
    # Read before the commit, while no other writer can prune the row.
    payload = row.with_entities(McpOAuthPending.payload).scalar()
    db.commit()
    return json.loads(payload)


def issue_tokens(
    db: Session, *, client_id: str, username: str, scope: str, family_id: str
) -> TokenPair:
    """Create an access and refresh token pair in ``family_id``."""
    now = int(time.time())
    # Spent refresh tokens stay until they expire, so a replay is recognised.
    db.query(McpOAuthToken).filter(McpOAuthToken.expires_at <= now).delete()
    pair = TokenPair(secrets.token_urlsafe(32), secrets.token_urlsafe(32), scope)
    for kind, token, ttl in (
        ("access", pair.access_token, ACCESS_TOKEN_TTL_SECONDS),
        ("refresh", pair.refresh_token, REFRESH_TOKEN_TTL_SECONDS),
    ):
        db.add(
            McpOAuthToken(
                token_hash=hash_token(token),
                kind=kind,
                family_id=family_id,
                client_id=client_id,
                username=username,
                scope=scope,
                expires_at=now + ttl,
            )
        )
    db.commit()
    return pair


def issue_access_token(
    db: Session, *, client_id: str, username: str, scope: str, ttl_seconds: int
) -> str:
    """Create a lone access token that cannot be refreshed (issue #510)."""
    token = secrets.token_urlsafe(32)
    db.add(
        McpOAuthToken(
            token_hash=hash_token(token),
            kind="access",
            family_id=secrets.token_hex(16),
            client_id=client_id,
            username=username,
            scope=scope,
            expires_at=int(time.time()) + ttl_seconds,
        )
    )
    db.commit()
    return token


def rotate_refresh_token(db: Session, *, refresh_token: str, client_id: str) -> TokenPair:
    """Spend ``refresh_token`` and return a new pair.

    Replaying a spent token revokes the whole family: either the caller or
    whoever used it first is not the legitimate client, and there is no way to
    tell which.
    """
    now = int(time.time())
    row = db.get(McpOAuthToken, hash_token(refresh_token))
    if (
        row is None
        or row.kind != "refresh"
        or row.client_id != client_id
        or row.revoked_at is not None
        or row.expires_at <= now
    ):
        raise InvalidGrantError
    if not is_user_allowed(row.username):
        revoke_family(db, row.family_id)
        raise InvalidGrantError

    family_id, username, scope = row.family_id, row.username, row.scope
    # Conditional update, so two concurrent refreshes cannot both succeed.
    spent = (
        db.query(McpOAuthToken)
        .filter(
            McpOAuthToken.token_hash == row.token_hash,
            McpOAuthToken.used_at.is_(None),
            McpOAuthToken.revoked_at.is_(None),
        )
        .update({"used_at": now}, synchronize_session=False)
    )
    if spent != 1:
        db.rollback()
        revoke_family(db, family_id)
        raise InvalidGrantError
    return issue_tokens(
        db, client_id=client_id, username=username, scope=scope, family_id=family_id
    )


def verify_access_token(db: Session, token: str) -> tuple[str, str] | None:
    """Return ``(login, scope)`` for a valid access token, else ``None``.

    The allow-lists are checked on every call, so removing a login from
    ``ALLOWED_USERS`` and ``READONLY_USERS`` cuts off tokens that were already issued. ``scope`` is
    the exact string stored when the token was issued, so the MCP server can
    gate each tool on whichever scope that tool requires — and so a token
    issued before a write scope existed can never satisfy that scope.
    """
    row = db.get(McpOAuthToken, hash_token(token))
    if (
        row is None
        or row.kind != "access"
        or row.revoked_at is not None
        or row.expires_at <= int(time.time())
        or not is_user_allowed(row.username)
    ):
        return None
    return row.username, row.scope


def revoke_family(db: Session, family_id: str) -> None:
    db.query(McpOAuthToken).filter(
        McpOAuthToken.family_id == family_id, McpOAuthToken.revoked_at.is_(None)
    ).update({"revoked_at": int(time.time())}, synchronize_session=False)
    db.commit()


def revoke_token(db: Session, *, token: str, client_id: str) -> None:
    """Revoke the grant ``token`` belongs to. Unknown tokens are ignored (RFC 7009)."""
    row = db.get(McpOAuthToken, hash_token(token))
    if row is not None and row.client_id == client_id:
        revoke_family(db, row.family_id)


def revoke_all(db: Session) -> int:
    """Revoke every live token and return how many there were."""
    now = int(time.time())
    count = (
        db.query(McpOAuthToken)
        .filter(
            McpOAuthToken.revoked_at.is_(None),
            McpOAuthToken.expires_at > now,
            or_(McpOAuthToken.kind == "access", McpOAuthToken.used_at.is_(None)),
        )
        .update({"revoked_at": now}, synchronize_session=False)
    )
    db.commit()
    return count
