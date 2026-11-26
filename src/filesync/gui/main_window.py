"""Main window: folder pairs, quarantine, history and settings tabs."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHBoxLayout, QHeaderView, QLabel, QMainWindow, QMessageBox, QProgressBar, QPushButton, QTableWidget,
    QTabWidget, QVBoxLayout, QWidget,
)

from .. import config as config_mod
from .. import db, engine, history
from ..dest import DestWriter
from ..quarantine import QuarantineStore
from .common import STATUS_COLORS, dot_icon, fmt_bytes, item, text_color
from .history_view import HistoryView
from .pair_dialog import PairDialog
from .preview_dialog import PreviewDialog
from .quarantine_view import QuarantineView
from .settings_view import SettingsView
from .worker import Job

COLS = ["Name", "Source", "Backup", "Last sync", "Status", "Quarantine"]


class MainWindow(QMainWindow):
    run_finished = Signal(object)  # RunOutcome, for the tray
    busy_changed = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("FileSync")
        self.setWindowIcon(dot_icon(STATUS_COLORS["ok"]))
        self.resize(1100, 680)
        self.cfg = config_mod.load()
        self.job: Job | None = None

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        pairs = QWidget()
        lay = QVBoxLayout(pairs)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.doubleClicked.connect(lambda _: self.edit_pair())
        lay.addWidget(self.table)

        row = QHBoxLayout()
        self.buttons: list[QPushButton] = []
        for label, fn in [
            ("Add…", self.add_pair), ("Edit…", self.edit_pair), ("Remove", self.remove_pair),
            (None, None),
            ("Preview", self.preview_selected), ("Preview all", self.preview_all),
            ("Sync now", self.sync_selected), ("Sync all", self.sync_all),
        ]:
            if label is None:
                row.addSpacing(24)
                continue
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
            self.buttons.append(b)
        row.addStretch()
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.cancel_job)
        self.cancel_btn.hide()
        row.addWidget(self.cancel_btn)
        lay.addLayout(row)
        self.progress = QProgressBar()
        self.progress.hide()
        lay.addWidget(self.progress)
        self.status = QLabel("Ready. FileSync only reads from source folders; it never changes them.")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        self.tabs.addTab(pairs, "Folder pairs")

        self.quarantine = QuarantineView()
        self.tabs.addTab(self.quarantine, "Quarantine")
        self.history = HistoryView()
        self.tabs.addTab(self.history, "History")
        self.settings = SettingsView()
        self.tabs.addTab(self.settings, "Schedule && settings")
        self.tabs.currentChanged.connect(self._tab_changed)
        self.refresh()

    # ----------------------------------------------------------------- pairs
    def _tab_changed(self, idx: int) -> None:
        w = self.tabs.widget(idx)
        if w is self.quarantine:
            self.quarantine.reload_pairs()
        elif w is self.history:
            self.history.refresh()

    def refresh(self) -> None:
        self.cfg = config_mod.load()
        conn = db.connect()
        try:
            self.table.setRowCount(len(self.cfg.pairs))
            for r, p in enumerate(self.cfg.pairs):
                last = history.last_run(conn, p.id)
                try:
                    held = QuarantineStore(conn, p.id, DestWriter(p.backup, self.cfg.source_roots())).held_totals()
                except Exception:  # noqa: BLE001
                    held = (0, 0)
                status = last.status if last else "never run"
                cells = [
                    item(p.name + ("" if p.enabled else " (off)")), item(p.source), item(p.backup),
                    item(last.started.replace("T", " ") if last else "—"),
                    item(f"{status}: {last.message}" if last else status),
                    item(f"{held[0]:,} files ({fmt_bytes(held[1])})" if held[0] else "empty"),
                ]
                if last:
                    cells[4].setForeground(QColor(text_color(last.status, self)))
                for c, cell in enumerate(cells):
                    self.table.setItem(r, c, cell)
        finally:
            conn.close()
        self.table.resizeColumnToContents(0)

    def _selected_pair(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            if len(self.cfg.pairs) == 1:
                return self.cfg.pairs[0]
            QMessageBox.information(self, "FileSync", "Select a folder pair first.")
            return None
        return self.cfg.pairs[rows[0].row()]

    def add_pair(self) -> None:
        self.cfg = config_mod.load()
        dlg = PairDialog(self.cfg, parent=self)
        if dlg.exec():
            self.cfg.pairs.append(dlg.pair)
            config_mod.save(self.cfg)
            self.refresh()
            if QMessageBox.question(self, "FileSync", "Preview the first sync for this pair now?") == QMessageBox.StandardButton.Yes:
                self._preview([dlg.pair])

    def edit_pair(self) -> None:
        p = self._selected_pair()
        if p and PairDialog(self.cfg, p, self).exec():
            config_mod.save(self.cfg)
            self.refresh()

    def remove_pair(self) -> None:
        p = self._selected_pair()
        if p and QMessageBox.question(
            self, "Remove pair", f"Remove pair {p.name!r}?\n\nNo files are touched on either drive."
        ) == QMessageBox.StandardButton.Yes:
            self.cfg.pairs.remove(p)
            config_mod.save(self.cfg)
            self.refresh()

    # ---------------------------------------------------------------- jobs
    def _start(self, fn, on_done, text: str) -> None:
        if self.job is not None:
            QMessageBox.information(self, "FileSync", "Another operation is still running.")
            return
        self.job = Job(fn, self)
        self.job.progress.connect(self._on_progress)
        self.job.finished_with.connect(lambda res: self._job_done(res, on_done))
        for b in self.buttons:
            b.setEnabled(False)
        self.cancel_btn.show()
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText(text)
        self.busy_changed.emit(True)
        self.job.start()

    def _on_progress(self, msg: str, done: int, total: int) -> None:
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        self.status.setText(f"{done:,}/{total:,}  {msg}")

    def _job_done(self, res, on_done) -> None:
        self.job = None
        for b in self.buttons:
            b.setEnabled(True)
        self.cancel_btn.hide()
        self.progress.hide()
        self.busy_changed.emit(False)
        if isinstance(res, Exception):
            self.status.setText(f"Error: {res}")
            QMessageBox.critical(self, "FileSync", f"Unexpected error:\n{res}")
        else:
            on_done(res)
        self.refresh()

    def cancel_job(self) -> None:
        if self.job:
            self.job.cancel.set()
            self.status.setText("Cancelling after the current file…")

    def preview_selected(self) -> None:
        p = self._selected_pair()
        if p:
            self._preview([p])

    def preview_all(self) -> None:
        self._preview(None)

    def _preview(self, pairs, preselect: list[str] | None = None) -> None:
        cfg = config_mod.load()
        if pairs is None:
            fn = lambda conn, job: engine.preview_all(cfg, conn)  # noqa: E731
        else:
            name = pairs[0].name
            fn = lambda conn, job: [engine.preview(cfg.get(name), cfg, conn)]  # noqa: E731
        self._start(fn, lambda res: self._show_preview(res, preselect), "Scanning (read only)…")

    def _show_preview(self, results, preselect: list[str] | None = None) -> None:
        self.status.setText("Preview ready.")
        if not results:
            QMessageBox.information(self, "FileSync", "No enabled folder pairs.")
            return
        dlg = PreviewDialog(results, config_mod.load().source_roots(), self, preselect=preselect)

        def on_run(pair, summary, allow, only, batch):
            # after a quarantine batch, preview again so the next batch can be reviewed
            follow_up = (pair.name, only) if batch is not None else None
            self._run([pair.name], summary, allow, only=only, quarantine_rels=batch, follow_up=follow_up)

        dlg.run_requested.connect(on_run)
        dlg.exec()

    def sync_selected(self) -> None:
        p = self._selected_pair()
        if p:
            self._run([p.name])

    def sync_all(self) -> None:
        self._run(None)

    def _run(self, names, expected_summary=None, allow_mass=False, trigger: str = "gui", only=None,
             quarantine_rels=None, follow_up=None) -> None:
        cfg = config_mod.load()
        targets = [p.name for p in cfg.pairs if p.enabled] if names is None else names
        only_set = set(only) if only else None

        def fn(conn, job):
            outs = []
            for n in targets:
                if job.cancel.is_set():
                    break
                outs.append(engine.run(cfg.get(n), cfg, conn, trigger=trigger, allow_mass_delete=allow_mass,
                                       expected_summary=expected_summary, only=only_set,
                                       quarantine_rels=quarantine_rels, progress=job.report, cancel=job.cancel))
            return outs

        def done(outs) -> None:
            self._run_done(outs)
            ok = outs and all(o.status in (history.OK, history.WARNINGS) for o in outs)
            if follow_up and ok:
                name, prev_only = follow_up
                remaining = outs[0].result is not None and (outs[0].preview.plan is not None) and (
                    len(outs[0].preview.plan.quarantines) > outs[0].result.done["quarantined"])
                if remaining:
                    self._preview([cfg.get(name)], preselect=prev_only)

        self._start(fn, done, "Syncing…")

    def _run_done(self, outs) -> None:
        lines = [f"{o.preview.pair.name}: {o.status} — {o.message}" for o in outs]
        self.status.setText("  |  ".join(lines) or "Nothing to sync.")
        for o in outs:
            self.run_finished.emit(o)
        needs = [o for o in outs if o.status == history.NEEDS_REVIEW]
        if needs:
            QMessageBox.warning(self, "Needs review", "\n".join(f"{o.preview.pair.name}: {o.message}" for o in needs)
                                + "\n\nOpen Preview, check the quarantine list and confirm.")
        aborted = [o for o in outs if o.status == history.ABORTED]
        if aborted:
            QMessageBox.warning(self, "Sync stopped", "\n".join(f"{o.preview.pair.name}: {o.message}" for o in aborted))

    def is_busy(self) -> bool:
        return self.job is not None

    keep_in_tray = False  # set by app.py when a tray icon exists

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self.keep_in_tray:
            event.ignore()  # closing the window keeps the tray app running
            self.hide()
        elif self.job is not None:
            QMessageBox.information(self, "FileSync", "Wait for the current operation to finish, or cancel it first.")
            event.ignore()
        else:
            event.accept()
