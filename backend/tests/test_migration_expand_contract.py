"""Expand/contract, rollback and pre-migration backup tests (issue #508).

These use throwaway SQLite files but are marked ``unit`` so they run in the
required ``Backend tests (unit)`` CI check, as the issue asks.
"""

import asyncio
import copy
import shutil
import sqlite3
from contextlib import closing
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select, text
from sqlalchemy.orm import Session as OrmSession

from app import main
from app.models import database
from app.services import backup, encryption
from scripts import check_migrations as cm


@pytest.fixture()
def baseline():
    return cm.load_baseline()


@pytest.fixture()
def rolled_forward_db(tmp_path, baseline):
    """A populated previous-release database after the current ``init_db()``."""
    path = tmp_path / "previous_release.db"
    cm.create_baseline_database(path, baseline)
    cm.run_init_db(path)
    return path


def _keys(violations):
    return [v.key for v in violations]


def _column(sql_type="VARCHAR", nullable=True, server_default=None):
    return {"type": sql_type, "nullable": nullable, "server_default": server_default}


# --- The current code ---


@pytest.mark.unit
def test_current_schema_has_no_unreviewed_violations(baseline):
    assert [str(v) for v in cm.check(baseline)] == []


@pytest.mark.unit
def test_baseline_ddl_rebuilds_the_recorded_schema(tmp_path, baseline):
    """The rollback test is only meaningful if the DDL matches the JSON."""
    path = tmp_path / "baseline.db"
    cm.create_baseline_database(path, baseline)
    with closing(sqlite3.connect(path)) as conn:
        assert cm.snapshot(conn) == baseline


@pytest.mark.unit
def test_cli_exit_codes(monkeypatch, capsys, baseline):
    assert cm.main([]) == 0
    baseline["tables"]["positions"]["columns"]["gone"] = _column()
    monkeypatch.setattr(cm, "load_baseline", lambda: baseline)
    monkeypatch.setattr(cm, "check_init_db", lambda *_: [])
    assert cm.main([]) == 1
    assert "dropped-column:positions.gone" in capsys.readouterr().err


@pytest.mark.unit
def test_update_baseline_is_refused_while_violations_exist(
    tmp_path, monkeypatch, baseline
):
    baseline["tables"]["positions"]["columns"]["gone"] = _column()
    path = tmp_path / "schema_baseline.json"
    path.write_text(cm.serialize(baseline))
    monkeypatch.setattr(cm, "BASELINE_PATH", path)
    monkeypatch.setattr(cm, "load_baseline", lambda: baseline)
    monkeypatch.setattr(cm, "check_init_db", lambda *_: [])

    assert cm.main(["--update-baseline"]) == 1
    assert path.read_text() == cm.serialize(baseline)

    monkeypatch.setattr(
        cm, "REVIEWED_SCHEMA_CHANGES", {"dropped-column:positions.gone": "reviewed"}
    )
    assert cm.main(["--update-baseline"]) == 0
    assert "gone" not in path.read_text()


# --- Schema rules ---


def _drop_table(t):
    del t["watchlist"]


def _rename_table(t):
    t["watchlist_v2"] = t.pop("watchlist")


def _drop_column(t):
    del t["positions"]["columns"]["notes"]


def _rename_column(t):
    columns = t["positions"]["columns"]
    columns["remarks"] = columns.pop("notes")


def _change_type(t):
    t["positions"]["columns"]["shares"]["type"] = "FLOAT"


def _tighten_null(t):
    t["positions"]["columns"]["notes"]["nullable"] = False


def _add_required(t):
    t["positions"]["columns"]["extra"] = _column(nullable=False)


def _add_required_null_default(t):
    t["positions"]["columns"]["extra"] = _column(nullable=False, server_default="NULL")


def _add_unique(t):
    t["positions"]["unique"].append(["ticker"])


def _change_primary_key(t):
    t["positions"]["primary_key"] = ["id", "ticker"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_drop_table, "dropped-table:watchlist"),
        (_rename_table, "dropped-table:watchlist"),
        (_drop_column, "dropped-column:positions.notes"),
        (_rename_column, "dropped-column:positions.notes"),
        (_change_type, "type-change:positions.shares"),
        (_tighten_null, "not-null:positions.notes"),
        (_add_required, "no-server-default:positions.extra"),
        (_add_required_null_default, "no-server-default:positions.extra"),
        (_add_unique, "new-unique:positions(ticker)"),
        (_change_primary_key, "primary-key:positions"),
    ],
)
def test_contracting_change_is_flagged(baseline, change, expected):
    current = copy.deepcopy(baseline)
    change(current["tables"])
    assert _keys(cm.compare_schemas(baseline, current)) == [expected]


