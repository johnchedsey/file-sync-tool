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
from dataclasses import dataclass

from . import winfs
from .dest import DestWriter
from .scanner import TRASH_DIR, FileEntry
from .source import SourceReader

MANIFEST = os.path.join(TRASH_DIR, "manifest.json")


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


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


class QuarantineStore:
    def __init__(self, conn: sqlite3.Connection, pair_id: str, writer: DestWriter):
        self.conn = conn
        self.pair_id = pair_id
        self.writer = writer
        self._dirty = False

    # ------------------------------------------------------------ add
    def add(self, old: FileEntry, reason: str, run_id: int | None) -> str:
        today = dt.date.today().isoformat()
        qrel = os.path.join(TRASH_DIR, today, f"run-{run_id or 0}", old.rel)
        if not self.writer.exists(TRASH_DIR):
            self.writer.makedirs(TRASH_DIR)
            self.writer.set_attrs(TRASH_DIR, winfs.FILE_ATTRIBUTE_HIDDEN)
        n = 2
        base = qrel
        while self.writer.exists(qrel):
            stem, ext = os.path.splitext(base)
            qrel = f"{stem} ({n}){ext}"
            n += 1
        self.writer.move(old.rel, qrel)
        self.conn.execute(
            "INSERT INTO quarantine(pair_id, run_id, original_rel, quarantine_rel, reason, size, mtime_ns, quarantined_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (self.pair_id, run_id, old.rel, qrel, reason, old.size, old.mtime_ns, _now()),
        )
        self.conn.commit()
        self._dirty = True
        return qrel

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
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size),0) FROM quarantine WHERE pair_id=? AND status='held'", (self.pair_id,)
        ).fetchone()
        return int(row[0]), int(row[1])

    def _get(self, ids: list[int]) -> list[QItem]:
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT * FROM quarantine WHERE pair_id=? AND status='held' AND id IN ({q})", [self.pair_id, *ids]
        )
        return [QItem.from_row(r) for r in rows]

    # ------------------------------------------------------------ actions
    def delete(self, ids: list[int]) -> tuple[int, int]:
        """Permanently delete the given held items. Returns (count, bytes)."""
        count = size = 0
        for item in self._get(ids):
            status = "deleted"
            if self.writer.exists(item.quarantine_rel):
                self.writer.delete_file(item.quarantine_rel)
            else:
                status = "missing"
            self._prune_dirs(os.path.dirname(item.quarantine_rel))
            self.conn.execute("UPDATE quarantine SET status=?, resolved_at=? WHERE id=?", (status, _now(), item.id))
            count += 1
            size += item.size
        self.conn.commit()
        self._dirty = True
        self.flush_manifest()
        return count, size

    def purge_older_than(self, days: int) -> tuple[int, int]:
        cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
        ids = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM quarantine WHERE pair_id=? AND status='held' AND quarantined_at < ?", (self.pair_id, cutoff)
            )
        ]
        return self.delete(ids)

    def export(self, ids: list[int], target_dir: str, forbidden_roots: list[str]) -> list[str]:
        """Copy held items out to ``target_dir``, keeping their original relative paths.

        ``target_dir`` must not be inside any source folder. FileSync never
        writes to a source, so to put a file back you copy it over yourself.
        """
        out = DestWriter(target_dir, forbidden_roots)
        out.ensure_root()
        backup_reader = SourceReader(self.writer.root)  # read-only access to the backup
        written = []
        for item in self._get(ids):
            entry = backup_reader.stat(item.quarantine_rel)
            if entry is None:
                continue
            entry = FileEntry(item.quarantine_rel, entry.size, entry.mtime_ns, entry.attrs)
            dst_rel = item.original_rel
            n = 2
            while out.exists(dst_rel):
                stem, ext = os.path.splitext(item.original_rel)
                dst_rel = f"{stem} ({n}){ext}"
                n += 1
            out.commit(out.stage(backup_reader, entry, dst_rel))
            written.append(os.path.join(out.root, dst_rel))
        return written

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
