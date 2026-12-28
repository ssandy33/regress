"""Expand/contract check for database schema changes (issue #508).

Image rollback is only safe while the previous release still works against a
database the current release has migrated. This script compares the current code
with ``app/models/schema_baseline.json``, a committed snapshot of the released
schema, and fails on any change that would break that:

- a dropped or renamed table or column
- a changed column type or primary key
- a nullable column that became NOT NULL
- a new NOT NULL column with no ``server_default``, or a NOT NULL column that
  lost one (a Python-side ``default=`` does not exist in the previous release)
- a new UNIQUE constraint or index on an existing table
- a new column that ``init_db()`` does not add to an existing database
- destructive DDL in ``app/`` that is not in ``REVIEWED_DDL``

The first five are checked twice: on the schema the ORM declares, and on the
result of running ``init_db()`` against a populated baseline database.

Usage (cwd is ``backend/``):

    python -m scripts.check_migrations                    # exit 1 on violations
    python -m scripts.check_migrations --update-baseline  # after a release

Update the baseline once a release has shipped, not in the PR that changes the
schema: until then it must keep describing what a rollback would run. A stale
baseline does not protect columns added since. The update is refused while
unreviewed violations exist.

To ship a reviewed contract step, add it to ``REVIEWED_SCHEMA_CHANGES`` or
``REVIEWED_DDL`` with the reason it is safe.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sqlite3
import sys
import tempfile
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine

from app.models import database

BACKEND_ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = BACKEND_ROOT / "app" / "models" / "schema_baseline.json"

# Violation key (as printed in brackets) -> why the change is safe to ship.
REVIEWED_SCHEMA_CHANGES: dict[str, str] = {}

# (file, function, normalized statement) -> why the statement is safe.
_TRADES_REBUILD = ("app/models/database.py", "_migrate_trades_equity_columns")
REVIEWED_DDL: dict[tuple[str, str, str], str] = {
    (*_TRADES_REBUILD, "DROP TABLE IF EXISTS trades_new"): (
        "#382: clears the staging table left by an interrupted rebuild"
    ),
    (*_TRADES_REBUILD, "DROP TABLE trades"): (
        "#382: rows were copied to trades_new in the preceding statement"
    ),
    (*_TRADES_REBUILD, "ALTER TABLE trades_new RENAME TO trades"): (
        "#382: moves the rebuilt table into place under its original name"
    ),
}


@dataclass(frozen=True)
class Violation:
    """One broken rule. ``key`` is stable, for use in the allowlist."""

    key: str
    message: str

    def __str__(self) -> str:
        return f"[{self.key}] {self.message}"


# --- Schema snapshots ---


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def snapshot(conn: sqlite3.Connection) -> dict:
    """Describe every table of a live database as plain JSON-able data.

    Both sides of every comparison come through here, so there is no separate
    ORM-to-SQL type mapping to drift.
    """
    tables = {}
    for name, ddl in conn.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall():
        columns = {}
        primary_key = {}
        for _, column, sql_type, not_null, default, pk in conn.execute(
            f"PRAGMA table_info({quote(name)})"
        ):
            columns[column] = {
                "type": sql_type.upper(),
                "nullable": not not_null,
                "server_default": default,
            }
            if pk:
                primary_key[pk] = column
        # Covers UNIQUE constraints and unique indexes; both reject rows.
        unique = []
        for _, index, is_unique, origin, _ in conn.execute(
            f"PRAGMA index_list({quote(name)})"
        ).fetchall():
            if is_unique and origin != "pk":
                unique.append(
                    sorted(
                        row[2] or "<expression>"
                        for row in conn.execute(f"PRAGMA index_info({quote(index)})")
                    )
                )
        indexes = [
            row[0]
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = ? AND sql IS NOT NULL ORDER BY name",
                (name,),
            )
        ]
        tables[name] = {
            "columns": columns,
            "primary_key": [primary_key[i] for i in sorted(primary_key)],
            "unique": sorted(unique),
            # Exact DDL, so the previous release's database can be rebuilt.
            "ddl": [ddl, *indexes],
        }
    return {"tables": tables}


def orm_snapshot(metadata=None) -> dict:
    """Snapshot the schema a fresh database gets from the ORM metadata."""
    metadata = database.Base.metadata if metadata is None else metadata
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "orm.db"
        engine = create_engine(f"sqlite:///{path}")
        try:
            metadata.create_all(engine)
        finally:
            engine.dispose()
        with closing(sqlite3.connect(path)) as conn:
            return snapshot(conn)


def load_baseline(path: Path = BASELINE_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def serialize(schema: dict) -> str:
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def create_baseline_database(path: Path, baseline: dict) -> None:
    """Create the previous release's database, with one row in every table."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        for table in baseline["tables"].values():
            for statement in table["ddl"]:
                conn.execute(statement)
        for name, table in baseline["tables"].items():
            insert_row(conn, name, table, "seed")
        conn.commit()


