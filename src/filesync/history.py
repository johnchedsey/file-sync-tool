"""Run history (SQLite) and per-run log files in the app-data folder."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass

from . import __version__, appdata
from .lock import AlreadyRunning, PairLock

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


#: Characters Windows doesn't allow in a file name, plus control characters.
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\s]')

INTERRUPTED_MESSAGE = "Interrupted (FileSync was closed or the PC shut down before the run finished)."


class RunLogError(Exception):
    """The run's log file couldn't be created. The run row is already finished as ``errors``."""

    def __init__(self, run_id: int, message: str):
        super().__init__(message)
        self.run_id = run_id
        self.message = message


def log_file_name(run_id: int, pair_name: str) -> str:
    """``run-<id>-<name>.log``, with the pair name made safe for a Windows file name.
    The run id keeps it unique, so the name part is only a hint."""
    part = _UNSAFE_FILENAME.sub("_", pair_name).rstrip(". ")[:60] or "pair"
    return f"run-{run_id:06d}-{part}.log"


def start(conn: sqlite3.Connection, pair_id: str, pair_name: str, kind: str, trigger: str) -> tuple[int, logging.Logger]:
    """Record a run as started and open its log. Raises RunLogError (with the row finished as
    ``errors``) if the log can't be created."""
    cur = conn.execute(
        "INSERT INTO runs(pair_id, pair_name, kind, trigger, started, status, app_version) VALUES (?,?,?,?,?,?,?)",
        (pair_id, pair_name, kind, trigger, _now(), RUNNING, __version__),
    )
    conn.commit()
    run_id = int(cur.lastrowid)
    logger = logging.getLogger(f"filesync.run.{run_id}")
    try:
        log_path = appdata.path("logs", log_file_name(run_id, pair_name))
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handler = logging.FileHandler(log_path, encoding="utf-8")
    except Exception as e:  # noqa: BLE001 - never leave a row "running" behind
        msg = f"Could not create the run log, so nothing was synced: {e}"
        conn.execute("UPDATE runs SET finished=?, status=?, message=? WHERE id=?", (_now(), ERRORS, msg, run_id))
        conn.commit()
        raise RunLogError(run_id, msg) from e
    conn.execute("UPDATE runs SET log_path=? WHERE id=?", (log_path, run_id))
    conn.commit()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    logger.addHandler(handler)
    logger.info("FileSync %s, run %d", __version__, run_id)
    return run_id, logger


def close_interrupted(conn: sqlite3.Connection, pair_id: str, keep: int | None = None) -> int:
    """Mark every ``running`` row of ``pair_id`` (except ``keep``) as interrupted. Only call
    this while holding the pair's lock: then no other run of the pair can be alive."""
    cur = conn.execute(
        "UPDATE runs SET status=?, message=?, finished=COALESCE(finished, ?) "
        "WHERE pair_id=? AND status=? AND id IS NOT ?",
        (ABORTED, INTERRUPTED_MESSAGE, _now(), pair_id, RUNNING, keep),
    )
    conn.commit()
    return cur.rowcount


def reconcile_interrupted(conn: sqlite3.Connection) -> int:
    """Close ``running`` rows left by a run that was killed (power loss, Task Scheduler's time
    limit, a forced shutdown). A run holds its pair lock for as long as its row is ``running``
    and Windows releases the lock when a process dies, so a free lock means the run is gone.
    Returns how many rows were closed."""
    pairs = {r[0] for r in conn.execute("SELECT DISTINCT pair_id FROM runs WHERE status=?", (RUNNING,))}
    closed = 0
    for pair_id in pairs:
        try:
            # Hold the lock while closing, so no run of the pair can start in between.
            with PairLock(pair_id):
                closed += close_interrupted(conn, pair_id)
        except AlreadyRunning:
            continue  # a run of this pair is alive
    return closed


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
