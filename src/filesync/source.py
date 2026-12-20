"""SourceReader: the ONLY gateway to the source tree. Strictly read-only.

Rules (see CLAUDE.md):
- exposes only read operations: exists, is_empty, scan, stat, open_read, partial_hash, volume
- files are opened with mode 'rb' only
- nothing here writes, renames, deletes, or changes attributes/timestamps
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import BinaryIO

from . import winfs
from .scanner import FileEntry, ScanOptions, ScanResult, scan

READ_RETRIES = 3
RETRY_DELAYS = (0.5, 1.0, 2.0)


class SourceUnavailable(Exception):
    pass


class SourceReader:
    def __init__(self, root: str):
        self._root = os.path.abspath(root)

    @property
    def root(self) -> str:
        return self._root

    def _abs(self, rel: str) -> str:
        if os.path.isabs(rel) or ".." in rel.replace("/", "\\").split("\\"):
            raise ValueError(f"source path must be relative and inside the source: {rel!r}")
        return os.path.join(self._root, rel)

    def exists(self) -> bool:
        return os.path.isdir(winfs.long_path(self._root))

    def is_empty(self) -> bool:
        with os.scandir(winfs.long_path(self._root)) as it:
            return next(it, None) is None

    def scan(self, options: ScanOptions | None = None) -> ScanResult:
        if not self.exists():
            raise SourceUnavailable(f"source folder not found: {self._root}")
        return scan(self._root, options)

    def stat(self, rel: str) -> FileEntry | None:
        try:
            st = os.stat(winfs.long_path(self._abs(rel)), follow_symlinks=False)
        except OSError:
            return None
        attrs = getattr(st, "st_file_attributes", 0)
        return FileEntry(rel, st.st_size, st.st_mtime_ns, attrs & winfs.MIRRORED_ATTRS)

    def open_read(self, rel: str, retries: int = READ_RETRIES) -> BinaryIO:
        """Open a source file read-only, retrying briefly if it is in use.

        On Windows the handle is opened with GENERIC_READ only, so the OS
        itself refuses any write through it.
        """
        path = winfs.long_path(self._abs(rel))
        for attempt in range(retries + 1):
            try:
                return _open_readonly(path)
            except PermissionError as e:
                if winfs.is_in_use(e) and attempt < retries:
                    time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                    continue
                raise
        raise AssertionError("unreachable")

    def partial_hash(self, rel: str, size: int, chunk: int = 64 * 1024) -> str:
        with self.open_read(rel, retries=0) as f:
            return partial_hash_stream(f, size, chunk)

    def full_hash(self, rel: str) -> str:
        with self.open_read(rel, retries=0) as f:
            return full_hash_stream(f)

    def volume(self) -> winfs.VolumeInfo | None:
        return winfs.volume_info(self._root)


_GENERIC_READ = 0x80000000
_SHARE_ALL = 0x1 | 0x2 | 0x4  # read | write | delete: never block other programs
_OPEN_EXISTING = 3
_FLAG_SEQUENTIAL_SCAN = 0x08000000


def _open_readonly(path: str) -> BinaryIO:
    if not winfs.IS_WINDOWS:
        return open(path, "rb")  # noqa: SIM115
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    h = k32.CreateFileW(path, _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, _FLAG_SEQUENTIAL_SCAN, None)
    if h is None or h == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        raise ctypes.WinError(err)  # OSError subclass with .winerror (PermissionError for 5/32)
    try:
        fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(h)  # the handle isn't owned by a file descriptor yet: close it here
        raise
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)  # closes the handle too
        raise


def partial_hash_stream(f: BinaryIO, size: int, chunk: int = 64 * 1024) -> str:
    h = hashlib.blake2b(digest_size=16)
    h.update(f.read(chunk))
    if size > chunk:
        f.seek(max(chunk, size - chunk))
        h.update(f.read(chunk))
    return h.hexdigest()


def full_hash_stream(f: BinaryIO) -> str:
    h = hashlib.blake2b(digest_size=32)
    while block := f.read(4 * 1024 * 1024):
        h.update(block)
    return h.hexdigest()