def insert_row(
    conn: sqlite3.Connection, name: str, table: dict, tag: str, number: int = 1
) -> dict:
    """Insert a row naming only ``table``'s columns, as that release would."""
    row = {
        column: number
        if spec["type"] in ("INTEGER", "FLOAT")
        else f"{tag}-{column}"
        for column, spec in table["columns"].items()
    }
    columns = ", ".join(quote(c) for c in row)
    marks = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO {quote(name)} ({columns}) VALUES ({marks})",  # noqa: S608
        tuple(row.values()),
    )
    return row


# --- Expand/contract rules ---


def compare_schemas(baseline: dict, current: dict) -> list[Violation]:
    """Return every change from ``baseline`` that breaks the previous release."""
    found = []
    for table, old in baseline["tables"].items():
        new = current["tables"].get(table)
        if new is None:
            found.append(
                Violation(f"dropped-table:{table}", "table was dropped or renamed")
            )
            continue
        for column, was in old["columns"].items():
            where = f"{table}.{column}"
            now = new["columns"].get(column)
            if now is None:
                found.append(
                    Violation(
                        f"dropped-column:{where}", "column was dropped or renamed"
                    )
                )
                continue
            if now["type"] != was["type"]:
                found.append(
                    Violation(
                        f"type-change:{where}",
                        f"type changed from {was['type']} to {now['type']}",
                    )
                )
            if was["nullable"] and not now["nullable"]:
                found.append(
                    Violation(
                        f"not-null:{where}",
                        "nullable column became NOT NULL; the previous release "
                        "may still write NULL",
                    )
                )
            if (
                not now["nullable"]
                and was["server_default"] is not None
                and not _has_default(now)
            ):
                found.append(
                    Violation(
                        f"default-removed:{where}",
                        "NOT NULL column lost its server_default",
                    )
                )
        for column, now in new["columns"].items():
            if (
                column not in old["columns"]
                and not now["nullable"]
                and not _has_default(now)
            ):
                found.append(
                    Violation(
                        f"no-server-default:{table}.{column}",
                        "new NOT NULL column needs a server_default; a Python "
                        "default= does not exist in the previous release",
                    )
                )
        if new["primary_key"] != old["primary_key"]:
            found.append(
                Violation(
                    f"primary-key:{table}",
                    f"primary key changed from {old['primary_key']} "
                    f"to {new['primary_key']}",
                )
            )
        for columns in new["unique"]:
            if columns not in old["unique"]:
                found.append(
                    Violation(
                        f"new-unique:{table}({','.join(columns)})",
                        "new UNIQUE constraint on an existing table",
                    )
                )
    return found


def _has_default(column: dict) -> bool:
    default = column["server_default"]
    return default is not None and default.upper() != "NULL"


