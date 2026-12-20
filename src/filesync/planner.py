"""Compare a source scan with a backup scan and produce an Echo plan.

Planning is side-effect free: it only reads. Rename and move detection may read
the first and last 64 KB of candidate files on both sides.
"""

from __future__ import annotations

import os
from collections import defaultdict
import hashlib
from dataclasses import dataclass, field, replace
from typing import Callable

from . import winfs
from .scanner import FileEntry, ScanResult, Skipped

MTIME_TOLERANCE_NS = 2_000_000_000  # FAT/exFAT have 2-second resolution

# Quarantine reasons
Q_DELETED = "deleted from source"
Q_REPLACED = "replaced by newer version"

#: Change categories a user can approve on their own (preview window, `filesync run --only`).
ACTION_CATEGORIES = ("new", "updated", "moved", "quarantine_deleted", "attributes", "folders_create", "folders_remove")

#: Stage 1 ("clear"): changes that write no new data and can free space once quarantine is reviewed.
CLEAR_CATEGORIES = ("quarantine_deleted", "moved", "folders_remove")
#: Stage 2 ("write"): changes that write data. Updates stay here, because the new version
#: is copied first and the old version is only quarantined after that succeeds.
WRITE_CATEGORIES = ("updated", "folders_create", "new", "attributes")
PHASES = {"all": ACTION_CATEGORIES, "clear": CLEAR_CATEGORIES, "write": WRITE_CATEGORIES}


@dataclass(frozen=True)
class Copy:
    entry: FileEntry


@dataclass(frozen=True)
class Update:
    entry: FileEntry  # source version
    old: FileEntry  # backup version (goes to quarantine)


@dataclass(frozen=True)
class Move:
    old: FileEntry  # backup file at its old location
    entry: FileEntry  # source file at its new location


@dataclass(frozen=True)
class Quarantine:
    old: FileEntry
    reason: str = Q_DELETED


@dataclass(frozen=True)
class Attrs:
    entry: FileEntry
    old_attrs: int


