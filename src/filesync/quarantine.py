"""Quarantine: deleted and replaced backup files are held here for review.

Files live under <backup>\\_SyncTrash\\<YYYY-MM-DD>\\run-<id>\\<original path>.
The manifest is kept in SQLite and mirrored to <backup>\\_SyncTrash\\manifest.json.
Files are permanently deleted only by ``delete`` (user-confirmed) or by the
opt-in ``purge``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from dataclasses import dataclass, field

from . import winfs
from .dest import DestWriter, PathGuardError, SourceChanged
from .scanner import TRASH_DIR, FileEntry
from .source import SourceReader

MANIFEST = os.path.join(TRASH_DIR, "manifest.json")
BACKUP_OFFLINE = "The backup drive isn't connected or isn't ready. Reconnect it and try again."


@dataclass(frozen=True)
class QItem:
    id: int
    pair_id: str
    run_id: int | None
    original_rel: str
    quarantine_rel: str
    reason: str
    size: int
    mtime_ns: int
    quarantined_at: str
    status: str

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> QItem:
        return cls(*(r[k] for k in cls.__dataclass_fields__))


@dataclass(frozen=True)
class DeleteFailure:
    """A quarantined file that could not be deleted. It stays held in quarantine."""
    item: QItem
    path: str  # full path of the file in _SyncTrash, for display and Explorer
    reason: str  # plain-language explanation


@dataclass
class DeleteResult:
    count: int = 0  # files deleted (or already gone)
    bytes: int = 0
    failures: list[DeleteFailure] = field(default_factory=list)


@dataclass(frozen=True)
class CopyFailure:
    """A quarantined file that could not be copied out."""
    item: QItem
    reason: str


@dataclass
class ExportResult:
    written: list[str] = field(default_factory=list)  # full paths of the copies
    failures: list[CopyFailure] = field(default_factory=list)
    not_held: list[int] = field(default_factory=list)  # requested IDs that aren't in quarantine (any more)


def describe_delete_error(exc: Exception) -> str:
    """Explain why a quarantined file couldn't be deleted, and what to try."""
    if isinstance(exc, PathGuardError):
        return ("FileSync refused to delete it: its path leads outside the backup folder "
                "(possibly through a junction or link). Check the folder in Explorer.")
    code = winfs.winerror(exc) if isinstance(exc, OSError) else None
    if isinstance(exc, OSError) and winfs.is_in_use(exc):
        return ("The file is open in another program (for example a media player, photo viewer, "
                "antivirus scan or backup/cloud sync). Close that program and try again.")
    if code == winfs.ERROR_WRITE_PROTECT:
        return "The backup drive is write-protected."
    if code in (winfs.ERROR_NOT_READY, winfs.ERROR_DEV_NOT_EXIST, winfs.ERROR_DEVICE_NOT_CONNECTED,
                winfs.ERROR_BAD_NETPATH):
        return BACKUP_OFFLINE
    if code == winfs.ERROR_ACCESS_DENIED or isinstance(exc, PermissionError):
        return ("Windows denied access. The file or its folder may have permissions from another PC "
                "or user account. Check its Security settings in Explorer (right-click > Properties).")
    text = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
    return f"Windows reported: {text}"


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def held_totals(conn: sqlite3.Connection, pair_id: str) -> tuple[int, int]:
    """Number and total size of the files a pair holds in quarantine."""
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM quarantine WHERE pair_id=? AND status='held'", (pair_id,)
    ).fetchone()
    return int(row[0]), int(row[1])


