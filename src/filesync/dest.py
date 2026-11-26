"""DestWriter: the ONLY module that performs filesystem writes.

Every operation goes through ``_guard``. It resolves the real target path,
following junctions, symlinks and subst drives, and refuses it unless the path
is strictly inside the writer's root and outside every forbidden root (all
configured source folders).
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import dataclass

from . import winfs
from .scanner import TEMP_SUFFIX, FileEntry
from .source import SourceReader

COPY_CHUNK = 4 * 1024 * 1024
WRITE_RETRIES = 3
RETRY_DELAYS = (0.5, 1.0, 2.0)

_KEEP_ATTRS = winfs.FILE_ATTRIBUTE_ARCHIVE | 0x2000 | 0x100  # archive, not-content-indexed, temporary


class PathGuardError(Exception):
    """A write was refused because the target is outside the backup or inside a source."""


class SourceChanged(Exception):
    """The source file changed while it was being copied."""


@dataclass
class Staged:
    tmp_abs: str
    dst_rel: str
    entry: FileEntry


def check_roots(root: str, forbidden_roots: list[str]) -> None:
    """Raise PathGuardError if ``root`` overlaps any forbidden root (either direction)."""
    for f in forbidden_roots:
        if winfs.is_within(root, f) or winfs.is_within(f, root):
            raise PathGuardError(f"backup folder {root!r} overlaps source folder {f!r}")


class DestWriter:
    def __init__(self, root: str, forbidden_roots: list[str]):
        if not forbidden_roots:
            raise ValueError("DestWriter requires the source root(s) to protect")
        self._root = os.path.abspath(root)
        self._forbidden = [os.path.abspath(f) for f in forbidden_roots]
        check_roots(self._root, self._forbidden)

    @property
    def root(self) -> str:
        return self._root

    # ---------------------------------------------------------------- guard
    def _guard(self, rel: str) -> str:
        parts = rel.replace("/", "\\").split("\\")
        if not rel or os.path.isabs(rel) or ".." in parts or os.path.splitdrive(rel)[0]:
            raise PathGuardError(f"refusing non-relative or escaping path: {rel!r}")
        abs_path = os.path.join(self._root, rel)
        real = winfs.resolved(abs_path)
        root_real = winfs.resolved(self._root)
        try:
            inside = os.path.commonpath([real, root_real]) == root_real and real != root_real
        except ValueError:
            inside = False
        if not inside:
            raise PathGuardError(f"refusing write outside backup root: {abs_path!r} -> {real!r}")
        for f in self._forbidden:
            if winfs.is_within(real, f):
                raise PathGuardError(f"refusing write inside source folder: {abs_path!r}")
        return winfs.long_path(abs_path)

    def abs_path(self, rel: str) -> str:
        """Guarded absolute path (for read-only use such as opening in Explorer)."""
        return winfs.plain_path(self._guard(rel))

    # ------------------------------------------------------------ attributes
    def _set_attrs_abs(self, long_abs: str, mirrored: int) -> None:
        if not winfs.IS_WINDOWS:
            return
        cur = winfs.get_attributes(long_abs)
        if cur is None:
            return
        new = (cur & _KEEP_ATTRS) | (mirrored & winfs.MIRRORED_ATTRS)
        if new == 0:
            new = winfs.FILE_ATTRIBUTE_NORMAL
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if not k32.SetFileAttributesW(wintypes.LPCWSTR(long_abs), wintypes.DWORD(new)):
            raise ctypes.WinError(ctypes.get_last_error())

    def set_attrs(self, rel: str, mirrored: int) -> None:
        self._set_attrs_abs(self._guard(rel), mirrored)

    def _clear_readonly_abs(self, long_abs: str) -> int | None:
        """Clear read-only on a backup file. Returns the previous mirrored attrs."""
        cur = winfs.get_attributes(long_abs)
        if cur is None:
            return None
        if cur & winfs.FILE_ATTRIBUTE_READONLY:
            self._set_attrs_abs(long_abs, cur & winfs.MIRRORED_ATTRS & ~winfs.FILE_ATTRIBUTE_READONLY)
        return cur & winfs.MIRRORED_ATTRS

    # ------------------------------------------------------------ operations
    def ensure_root(self) -> None:
        """Create the root folder itself (already checked against forbidden roots)."""
        os.makedirs(winfs.long_path(self._root), exist_ok=True)

    def makedirs(self, rel: str) -> None:
        os.makedirs(self._guard(rel), exist_ok=True)

    def exists(self, rel: str) -> bool:
        return os.path.lexists(self._guard(rel))

    def _retry(self, fn, *args):
        for attempt in range(WRITE_RETRIES + 1):
            try:
                return fn(*args)
            except PermissionError as e:
                if winfs.is_in_use(e) and attempt < WRITE_RETRIES:
                    time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                    continue
                raise

    def stage(self, reader: SourceReader, entry: FileEntry, dst_rel: str | None = None) -> Staged:
        """Copy a source file to a temp file next to its backup location.

        The existing backup file is not touched until ``commit``. If the
        source cannot be read, or changes during the copy, nothing on the
        backup changes apart from the temp file, which is removed.
        """
        dst_rel = dst_rel or entry.rel
        parent = os.path.dirname(dst_rel)
        if parent:
            self.makedirs(parent)
        tmp = self._guard(dst_rel + TEMP_SUFFIX)
        copied = 0
        try:
            with reader.open_read(entry.rel) as src, open(tmp, "wb") as out:
                while block := src.read(COPY_CHUNK):
                    out.write(block)
                    copied += len(block)
                out.flush()
                os.fsync(out.fileno())
            after = reader.stat(entry.rel)
            if after is None or copied != entry.size or after.size != entry.size or after.mtime_ns != entry.mtime_ns:
                raise SourceChanged(f"source changed during copy: {entry.rel}")
            os.utime(tmp, ns=(time.time_ns(), entry.mtime_ns))
        except BaseException:
            if os.path.lexists(tmp):
                os.remove(tmp)
            raise
        return Staged(tmp, dst_rel, entry)

    def commit(self, staged: Staged) -> None:
        target = self._guard(staged.dst_rel)
        if os.path.lexists(target):
            self._clear_readonly_abs(target)
        self._retry(os.replace, staged.tmp_abs, target)
        self._set_attrs_abs(target, staged.entry.attrs)

    def discard(self, staged: Staged) -> None:
        if os.path.lexists(staged.tmp_abs):
            os.remove(staged.tmp_abs)

    def move(self, from_rel: str, to_rel: str) -> None:
        """Move a backup file within the backup. Never overwrites."""
        src = self._guard(from_rel)
        dst = self._guard(to_rel)
        if os.path.lexists(dst):
            raise FileExistsError(f"move target exists: {to_rel}")
        parent = os.path.dirname(to_rel)
        if parent:
            self.makedirs(parent)
        prev = self._clear_readonly_abs(src)
        self._retry(os.rename, src, dst)
        if prev is not None and prev & winfs.FILE_ATTRIBUTE_READONLY:
            self._set_attrs_abs(dst, prev)

    def rmdir(self, rel: str) -> bool:
        """Remove an empty backup folder. Returns False if it is not empty."""
        path = self._guard(rel)
        try:
            os.rmdir(path)
            return True
        except OSError:
            return False

    def delete_file(self, rel: str) -> None:
        """Permanently delete a backup file. Only quarantine.delete and temp cleanup may call this."""
        path = self._guard(rel)
        self._clear_readonly_abs(path)
        self._retry(os.remove, path)

    def remove_stale_temp(self, rel: str) -> None:
        if not rel.endswith(TEMP_SUFFIX):
            raise PathGuardError(f"not a FileSync temp file: {rel!r}")
        self.delete_file(rel)

    def write_bytes(self, rel: str, data: bytes) -> None:
        """Atomically write a small file (marker or manifest)."""
        target = self._guard(rel)
        tmp = self._guard(rel + TEMP_SUFFIX)
        parent = os.path.dirname(rel)
        if parent:
            self.makedirs(parent)
        with open(tmp, "wb") as f:
            f.write(data)
        if os.path.lexists(target):
            prev = self._clear_readonly_abs(target)
        else:
            prev = None
        os.replace(tmp, target)
        if prev:
            self._set_attrs_abs(target, prev)

    def read_bytes(self, rel: str) -> bytes | None:
        path = self._guard(rel)
        try:
            with open(path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None