@dataclass
class Plan:
    copies: list[Copy] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    moves: list[Move] = field(default_factory=list)
    quarantines: list[Quarantine] = field(default_factory=list)
    attrs: list[Attrs] = field(default_factory=list)
    mkdirs: list[str] = field(default_factory=list)
    rmdirs: list[str] = field(default_factory=list)  # deepest first
    unchanged_files: int = 0
    unchanged_bytes: int = 0
    unchanged_dirs: int = 0
    protected: list[FileEntry] = field(default_factory=list)  # backup files kept because the source side was unreadable
    #: Source files not copied because their place in the backup couldn't be read (a folder that
    #: failed to list, a cloud-only or linked item). Copying would overwrite whatever is there
    #: without quarantining it first.
    blocked: list[FileEntry] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)  # source items that could not be read
    excluded: int = 0
    stale_temp: list[str] = field(default_factory=list)
    backup_file_count: int = 0

    def restricted(self, categories: set[str] | None, quarantine_rels: set[str] | None = None) -> Plan:
        """A copy of the plan that keeps only the chosen action categories.

        Categories are listed in ACTION_CATEGORIES. "updated" includes quarantining
        the old versions, because an update can't happen without that step.
        None means everything. ``quarantine_rels`` (relative paths) limits the
        quarantine of deleted files to one batch.
        """
        if categories is None and quarantine_rels is None:
            return self
        cats = set(ACTION_CATEGORIES) if categories is None else set(categories)
        unknown = cats - set(ACTION_CATEGORIES)
        if unknown:
            raise ValueError(f"unknown change categories: {sorted(unknown)}")
        quarantines = list(self.quarantines) if "quarantine_deleted" in cats else []
        if quarantine_rels is not None:
            keys = {winfs.rel_key(r) for r in quarantine_rels}
            quarantines = [q for q in quarantines if winfs.rel_key(q.old.rel) in keys]
        categories = cats
        return replace(
            self,
            copies=list(self.copies) if "new" in categories else [],
            updates=list(self.updates) if "updated" in categories else [],
            moves=list(self.moves) if "moved" in categories else [],
            quarantines=quarantines,
            attrs=list(self.attrs) if "attributes" in categories else [],
            mkdirs=list(self.mkdirs) if "folders_create" in categories else [],
            rmdirs=list(self.rmdirs) if "folders_remove" in categories else [],
        )

    def signature(self, categories=None) -> dict[str, list]:
        """[count, bytes, digest] for each change category. Used to check that nothing changed
        since the preview: the digest identifies *which* files, so a different set of files with
        the same totals doesn't pass."""
        sizes = {
            "new": sum(c.entry.size for c in self.copies),
            "updated": sum(u.entry.size for u in self.updates),
            "moved": sum(m.entry.size for m in self.moves),
            "quarantine_deleted": sum(q.old.size for q in self.quarantines),
            "attributes": 0, "folders_create": 0, "folders_remove": 0,
        }
        paths = {
            "new": [c.entry.rel for c in self.copies],
            "updated": [u.entry.rel for u in self.updates],
            "moved": [f"{m.old.rel}>{m.entry.rel}" for m in self.moves],
            "quarantine_deleted": [q.old.rel for q in self.quarantines],
            "attributes": [a.entry.rel for a in self.attrs],
            "folders_create": list(self.mkdirs), "folders_remove": list(self.rmdirs),
        }
        return {c: [self.category_count(c), sizes[c], _digest(paths[c])] for c in (categories or ACTION_CATEGORIES)}

    def write_bytes(self) -> int:
        """Bytes stage 2 writes: new files plus the new versions of updated files."""
        return sum(c.entry.size for c in self.copies) + sum(u.entry.size for u in self.updates)

    def category_count(self, category: str) -> int:
        return {
            "new": len(self.copies), "updated": len(self.updates), "moved": len(self.moves),
            "quarantine_deleted": len(self.quarantines), "attributes": len(self.attrs),
            "folders_create": len(self.mkdirs), "folders_remove": len(self.rmdirs),
        }[category]

    @property
    def is_empty(self) -> bool:
        return not (self.copies or self.updates or self.moves or self.quarantines or self.attrs or self.mkdirs or self.rmdirs)

    def summary(self) -> dict:
        """Counts and bytes for each kind of change (shown in the preview, stored in history)."""
        by_reason: dict[str, int] = defaultdict(int)
        for s in self.skipped:
            by_reason[s.reason] += 1
        return {
            "files": {
                "new": [len(self.copies), sum(c.entry.size for c in self.copies)],
                "updated": [len(self.updates), sum(u.entry.size for u in self.updates)],
                "moved": [len(self.moves), sum(m.entry.size for m in self.moves)],
                "quarantine_deleted": [len(self.quarantines), sum(q.old.size for q in self.quarantines)],
                "quarantine_replaced": [len(self.updates), sum(u.old.size for u in self.updates)],
                "attributes": [len(self.attrs), 0],
                "unchanged": [self.unchanged_files, self.unchanged_bytes],
                "protected": [len(self.protected), sum(p.size for p in self.protected)],
                "blocked": [len(self.blocked), sum(b.size for b in self.blocked)],
            },
            "folders": {
                "create": len(self.mkdirs),
                "remove": len(self.rmdirs),
                "unchanged": self.unchanged_dirs,
            },
            "skipped": dict(by_reason),
            "excluded": self.excluded,
        }


def _digest(rels: list[str]) -> str:
    h = hashlib.blake2b(digest_size=8)
    for k in sorted(winfs.rel_key(r) for r in rels):
        h.update(k.encode("utf-8", "surrogatepass") + b"\0")
    return h.hexdigest()


def signature_matches(expected: dict, current: dict, categories) -> bool:
    """Compare two ``Plan.signature()``s for ``categories``. A signature without digests
    ([count, bytes], from an older version) is compared on its totals only."""
    for c in categories:
        exp, cur = expected.get(c), current.get(c)
        if exp is None or cur is None or list(exp[:2]) != list(cur[:2]):
            return False
        if len(exp) > 2 and exp[2] != cur[2]:
            return False
    return True


HashFn = Callable[[FileEntry], str | None]


def _same_content_meta(a: FileEntry, b: FileEntry) -> bool:
    return a.size == b.size and abs(a.mtime_ns - b.mtime_ns) <= MTIME_TOLERANCE_NS


def build_plan(
    src: ScanResult,
    dst: ScanResult,
    *,
    src_hash: HashFn | None = None,
    dst_hash: HashFn | None = None,
    verify: Callable[[FileEntry, FileEntry], bool] | None = None,
) -> Plan:
    """Build the Echo plan.

    ``src_hash`` and ``dst_hash`` return a partial content hash, used to confirm
    rename/move matches. Without them, matching uses size, modified time and
    file name only.
    ``verify(src_entry, dst_entry)`` returns True if the contents are identical.
    It is used when verify mode is on, for files whose metadata matches.
    """
    plan = Plan(skipped=list(src.skipped), excluded=src.excluded, stale_temp=list(dst.stale_temp))
    plan.backup_file_count = len(dst.files)

    new: list[FileEntry] = []
    for key, s in src.files.items():
        d = dst.files.get(key)
        if d is None:
            if dst.is_protected(key):
                plan.blocked.append(s)  # backup side unreadable: never write over it
            else:
                new.append(s)
            continue
        if not _same_content_meta(s, d) or (verify is not None and not verify(s, d)):
            plan.updates.append(Update(s, d))
        elif s.attrs != d.attrs:
            plan.attrs.append(Attrs(s, d.attrs))
        else:
            plan.unchanged_files += 1
            plan.unchanged_bytes += s.size

    orphans: list[FileEntry] = []
    for key, d in dst.files.items():
        if key in src.files:
            continue
        if src.is_protected(key):
            plan.protected.append(d)  # source side unreadable: never touch
            continue
        orphans.append(d)

    # ---- rename / move detection
    by_size: dict[int, list[FileEntry]] = defaultdict(list)
    for o in orphans:
        if o.size > 0:
            by_size[o.size].append(o)
    used: set[str] = set()
    remaining_new: list[FileEntry] = []
    for s in new:
        candidates = [o for o in by_size.get(s.size, ()) if o.rel not in used and _same_content_meta(s, o)]
        match = None
        if candidates:
            name = os.path.normcase(os.path.basename(s.rel))
            candidates.sort(key=lambda o: os.path.normcase(os.path.basename(o.rel)) != name)
            if src_hash and dst_hash:
                sh = src_hash(s)
                if sh is not None:
                    match = next((o for o in candidates if dst_hash(o) == sh), None)
            elif os.path.normcase(os.path.basename(candidates[0].rel)) == name:
                match = candidates[0]  # no hashing available: only accept same-name moves
        if match is not None:
            used.add(match.rel)
            plan.moves.append(Move(match, s))
        else:
            remaining_new.append(s)
    plan.copies = [Copy(s) for s in remaining_new]
    plan.quarantines = [Quarantine(o) for o in orphans if o.rel not in used]

    # ---- folders
    for key, rel in src.dirs.items():
        if key in dst.dirs:
            plan.unchanged_dirs += 1
        elif not dst.is_protected(key):
            plan.mkdirs.append(rel)
    plan.mkdirs.sort(key=lambda r: r.count(os.sep))
    for key, rel in dst.dirs.items():
        if key in src.dirs or src.is_protected(key):
            continue
        if _has_protected_descendant(key, plan.protected) or dst.is_protected(key):
            continue
        plan.rmdirs.append(rel)
    plan.rmdirs.sort(key=lambda r: r.count(os.sep), reverse=True)
    return plan


def quarantine_batches(quarantines: list[Quarantine], limit: int) -> list[list[Quarantine]]:
    """Split quarantines into batches of at most ``limit`` files, in path order.

    Files in the same folder (an album, a shoot) stay in the same batch unless
    the folder alone is bigger than the limit.
    """
    def folder(q: Quarantine) -> str:
        return winfs.rel_key(os.path.dirname(q.old.rel))

    ordered = sorted(quarantines, key=lambda q: (folder(q), winfs.rel_key(q.old.rel)))
    batches: list[list[Quarantine]] = []
    current: list[Quarantine] = []
    i = 0
    while i < len(ordered):
        j = i
        while j < len(ordered) and folder(ordered[j]) == folder(ordered[i]):
            j += 1
        group = ordered[i:j]
        i = j
        if current and len(current) + len(group) > limit:
            batches.append(current)
            current = []
        while len(group) > limit:  # one folder bigger than the limit
            batches.append(group[:limit])
            group = group[limit:]
        current.extend(group)
    if current:
        batches.append(current)
    return batches


def _has_protected_descendant(dir_key: str, protected: list[FileEntry]) -> bool:
    prefix = dir_key + os.sep
    return any(winfs.rel_key(p.rel).startswith(prefix) for p in protected)