class QuarantineStore:
    def __init__(self, conn: sqlite3.Connection, pair_id: str, writer: DestWriter):
        self.conn = conn
        self.pair_id = pair_id
        self.writer = writer
        self._dirty = False

    # ------------------------------------------------------------ add
    def _taken(self, qrel: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM quarantine WHERE pair_id=? AND quarantine_rel=? AND status IN ('held', 'pending')",
            (self.pair_id, qrel),
        ).fetchone()
        return row is not None or self.writer.exists(qrel)

    def add(self, old: FileEntry, reason: str, run_id: int | None) -> str:
        """Move a backup file into quarantine and record it.

        The row is written first, as ``pending``, then the file is moved, then the row becomes
        ``held``. If the process dies in between, ``reconcile_pending`` settles the row from
        what is on disk, so a quarantined file is never left without a record.
        """
        today = dt.date.today().isoformat()
        qrel = os.path.join(TRASH_DIR, today, f"run-{run_id or 0}", old.rel)
        if not self.writer.exists(TRASH_DIR):
            self.writer.makedirs(TRASH_DIR)
            self.writer.set_attrs(TRASH_DIR, winfs.FILE_ATTRIBUTE_HIDDEN)
        n = 2
        base = qrel
        while self._taken(qrel):
            stem, ext = os.path.splitext(base)
            qrel = f"{stem} ({n}){ext}"
            n += 1
        cur = self.conn.execute(
            "INSERT INTO quarantine(pair_id, run_id, original_rel, quarantine_rel, reason, size, mtime_ns, quarantined_at,"
            " status) VALUES (?,?,?,?,?,?,?,?,'pending')",
            (self.pair_id, run_id, old.rel, qrel, reason, old.size, old.mtime_ns, _now()),
        )
        self.conn.commit()
        row_id = int(cur.lastrowid)
        try:
            self.writer.move(old.rel, qrel)
        except Exception:
            self._settle(row_id, old.rel, qrel)  # normally the file is still in place: the row is dropped
            raise
        self.conn.execute("UPDATE quarantine SET status='held' WHERE id=?", (row_id,))
        self.conn.commit()
        self._dirty = True
        return qrel

    def _settle(self, row_id: int, original_rel: str, quarantine_rel: str) -> str | None:
        """Decide a ``pending`` row from the files on disk. Returns the new status, ``"dropped"``
        or None if the backup can't be checked (the row stays pending for next time)."""
        try:
            if self.writer.exists(quarantine_rel):
                status = "held"
            elif self.writer.exists(original_rel):
                status = "dropped"  # the move never happened
            else:
                status = "missing"
        except (OSError, PathGuardError):
            return None
        if status == "dropped":
            self.conn.execute("DELETE FROM quarantine WHERE id=?", (row_id,))
        else:
            self.conn.execute("UPDATE quarantine SET status=?, resolved_at=? WHERE id=?",
                              (status, _now() if status == "missing" else None, row_id))
        self.conn.commit()
        self._dirty = True
        return status

    def reconcile_pending(self) -> int:
        """Settle rows left ``pending`` by a run that died mid-move. Call it while holding the
        pair lock (no run of the pair is adding at the same time). Returns how many were settled."""
        rows = self.conn.execute(
            "SELECT id, original_rel, quarantine_rel FROM quarantine WHERE pair_id=? AND status='pending'",
            (self.pair_id,),
        ).fetchall()
        return sum(1 for r in rows if self._settle(r[0], r[1], r[2]) is not None)

    def undo_add(self, qrel: str) -> None:
        """Put a file quarantined moments ago back where it was and forget its record.

        Only for rolling back one operation that failed half-way (an update whose new version
        couldn't be put in place). It is not a "restore": FileSync never restores files.
        """
        row = self.conn.execute(
            "SELECT id, original_rel FROM quarantine WHERE pair_id=? AND quarantine_rel=? AND status='held'",
            (self.pair_id, qrel),
        ).fetchone()
        if row is None:
            raise KeyError(f"no held quarantine record for {qrel!r}")
        self.writer.move(qrel, row[1])
        self.conn.execute("DELETE FROM quarantine WHERE id=?", (row[0],))
        self.conn.commit()
        self._dirty = True
        self._prune_dirs(os.path.dirname(qrel))

    # ------------------------------------------------------------ query
    def items(self, status: str = "held", reason: str | None = None, run_id: int | None = None) -> list[QItem]:
        sql = "SELECT * FROM quarantine WHERE pair_id=? AND status=?"
        args: list = [self.pair_id, status]
        if reason:
            sql += " AND reason=?"
            args.append(reason)
        if run_id is not None:
            sql += " AND run_id=?"
            args.append(run_id)
        sql += " ORDER BY id DESC"
        return [QItem.from_row(r) for r in self.conn.execute(sql, args)]

    def held_totals(self) -> tuple[int, int]:
        return held_totals(self.conn, self.pair_id)

    def _get(self, ids: list[int]) -> list[QItem]:
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT * FROM quarantine WHERE pair_id=? AND status='held' AND id IN ({q})", [self.pair_id, *ids]
        )
        return [QItem.from_row(r) for r in rows]

    # ------------------------------------------------------------ actions
    def delete(self, ids: list[int]) -> DeleteResult:
        """Permanently delete the given held items.

        A file that can't be deleted (in use, access denied, drive gone…) doesn't stop
        the others: it stays held and is reported in ``failures``. Every file that was
        deleted is recorded, even if something unexpected stops the loop part-way.
        """
        res = DeleteResult()
        try:
            for item in self._get(ids):
                status = "deleted"
                try:
                    if not self.writer.exists(item.quarantine_rel):
                        raise FileNotFoundError(item.quarantine_rel)
                    self.writer.delete_file(item.quarantine_rel)
                except FileNotFoundError:
                    if not os.path.isdir(winfs.long_path(self.writer.root)):  # unplugged: the file may still be there
                        res.failures.append(DeleteFailure(item, self._display_path(item), BACKUP_OFFLINE))
                        continue
                    status = "missing"
                except (OSError, PathGuardError) as e:
                    res.failures.append(DeleteFailure(item, self._display_path(item), describe_delete_error(e)))
                    continue
                self.conn.execute("UPDATE quarantine SET status=?, resolved_at=? WHERE id=?", (status, _now(), item.id))
                res.count += 1
                res.bytes += item.size
                self._prune_dirs(os.path.dirname(item.quarantine_rel))
        finally:
            self.conn.commit()
            self._dirty = True
            try:
                self.flush_manifest()
            except (OSError, PathGuardError):
                pass  # the SQLite manifest is authoritative; the JSON mirror is rewritten on the next change
        return res

    def _display_path(self, item: QItem) -> str:
        try:
            return self.writer.abs_path(item.quarantine_rel)
        except PathGuardError:
            return os.path.join(self.writer.root, item.quarantine_rel)

    def purge_older_than(self, days: int) -> DeleteResult:
        cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
        ids = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM quarantine WHERE pair_id=? AND status='held' AND quarantined_at < ?", (self.pair_id, cutoff)
            )
        ]
        return self.delete(ids)

    def export(self, ids: list[int], target_dir: str, forbidden_roots: list[str]) -> ExportResult:
        """Copy held items out to ``target_dir``, keeping their original relative paths.

        ``target_dir`` must not be inside any source folder. FileSync never
        writes to a source, so to put a file back you copy it over yourself.
        A file that can't be copied doesn't stop the others: it is reported in ``failures``.
        """
        out = DestWriter(target_dir, forbidden_roots)
        out.ensure_root()
        backup_reader = SourceReader(self.writer.root)  # read-only access to the backup
        items = self._get(ids)
        res = ExportResult(not_held=sorted(set(ids) - {i.id for i in items}))
        for item in items:
            try:
                dst_rel = self._copy_out(item, backup_reader, out)
            except (OSError, PathGuardError, SourceChanged) as e:
                offline = not os.path.isdir(winfs.long_path(self.writer.root))
                res.failures.append(CopyFailure(item, BACKUP_OFFLINE if offline else str(e)))
            else:
                res.written.append(os.path.join(out.root, dst_rel))
        return res

    @staticmethod
    def _copy_out(item: QItem, backup_reader: SourceReader, out: DestWriter) -> str:
        entry = backup_reader.stat(item.quarantine_rel)
        if entry is None:
            raise FileNotFoundError("The file is no longer in the quarantine folder, or can't be read.")
        entry = FileEntry(item.quarantine_rel, entry.size, entry.mtime_ns, entry.attrs)
        dst_rel = item.original_rel
        n = 2
        while out.exists(dst_rel):
            stem, ext = os.path.splitext(item.original_rel)
            dst_rel = f"{stem} ({n}){ext}"
            n += 1
        staged = out.stage(backup_reader, entry, dst_rel)
        try:
            out.commit(staged)
        except BaseException:
            out.discard(staged)
            raise
        return dst_rel

    def _prune_dirs(self, rel_dir: str) -> None:
        while rel_dir and os.path.normcase(rel_dir) != os.path.normcase(TRASH_DIR):
            if not self.writer.rmdir(rel_dir):
                return
            rel_dir = os.path.dirname(rel_dir)

    def flush_manifest(self) -> None:
        if not self._dirty:
            return
        if not self.writer.exists(TRASH_DIR):
            self._dirty = False
            return
        items = [
            {k: getattr(i, k) for k in ("id", "run_id", "original_rel", "quarantine_rel", "reason", "size", "quarantined_at")}
            for i in self.items()
        ]
        self.writer.write_bytes(MANIFEST, json.dumps({"pair_id": self.pair_id, "held": items}, indent=1).encode())
        self._dirty = False