def check_init_db(baseline: dict, expected: dict, init_db=None) -> list[Violation]:
    """Run ``init_db()`` twice on a populated baseline database and check it.

    ``create_all`` never alters an existing table, so this is what proves that
    a new column has a migration step, and that the step is idempotent, works on
    a non-empty table and keeps existing rows.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "previous_release.db"
        create_baseline_database(path, baseline)
        for attempt in ("first", "second"):
            try:
                run_init_db(path, init_db)
            except Exception as exc:
                return [
                    Violation(
                        f"init-db-failed:{attempt}-run",
                        f"init_db() raised {type(exc).__name__} on its {attempt} "
                        f"run against a baseline database: {exc}",
                    )
                ]
        with closing(sqlite3.connect(path)) as conn:
            migrated = snapshot(conn)
            found = compare_schemas(baseline, migrated)
            for table in baseline["tables"].keys() & migrated["tables"].keys():
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {quote(table)}"  # noqa: S608
                ).fetchone()[0]
                if count != 1:
                    found.append(
                        Violation(
                            f"rows-changed:{table}",
                            f"init_db() turned 1 existing row into {count}",
                        )
                    )
    return found + _unmigrated(expected, migrated)


def _unmigrated(expected: dict, migrated: dict) -> list[Violation]:
    """Report ORM columns that a migrated database lacks or shapes differently."""
    found = []
    for table, spec in expected["tables"].items():
        live = migrated["tables"].get(table, {"columns": {}})["columns"]
        for column, want in spec["columns"].items():
            have = live.get(column)
            if have is None:
                problem = "init_db() does not add this column to an existing database"
            elif (have["type"], have["nullable"]) != (want["type"], want["nullable"]):
                problem = (
                    "init_db() leaves an existing database with "
                    f"{_shape(have)}, but the ORM declares {_shape(want)}"
                )
            else:
                continue
            found.append(
                Violation(
                    f"missing-migration:{table}.{column}",
                    f"{problem}; add an idempotent ALTER TABLE ... ADD COLUMN "
                    "or equivalent step",
                )
            )
    return found


def _shape(column: dict) -> str:
    return f"{column['type']} {'NULL' if column['nullable'] else 'NOT NULL'}"


def run_init_db(path: Path, init_db=None) -> None:
    """Run ``init_db`` with the module-level engine pointed at ``path``."""
    original = database.engine
    database.engine = create_engine(f"sqlite:///{path}")
    try:
        (init_db or database.init_db)()
    finally:
        database.engine.dispose()
        database.engine = original


# --- Destructive DDL scan ---

# SQLite accepts DROP and RENAME of a column without the COLUMN keyword.
_DESTRUCTIVE_SQL = re.compile(
    r"\bDROP\s+(TABLE|COLUMN)\b"
    r"|\bRENAME\s+(TO|COLUMN)\b"
    r"|\bALTER\s+(TYPE|COLUMN)\b"
    r"|\bALTER\s+TABLE\s+\S+\s+(DROP|RENAME)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_CALLS = frozenset(
    {
        "DropColumn",
        "DropTable",
        "alter_column",
        "drop_all",
        "drop_column",
        "drop_table",
        "rename_table",
    }
)


@dataclass(frozen=True)
class DdlUse:
    """One destructive statement, identified independently of its line number."""

    file: str
    function: str
    statement: str
    line: int

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.file, self.function, self.statement)


def _literal(node: ast.AST) -> str | None:
    """Text of a string expression, with ``{}`` for each interpolated value."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(_literal(part) or "{}" for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal(node.left), _literal(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else "{}") + (
            right if right is not None else "{}"
        )
    return None


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.DOTALL)


def _normalize(sql: str) -> str:
    return " ".join(_strip_comments(sql).split())


