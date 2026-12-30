import logging
import os
import threading
from contextlib import asynccontextmanager

# Fix macOS SSL certificate issue
import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.routing import Route

from app.auth import get_current_user
from app.config import settings as app_settings
from app.logging_config import setup_logging
from app.mcp_auth.router import router as mcp_auth_router
from app.mcp_server.server import mcp_endpoint
from app.middleware import RequestLoggingMiddleware
from app.models.database import init_db, SessionLocal
from app.routers import assets, covered_call, dashboard, data, health, journal, legs, okrs, options, pnl, positions, regression, research, sessions, settings, watchlist
from app.services.backup import create_backup
from app.services.cache import CacheService
from app.services.journal_sync import JournalSyncScheduler
from app.services.data_fetcher import DataFetcher, DataFetchError, InvalidTickerError, DataAlignmentError
from app.services.options_scanner import OptionScannerError
from app.services.schwab_auth import SchwabAuthError

logger = logging.getLogger(__name__)

# Common assets to pre-cache on startup
PRE_CACHE_ASSETS = ["^GSPC", "GC=F", "DGS10", "CSUSHPINSA"]


def _pre_cache_common_assets():
    """Background task to pre-cache commonly used assets."""
    try:
        db = SessionLocal()
        cache = CacheService(db)
        fetcher = DataFetcher(cache)
        from datetime import datetime, timedelta
        end = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=365 * 5)).strftime("%Y-%m-%d")

        for asset in PRE_CACHE_ASSETS:
            try:
                fetcher.fetch(asset, start, end)
                logger.info(f"Pre-cached: {asset}")
            except Exception as e:
                logger.warning(f"Pre-cache failed for {asset}: {e}")
        db.close()
    except Exception as e:
        logger.warning(f"Pre-cache task failed: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()

    # Snapshot before init_db() can touch the schema (issue #508). A failure
    # here aborts startup: migrating without a restore point is not reversible.
    # No-op when the database file does not exist yet. Plaintext tokens are
    # encrypted inside the snapshot when a key is set.
    backup_name = create_backup()
    if backup_name:
        logger.info(f"Startup backup created: {backup_name}")

    init_db()

    # Fail-closed check for Schwab tokens stored without an encryption key
    _run_security_checks()

    # Send Slack startup notification (no-op when not configured)
    from app.services.slack_notifier import get_slack_notifier

    notifier = get_slack_notifier()
    if notifier.is_configured:
        notifier.notify_startup()

    scheduler = JournalSyncScheduler()
    if app_settings.journal_sync_enabled:
        scheduler.start()
    try:
        async with mcp_endpoint.run():
            yield
    finally:
        scheduler.stop()


def _run_security_checks():
    """Run encryption and file-permission checks at startup.

    Fail-closed: raises EncryptionKeyMissing if Schwab tokens exist in DB
    but SCHWAB_ENCRYPTION_KEY is not set.
    """
    from app.services.encryption import (
        EncryptionKeyMissing,
        check_db_file_permissions,
        get_encryption_key,
        migrate_plaintext_tokens,
        schwab_tokens_exist,
    )

    enc_key = get_encryption_key()
    if not enc_key:
        # Fail closed: refuse to start if Schwab tokens exist without key.
        # DB errors intentionally propagate — better to fail than silently
        # run with unencrypted tokens.
        db = SessionLocal()
        try:
            tokens_found = schwab_tokens_exist(db)
        finally:
            db.close()
        if tokens_found:
            raise EncryptionKeyMissing(
                "SCHWAB_ENCRYPTION_KEY env var is required when Schwab "
                "tokens exist in the database. Set this env var or remove "
                "existing tokens to start the application."
            )

        logger.warning(
            "SCHWAB_ENCRYPTION_KEY not set — Schwab tokens will be stored in "
            "plaintext. Set this env var for production deployments."
        )
    else:
        # Migrate any existing plaintext tokens
        try:
            db = SessionLocal()
            try:
                migrated = migrate_plaintext_tokens(db)
                if migrated:
                    logger.info("Encrypted %d plaintext Schwab tokens on startup", migrated)
            finally:
                db.close()
        except Exception as e:
            logger.warning("Plaintext token migration failed: %s", e)

    # Check DB file permissions
    db_url = app_settings.database_url
    if db_url.startswith("sqlite:///"):
        db_path = os.path.abspath(db_url.replace("sqlite:///", ""))
        for warning in check_db_file_permissions(db_path):
            logger.warning(warning)


app = FastAPI(
    title="Financial Regression Analysis Tool",
    description="Backend API for financial data fetching, caching, and regression analysis",
    version="1.8.0",
    lifespan=lifespan,
)

# CORS — restrict to configured origins (default: localhost dev servers)
# In production behind Caddy, requests are same-origin so CORS is not needed.
# Override with CORS_ORIGINS env var: CORS_ORIGINS="https://mysite.com,https://www.mysite.com"
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in app_settings.cors_origins.split(",") if o.strip()],
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)

