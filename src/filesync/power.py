"""Keep Windows from sleeping on its own while a sync runs.

Uses ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)``. That resets the
idle-sleep timer only: the display may still turn off, and closing the lid, pressing
the power button or choosing Sleep still puts the PC to sleep. The request belongs to
the calling thread and Windows drops it when that thread or the process ends, so a
crash can never leave the PC unable to sleep.

``keep_awake()`` nests (``Sync all`` runs pairs one after another on one thread).
``allow_sleep()`` lifts the request for a while, e.g. while a sync is paused, so a
paused sync never keeps the PC awake.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import sys
import threading
from collections.abc import Iterator

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

log = logging.getLogger(__name__)
_state = threading.local()


def _set_thread_state(flags: int) -> None:
    """Call SetThreadExecutionState (separate so tests can record the calls)."""
    if sys.platform != "win32":
        return
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetThreadExecutionState.restype = ctypes.c_uint32
    k32.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
    if not k32.SetThreadExecutionState(flags):
        log.warning("SetThreadExecutionState(%#x) failed", flags)


def _apply() -> None:
    awake = getattr(_state, "depth", 0) > 0 and getattr(_state, "suspended", 0) == 0
    if awake != getattr(_state, "applied", False):
        _set_thread_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED if awake else ES_CONTINUOUS)
        _state.applied = awake


@contextlib.contextmanager
def keep_awake() -> Iterator[None]:
    """Keep the PC from going to sleep by itself until the block ends."""
    _state.depth = getattr(_state, "depth", 0) + 1
    _apply()
    try:
        yield
    finally:
        _state.depth -= 1
        _apply()


@contextlib.contextmanager
def allow_sleep() -> Iterator[None]:
    """Let the PC sleep normally for the duration of the block (e.g. while paused)."""
    _state.suspended = getattr(_state, "suspended", 0) + 1
    _apply()
    try:
        yield
    finally:
        _state.suspended -= 1
        _apply()


def keeping_awake() -> bool:
    """Whether this thread currently asks Windows to stay awake."""
    return getattr(_state, "applied", False)
