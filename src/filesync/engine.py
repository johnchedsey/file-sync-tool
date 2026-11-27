"""High-level preview and run orchestration, shared by the CLI, the scheduler and the GUI."""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from . import config as config_mod
from . import history, safety, space, winfs
from .config import AppConfig, FolderPair
from .dest import DestWriter
from .executor import Progress, RunResult, execute
from .lock import AlreadyRunning, PairLock
from .planner import ACTION_CATEGORIES, PHASES, Plan, build_plan

CATEGORY_LABELS = {
    "new": "new files",
    "updated": "updated files",
    "moved": "moves/renames",
    "quarantine_deleted": "quarantine of deleted files",
    "attributes": "attribute changes",
    "folders_create": "new folders",
    "folders_remove": "folder removals",
}
from .quarantine import QuarantineStore
from .scanner import MARKER_FILE, FileEntry
from .source import SourceReader


@dataclass
class PreviewResult:
    pair: FolderPair
    plan: Plan | None = None
    space: space.SpaceReport | None = None
    error: safety.SafetyError | None = None
    mass_delete: str | None = None
    quarantine_limit: int = 0  # files one run may quarantine without "confirm all"
    quarantine_held: tuple[int, int] = (0, 0)
    last_access: str = ""
    space_need: space.SpaceNeed | None = None

    @property
    def blocking(self) -> bool:
        return self.error is not None or (self.space is not None and self.space.blocking)


@dataclass
class RunOutcome:
    run_id: int
    status: str
    message: str
    preview: PreviewResult
    result: RunResult | None = None
    summary: dict = field(default_factory=dict)


def _open(pair: FolderPair, cfg: AppConfig) -> tuple[SourceReader, DestWriter]:
    safety.check_paths(pair, cfg.source_roots())
    reader = SourceReader(pair.source)
    writer = DestWriter(pair.backup, cfg.source_roots() or [pair.source])
    return reader, writer


def init_pair(pair: FolderPair, cfg: AppConfig) -> None:
    """Record the source drive identity (in config only) and write the backup marker."""
    reader, writer = _open(pair, cfg)
    vol = reader.volume()
    if vol is not None:
        pair.source_volume_serial = vol.serial
        pair.source_volume_label = vol.label
    writer.ensure_root()
    if pair.backup_id is None:
        existing = writer.read_bytes(MARKER_FILE)
        pair.backup_id = existing.decode().strip() if existing else uuid.uuid4().hex
    writer.write_bytes(MARKER_FILE, pair.backup_id.encode())
    writer.set_attrs(MARKER_FILE, winfs.FILE_ATTRIBUTE_HIDDEN)
    config_mod.save(cfg)


def _hashers(pair: FolderPair, reader: SourceReader, backup_reader: SourceReader):
    def src_hash(e: FileEntry) -> str | None:
        try:
            return reader.partial_hash(e.rel, e.size)
        except OSError:
            return None

    def dst_hash(e: FileEntry) -> str | None:
        try:
            return backup_reader.partial_hash(e.rel, e.size)
        except OSError:
            return None

    verify = None
    if pair.verify:
        def verify(s: FileEntry, d: FileEntry) -> bool:
            try:
                return reader.full_hash(s.rel) == backup_reader.full_hash(d.rel)
            except OSError:
                return True  # unreadable: don't treat as changed

    return src_hash, dst_hash, verify


def preview(pair: FolderPair, cfg: AppConfig, conn: sqlite3.Connection, *, check_space: bool = True) -> PreviewResult:
    """Scan both sides and build the plan. Writes nothing to the source or backup."""
    pr = PreviewResult(pair=pair, last_access=winfs.last_access_updates_enabled())
    try:
        reader, writer = _open(pair, cfg)
        safety.check_source(reader, pair)
        safety.check_backup(writer, pair)
        backup_reader = SourceReader(pair.backup)  # read-only view of the backup
        src_scan = reader.scan(pair.scan_options(for_source=True))
        dst_scan = backup_reader.scan(pair.scan_options(for_source=False))
    except safety.SafetyError as e:
        pr.error = e
        return pr
    except OSError as e:
        pr.error = safety.SafetyError("scan_failed", f"Could not scan: {e}")
        return pr
    sh, dh, verify = _hashers(pair, reader, backup_reader)
    pr.plan = build_plan(src_scan, dst_scan, src_hash=sh, dst_hash=dh, verify=verify)
    pr.mass_delete = safety.check_mass_delete(pr.plan, cfg.settings)
    pr.quarantine_limit = safety.quarantine_limit(pr.plan, cfg.settings)
    pr.quarantine_held = QuarantineStore(conn, pair.id, writer).held_totals()
    pr.space_need = space.need_for(pr.plan, pair.backup)
    if check_space:
        pr.space = space.check([pr.space_need], cfg.settings, pr.quarantine_held[1], _reclaimable(pr))
    return pr


def _reclaimable(pr: PreviewResult) -> int:
    """Space that deleting quarantined files at the review step could free: already held + about to be quarantined."""
    to_quarantine = sum(q.old.size for q in pr.plan.quarantines) if pr.plan else 0
    return pr.quarantine_held[1] + to_quarantine