def _call_name(node: ast.Call) -> str | None:
    """Name of a destructive SQLAlchemy/Alembic call, or None."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id if func.id in _DESTRUCTIVE_CALLS else None
    if isinstance(func, ast.Attribute):
        if func.attr in _DESTRUCTIVE_CALLS:
            return func.attr
        # Only Model.__table__.drop(): a bare .drop() is usually pandas.
        if (
            func.attr == "drop"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "__table__"
        ):
            return "__table__.drop"
    return None


def scan_python(source: str, file: str) -> list[DdlUse]:
    """Find destructive DDL in Python code, ignoring comments and docstrings."""
    uses = []

    def visit(node: ast.AST, function: str) -> None:
        # A string that is a whole statement is a docstring or has no effect.
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        text = _literal(node)
        if text is not None:
            statement = _normalize(text)
            if _DESTRUCTIVE_SQL.search(statement):
                uses.append(DdlUse(file, function, statement, node.lineno))
            return
        if isinstance(node, ast.Call) and (name := _call_name(node)):
            uses.append(DdlUse(file, function, f"{name}()", node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source, filename=file), "<module>")
    return uses


def scan_sql(source: str, file: str) -> list[DdlUse]:
    """Find destructive statements in a ``.sql`` migration file."""
    return [
        DdlUse(file, "<sql>", statement, 1)
        for statement in map(_normalize, _strip_comments(source).split(";"))
        if _DESTRUCTIVE_SQL.search(statement)
    ]


def scan_tree(root: Path = BACKEND_ROOT) -> list[DdlUse]:
    """Scan all of ``app/``, so a migration module is covered wherever it lives."""
    uses = []
    for path in sorted((root / "app").rglob("*")):
        file = path.relative_to(root).as_posix()
        if path.suffix == ".py":
            uses += scan_python(path.read_text(encoding="utf-8"), file)
        elif path.suffix == ".sql":
            uses += scan_sql(path.read_text(encoding="utf-8"), file)
    return uses


def check_ddl(
    uses: Iterable[DdlUse], reviewed: dict[tuple[str, str, str], str] | None = None
) -> list[Violation]:
    """Report DDL missing from the allowlist, and allowlist entries now unused."""
    reviewed = REVIEWED_DDL if reviewed is None else reviewed
    uses = list(uses)
    found = [
        Violation(
            f"destructive-ddl:{use.file}:{use.line}",
            f"{use.statement!r} in {use.function} is not in REVIEWED_DDL",
        )
        for use in uses
        if use.identity not in reviewed
    ]
    for file, function, statement in reviewed.keys() - {u.identity for u in uses}:
        found.append(
            Violation(
                f"stale-allowlist:{file}",
                f"REVIEWED_DDL lists {statement!r} in {function}, "
                "which no longer exists; remove the entry",
            )
        )
    return found


# --- CLI ---


def check(baseline: dict) -> list[Violation]:
    """Run every rule and return the violations nobody has reviewed."""
    current = orm_snapshot()
    found = (
        compare_schemas(baseline, current)
        + check_init_db(baseline, current)
        + check_ddl(scan_tree())
    )
    # The ORM and the migrated database usually report the same violation.
    unique = {v.key: v for v in found if v.key not in REVIEWED_SCHEMA_CHANGES}
    return list(unique.values())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Expand/contract migration check.")
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Record the current schema as released. Run after a release ships.",
    )
    args = parser.parse_args(argv)

    if args.update_baseline and not BASELINE_PATH.exists():
        violations = []
    else:
        violations = check(load_baseline())
    if violations:
        for violation in violations:
            print(violation, file=sys.stderr)
        print(
            f"check_migrations: FAIL: {len(violations)} change(s) would break the "
            "previous release after a rollback. See scripts/check_migrations.py.",
            file=sys.stderr,
        )
        return 1

    if args.update_baseline:
        BASELINE_PATH.write_text(serialize(orm_snapshot()), encoding="utf-8")
        print(f"check_migrations: wrote {BASELINE_PATH}")
    else:
        print("check_migrations: OK: the previous release can run on this schema.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