@pytest.mark.unit
def test_removed_server_default_is_flagged(baseline):
    current = copy.deepcopy(baseline)
    baseline["tables"]["positions"]["columns"]["status"]["server_default"] = "'open'"
    assert _keys(cm.compare_schemas(baseline, current)) == [
        "default-removed:positions.status"
    ]


@pytest.mark.unit
def test_expanding_changes_are_allowed(baseline):
    current = copy.deepcopy(baseline)
    tables = current["tables"]
    tables["positions"]["columns"]["optional"] = _column()
    tables["positions"]["columns"]["required"] = _column("INTEGER", False, "0")
    tables["positions"]["columns"]["ticker"]["nullable"] = True
    tables["brand_new"] = {
        "columns": {"id": _column(nullable=False)},
        "primary_key": ["id"],
        "unique": [["id"]],
    }
    assert cm.compare_schemas(baseline, current) == []


@pytest.mark.unit
def test_orm_snapshot_reads_defaults_and_uniqueness():
    """A Python-only default must not count; both kinds of UNIQUE must."""
    metadata = MetaData()
    Table(
        "t",
        metadata,
        Column("id", String, primary_key=True),
        Column("python_only", Integer, nullable=False, default=1),
        Column("server_side", Integer, nullable=False, server_default="1"),
        Column("constrained", String, unique=True),
        Column("indexed", String, unique=True, index=True),
        Column("plain_index", String, index=True),
    )
    table = cm.orm_snapshot(metadata)["tables"]["t"]
    assert table["columns"]["python_only"]["server_default"] is None
    assert table["columns"]["server_side"]["server_default"] == "'1'"
    assert table["unique"] == [["constrained"], ["indexed"]]


# --- Migration step required for new columns ---


def _init_db_running(*statements, guarded=True):
    """An ``init_db`` that also applies ``statements`` to ``positions``."""

    def init_db():
        database.init_db()
        with database.engine.begin() as conn:
            existing = conn.execute(text("PRAGMA table_info(positions)")).fetchall()
            if guarded and any(row[1] == "extra" for row in existing):
                return
            for statement in statements:
                conn.execute(text(statement))

    return init_db


@pytest.mark.unit
@pytest.mark.parametrize(
    ("column", "init_db", "expected"),
    [
        (_column(), None, ["missing-migration:positions.extra"]),
        (
            _column(),
            _init_db_running("ALTER TABLE positions ADD COLUMN extra VARCHAR"),
            [],
        ),
        (
            _column("INTEGER", False, "0"),
            _init_db_running(
                "ALTER TABLE positions ADD COLUMN extra INTEGER NOT NULL DEFAULT 0"
            ),
            [],
        ),
        # Added, but not in the shape the ORM declares.
        (
            _column("INTEGER"),
            _init_db_running("ALTER TABLE positions ADD COLUMN extra VARCHAR"),
            ["missing-migration:positions.extra"],
        ),
        # Not idempotent: "duplicate column name" on the next restart.
        (
            _column(),
            _init_db_running(
                "ALTER TABLE positions ADD COLUMN extra VARCHAR", guarded=False
            ),
            ["init-db-failed:second-run"],
        ),
        # SQLite accepts this on an empty table only.
        (
            _column("VARCHAR", False, "CURRENT_TIMESTAMP"),
            _init_db_running(
                "ALTER TABLE positions ADD COLUMN extra VARCHAR NOT NULL "
                "DEFAULT CURRENT_TIMESTAMP"
            ),
            ["init-db-failed:first-run"],
        ),
    ],
    ids=["none", "nullable", "defaulted", "mismatch", "unguarded", "nonconstant"],
)
def test_new_column_needs_working_migration(baseline, column, init_db, expected):
    current = copy.deepcopy(baseline)
    current["tables"]["positions"]["columns"]["extra"] = column
    assert _keys(cm.check_init_db(baseline, current, init_db)) == expected


@pytest.mark.unit
def test_migration_that_loses_rows_is_flagged(baseline):
    init_db = _init_db_running("DELETE FROM positions")
    assert _keys(cm.check_init_db(baseline, baseline, init_db)) == [
        "rows-changed:positions"
    ]


# --- Destructive DDL scan ---