app.add_middleware(RequestLoggingMiddleware)

# Include routers — health is public (except /trading-readiness, which adds its own
# auth dependency), all others require authentication
app.include_router(health.router)
app.include_router(assets.router, dependencies=[Depends(get_current_user)])
app.include_router(data.router, dependencies=[Depends(get_current_user)])
app.include_router(regression.router, dependencies=[Depends(get_current_user)])
app.include_router(sessions.router, dependencies=[Depends(get_current_user)])
app.include_router(settings.router, dependencies=[Depends(get_current_user)])
app.include_router(options.router, dependencies=[Depends(get_current_user)])
app.include_router(journal.router, dependencies=[Depends(get_current_user)])
app.include_router(dashboard.router, dependencies=[Depends(get_current_user)])
app.include_router(pnl.router, dependencies=[Depends(get_current_user)])
app.include_router(positions.router, dependencies=[Depends(get_current_user)])
app.include_router(research.router, dependencies=[Depends(get_current_user)])
app.include_router(legs.router, dependencies=[Depends(get_current_user)])
app.include_router(covered_call.router, dependencies=[Depends(get_current_user)])
app.include_router(okrs.router, dependencies=[Depends(get_current_user)])
app.include_router(watchlist.router, dependencies=[Depends(get_current_user)])


# Remote MCP server (issue #480). These do not use ``get_current_user``: /mcp
# checks its own OAuth access tokens, and the OAuth routes are how a client gets
# one. They are protocol endpoints defined by RFCs, so they stay out of the
# OpenAPI snapshot. All of them answer 404 until MCP is configured.
app.include_router(mcp_auth_router)
app.router.routes.append(Route("/mcp", endpoint=mcp_endpoint))


# --- Exception handlers ---


@app.exception_handler(DataFetchError)
async def data_fetch_error_handler(request: Request, exc: DataFetchError):
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(InvalidTickerError)
async def invalid_ticker_error_handler(request: Request, exc: InvalidTickerError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(DataAlignmentError)
async def data_alignment_error_handler(request: Request, exc: DataAlignmentError):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(OptionScannerError)
async def option_scanner_error_handler(request: Request, exc: OptionScannerError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(SchwabAuthError)
async def schwab_auth_error_handler(request: Request, exc: SchwabAuthError):
    logger.error("Schwab auth error: %s", exc)
    return JSONResponse(
        status_code=401,
        content={"detail": "Schwab API authentication is not configured. Please contact your administrator."},
    )


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# --- Health check ---
# Issue #274: the inline ``GET /api/health`` handler moved to
# :mod:`app.routers.health` so the endpoint can return an Axiom logging
# self-monitoring block. The router is mounted at ``prefix="/api/health"``
# elsewhere in this module, so the new ``@router.get("")`` resolves to the
# same external URL.
