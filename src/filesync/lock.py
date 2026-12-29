"""Per-pair run lock held in the app-data folder. Windows releases it if the process dies."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import time
from collections.abc import Iterator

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


#: Lock name for a whole scheduled sync. Pair ids are hex, so it can't clash with a pair's lock.
_SCHEDULED_SYNC = "scheduled-sync"
SCHEDULED_WAIT = 2.0  # seconds


@contextlib.contextmanager
def scheduled_sync(pairs: int = 0) -> Iterator[None]:
    """Held for a whole scheduled sync, across all its folder pairs, so the tray can tell when
    it has ended. The file records how many ``pairs`` it set out to sync, and its modified time is
    when it started. It only informs: if another process has it, the sync goes ahead without it."""
    with contextlib.ExitStack() as held:
        deadline = time.monotonic() + SCHEDULED_WAIT
        while True:
            try:
                own = held.enter_context(PairLock(_SCHEDULED_SYNC))
                assert own._fd is not None
                os.ftruncate(own._fd, 0)
                os.write(own._fd, str(pairs).encode())
                os.utime(own.path)
                break
            except AlreadyRunning:  # the tray checking it (a moment), or another scheduled sync
                if time.monotonic() > deadline:
                    break
                time.sleep(0.02)
            except OSError:  # never a reason not to back up
                break
        yield


def scheduled_sync_started() -> dt.datetime | None:
    """When the scheduled sync that is running now started (whole seconds, like the run history),
    or None if none is running (or the lock file can't be read)."""
    held = PairLock(_SCHEDULED_SYNC)
    try:
        if not held.is_locked():
            return None
        return dt.datetime.fromtimestamp(int(os.path.getmtime(held.path)))
    except OSError:  # the tray must keep working
        return None


def scheduled_sync_pairs() -> int:
    """How many folder pairs the latest scheduled sync set out to sync; 0 if that isn't known.
    Only readable once it has ended."""
    try:
        with open(PairLock(_SCHEDULED_SYNC).path, "rb") as f:
            return int(f.read(20))
    except (OSError, ValueError):
        return 0


@contextlib.contextmanager
def config_lock(timeout: float = 30.0) -> Iterator[None]:
    """Serialise config.json reads and writes across FileSync processes (GUI, CLI, the
    scheduled task) and threads. Each holder opens its own handle, so it also works
    between threads of one process. Not re-entrant."""
    path = appdata.path("config.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + timeout
        while msvcrt is not None:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("FileSync's settings file is locked by another FileSync process") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            if msvcrt is not None:
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)
