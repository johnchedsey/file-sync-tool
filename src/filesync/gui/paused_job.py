"""A sync that was paused when FileSync closed, kept so it can be resumed next time.

Stored as ``paused_job.json`` in the app-data folder. It records *what* to run, not
a half-finished plan: an echo sync can always pick up where it stopped, because
files already copied are simply up to date on the next run.

- ``kind == "sync"``: a plain "Sync now" / "Sync all" run. Resuming runs it again
  directly, with the usual safety checks (it needed no approval in the first place).
- ``kind == "staged"``: a run the user approved in a preview. The source may have
  changed while FileSync was closed, so resuming opens a fresh preview with the same
  categories preselected; the run must match what the user reviews.

The record is dropped when the user discards it, or once every pair in it has a
later successful run (for example the nightly scheduled task finished the job).
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import asdict, dataclass, field

from .. import appdata, history
from ..config import AppConfig

FILE = "paused_job.json"
SYNC, STAGED = "sync", "staged"


@dataclass
class PausedJob:
    kind: str
    pairs: list[str]  # pair names still to do, the paused one first
    phase: str = "all"
    only: list[str] | None = None
    trigger: str = "gui"
    done: int = 0  # changes done in the paused pair
    total: int = 0
    after_run_id: int = 0  # a later successful run of a pair means that pair is finished
    paused_at: str = field(default_factory=lambda: dt.datetime.now().isoformat(timespec="seconds"))

    def describe(self) -> str:
        what = "Sync all" if len(self.pairs) > 1 else ("Sync" if self.kind == SYNC else "Approved sync")
        names = ", ".join(self.pairs)
        progress = f" ({self.done:,} of {self.total:,} changes done)" if self.total else ""
        when = self.paused_at.replace("T", " ")[:16]
        return f"{what} of {names}{progress}, paused {when}"


def load() -> PausedJob | None:
    try:
        with open(appdata.path(FILE), encoding="utf-8") as f:
            data = json.load(f)
        return PausedJob(**data)
    except (OSError, ValueError, TypeError):
        return None


def save(job: PausedJob) -> None:
    appdata.atomic_write_text(appdata.path(FILE), json.dumps(asdict(job), indent=1))


def clear() -> None:
    appdata.remove_file(appdata.path(FILE))


def still_needed(job: PausedJob | None, cfg: AppConfig, conn: sqlite3.Connection) -> PausedJob | None:
    """Drop pairs that were removed or have since finished; clear the record when none are left."""
    if job is None:
        return None
    left = []
    for name in job.pairs:
        pair = next((p for p in cfg.pairs if p.name == name), None)
        if pair is None:
            continue
        last = history.last_run(conn, pair.id)
        if last and last.id > job.after_run_id and last.status in (history.OK, history.WARNINGS):
            continue
        left.append(name)
    if not left:
        clear()
        return None
    if left != job.pairs:
        job.pairs = left
        save(job)
    return job
