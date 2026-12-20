"""Apply a Plan to the backup through DestWriter. The source is only read via SourceReader."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Callable

from .dest import DestWriter, PathGuardError, SourceChanged
from .planner import Plan, Q_DELETED, Q_REPLACED
from .quarantine import QuarantineStore
from .scanner import R_ACCESS, R_ERROR, R_IN_USE
from . import winfs
from .source import SourceReader

Progress = Callable[[str, int, int], None]  # (message, done, total)


@dataclass
class RunResult:
    done: dict[str, int] = field(default_factory=lambda: {
        "copied": 0, "updated": 0, "moved": 0, "quarantined": 0, "attributes": 0,
        "folders_created": 0, "folders_removed": 0, "bytes_copied": 0,
    })
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (rel, reason) source unreadable at copy time
    failed: list[tuple[str, str]] = field(default_factory=list)  # (rel, error)
    kept_dirs: list[str] = field(default_factory=list)  # folders not removed because they were not empty
    cancelled: bool = False
    steps_done: int = 0  # changes handled before a cancel or pause
    steps_total: int = 0


def _read_failure_reason(e: BaseException) -> str:
    if isinstance(e, PermissionError):
        return R_IN_USE if winfs.is_in_use(e) else R_ACCESS
    if isinstance(e, SourceChanged):
        return "changed during copy"
    return R_ERROR


def execute(
    plan: Plan,
    reader: SourceReader,
    writer: DestWriter,
    store: QuarantineStore,
    run_id: int,
    log: logging.Logger,
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> RunResult:
    try:
        return _apply(plan, reader, writer, store, run_id, log, progress, cancel)
    finally:
        # Also after a cancel, a pause or an error: the JSON mirror of the quarantine
        # manifest is there in case the app data is lost.
        try:
            store.flush_manifest()
        except (OSError, PathGuardError) as e:
            log.warning("could not update %s: %s", "_SyncTrash\\manifest.json", e)


def _apply(
    plan: Plan,
    reader: SourceReader,
    writer: DestWriter,
    store: QuarantineStore,
    run_id: int,
    log: logging.Logger,
    progress: Progress | None,
    cancel: threading.Event | None,
) -> RunResult:
    # Stage 1 (clear: quarantine, moves, folder removal) always completes before stage 2
    # (write: updates, new folders, new files, attributes), so space is freed before data is written.
    res = RunResult()
    total = len(plan.quarantines) + len(plan.moves) + len(plan.updates) + len(plan.rmdirs) + len(plan.mkdirs) + len(plan.copies) + len(plan.attrs)
    step = 0
    res.steps_total = total

    def tick(msg: str) -> bool:
        """Called before each change. The progress callback may block here while the
        user has paused the run: nothing is open or half-written at this point."""
        nonlocal step
        step += 1
        res.steps_done = step - 1
        if progress:
            progress(msg, step, total)
        if cancel is not None and cancel.is_set():
            res.cancelled = True
            return False
        return True

    # 0. leftover temp files from an interrupted run (backup only)
    for rel in plan.stale_temp:
        try:
            writer.remove_stale_temp(rel)
            log.info("removed stale temp file %s", rel)
        except OSError as e:
            log.warning("could not remove stale temp %s: %s", rel, e)

    # 1. files deleted from the source -> quarantine
    for q in plan.quarantines:
        if not tick(f"Quarantine {q.old.rel}"):
            return res
        try:
            qrel = store.add(q.old, Q_DELETED, run_id)
            res.done["quarantined"] += 1
            log.info("QUARANTINE %s -> %s", q.old.rel, qrel)
        except Exception as e:  # noqa: BLE001
            res.failed.append((q.old.rel, str(e)))
            log.error("quarantine failed %s: %s", q.old.rel, e)

    # 2. renames / moves within the backup
    for m in plan.moves:
        if not tick(f"Move {m.old.rel}"):
            return res
        try:
            writer.move(m.old.rel, m.entry.rel)
            if m.entry.attrs != m.old.attrs:
                writer.set_attrs(m.entry.rel, m.entry.attrs)
            res.done["moved"] += 1
            log.info("MOVE %s -> %s", m.old.rel, m.entry.rel)
        except Exception as e:  # noqa: BLE001
            res.failed.append((m.entry.rel, str(e)))
            log.error("move failed %s -> %s: %s", m.old.rel, m.entry.rel, e)

    # 3. remove folders that no longer exist in the source (deepest first, only if empty)
    for rel in plan.rmdirs:
        if not tick(f"Remove folder {rel}"):
            return res
        if writer.rmdir(rel):
            res.done["folders_removed"] += 1
            log.info("RMDIR %s", rel)
        else:
            res.kept_dirs.append(rel)
            log.info("kept folder %s (not empty, e.g. excluded files)", rel)

    # ---- stage 2 ("write") starts here: everything below writes data ----

    # 4. updates: stage the new copy FIRST, then quarantine the old version, then commit.
    for u in plan.updates:
        if not tick(f"Update {u.entry.rel}"):
            return res
        try:
            staged = writer.stage(reader, u.entry)
        except Exception as e:  # noqa: BLE001  - source unreadable: backup untouched
            reason = _read_failure_reason(e)
            res.skipped.append((u.entry.rel, reason))
            log.warning("SKIP update %s (%s): %s", u.entry.rel, reason, e)
            continue
        qrel = None
        try:
            qrel = store.add(u.old, Q_REPLACED, run_id)
            writer.commit(staged)
            res.done["updated"] += 1
            res.done["bytes_copied"] += u.entry.size
            log.info("UPDATE %s (%d bytes)", u.entry.rel, u.entry.size)
        except Exception as e:  # noqa: BLE001
            writer.discard(staged)
            res.failed.append((u.entry.rel, str(e)))
            log.error("update failed %s: %s", u.entry.rel, e)
            if qrel is not None:
                # The new version isn't in place: put the old one back rather than leave a hole.
                try:
                    store.undo_add(qrel)
                    log.info("put the old version of %s back", u.old.rel)
                except Exception as e2:  # noqa: BLE001
                    log.error("could not put the old version of %s back; it stays in quarantine as %s: %s",
                              u.old.rel, qrel, e2)

    # 5. create folders
    for rel in plan.mkdirs:
        if not tick(f"Create folder {rel}"):
            return res
        try:
            writer.makedirs(rel)
            res.done["folders_created"] += 1
        except Exception as e:  # noqa: BLE001
            res.failed.append((rel, str(e)))
            log.error("mkdir failed %s: %s", rel, e)

    # 6. new files
    for c in plan.copies:
        if not tick(f"Copy {c.entry.rel}"):
            return res
        try:
            staged = writer.stage(reader, c.entry)
        except Exception as e:  # noqa: BLE001
            reason = _read_failure_reason(e)
            res.skipped.append((c.entry.rel, reason))
            log.warning("SKIP copy %s (%s): %s", c.entry.rel, reason, e)
            continue
        try:
            writer.commit(staged)
            res.done["copied"] += 1
            res.done["bytes_copied"] += c.entry.size
            log.info("COPY %s (%d bytes)", c.entry.rel, c.entry.size)
        except Exception as e:  # noqa: BLE001
            writer.discard(staged)
            res.failed.append((c.entry.rel, str(e)))
            log.error("copy failed %s: %s", c.entry.rel, e)

    # 7. attribute-only changes
    for a in plan.attrs:
        if not tick(f"Attributes {a.entry.rel}"):
            return res
        try:
            writer.set_attrs(a.entry.rel, a.entry.attrs)
            res.done["attributes"] += 1
            log.info("ATTRS %s %#x -> %#x", a.entry.rel, a.old_attrs, a.entry.attrs)
        except Exception as e:  # noqa: BLE001
            res.failed.append((a.entry.rel, str(e)))
            log.error("attributes failed %s: %s", a.entry.rel, e)

    res.steps_done = total
    for rel, reason in [(s.rel, s.reason) for s in plan.skipped]:
        log.warning("SKIPPED (source) %s: %s", rel, reason)
    if plan.protected:
        log.info("%d backup files kept because their source location could not be read", len(plan.protected))
    for b in plan.blocked:
        log.warning("NOT COPIED %s: its place in the backup could not be read; the backup was left as it is", b.rel)
    return res


def relpath_display(rel: str) -> str:
    return rel.replace(os.sep, "/")
