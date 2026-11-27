"""Run engine calls on a background thread. Each job opens its own SQLite connection."""

from __future__ import annotations

import threading
from typing import Callable

from PySide6.QtCore import QThread, Signal

from .. import db, power
from ..engine import StopSignal


class Job(QThread):
    progress = Signal(str, int, int)
    paused = Signal(bool)  # True once the worker has actually stopped between files; False when it goes on
    finished_with = Signal(object)  # result or Exception

    def __init__(self, fn: Callable, parent=None, meta: dict | None = None):
        super().__init__(parent)
        self.fn = fn
        self.meta = meta  # for sync jobs: what to resume if the app closes mid-run (see main_window)
        self.cancel = StopSignal()
        self._go = threading.Event()
        self._go.set()
        self.last: tuple[str, int, int] = ("", 0, 0)
        self.result = None

    # ---- pause / resume / stop (called from the GUI thread)
    def request_pause(self) -> None:
        self._go.clear()

    def resume(self) -> None:
        self._go.set()

    @property
    def pause_requested(self) -> bool:
        return not self._go.is_set()

    def stop(self, pausing: bool = False) -> None:
        """Stop after the current file. ``pausing`` records the run as paused, not cancelled."""
        self.cancel.stop(pausing)
        self._go.set()

    # ---- worker thread
    def report(self, msg: str, done: int, total: int) -> None:
        """Progress callback. The engine calls it before each change, so waiting here
        pauses the run cleanly between files."""
        self.last = (msg, done, total)
        self.progress.emit(msg, done, total)
        if self._go.is_set() or self.cancel.is_set():
            return
        self.paused.emit(True)
        with power.allow_sleep():  # a paused sync never keeps the PC awake
            while not self._go.wait(0.2):
                if self.cancel.is_set():
                    break
        self.paused.emit(False)

    def run(self) -> None:
        conn = db.connect()
        try:
            result = self.fn(conn, self)
        except Exception as e:  # noqa: BLE001
            result = e
        finally:
            conn.close()
        self.result = result
        self.finished_with.emit(result)
