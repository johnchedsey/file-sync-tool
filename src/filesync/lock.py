"""Per-pair run lock held in the app-data folder. Windows releases it if the process dies."""

from __future__ import annotations

import os

from . import appdata

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None  # type: ignore[assignment]


class AlreadyRunning(Exception):
    pass


class PairLock:
    def __init__(self, pair_id: str):
        self.path = appdata.path("locks", f"{pair_id}.lock")
        self._fd: int | None = None

    def __enter__(self) -> PairLock:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            if msvcrt is not None:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            raise AlreadyRunning("a sync for this folder pair is already running") from None
        self._fd = fd
        return self

    def __exit__(self, *exc) -> None:
        if self._fd is not None:
            try:
                if msvcrt is not None:
                    os.lseek(self._fd, 0, 0)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(self._fd)
                self._fd = None

    def is_locked(self) -> bool:
        try:
            with PairLock(os.path.basename(self.path)[:-5]):
                return False
        except AlreadyRunning:
            return True
