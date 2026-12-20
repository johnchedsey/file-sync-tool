"""Checks that run before a sync. Any failure aborts the run; nothing is guessed."""

from __future__ import annotations

import os

from . import winfs
from .config import FolderPair, Settings
from .dest import DestWriter, PathGuardError, check_roots
from .planner import Plan
from .scanner import MARKER_FILE
from .source import SourceReader


class SafetyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def ensure_outside_sources(path: str, source_roots: list[str]) -> None:
    """Refuse a user-chosen output path (CSV export, copy-out folder) inside any source folder."""
    for root in source_roots:
        if winfs.is_within(path, root):
            raise SafetyError("inside_source", f"{path} is inside source folder {root}. FileSync never writes to a source.")


def check_paths(pair: FolderPair, all_source_roots: list[str]) -> None:
    """Source and backup must not overlap, even via links, subst or another drive letter."""
    src, dst = os.path.abspath(pair.source), os.path.abspath(pair.backup)
    try:
        check_roots(dst, list({*all_source_roots, src}))
    except PathGuardError as e:
        raise SafetyError("overlap", str(e)) from None
    sv, dv = winfs.volume_info(src), winfs.volume_info(dst)
    if sv and dv and sv.serial == dv.serial:
        # Same volume, maybe reached through different letters or mounts: compare volume-relative paths.
        s_rel = os.path.normcase(winfs.resolved(src))[len(os.path.normcase(sv.mount_point)) - 1 :]
        d_rel = os.path.normcase(winfs.resolved(dst))[len(os.path.normcase(dv.mount_point)) - 1 :]
        s_rel, d_rel = s_rel.rstrip("\\") + "\\", d_rel.rstrip("\\") + "\\"
        if s_rel.startswith(d_rel) or d_rel.startswith(s_rel):
            raise SafetyError("overlap", f"source {src!r} and backup {dst!r} overlap on the same volume")


def check_pair_against_all(pair: FolderPair, all_pairs: list[FolderPair]) -> None:
    """A pair's backup must not overlap any source or any other pair's backup, and its source
    must not overlap any other pair's backup."""
    others = [p for p in all_pairs if p is not pair]
    check_paths(pair, [os.path.abspath(p.source) for p in others] + [os.path.abspath(pair.source)])
    for p in others:
        check_paths(FolderPair(name=p.name, source=pair.source, backup=p.backup), [os.path.abspath(pair.source)])
        # Two pairs sharing (or nesting) a backup would each quarantine the other's files.
        if winfs.is_within(pair.backup, p.backup) or winfs.is_within(p.backup, pair.backup):
            raise SafetyError(
                "overlap", f"backup {os.path.abspath(pair.backup)!r} overlaps the backup of pair {p.name!r} ({p.backup!r})"
            )


def check_source(reader: SourceReader, pair: FolderPair) -> None:
    if not reader.exists():
        raise SafetyError("source_missing", f"Source folder not found: {reader.root}. Is the drive connected?")
    try:
        empty = reader.is_empty()
    except OSError as e:
        raise SafetyError("source_unreadable", f"Source folder can't be read: {e}") from None
    if empty:
        raise SafetyError(
            "source_empty",
            f"Source folder {reader.root} is empty. Refusing to sync, because that would quarantine the whole backup.",
        )
    if pair.source_volume_serial is not None:
        vol = reader.volume()
        if vol is not None and vol.serial != pair.source_volume_serial:
            raise SafetyError(
                "source_identity",
                f"The drive at {reader.root} is not the drive this pair was set up with "
                f"(expected volume serial {pair.source_volume_serial:08X}, found {vol.serial:08X}). "
                "Drive letters may have changed.",
            )


def backup_to_be_created(writer: DestWriter, pair: FolderPair) -> bool:
    """True when the backup folder doesn't exist yet but the first sync may create it:
    the pair has never synced and the drive (some folder above it) is there."""
    return (
        pair.backup_id is None
        and not os.path.exists(winfs.long_path(writer.root))
        and winfs.existing_ancestor(writer.root) is not None
    )


def check_backup(writer: DestWriter, pair: FolderPair) -> None:
    if backup_to_be_created(writer, pair):
        return  # first sync: engine.init_pair creates the folder and writes the marker
    if not os.path.isdir(winfs.long_path(writer.root)):
        if os.path.exists(winfs.long_path(writer.root)):
            raise SafetyError("backup_not_folder", f"The backup path {writer.root} is a file, not a folder.")
        raise SafetyError("backup_missing", f"Backup folder not found: {writer.root}. Is the drive connected?")
    marker = writer.read_bytes(MARKER_FILE)
    if pair.backup_id is None:
        return  # first run: engine initialises the marker
    if marker is None:
        raise SafetyError(
            "backup_identity",
            f"The backup folder {writer.root} has no {MARKER_FILE} marker. It may be a different drive. "
            "Re-initialise the pair if this is intended.",
        )
    if marker.decode(errors="replace").strip() != pair.backup_id:
        raise SafetyError("backup_identity", f"The backup folder {writer.root} belongs to a different folder pair.")


def _per_run_limit(plan: Plan, count: int, percent: float) -> int:
    """The larger of ``count`` and ``percent`` of the backup, but never more than half the
    backup (for backups of 10 files or more)."""
    total = max(plan.backup_file_count, 1)
    limit = max(count, total * percent / 100)
    if total >= 10:
        limit = min(limit, total / 2)
    return max(int(limit), 1)


def quarantine_limit(plan: Plan, settings: Settings) -> int:
    """How many files one run may quarantine without explicit confirmation."""
    return _per_run_limit(plan, settings.max_delete_count, settings.max_delete_percent)


def update_limit(plan: Plan, settings: Settings) -> int:
    """How many backup files one run may replace with a new version without explicit confirmation."""
    return _per_run_limit(plan, settings.max_update_count, settings.max_update_percent)


def check_mass_delete(plan: Plan, settings: Settings, count: int | None = None) -> str | None:
    """Return a reason if ``count`` quarantines (default: the whole plan's) exceed the per-run limit."""
    n = len(plan.quarantines) if count is None else count
    limit = quarantine_limit(plan, settings)
    if n > limit:
        return (f"{n:,} files would be quarantined; the limit for one run is {limit:,}. "
                "Review the list and approve it in batches, or confirm it all at once.")
    return None


def check_mass_update(plan: Plan, settings: Settings, count: int | None = None) -> str | None:
    """Return a reason if ``count`` updates (default: the whole plan's) exceed the per-run limit.

    Many files changing at once is what ransomware, or a program that rewrites every file
    (a tag editor, a photo app writing metadata), looks like. The old versions would go to
    quarantine, but an unattended run shouldn't replace the whole backup without a look.
    """
    n = len(plan.updates) if count is None else count
    limit = update_limit(plan, settings)
    if n > limit:
        return (f"{n:,} backup files would be replaced by new versions; the limit for one run is {limit:,}. "
                "So many changed files can mean ransomware, or a program that rewrote them (a tag editor, "
                "a photo app). Check the Updated files list, then confirm.")
    return None
