"""Run engine calls on a background thread. Each job opens its own SQLite connection."""

from __future__ import annotations

import threading
from typing import Callable

from PySide6.QtCore import QThread, Signal

from .. import db


class Job(QThread):
    progress = Signal(str, int, int)
    finished_with = Signal(object)  # result or Exception

    def __init__(self, fn: Callable, parent=None):
        super().__init__(parent)
        self.fn = fn
        self.cancel = threading.Event()

    def report(self, msg: str, done: int, total: int) -> None:
        self.progress.emit(msg, done, total)

    def run(self) -> None:
        conn = db.connect()
        try:
            result = self.fn(conn, self)
        except Exception as e:  # noqa: BLE001
            result = e
        finally:
            conn.close()
        self.finished_with.emit(result)
