"""Keep the journal in step with Schwab, without anyone pressing Import.

Reads new transactions from every linked account and puts them through the same import
the Settings page uses (:mod:`app.services.schwab_import`). Read-only against Schwab.

* **Window.** The first sync starts the day after the newest trade in the journal, so
  history that came from CSV files is never read again. Later ones start
  ``OVERLAP_DAYS`` before the cursor, because Schwab posts some records late, and never
  before that first day. Trades the journal already has are skipped. An empty journal
  starts ``OVERLAP_DAYS`` back: importing older history is left to the user.
* **Lock.** A lease in the one ``journal_sync_state`` row, taken with a conditional
  UPDATE. Production runs one uvicorn process, but this also holds with several, and
  between the background job and ``POST /api/journal/sync``.
* **Errors.** Recorded in the same row as a sanitized reason, never raised. A failing
  sync logs a warning when the reason changes, not on every run.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.mcp_server.readonly import NOT_CONNECTED, auth_failure_reason
from app.models import database
from app.models.database import JournalSyncState
from app.services.realized_pnl_schwab import TRADER_TZ
from app.services.schwab_auth import SchwabAuthError
from app.services.schwab_client import SchwabClientError
from app.services.schwab_connection import read_connection_facts
from app.services.schwab_import import (
    execute_mapped_import,
    newest_trade_day,
    read_schwab_trades,
)

logger = logging.getLogger(__name__)

OVERLAP_DAYS = 3
# Longer than any sync takes. Only matters when a process dies while holding the lock.
LEASE_SECONDS = 10 * 60
_STATE_ID = 1

# Arizona time, around the regular US session whichever way daylight saving falls.
_MARKET_OPEN, _MARKET_CLOSE = (6, 0), (14, 30)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> date:
    return datetime.now(TRADER_TZ).date()


# --- State ---


def read_sync_status(db: Session) -> dict:
    """The saved state, without the lock. Never writes, so a read-only session works."""
    state = db.get(JournalSyncState, _STATE_ID) or JournalSyncState()
    return {
        "enabled": settings.journal_sync_enabled,
        "last_run_at": state.last_run_at,
        "last_success_at": state.last_success_at,
        "last_error": state.last_error,
        "cursor_date": state.cursor_date,
        "last_imported": state.last_imported,
        "last_duplicates": state.last_duplicates,
        "last_skip_reasons": json.loads(state.last_skip_reasons or "{}"),
    }


def _save(db: Session, **values) -> None:
    db.execute(
        update(JournalSyncState).where(JournalSyncState.id == _STATE_ID).values(**values)
    )
    db.commit()


# --- Lock ---


def acquire_lock(db: Session, owner: str) -> bool:
    """Take the lease. False when another sync holds one that has not expired."""
    if db.get(JournalSyncState, _STATE_ID) is None:
        db.add(JournalSyncState(id=_STATE_ID))
        try:
            db.commit()
        except IntegrityError:  # another process just created it
            db.rollback()
    now = int(time.time())
    taken = db.execute(
        update(JournalSyncState)
        .where(
            JournalSyncState.id == _STATE_ID,
            or_(
                JournalSyncState.lock_expires_at.is_(None),
                JournalSyncState.lock_expires_at <= now,
            ),
        )
        .values(lock_owner=owner, lock_expires_at=now + LEASE_SECONDS)
    )
    db.commit()
    return taken.rowcount == 1


def release_lock(db: Session, owner: str) -> None:
    """Give the lease back, unless it expired and someone else has it now."""
    db.execute(
        update(JournalSyncState)
        .where(JournalSyncState.id == _STATE_ID, JournalSyncState.lock_owner == owner)
        .values(lock_owner=None, lock_expires_at=None)
    )
    db.commit()


# --- One sync ---


def sync_window(
    today: date, newest_trade: date | None, start: date | None, cursor: date | None
) -> tuple[date, date]:
    """Return ``(first day to read, the day no sync may read before)``."""
    overlap = timedelta(days=OVERLAP_DAYS)
    if start is None:
        start = newest_trade + timedelta(days=1) if newest_trade else today - overlap
    return (max(start, cursor - overlap) if cursor else start), start


def _sync(db: Session) -> dict:
    if not read_connection_facts(db)["configured"]:
        return {"status": "failed", "error": NOT_CONNECTED}
    state = db.get(JournalSyncState, _STATE_ID)
    today = _today()
    first, start = sync_window(
        today,
        newest_trade_day(db, today),
        date.fromisoformat(state.start_date) if state.start_date else None,
        date.fromisoformat(state.cursor_date) if state.cursor_date else None,
    )
    result: dict = {"status": "success"}
    saved: dict = {"last_imported": 0, "last_duplicates": 0, "last_skip_reasons": "{}"}
    # The newest journal trade can be from today. Then there is nothing to read yet.
    if first <= today:
        read = read_schwab_trades(db, first.isoformat(), today.isoformat())
        done = execute_mapped_import(db, read.trades)
        result |= {
            "start_date": first.isoformat(),
            "end_date": today.isoformat(),
            "accounts_read": len(read.account_numbers),
            "imported": done["imported"],
            "skipped_duplicates": done["skipped_duplicates"],
            "positions_created": done["positions_created"],
            "skip_reasons": dict(read.skipped),
        }
        saved = {
            "start_date": start.isoformat(),
            "cursor_date": today.isoformat(),
            "last_imported": done["imported"],
            "last_duplicates": done["skipped_duplicates"],
            "last_skip_reasons": json.dumps(dict(read.skipped)),
        }
    _save(db, last_success_at=_now(), last_error=None, **saved)
    return result


def run_sync(db: Session) -> dict:
    """Run one sync. Returns the ``JournalSyncResponse`` fields; a failure is one of them."""
    owner = uuid.uuid4().hex
    started = time.monotonic()
    if not acquire_lock(db, owner):
        return {
            "status": "already_running",
            "error": "already_running: another sync is in progress.",
            "state": read_sync_status(db),
        }
    previous_error = read_sync_status(db)["last_error"]
    error_class = None
    try:
        try:
            _save(db, last_run_at=_now())
            result = _sync(db)
        except SchwabAuthError as exc:
            error_class = type(exc).__name__
            result = {"status": "failed", "error": auth_failure_reason(exc)}
        except SchwabClientError as exc:
            error_class = type(exc).__name__
            result = {
                "status": "failed",
                "error": "schwab_unavailable: Schwab did not return the transactions. "
                "The next sync tries again.",
            }
        except Exception as exc:  # noqa: BLE001 — must not take the app down.
            error_class = type(exc).__name__
            result = {
                "status": "failed",
                "error": "internal_error: the sync could not finish. The next one tries again.",
            }
        if result["status"] == "failed":
            db.rollback()
            _save(db, last_error=result["error"])
    finally:
        release_lock(db, owner)

    failed = result["status"] == "failed"
    level = logging.INFO
    if failed:
        level = logging.DEBUG if result["error"] == previous_error else logging.WARNING
    event = "journal_sync.failed" if failed else "journal_sync.complete"
    logger.log(
        level,
        event,
        extra={
            "event": event,
            "outcome": result["status"],
            "duration_ms": int((time.monotonic() - started) * 1000),
            "imported": result.get("imported", 0),
            **({"error_class": error_class} if error_class else {}),
        },
    )
    return {**result, "state": read_sync_status(db)}


# --- Background job ---


def next_delay(now: datetime) -> float:
    """Seconds until the next background sync."""
    local = now.astimezone(TRADER_TZ)
    opens = local.replace(hour=_MARKET_OPEN[0], minute=_MARKET_OPEN[1], second=0, microsecond=0)
    weekday = local.weekday() < 5
    if weekday and _MARKET_OPEN <= (local.hour, local.minute) < _MARKET_CLOSE:
        return settings.journal_sync_market_minutes * 60
    delay = settings.journal_sync_idle_minutes * 60
    if weekday and local < opens:
        # Do not sleep through the start of the session.
        delay = min(delay, max((opens - local).total_seconds(), 1))
    return delay


class JournalSyncScheduler:
    """Runs :func:`run_sync` on a daemon thread until stopped."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="journal-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            # A sync waiting on Schwab may outlive this; the daemon flag covers that.
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        delay: float = settings.journal_sync_startup_delay_seconds
        while not self._stop.wait(delay):
            try:
                with database.SessionLocal() as db:
                    run_sync(db)
            except Exception as exc:  # noqa: BLE001 — e.g. a locked database; try again later.
                logger.warning(
                    "journal_sync.failed",
                    extra={
                        "event": "journal_sync.failed",
                        "outcome": "failed",
                        "duration_ms": 0,
                        "error_class": type(exc).__name__,
                    },
                )
            delay = next_delay(datetime.now(timezone.utc))
