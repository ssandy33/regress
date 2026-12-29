"""Mint a short-lived credential for the read-only test account (issue #510).

Run inside the backend container, where ``NEXTAUTH_SECRET`` and the database already
are, so the secret never has to be copied to GitHub Actions::

    python -m scripts.mint_readonly_test_tokens --username NAME --type session

Types:

- ``session``: NextAuth session cookie value, for ``LIVE_SESSION_COOKIE``.
- ``api``: bearer JWT for direct ``/api/*`` calls.
- ``mcp``: ``regress:read`` MCP access token, for ``MCP_LIVE_ACCESS_TOKEN``.

Only names in ``READONLY_USERS`` are accepted. The token is the only thing written to
stdout, so it can be piped; everything else goes to stderr. Nothing here can be
refreshed: when it expires, mint another.

Exit codes: 0 minted, 1 refused (2 for bad arguments).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import time
import uuid

import jwt
from cryptography.hazmat.primitives import hashes, hmac, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.auth import is_readonly_user
from app.config import settings
from app.mcp_auth import store
from app.mcp_auth.config import SCOPE_READ, is_mcp_enabled
from app.models import database

DEFAULT_TTL_MINUTES = 15
MAX_TTL_MINUTES = 60
MCP_CLIENT_ID = "readonly-test-cli"

# Auth.js names the cookie by scheme, and derives the encryption key from the name.
SECURE_COOKIE = "__Secure-authjs.session-token"
INSECURE_COOKIE = "authjs.session-token"


class MintError(Exception):
    """The request was refused. The message is safe to print."""


def _check(username: str, ttl_minutes: int) -> tuple[str, int]:
    """Return the normalized login and the TTL in seconds, or refuse."""
    if not is_readonly_user(username):
        raise MintError("That username is not in READONLY_USERS. Refusing to mint.")
    if not 1 <= ttl_minutes <= MAX_TTL_MINUTES:
        raise MintError(f"The TTL must be from 1 to {MAX_TTL_MINUTES} minutes.")
    return username.strip().lower(), ttl_minutes * 60


def _secret() -> str:
    if not settings.nextauth_secret:
        raise MintError("NEXTAUTH_SECRET is not set here. Run this in the backend container.")
    return settings.nextauth_secret


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _encrypt_session(claims: dict, secret: str, cookie_name: str) -> str:
    """Encrypt ``claims`` as Auth.js v5 does: a compact JWE, ``dir`` + ``A256CBC-HS512``."""
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=cookie_name.encode(),
        info=f"Auth.js Generated Encryption Key ({cookie_name})".encode(),
    ).derive(secret.encode())
    mac_key, enc_key = key[:32], key[32:]

    # RFC 7638 thumbprint, which Auth.js uses to pick the key.
    jwk = json.dumps({"k": _b64url(key), "kty": "oct"}, separators=(",", ":"))
    header = {
        "alg": "dir",
        "enc": "A256CBC-HS512",
        "kid": _b64url(hashlib.sha512(jwk.encode()).digest()),
    }
    protected = _b64url(json.dumps(header, separators=(",", ":")).encode())

    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    plaintext = padder.update(json.dumps(claims).encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()

    # RFC 7518 §5.2.2.1: the tag is the first half of the HMAC.
    aad = protected.encode()
    mac = hmac.HMAC(mac_key, hashes.SHA512())
    mac.update(aad + iv + ciphertext + (len(aad) * 8).to_bytes(8, "big"))
    tag = mac.finalize()[:32]
    # The empty part is the encrypted key, which ``dir`` does not have.
    return ".".join([protected, "", _b64url(iv), _b64url(ciphertext), _b64url(tag)])


def mint_session_cookie(
    username: str, ttl_minutes: int = DEFAULT_TTL_MINUTES, cookie_name: str = SECURE_COOKIE
) -> str:
    """Return a NextAuth session cookie value for a read-only login."""
    login, ttl = _check(username, ttl_minutes)
    now = int(time.time())
    claims = {
        "sub": f"readonly-test:{login}",
        "name": login,
        "username": login,
        "iat": now,
        "exp": now + ttl,
        # NextAuth pushes ``exp`` out 30 days whenever the cookie is used. The
        # web app ends the session at this one instead (frontend/auth.js).
        "hardExp": now + ttl,
        "jti": str(uuid.uuid4()),
    }
    return _encrypt_session(claims, _secret(), cookie_name)


def mint_api_token(username: str, ttl_minutes: int = DEFAULT_TTL_MINUTES) -> str:
    """Return a backend bearer JWT, the same kind the web app sends."""
    login, ttl = _check(username, ttl_minutes)
    now = int(time.time())
    claims = {
        "sub": f"readonly-test:{login}",
        "username": login,
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(claims, _secret(), algorithm="HS256")


def mint_mcp_token(username: str, ttl_minutes: int = DEFAULT_TTL_MINUTES) -> str:
    """Store and return an MCP access token that can only read."""
    login, ttl = _check(username, ttl_minutes)
    if not is_mcp_enabled():
        raise MintError("The MCP server is not configured here, so the token would not work.")
    with database.SessionLocal() as db:
        return store.issue_access_token(
            db, client_id=MCP_CLIENT_ID, username=login, scope=SCOPE_READ, ttl_seconds=ttl
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint a short-lived credential for the read-only test account."
    )
    parser.add_argument("--username", required=True, help="A login listed in READONLY_USERS.")
    parser.add_argument("--type", required=True, choices=["session", "api", "mcp"])
    parser.add_argument(
        "--ttl-minutes",
        type=int,
        default=DEFAULT_TTL_MINUTES,
        help=f"Lifetime, 1 to {MAX_TTL_MINUTES} (default {DEFAULT_TTL_MINUTES}).",
    )
    parser.add_argument(
        "--cookie-name",
        choices=[SECURE_COOKIE, INSECURE_COOKIE],
        default=SECURE_COOKIE,
        help="For --type session: use the name without __Secure- on a plain http:// site.",
    )
    args = parser.parse_args(argv)

    try:
        if args.type == "session":
            token = mint_session_cookie(args.username, args.ttl_minutes, args.cookie_name)
        elif args.type == "api":
            token = mint_api_token(args.username, args.ttl_minutes)
        else:
            token = mint_mcp_token(args.username, args.ttl_minutes)
    except MintError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Minted a read-only {args.type} token, valid {args.ttl_minutes} min.", file=sys.stderr)
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