@pytest.mark.unit
@pytest.mark.parametrize(
    "code",
    [
        'text("DROP TABLE trades")',
        'text("drop  table\\n trades")',
        'text(f"DROP TABLE {name}")',
        'text("DROP " + "TABLE trades")',
        'text("ALTER TABLE trades " "DROP COLUMN fees")',
        'text("ALTER TABLE trades DROP fees")',
        'text("ALTER TABLE trades RENAME TO old")',
        'text("ALTER TABLE trades RENAME COLUMN fees TO cost")',
        'text("ALTER TABLE trades RENAME fees TO cost")',
        'text("ALTER TABLE trades ALTER COLUMN fees TYPE TEXT")',
        'text("ALTER TYPE status ADD VALUE x")',
        "Base.metadata.drop_all(engine)",
        "Trade.__table__.drop(engine)",
        'op.drop_column("trades", "fees")',
    ],
)
def test_destructive_ddl_is_flagged(code):
    uses = cm.scan_python(f"def migrate():\n    {code}\n", "m.py")
    assert [(u.function, u.line) for u in uses] == [("migrate", 2)]
    assert len(cm.check_ddl(uses, reviewed={})) == 1


@pytest.mark.unit
def test_harmless_code_is_not_flagged():
    source = '''
"""Rollback is a manual DROP TABLE trades."""
def migrate():
    """DROP TABLE trades"""
    # DROP TABLE trades
    text("ALTER TABLE trades ADD COLUMN extra VARCHAR")
    frame.drop(columns=["a"])
'''
    assert cm.scan_python(source, "m.py") == []


@pytest.mark.unit
def test_tree_scan_covers_new_migration_files(tmp_path):
    migrations = tmp_path / "app" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "one.py").write_text('SQL = "DROP TABLE trades"\n')
    (migrations / "two.sql").write_text(
        "-- DROP TABLE x; comment\nSELECT 1;\nDROP TABLE positions;\n"
    )
    assert [u.identity for u in cm.scan_tree(tmp_path)] == [
        ("app/migrations/one.py", "<module>", "DROP TABLE trades"),
        ("app/migrations/two.sql", "<sql>", "DROP TABLE positions"),
    ]


@pytest.mark.unit
def test_ddl_allowlist_is_scoped_and_must_stay_current():
    reviewed = {("m.py", "rebuild", "DROP TABLE trades"): "reviewed"}
    allowed = cm.DdlUse("m.py", "rebuild", "DROP TABLE trades", 1)
    elsewhere = cm.DdlUse("m.py", "other", "DROP TABLE trades", 9)

    assert cm.check_ddl([allowed], reviewed) == []
    assert _keys(cm.check_ddl([allowed, elsewhere], reviewed)) == [
        "destructive-ddl:m.py:9"
    ]
    assert _keys(cm.check_ddl([], reviewed)) == ["stale-allowlist:m.py"]


# --- Rollback compatibility ---


@pytest.mark.unit
def test_previous_schema_survives_init_db(rolled_forward_db, baseline):
    with closing(sqlite3.connect(rolled_forward_db)) as conn:
        migrated = cm.snapshot(conn)
    assert cm.compare_schemas(baseline, migrated) == []


@pytest.mark.unit
def test_previous_release_queries_work_after_rollback(rolled_forward_db, baseline):
    """Baseline SQL names only baseline columns, as the old image would."""
    with closing(sqlite3.connect(rolled_forward_db)) as conn:
        for name, table in baseline["tables"].items():
            written = cm.insert_row(conn, name, table, "rollback", number=2)
            columns = ", ".join(cm.quote(c) for c in written)
            rows = conn.execute(f"SELECT {columns} FROM {cm.quote(name)}").fetchall()
            assert len(rows) == 2, name  # seeded before the migration + new
            assert tuple(written.values()) in rows, name
        conn.commit()


@pytest.mark.unit
def test_current_orm_works_on_migrated_database(rolled_forward_db, baseline):
    engine = create_engine(f"sqlite:///{rolled_forward_db}")
    models = [m.class_ for m in database.Base.registry.mappers]
    try:
        with OrmSession(engine) as session:
            for model in models:
                session.add(
                    model(
                        **{
                            c.name: 2 if c.type.python_type in (int, float) else "orm"
                            for c in model.__table__.columns
                        }
                    )
                )
            session.commit()
        with OrmSession(engine) as session:
            for model in models:
                seeded = model.__tablename__ in baseline["tables"]
                rows = session.scalars(select(model)).all()
                assert len(rows) == 1 + seeded, model.__name__
    finally:
        engine.dispose()

    # The previous release must also be able to read what this one wrote.
    with closing(sqlite3.connect(rolled_forward_db)) as conn:
        for name, table in baseline["tables"].items():
            columns = ", ".join(cm.quote(c) for c in table["columns"])
            rows = conn.execute(f"SELECT {columns} FROM {cm.quote(name)}").fetchall()
            assert len(rows) == 2, name


