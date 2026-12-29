import logging
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.services.encryption import (
    ENCRYPTED_SETTING_KEYS,
    encrypt_value,
    get_encryption_key,
    is_encrypted,
)

logger = logging.getLogger(__name__)

BACKUP_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "backups"
MAX_BACKUPS = 5


def _get_db_path() -> Path:
    """Extract the file path from the SQLite URL."""
    url = settings.database_url
    # "sqlite:///./regression_tool.db" -> "./regression_tool.db"
    path_str = url.replace("sqlite:///", "")
    return Path(path_str).resolve()


def ensure_backup_dir() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


def _online_copy(source: Path, target: Path) -> None:
    """Copy one SQLite database over another with the online backup API.

    Unlike a file copy, this reads through SQLite, so commits that still live
    only in the source's ``-wal`` file are included and a stale ``-wal`` beside
    the target cannot be replayed over the copied pages.
    """
    with closing(sqlite3.connect(source)) as src, closing(
        sqlite3.connect(target)
    ) as dst:
        src.backup(dst)


def _encrypt_tokens_in_snapshot(path: Path) -> None:
    """Encrypt plaintext Schwab tokens inside a snapshot, if a key is set.

    The startup backup runs before the live database's own plaintext-token
    migration, so without this a snapshot could retain readable tokens. Uses
    plain SQL because the snapshot may predate the current ORM schema.
    """
    key = get_encryption_key()
    if not key:
        return
    with closing(sqlite3.connect(path)) as conn:
        has_settings = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'app_settings'"
        ).fetchone()
        if not has_settings:
            return
        # Zero the replaced values rather than leaving them in free space.
        conn.execute("PRAGMA secure_delete = ON")
        for name in ENCRYPTED_SETTING_KEYS:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (name,)
            ).fetchone()
            if row and row[0] and not is_encrypted(row[0]):
                conn.execute(
                    "UPDATE app_settings SET value = ? WHERE key = ?",
                    (encrypt_value(row[0], key), name),
                )
        conn.commit()


def _write_snapshot(db_path: Path, backup_path: Path) -> None:
    """Write a complete, self-contained snapshot of ``db_path``.

    Built under a temporary name and renamed into place, so a failed backup is
    never listed as a restore point.
    """
    partial = backup_path.with_name(backup_path.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        partial.touch(mode=0o600)
        _online_copy(db_path, partial)
        with closing(sqlite3.connect(partial)) as conn:
            # The WAL flag is copied with the pages; clear it so the snapshot is
            # a single file with no sidecars.
            conn.execute("PRAGMA journal_mode = DELETE")
        _encrypt_tokens_in_snapshot(partial)
        shutil.copymode(db_path, partial)
        partial.replace(backup_path)
    finally:
        partial.unlink(missing_ok=True)


def create_backup() -> str:
    """Snapshot the current DB into the backups dir. Returns backup filename."""
    db_path = _get_db_path()
    if not db_path.exists():
        logger.info("No database file to backup yet")
        return ""

    ensure_backup_dir()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_name = f"regression_tool_{timestamp}.db"
    backup_path = BACKUP_DIR / backup_name

    _write_snapshot(db_path, backup_path)
    logger.info(f"Backup created: {backup_name}")

    # Prune old backups, keep MAX_BACKUPS most recent
    backups = sorted(
        BACKUP_DIR.glob("regression_tool_*.db"),
        key=os.path.getmtime,
        reverse=True,
    )
    for old in backups[MAX_BACKUPS:]:
        old.unlink()
        logger.info(f"Pruned old backup: {old.name}")

    return backup_name


def list_backups() -> list[dict]:
    """Return list of available backups with metadata."""
    ensure_backup_dir()
    backups = sorted(
        BACKUP_DIR.glob("regression_tool_*.db"),
        key=os.path.getmtime,
        reverse=True,
    )
    result = []
    for b in backups:
        stat = b.stat()
        result.append({
            "filename": b.name,
            "size_bytes": stat.st_size,
            "created_at": datetime.fromtimestamp(
                stat.st_mtime, tz=timezone.utc
            ).isoformat(),
        })
    return result


def restore_backup(filename: str) -> None:
    """Restore a backup by copying it over the current DB. Live swap, no restart."""
    ensure_backup_dir()

    # Only allow restoring files that exist in our known backup listing.
    # This avoids any user-controlled data in path expressions.
    known_backups = {b.name: b for b in BACKUP_DIR.glob("regression_tool_*.db")}
    backup_path = known_backups.get(filename)
    if backup_path is None:
        raise FileNotFoundError(f"Backup not found")

    db_path = _get_db_path()

    # Close all SQLAlchemy connections, copy, reinitialize
    from app.models.database import engine, init_db

    engine.dispose()
    _online_copy(backup_path, db_path)
    init_db()
    logger.info("Restored from backup: %s", backup_path.name)
