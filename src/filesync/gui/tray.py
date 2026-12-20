"""System tray icon: status colour, notifications, Sync now / Open / Quit."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .. import __version__
from .. import config as config_mod
from .. import db, history
from ..dest import DestWriter
from ..quarantine import QuarantineStore
from .common import STATUS_COLORS, dot_icon, fmt_bytes
from .main_window import MainWindow

POLL_MS = 5000


class Tray(QSystemTrayIcon):
    def __init__(self, window: MainWindow):
        super().__init__(dot_icon(STATUS_COLORS["idle"]))
        self.window = window
        self.last_seen_run: int | None = None
        self.busy = False
        self.paused = False  # a running sync is paused in this session
        self.config_error: str | None = None  # config.json can't be read

        menu = QMenu()
        self.sync_action = QAction("Sync all now", menu, triggered=lambda: window.sync_all())
        menu.addAction(self.sync_action)
        menu.addAction(QAction("Preview all…", menu, triggered=self._preview))
        menu.addSeparator()
        menu.addAction(QAction("Open FileSync", menu, triggered=self.show_window))
        menu.addAction(QAction("Review quarantine", menu, triggered=self._quarantine))
        menu.addSeparator()
        menu.addAction(QAction("Quit", menu, triggered=window.request_quit))  # a running sync is paused, not lost
        self.setContextMenu(menu)
        self.activated.connect(self._activated)

        window.busy_changed.connect(self._busy)
        window.paused_changed.connect(self._paused)
        window.run_finished.connect(lambda _o: self.poll())
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(POLL_MS)
        self.poll(initial=True)

    def show_window(self) -> None:
        self.window.refresh()
        # un-minimize without dropping a maximized state restored from the last session
        self.window.setWindowState(self.window.windowState() & ~Qt.WindowState.WindowMinimized)
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def _preview(self) -> None:
        self.show_window()
        self.window.preview_all()

    def _quarantine(self) -> None:
        self.show_window()
        self.window.tabs.setCurrentWidget(self.window.quarantine)

    def _activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def _busy(self, busy: bool) -> None:
        self.busy = busy
        if not busy:
            self.paused = False
        self.sync_action.setEnabled(not busy)
        if busy:
            self.setIcon(dot_icon(STATUS_COLORS["running"]))
            self.setToolTip("FileSync: syncing…")
        else:
            self.poll()

    def _paused(self, paused: bool) -> None:
        self.paused = paused
        if paused:
            self.setIcon(dot_icon(STATUS_COLORS["paused"]))
            self.setToolTip("FileSync: sync paused. Open FileSync to resume.")
        elif self.busy:
            self._busy(True)

    def poll(self, initial: bool = False) -> None:
        """Read the latest runs from the history DB (this includes runs started by the scheduler)."""
        try:
            cfg = config_mod.load()
        except config_mod.ConfigError as e:
            # Runs every few seconds: say it once, in the tray, and never rewrite the file.
            if self.config_error is None:
                self.showMessage("FileSync: settings file can't be read", str(e),
                                 QSystemTrayIcon.MessageIcon.Critical, 15000)
            self.config_error = str(e)
            self.setIcon(dot_icon(STATUS_COLORS["errors"]))
            self.setToolTip(f"FileSync {__version__}\nThe settings file can't be read. Open FileSync for details.")
            return
        self.config_error = None
        conn = db.connect()
        try:
            history.reconcile_interrupted(conn)  # includes runs started by the scheduler
            runs = history.recent(conn, 50)
            latest_per_pair = {}
            for r in runs:
                latest_per_pair.setdefault(r.pair_id, r)
            held = 0
            held_bytes = 0
            for p in cfg.pairs:
                try:
                    n, b = QuarantineStore(conn, p.id, DestWriter(p.backup, cfg.source_roots())).held_totals()
                except Exception:  # noqa: BLE001
                    n, b = 0, 0
                held += n
                held_bytes += b
        finally:
            conn.close()

        running = any(r.status == history.RUNNING for r in latest_per_pair.values())
        statuses = [r.status for r in latest_per_pair.values() if r.status != history.RUNNING]
        if self.paused:
            state = "paused"
        elif self.busy or running:
            state = "running"
        elif any(s in (history.ERRORS, history.ABORTED) for s in statuses):
            state = "errors"
        elif any(s in (history.WARNINGS, history.NEEDS_REVIEW, history.PAUSED) for s in statuses):
            state = "warnings"
        elif statuses:
            state = "ok"
        else:
            state = "idle"
        self.setIcon(dot_icon(STATUS_COLORS[state]))
        lines = [f"{r.pair_name}: {r.status} ({r.started[5:16].replace('T', ' ')})" for r in latest_per_pair.values()]
        if held:
            lines.append(f"Quarantine: {held:,} files awaiting review ({fmt_bytes(held_bytes)})")
        if self.paused:
            lines.insert(0, "Sync paused: open FileSync to resume")
        self.setToolTip(f"FileSync {__version__}\n" + "\n".join(lines[:6]))

        # notify about runs that finished since the last poll (including scheduled ones)
        finished = [r for r in runs if r.status != history.RUNNING]
        newest = max((r.id for r in finished), default=None)
        if initial or self.last_seen_run is None:
            self.last_seen_run = newest
            return
        new = [r for r in finished if newest is not None and r.id > self.last_seen_run]
        self.last_seen_run = newest if newest is not None else self.last_seen_run
        for r in reversed(new):
            icon = {
                history.OK: QSystemTrayIcon.MessageIcon.Information,
                history.WARNINGS: QSystemTrayIcon.MessageIcon.Warning,
                history.NEEDS_REVIEW: QSystemTrayIcon.MessageIcon.Warning,
                history.PAUSED: QSystemTrayIcon.MessageIcon.Information,
            }.get(r.status, QSystemTrayIcon.MessageIcon.Critical)
            self.showMessage(f"FileSync: {r.pair_name} — {r.status}", r.message or "", icon, 8000)