def preview_all(cfg: AppConfig, conn: sqlite3.Connection) -> list[PreviewResult]:
    """Preview every enabled pair; pairs on the same backup drive share one space check."""
    results = [preview(p, cfg, conn, check_space=False) for p in cfg.pairs if p.enabled]
    groups: dict[object, list[PreviewResult]] = defaultdict(list)
    for r in results:
        if r.space_need is None:
            continue
        vol = winfs.volume_info(r.pair.backup)
        groups[vol.serial if vol else os.path.splitdrive(os.path.abspath(r.pair.backup))[0].lower()].append(r)
    for members in groups.values():
        report = space.check(
            [m.space_need for m in members if m.space_need], cfg.settings, sum(m.quarantine_held[1] for m in members),
            sum(_reclaimable(m) for m in members),
        )
        if len(members) > 1:
            report.messages.insert(0, f"{len(members)} folder pairs back up to this drive; their space needs are added together.")
        for m in members:
            m.space = report
    return results


def _outcome_message(phase, partial, effective, quarantine_rels, plan, pr, res, space_report) -> tuple[str, str]:
    """Status and a plain-language message saying what the run did and why it isn't plain OK."""
    d = res.done
    # Why the status isn't plain OK: each reason is spelled out, never just a count.
    concerns: list[str] = []
    if res.failed:
        concerns.append(f"{len(res.failed):,} items failed (see the log)")
    skipped = len(res.skipped) + len(pr.plan.skipped)
    if skipped:
        concerns.append(f"{skipped:,} source items skipped because they couldn't be read (in use, access denied, cloud-only…)")
    if plan.write_bytes() and space_report.level != space.GREEN and space_report.messages:
        concerns.append(space_report.messages[0])
    status = history.ERRORS if res.failed else history.WARNINGS if concerns else history.OK

    if phase == "clear":
        what = (f"Quarantine step done: {d['quarantined']:,} quarantined, {d['moved']:,} moved, "
                f"{d['folders_removed']:,} folders removed")
    elif phase == "write":
        what = (f"Write step done: {d['copied']:,} new, {d['updated']:,} updated, "
                f"{space.fmt_bytes(d['bytes_copied'])} written")
    elif partial or quarantine_rels is not None:
        cats = sorted(effective, key=ACTION_CATEGORIES.index)
        labels = [CATEGORY_LABELS[c] for c in cats if c != "quarantine_deleted" or quarantine_rels is None]
        if quarantine_rels is not None and "quarantine_deleted" in cats:
            remaining = len(pr.plan.quarantines) - d["quarantined"]
            labels.append(f"quarantine batch of {len(plan.quarantines):,}; {remaining:,} still to review")
        what = "Partial sync, only: " + ", ".join(labels)
    else:
        what = ("Backup is up to date" if not concerns else
                f"Sync done: {d['copied']:,} new, {d['updated']:,} updated, {d['quarantined']:,} quarantined")
    left = [c for c in PHASES[phase] if c not in effective and pr.plan.category_count(c)]
    if left:
        what += "; not approved yet: " + ", ".join(CATEGORY_LABELS[c] for c in left)
    if concerns:
        what += ". Warning: " + " ".join(concerns) if status == history.WARNINGS else ". " + " ".join(concerns)
    return status, what


class StopSignal(threading.Event):
    """A cancel event that also says why the run stops. ``stop(pausing=True)`` ends the run
    between files with status ``paused`` (the GUI closing mid-sync) instead of ``aborted``."""

    def __init__(self) -> None:
        super().__init__()
        self.pausing = False

    def stop(self, pausing: bool = False) -> None:
        self.pausing = pausing
        self.set()


