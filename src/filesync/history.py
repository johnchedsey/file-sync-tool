"""Run history (SQLite) and per-run log files in the app-data folder."""

from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
from dataclasses import dataclass

from . import __version__, appdata

OK = "ok"
WARNINGS = "warnings"
ERRORS = "errors"
ABORTED = "aborted"
NEEDS_REVIEW = "needs_review"
RUNNING = "running"
PAUSED = "paused"  # stopped between files when the app closed during a sync; the GUI can resume it


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


@dataclass
class RunRecord:
    id: int
    pair_id: str
    pair_name: str
    kind: str
    trigger: str
    started: str
    finished: str | None
    status: str
    message: str | None
    summary: dict | None
    log_path: str | None
    app_version: str | None = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> RunRecord:
        d = dict(r)
        d["summary"] = json.loads(d["summary"]) if d["summary"] else None
        return cls(**d)


def start(conn: sqlite3.Connection, pair_id: str, pair_name: str, kind: str, trigger: str) -> tuple[int, logging.Logger]:
    cur = conn.execute(
        "INSERT INTO runs(pair_id, pair_name, kind, trigger, started, status, app_version) VALUES (?,?,?,?,?,?,?)",
        (pair_id, pair_name, kind, trigger, _now(), RUNNING, __version__),
    )
    conn.commit()
    run_id = int(cur.lastrowid)
    log_path = appdata.path("logs", f"run-{run_id:06d}-{pair_name.replace(' ', '_')}.log")
    import os

    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    conn.execute("UPDATE runs SET log_path=? WHERE id=?", (log_path, run_id))
    conn.commit()
    logger = logging.getLogger(f"filesync.run.{run_id}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    logger.addHandler(handler)
    logger.info("FileSync %s, run %d", __version__, run_id)
    return run_id, logger


def finish(conn: sqlite3.Connection, run_id: int, logger: logging.Logger, status: str, message: str = "", summary: dict | None = None) -> None:
    conn.execute(
        "UPDATE runs SET finished=?, status=?, message=?, summary=? WHERE id=?",
        (_now(), status, message, json.dumps(summary) if summary is not None else None, run_id),
    )
    conn.commit()
    logger.info("finished: %s %s", status, message)
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


def recent(conn: sqlite3.Connection, limit: int = 50, pair_id: str | None = None, kind: str | None = "run") -> list[RunRecord]:
    sql = "SELECT * FROM runs WHERE 1=1"
    args: list = []
    if pair_id:
        sql += " AND pair_id=?"
        args.append(pair_id)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [RunRecord.from_row(r) for r in conn.execute(sql, args)]


def last_run(conn: sqlite3.Connection, pair_id: str) -> RunRecord | None:
    rows = recent(conn, 1, pair_id)
    return rows[0] if rows else None
