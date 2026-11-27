"""Main window: folder pairs, quarantine, history and settings tabs."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QMainWindow, QMessageBox, QProgressBar, QPushButton, QTableWidget,
    QTabWidget, QVBoxLayout, QWidget,
)

import shutil
from dataclasses import dataclass

from .. import __version__
from .. import config as config_mod
from .. import db, engine, history, space
from ..dest import DestWriter
from ..planner import ACTION_CATEGORIES, CLEAR_CATEGORIES, WRITE_CATEGORIES
from ..quarantine import QuarantineStore
from .review_dialog import CONTINUE as REVIEW_CONTINUE
from .review_dialog import ReviewDialog
from .common import STATUS_COLORS, dot_icon, fmt_bytes, item, text_color
from .history_view import HistoryView
from .pair_dialog import PairDialog
from .preview_dialog import PreviewDialog
from .quarantine_view import QuarantineView
from .settings_view import SettingsView
from .worker import Job
from . import ui_state

COLS = ["Name", "Source", "Backup", "Last sync", "Status", "Quarantine"]


@dataclass
class SyncSession:
    """What the user approved in the preview, carried across the staged sync."""
    name: str
    signature: dict
    allow: bool
    only: list[str] | None
    batch: set[str] | None
    write_cats: list[str]
    has_write: bool
    write_need: int
    remaining_batches: int


class MainWindow(QMainWindow):
    run_finished = Signal(object)  # RunOutcome, for the tray
    busy_changed = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"FileSync {__version__}")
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
        ui_state.draggable(self.table.horizontalHeader(), {1: 240, 2: 240, 3: 140, 4: 260})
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
        ui_state.restore_geometry(self, "main")
        self._pairs_layout_restored = ui_state.restore_header(self.table.horizontalHeader(), "main/pairs")
        self.refresh()

    def save_layout(self) -> None:
        """Remember the window size and position and the column widths of every tab."""
        ui_state.save_geometry(self, "main")
        ui_state.save_header(self.table.horizontalHeader(), "main/pairs")
        self.quarantine.save_layout()
        self.history.save_layout()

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
        if not self._pairs_layout_restored:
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
        dlg.run_requested.connect(self._begin_sync)
        dlg.exec()

    # ------------------------------------------------------------ staged sync
    # Preview → stage 1 (quarantine, moves, folder removal) → review & delete → stage 2 (write).
    def _begin_sync(self, pr, signature, allow, only, batch) -> None:
        cats = set(only) if only else set(ACTION_CATEGORIES)
        clear_plan = pr.plan.restricted(cats & set(CLEAR_CATEGORIES), batch)
        write_plan = pr.plan.restricted(cats & set(WRITE_CATEGORIES))
        need = space.need_for(write_plan, pr.pair.backup)
        remaining_batches = 0
        if batch is not None and "quarantine_deleted" in cats:
            left = len(pr.plan.quarantines) - len(batch)
            remaining_batches = -(-left // max(pr.quarantine_limit, 1)) if left > 0 else 0
        s = SyncSession(
            name=pr.pair.name, signature=signature, allow=allow, only=only, batch=batch,
            write_cats=sorted(cats & set(WRITE_CATEGORIES), key=ACTION_CATEGORIES.index),
            # new files are written after the last quarantine batch
            has_write=not write_plan.is_empty and remaining_batches == 0,
            write_need=need.needed + need.largest, remaining_batches=remaining_batches,
        )
        if not clear_plan.is_empty:
            clear_only = sorted(cats & set(CLEAR_CATEGORIES), key=ACTION_CATEGORIES.index)
            self._run([s.name], signature, allow, only=clear_only, quarantine_rels=batch, phase="clear",
                      on_done=lambda outs: self._after_clear(s, outs), text="Step 1 of 3: quarantining…")
        else:
            self._after_clear(s, None)

    def _after_clear(self, s: SyncSession, outs) -> None:
        run_ids: list[int] | None = None
        quarantined = 0
        msg = "Nothing needed quarantining"
        if outs is not None:
            self._run_done(outs)
            o = outs[0] if outs else None
            if o is None or o.status not in (history.OK, history.WARNINGS):
                return  # stopped: _run_done already explained why
            run_ids = [o.run_id]
            quarantined = o.result.done["quarantined"] if o.result else 0
            msg = o.message
        cfg = config_mod.load()
        pair = cfg.get(s.name)
        try:
            free = shutil.disk_usage(pair.backup).free
        except OSError:
            free = 0
        short_on_space = s.has_write and free < s.write_need
        if quarantined or short_on_space:
            if s.remaining_batches:
                msg += f". {s.remaining_batches} more quarantine batch(es) to review; new files are written after the last one"
            dlg = ReviewDialog(pair, run_ids if quarantined else None, s.write_need, msg, s.has_write, self)
            if dlg.exec() != REVIEW_CONTINUE:
                self.refresh()
                if s.remaining_batches:
                    self._preview([pair], preselect=s.only)  # next batch
                else:
                    self.status.setText(f"{s.name}: stopped after review. Preview again to continue.")
                return
        if s.has_write:
            self._run([s.name], s.signature, False, only=s.write_cats, phase="write",
                      on_done=self._run_done, text="Step 3 of 3: writing new and updated files…")
        elif s.remaining_batches:
            self._preview([pair], preselect=s.only)

    def sync_selected(self) -> None:
        p = self._selected_pair()
        if p:
            self._run([p.name])

    def sync_all(self) -> None:
        self._run(None)

    def _run(self, names, expected_summary=None, allow_mass=False, trigger: str = "gui", only=None,
             quarantine_rels=None, phase: str = "all", on_done=None, text: str = "Syncing…") -> None:
        """Run engine.run on a worker thread. "Sync now" and "Sync all" use phase "all":
        both stages back to back with no review pause, like a scheduled run."""
        cfg = config_mod.load()
        targets = [p.name for p in cfg.pairs if p.enabled] if names is None else names
        only_set = set(only) if only else None

        def fn(conn, job):
            outs = []
            for n in targets:
                if job.cancel.is_set():
                    break
                outs.append(engine.run(cfg.get(n), cfg, conn, trigger=trigger, allow_mass_delete=allow_mass,
                                       expected_summary=expected_summary, only=only_set, phase=phase,
                                       quarantine_rels=quarantine_rels, progress=job.report, cancel=job.cancel))
            return outs

        self._start(fn, on_done or self._run_done, text)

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
        self.save_layout()
        if self.keep_in_tray:
            event.ignore()  # closing the window keeps the tray app running
            self.hide()
        elif self.job is not None:
            QMessageBox.information(self, "FileSync", "Wait for the current operation to finish, or cancel it first.")
            event.ignore()
        else:
            event.accept()