def run(
    pair: FolderPair,
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    trigger: str = "manual",
    allow_mass_delete: bool = False,
    expected_summary: dict | None = None,
    only: set[str] | None = None,
    quarantine_rels: set[str] | None = None,
    phase: str = "all",
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> RunOutcome:
    """Sync one pair.

    ``only`` limits the run to some change categories (see planner.ACTION_CATEGORIES).
    ``quarantine_rels`` limits quarantining deleted files to one batch of paths. A batch
    within the per-run limit needs no extra confirmation.
    ``phase``:
    - "clear" runs stage 1 only (quarantine, moves, folder removal; no new data written)
    - "write" runs stage 2 only (updates, new folders, new files, attributes)
    - "all" runs both, back to back
    The GUI runs "clear", lets the user review and delete quarantined files, then runs "write".
    ``expected_summary`` is a ``Plan.signature()`` from the preview. Only the categories
    this run would apply are compared.
    """
    if phase not in PHASES:
        raise ValueError(f"unknown phase {phase!r}")
    run_id, log = history.start(conn, pair.id, pair.name, "run", trigger)
    log.info("sync %s: %s -> %s (trigger=%s, phase=%s)", pair.name, pair.source, pair.backup, trigger, phase)
    if only is not None:
        only = set(only)
        log.info("partial sync, approved categories: %s", ", ".join(sorted(only)) or "(none)")
    # categories this run may apply
    effective = set(PHASES[phase]) & (only if only is not None else set(ACTION_CATEGORIES))

    def done(status: str, msg: str, pr: PreviewResult, res: RunResult | None = None, summary: dict | None = None) -> RunOutcome:
        summary = summary or {}
        history.finish(conn, run_id, log, status, msg, summary)
        return RunOutcome(run_id, status, msg, pr, res, summary)

    try:
        with PairLock(pair.id):
            if pair.backup_id is None:
                try:
                    reader, writer = _open(pair, cfg)
                    safety.check_source(reader, pair)
                    init_pair(pair, cfg)
                    log.info("initialised pair: backup marker written, source volume recorded")
                except safety.SafetyError as e:
                    return done(history.ABORTED, e.message, PreviewResult(pair=pair, error=e))
            pr = preview(pair, cfg, conn)
            if pr.error is not None:
                log.error("aborted: %s", pr.error.message)
                return done(history.ABORTED, pr.error.message, pr)
            assert pr.plan is not None and pr.space is not None
            summary = {"plan": pr.plan.summary(), "space": pr.space.level, "phase": phase}
            if only is not None:
                summary["only"] = sorted(only)
            if expected_summary is not None:
                # File categories only. Folder counts follow from file changes and legitimately
                # shift between stages (a move in stage 1 can create a folder stage 2 planned).
                cats = [c for c in ACTION_CATEGORIES if c in effective and not c.startswith("folders_")]
                if {c: expected_summary.get(c) for c in cats} != pr.plan.signature(cats):
                    msg = "Files changed since the preview. Preview again before running."
                    return done(history.ABORTED, msg, pr, summary=summary)
            partial = effective != set(ACTION_CATEGORIES)
            plan = pr.plan.restricted(effective if partial else None, quarantine_rels)
            if quarantine_rels is not None:
                summary["quarantine_batch"] = len(plan.quarantines)
                log.info("quarantine batch: %d of %d files", len(plan.quarantines), len(pr.plan.quarantines))
            too_many = safety.check_mass_delete(pr.plan, cfg.settings, len(plan.quarantines))
            if too_many and not allow_mass_delete:
                log.warning("needs review: %s", too_many)
                return done(history.NEEDS_REVIEW, too_many, pr, summary=summary)
            # Space: only data writes need room. Stage 1 alone needs none. Otherwise the
            # space must be free *now*: nothing gets deleted from quarantine during the run.
            space_report = pr.space
            if partial or quarantine_rels is not None:
                reclaim = pr.quarantine_held[1] + sum(q.old.size for q in plan.quarantines)
                space_report = space.check([space.need_for(plan, pair.backup)], cfg.settings, pr.quarantine_held[1], reclaim)
            if plan.write_bytes() and (space_report.blocking or not space_report.fits_now):
                msg = " ".join(space_report.messages[:1]) or "Not enough free space on the backup drive."
                log.error("aborted: %s", msg)
                return done(history.ABORTED, msg, pr, summary=summary)
            reader, writer = _open(pair, cfg)
            store = QuarantineStore(conn, pair.id, writer)
            res = execute(plan, reader, writer, store, run_id, log, progress, cancel)
            if cfg.settings.auto_purge_days:
                purged = store.purge_older_than(cfg.settings.auto_purge_days)
                if purged.count:
                    log.info("auto-purge: deleted %d quarantined files (%d bytes)", purged.count, purged.bytes)
                for f in purged.failures:
                    log.warning("auto-purge: could not delete %s (kept in quarantine): %s", f.path, f.reason)
            summary.update(
                done=res.done,
                skipped=len(res.skipped) + len(pr.plan.skipped),
                failed=len(res.failed),
                kept_dirs=len(res.kept_dirs),
                quarantine_held=store.held_totals(),
            )
            if res.cancelled:
                if getattr(cancel, "pausing", False):
                    summary["paused_at_step"] = res.steps_done
                    msg = (f"Paused after {res.steps_done:,} of {res.steps_total:,} changes. "
                           "Open FileSync and click Resume to continue.")
                    return done(history.PAUSED, msg, pr, res, summary)
                return done(history.ABORTED, "Cancelled by user.", pr, res, summary)
            status, msg = _outcome_message(phase, partial, effective, quarantine_rels, plan, pr, res, space_report)
            return done(status, msg, pr, res, summary)
    except AlreadyRunning as e:
        return done(history.ABORTED, str(e), PreviewResult(pair=pair))
    except PermissionError as e:
        # Raised outside the per-file handling, e.g. writing the backup marker on the first run.
        # FileSync never writes to a source, so this is the backup (or app-data) folder.
        log.exception("permission denied")
        where = winfs.plain_path(str(e.filename)) if e.filename else pair.backup
        msg = (f"Windows refused FileSync write access to {where}. Your account probably doesn't have write "
               f"permission on the backup folder (common on drives set up on another PC or Windows install). "
               f"Check with: icacls \"{pair.backup}\"")
        return done(history.ABORTED, msg, PreviewResult(pair=pair))
    except Exception as e:  # noqa: BLE001
        log.exception("unexpected error")
        return done(history.ERRORS, f"Unexpected error: {e}", PreviewResult(pair=pair))
