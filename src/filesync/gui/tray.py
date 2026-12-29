"""System tray icon: status colour, notifications, Sync now / Open / Quit."""

from __future__ import annotations

import datetime as dt

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .. import __version__
from .. import config as config_mod
from .. import db, history, lock
from ..dest import DestWriter
from ..quarantine import QuarantineStore
from .common import STATUS_COLORS, dot_icon, fmt_bytes
from .main_window import MainWindow
from .worker import Job

POLL_MS = 5000


_ICONS = {
    history.OK: QSystemTrayIcon.MessageIcon.Information,
    history.PAUSED: QSystemTrayIcon.MessageIcon.Information,
    history.WARNINGS: QSystemTrayIcon.MessageIcon.Warning,
    history.NEEDS_REVIEW: QSystemTrayIcon.MessageIcon.Warning,
}


#: What to call each problem in a summary, worst first.
_PROBLEMS = {
    history.ERRORS: "errors",
    history.ABORTED: "stopped",
    history.NEEDS_REVIEW: "needs review",
    history.PAUSED: "paused",
    history.WARNINGS: "warnings",
}
_NAMED_PROBLEMS = 3  # Windows cuts notification text off at about 250 characters


def _message_icon(runs: list[history.RunRecord]) -> QSystemTrayIcon.MessageIcon:
    """The icon for the most serious result; plain information if there are none."""
    icons = [_ICONS.get(r.status, QSystemTrayIcon.MessageIcon.Critical) for r in runs]
    return max(icons, key=lambda i: i.value, default=QSystemTrayIcon.MessageIcon.Information)


def sync_summary(what: str, runs: list[history.RunRecord], not_run: int = 0,
                 stopped: str | None = None) -> tuple[str, str, QSystemTrayIcon.MessageIcon]:
    """The title, text and icon of the one notification for a whole sync of several folder pairs.

    ``what`` is what to call the sync. ``not_run`` is how many pairs it never got to.
    ``stopped`` ("cancelled" or "paused") means the user ended it early: the pair it stopped in
    and the ones it didn't get to are then not problems."""
    done = [(r.summary or {}).get("done", {}) for r in runs]
    totals = [(sum(d.get(key, 0) for d in done), label) for key, label in (
        ("copied", "new"), ("updated", "updated"), ("moved", "moved"), ("quarantined", "quarantined"))]
    changes = ", ".join(f"{n:,} {label}" for n, label in totals if n)
    changes = f"{changes}." if changes else "No changes."
    total = len(runs) + not_run

    worst_first = list(_PROBLEMS)
    # the pair that was being synced when the user stopped is the last one
    judged = runs[:-1] if stopped and runs[-1].status in (history.ABORTED, history.PAUSED) else runs
    problems = sorted((r for r in judged if r.status != history.OK), key=lambda r: worst_first.index(r.status))
    named = [f"{not_run:,} not run"] if not_run and not stopped else []
    named += [f"{r.pair_name} ({_PROBLEMS[r.status]})" for r in problems[:_NAMED_PROBLEMS]]
    names = ", ".join(named)
    if len(problems) > _NAMED_PROBLEMS:
        names += f" and {len(problems) - _NAMED_PROBLEMS:,} more"
    icon = _message_icon(problems)

    if stopped:
        synced = sum(r.status in (history.OK, history.WARNINGS) for r in runs)
        text = f"{synced:,} of {total:,} folder pairs were synced."
        if names:
            text += f" Problems: {names}."
        text += f"\n{changes}"
        if stopped == "paused":
            text += " Open FileSync and click Resume to continue."
        return f"FileSync: {what} {stopped}", text, icon
    if not names:
        return f"FileSync: {what} finished", f"All {total:,} folder pairs are backed up.\n{changes}", icon
    return (f"FileSync: {what} needs attention",
            f"{len(problems) + not_run:,} of {total:,} folder pairs had problems: {names}.\n"
            f"{changes} Open FileSync for details.",
            QSystemTrayIcon.MessageIcon.Critical if not_run else icon)


class Tray(QSystemTrayIcon):
    def __init__(self, window: MainWindow):
        super().__init__(dot_icon(STATUS_COLORS["idle"]))
        self.window = window
        self.seen_runs: set[int] | None = None  # finished runs already dealt with; None before the first poll
        self.scheduled_runs: list[history.RunRecord] = []  # finished, waiting for the scheduled sync to end
        self.all_job: Job | None = None  # the "Sync all" that is running, or whose summary is still to come
        self.all_runs: list[history.RunRecord] = []  # its finished runs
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
        self.poll()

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
            job = self.window.job
            if job is not None and job.meta is not None and len(job.meta["targets"]) > 1:
                self.all_job = job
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

    def poll(self) -> None:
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
        # Checked before reading the history: once it has ended, all its runs are there to read.
        scheduled_since = lock.scheduled_sync_started()
        conn = db.connect()
        try:
            history.reconcile_interrupted(conn)  # includes runs started by the scheduler
            runs = history.recent(conn, 200)
            current = {p.id for p in cfg.pairs}
            latest_per_pair = {}
            for r in runs:
                if r.pair_id in current:  # a removed pair's last result no longer matters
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

        self._notify_finished([r for r in runs if r.status != history.RUNNING], scheduled_since)

    def _notify_finished(self, finished: list[history.RunRecord], scheduled_since: dt.datetime | None) -> None:
        """Notify about runs that finished since the last poll. A scheduled sync and "Sync all"
        each get one notification for all their folder pairs, once they have ended."""
        if self.seen_runs is None:
            # Runs from before the tray started are old news, except those of a scheduled sync
            # that is still going: its summary covers every pair.
            self.seen_runs = {r.id for r in finished if not (
                scheduled_since and r.trigger == "scheduled" and dt.datetime.fromisoformat(r.started) >= scheduled_since)}
        # By id, not "newer than the last one": a long run can end after one that started later.
        new = [r for r in reversed(finished) if r.id not in self.seen_runs]
        self.seen_runs.update(r.id for r in new)
        for r in new:
            if r.trigger == "scheduled":
                self.scheduled_runs.append(r)
            elif r.trigger == "gui" and self.all_job is not None:
                self.all_runs.append(r)  # the window runs one sync at a time, so this one is part of it
            else:
                self._notify_run(r)
        if self.scheduled_runs and scheduled_since is None:
            ended, self.scheduled_runs = self.scheduled_runs, []
            self._notify_sync("scheduled sync", ended, lock.scheduled_sync_pairs())
        if self.all_job is not None and not self.busy:
            job, self.all_job = self.all_job, None
            ended, self.all_runs = self.all_runs, []
            stopped = ("paused" if job.cancel.pausing else "cancelled") if job.cancel.is_set() else None
            if ended:
                self._notify_sync("Sync all", ended, len(job.meta["targets"]), stopped)

    def _notify_sync(self, what: str, runs: list[history.RunRecord], pairs: int, stopped: str | None = None) -> None:
        """One notification for a sync that set out to cover ``pairs`` folder pairs."""
        not_run = max(pairs - len(runs), 0)
        if not not_run and runs[-1].status not in (history.ABORTED, history.PAUSED):
            stopped = None  # it had finished by the time the user stopped it
        if len(runs) == 1 and not not_run:
            self._notify_run(runs[0])
        else:
            title, text, icon = sync_summary(what, runs, not_run, stopped)
            self.showMessage(title, text, icon, 8000)

    def _notify_run(self, r: history.RunRecord) -> None:
        self.showMessage(f"FileSync: {r.pair_name} — {r.status}", r.message or "", _message_icon([r]), 8000)