# --- Pre-migration backup ---


@pytest.fixture()
def live_db(tmp_path, monkeypatch):
    """Point the backup service at a temporary database path and directory."""
    path = tmp_path / "live.db"
    monkeypatch.setattr(backup.settings, "database_url", f"sqlite:///{path}")
    monkeypatch.setattr(backup, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(encryption.settings, "schwab_encryption_key", "")
    return path


def _count(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]


@pytest.mark.unit
def test_backup_includes_commits_still_in_the_wal(live_db, tmp_path):
    with closing(sqlite3.connect(live_db)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("CREATE TABLE t (id INTEGER)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
        writer.commit()
        # An open transaction must neither block the backup nor leak into it.
        writer.execute("INSERT INTO t VALUES (999)")

        # Control: the raw file copy this replaced misses all 50 rows.
        raw_copy = tmp_path / "raw.db"
        shutil.copy2(live_db, raw_copy)
        assert _count(raw_copy) == 0

        name = backup.create_backup()

    snapshot = backup.BACKUP_DIR / name
    assert [p.name for p in backup.BACKUP_DIR.iterdir()] == [name]
    assert _count(snapshot) == 50
    with closing(sqlite3.connect(snapshot)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


@pytest.mark.unit
def test_backup_keeps_file_permissions(live_db):
    with closing(sqlite3.connect(live_db)) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
    live_db.chmod(0o600)
    name = backup.create_backup()
    assert (backup.BACKUP_DIR / name).stat().st_mode & 0o777 == 0o600


@pytest.mark.unit
def test_backup_without_a_database_is_a_noop(live_db):
    assert backup.create_backup() == ""
    assert not live_db.exists()


@pytest.mark.unit
def test_failed_backup_is_not_listed(live_db):
    live_db.write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        backup.create_backup()
    assert list(backup.BACKUP_DIR.iterdir()) == []


@pytest.mark.unit
def test_backup_encrypts_plaintext_tokens(live_db, monkeypatch):
    """The snapshot now precedes the live database's own token migration."""
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(encryption.settings, "schwab_encryption_key", key)
    with closing(sqlite3.connect(live_db)) as conn:
        conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany(
            "INSERT INTO app_settings VALUES (?, ?)",
            [("schwab_access_token", "plaintext-secret"), ("theme", "dark")],
        )
        conn.commit()

    snapshot = backup.BACKUP_DIR / backup.create_backup()

    assert b"plaintext-secret" not in snapshot.read_bytes()
    with closing(sqlite3.connect(snapshot)) as conn:
        values = dict(conn.execute("SELECT key, value FROM app_settings"))
    assert encryption.decrypt_value(values["schwab_access_token"]) == "plaintext-secret"
    assert values["theme"] == "dark"


@pytest.mark.unit
def test_restore_discards_newer_wal_commits(live_db, monkeypatch):
    engine = create_engine(f"sqlite:///{live_db}")
    monkeypatch.setattr(database, "engine", engine)
    with closing(sqlite3.connect(live_db)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("CREATE TABLE t (id INTEGER)")
        writer.execute("INSERT INTO t VALUES (1)")
        writer.commit()
        name = backup.create_backup()
        writer.execute("INSERT INTO t VALUES (2)")
        writer.commit()

        backup.restore_backup(name)

        # The connection left open across the restore sees it too.
        assert writer.execute("SELECT id FROM t").fetchall() == [(1,)]
    engine.dispose()
    assert _count(live_db) == 1


@pytest.fixture()
def startup_calls(monkeypatch):
    """Record startup steps, stopping at ``init_db`` before anything else runs."""
    calls = MagicMock()
    calls.init_db.side_effect = InterruptedError
    monkeypatch.setattr(main, "setup_logging", lambda: None)
    monkeypatch.setattr(main, "create_backup", calls.create_backup)
    monkeypatch.setattr(main, "init_db", calls.init_db)
    return calls


@pytest.mark.unit
def test_startup_backs_up_before_init_db(startup_calls):
    with pytest.raises(InterruptedError):
        asyncio.run(main.lifespan(main.app).__aenter__())
    assert [c[0] for c in startup_calls.method_calls] == ["create_backup", "init_db"]


@pytest.mark.unit
def test_startup_does_not_migrate_when_backup_fails(startup_calls):
    startup_calls.create_backup.side_effect = OSError
    with pytest.raises(OSError):
        asyncio.run(main.lifespan(main.app).__aenter__())
    startup_calls.init_db.assert_not_called()
