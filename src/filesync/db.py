"""SQLite store (in the app-data folder) for run history and the quarantine manifest."""

from __future__ import annotations

import sqlite3

from . import appdata

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_id TEXT NOT NULL,
    pair_name TEXT NOT NULL,
    kind TEXT NOT NULL,              -- run | preview
    trigger TEXT NOT NULL DEFAULT 'manual',  -- manual | scheduled | gui
    started TEXT NOT NULL,
    finished TEXT,
    status TEXT NOT NULL,            -- running | ok | warnings | errors | aborted | needs_review
    message TEXT,
    summary TEXT,                    -- JSON
    log_path TEXT,
    app_version TEXT                 -- FileSync version that ran it (schema v2+)
);
CREATE TABLE IF NOT EXISTS quarantine (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_id TEXT NOT NULL,
    run_id INTEGER,
    original_rel TEXT NOT NULL,
    quarantine_rel TEXT NOT NULL,
    reason TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    quarantined_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'held',  -- pending (mid-move) | held | deleted | missing
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_q_pair ON quarantine(pair_id, status);
CREATE INDEX IF NOT EXISTS ix_runs_pair ON runs(pair_id, id);
"""


#: Database schema version, stored in SQLite's PRAGMA user_version.
#: To change the schema: update SCHEMA for new databases, add a step to MIGRATIONS
#: that upgrades existing ones, and bump SCHEMA_VERSION.
SCHEMA_VERSION = 2


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


#: MIGRATIONS[n] upgrades a database from schema version n to n + 1.
MIGRATIONS = {
    1: lambda c: _add_column_if_missing(c, "runs", "app_version", "TEXT"),
}


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(appdata.path("filesync.db"), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to SCHEMA_VERSION. Databases made before versioning count as v1."""
    current = conn.execute("PRAGMA user_version").fetchone()[0] or 1
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"The FileSync database was created by a newer version (schema {current}, this app supports "
            f"{SCHEMA_VERSION}). Update FileSync before using it."
        )
    while current < SCHEMA_VERSION:
        MIGRATIONS[current](conn)
        current += 1
        conn.execute(f"PRAGMA user_version = {current}")
    conn.commit()
