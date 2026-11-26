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
    log_path TEXT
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
    status TEXT NOT NULL DEFAULT 'held',  -- held | deleted | missing
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_q_pair ON quarantine(pair_id, status);
CREATE INDEX IF NOT EXISTS ix_runs_pair ON runs(pair_id, id);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(appdata.path("filesync.db"), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn
