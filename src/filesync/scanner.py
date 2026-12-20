"""Read-only directory walker used for both the source and the backup.

This module only lists directories and reads metadata. It never opens file
contents and never writes. Unreadable items are reported in ``skipped`` and
the planner treats them as *protected* (never deleted on the backup side).
"""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field

from . import winfs

TEMP_SUFFIX = ".filesync-tmp"
TRASH_DIR = "_SyncTrash"
MARKER_FILE = ".filesync-id"

DEFAULT_EXCLUDES = (
    "Thumbs.db",
    "desktop.ini",
    "$RECYCLE.BIN",
    "System Volume Information",
    "*.tmp",
    "~$*",
    "*" + TEMP_SUFFIX,
)

# Skip reasons
R_IN_USE = "in use"
R_ACCESS = "access denied"
R_CLOUD = "cloud-only"
R_ENCRYPTED = "encrypted"
R_LINK = "link"
R_HIDDEN = "hidden/system"
R_ERROR = "error"


@dataclass(frozen=True)
class FileEntry:
    rel: str
    size: int
    mtime_ns: int
    attrs: int


@dataclass(frozen=True)
class Skipped:
    rel: str
    reason: str
    is_dir: bool
    detail: str = ""


@dataclass
class ScanOptions:
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES
    root_excludes: tuple[str, ...] = (TRASH_DIR, MARKER_FILE)
    skip_hidden_system: bool = False
    include_encrypted: bool = False


@dataclass
class ScanResult:
    root: str
    files: dict[str, FileEntry] = field(default_factory=dict)
    dirs: dict[str, str] = field(default_factory=dict)
    skipped: list[Skipped] = field(default_factory=list)
    stale_temp: list[str] = field(default_factory=list)
    excluded: int = 0

    def __post_init__(self) -> None:
        self._protected_files: set[str] | None = None
        self._protected_dirs: set[str] = set()
        self._protect_all = False

    def _build_protection(self) -> None:
        self._protected_files = {winfs.rel_key(s.rel) for s in self.skipped if not s.is_dir}
        dirs = {winfs.rel_key(s.rel) for s in self.skipped if s.is_dir}
        # The root itself unreadable (rel "" or "."): nothing on this side can be trusted.
        self._protect_all = bool(dirs & {"", "."})
        self._protected_dirs = dirs - {"", "."}

    def is_protected(self, key: str) -> bool:
        """True if ``key`` (or an ancestor folder) could not be read on this side."""
        if self._protected_files is None:
            self._build_protection()
        assert self._protected_files is not None
        if self._protect_all or key in self._protected_files:
            return True
        if not self._protected_dirs:
            return False
        # Check each ancestor folder: O(depth) rather than O(protected folders).
        parent = os.path.dirname(key)
        while parent:
            if parent in self._protected_dirs:
                return True
            parent = os.path.dirname(parent)
        return False

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files.values())


def _matches(name: str, rel: str, patterns: tuple[str, ...]) -> bool:
    n, r = name.lower(), rel.lower().replace("/", "\\")
    for pat in patterns:
        p = pat.lower().replace("/", "\\")
        if "\\" in p:
            if fnmatch.fnmatchcase(r, p):
                return True
        elif fnmatch.fnmatchcase(n, p):
            return True
    return False


def scan(root: str, options: ScanOptions | None = None) -> ScanResult:
    """Walk ``root`` without following links. Raises if the root itself is unreadable."""
    opts = options or ScanOptions()
    result = ScanResult(root=os.path.abspath(root))
    stack: list[str] = [""]  # relative dir paths
    while stack:
        rel_dir = stack.pop()
        abs_dir = os.path.join(result.root, rel_dir) if rel_dir else result.root
        try:
            it = os.scandir(winfs.long_path(abs_dir))
        except PermissionError as e:
            if not rel_dir:
                raise
            result.skipped.append(Skipped(rel_dir, R_ACCESS, True, str(e)))
            continue
        except OSError as e:
            if not rel_dir:
                raise
            result.skipped.append(Skipped(rel_dir, R_ERROR, True, str(e)))
            continue
        with it:
            while True:
                try:
                    entry = next(it)
                except StopIteration:
                    break
                except OSError as e:
                    if not rel_dir:
                        # The root listing failed part-way: what's missing can't be told from what
                        # was deleted, so the caller aborts the run (CLAUDE.md rules 5 and 6).
                        raise
                    # A subfolder's listing failed part-way: protect the whole folder.
                    result.skipped.append(Skipped(rel_dir, R_ERROR, True, str(e)))
                    break
                name = entry.name
                rel = os.path.join(rel_dir, name) if rel_dir else name
                if (not rel_dir and _matches(name, rel, opts.root_excludes)) or _matches(name, rel, opts.excludes):
                    if name.endswith(TEMP_SUFFIX):
                        result.stale_temp.append(rel)
                    result.excluded += 1
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as e:
                    result.skipped.append(Skipped(rel, R_ERROR, False, str(e)))
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                is_dir = bool(attrs & winfs.FILE_ATTRIBUTE_DIRECTORY) if winfs.IS_WINDOWS else entry.is_dir(follow_symlinks=False)
                if attrs & winfs.CLOUD_ATTRS:
                    result.skipped.append(Skipped(rel, R_CLOUD, is_dir))
                    continue
                if attrs & winfs.FILE_ATTRIBUTE_REPARSE_POINT or entry.is_symlink():
                    result.skipped.append(Skipped(rel, R_LINK, is_dir))
                    continue
                if opts.skip_hidden_system and attrs & (winfs.FILE_ATTRIBUTE_HIDDEN | winfs.FILE_ATTRIBUTE_SYSTEM):
                    result.skipped.append(Skipped(rel, R_HIDDEN, is_dir))
                    continue
                if is_dir:
                    result.dirs[winfs.rel_key(rel)] = rel
                    stack.append(rel)
                    continue
                if attrs & winfs.FILE_ATTRIBUTE_ENCRYPTED and not opts.include_encrypted:
                    result.skipped.append(Skipped(rel, R_ENCRYPTED, False))
                    continue
                result.files[winfs.rel_key(rel)] = FileEntry(rel, st.st_size, st.st_mtime_ns, attrs & winfs.MIRRORED_ATTRS)
    return result
