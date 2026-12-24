"""Main window: folder pairs, quarantine, history and settings tabs."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QProgressBar, QPushButton, QTableWidget,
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
from . import paused_job, ui_state

COLS = ["Name", "Source", "Backup", "Last sync", "Status", "Quarantine"]


def _status_text(last) -> str:
    """Status cell text. A warnings run shows just its warning ("Warning: …"); the
    full message stays in the cell's tooltip and the History tab."""
    if last.status == history.WARNINGS:
        _what, warning = engine.split_warning(last.message)
        if warning:
            return f"Warning: {warning}"
    return f"{last.status}: {last.message}"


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
    allow_update: bool = False  # many updates approved in the preview (applies to the write step)


class MainWindow(QMainWindow):
    run_finished = Signal(object)  # RunOutcome, for the tray
    busy_changed = Signal(bool)
    paused_changed = Signal(bool)  # a running sync paused / resumed, for the tray

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"FileSync {__version__}")
        self.setWindowIcon(dot_icon(STATUS_COLORS["ok"]))
        self.resize(1100, 680)
        self.cfg = config_mod.load()
        self.job: Job | None = None
        self.paused_record: paused_job.PausedJob | None = None  # a sync paused when the app last closed
        self._quitting = False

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
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setToolTip("Pause after the current file. You can resume later, even after closing FileSync.")
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.pause_btn.hide()
        row.addWidget(self.pause_btn)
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
        self.pairs_tab = pairs

        self.quarantine = QuarantineView()
        self.quarantine.changed.connect(self.refresh)  # keep the Quarantine column current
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
        if w is self.pairs_tab:
            self.refresh()
        elif w is self.quarantine:
            self.quarantine.reload_pairs()
        elif w is self.history:
            self.history.refresh()

    def refresh(self) -> None:
        self.cfg = config_mod.load()
        conn = db.connect()
        try:
            history.reconcile_interrupted(conn)  # runs killed mid-sync would show "running" forever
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
                    item(_status_text(last) if last else status),
                    item(f"{held[0]:,} files ({fmt_bytes(held[1])})" if held[0] else "empty"),
                ]
                if last:
                    cells[4].setForeground(QColor(text_color(last.status, self)))
                    cells[4].setToolTip(f"{last.status}: {last.message}")
                for c, cell in enumerate(cells):
                    self.table.setItem(r, c, cell)
        finally:
            conn.close()
        if not self._pairs_layout_restored:
            self.table.resizeColumnToContents(0)
        if self.job is None:
            self._show_paused_record()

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
            config_mod.add_pair(dlg.pair)
            self.refresh()
            if QMessageBox.question(self, "FileSync", "Preview the first sync for this pair now?") == QMessageBox.StandardButton.Yes:
                self._preview([dlg.pair])

    def edit_pair(self) -> None:
        p = self._selected_pair()
        if not p:
            return
        # Edit the pair as it is on disk now (a scheduled run may have recorded its drive identity).
        self.cfg = config_mod.load()
        p = next((x for x in self.cfg.pairs if x.id == p.id), None)
        if p is None:
            self.refresh()
            return
        old_name, old_id = p.name, p.id
        dlg = PairDialog(self.cfg, p, self)
        if not dlg.exec():
            return
        config_mod.update_pair(old_id, **dlg.changed_fields())
        if dlg.folder_change is not None:
            self._forget_paused_pair(old_name)
        self.refresh()
        ch = dlg.folder_change
        if ch is not None and ch.initialised and QMessageBox.question(
            self, "FileSync", "Preview the next sync for this pair now?"
        ) == QMessageBox.StandardButton.Yes:
            self._preview([p])

    def _forget_paused_pair(self, name: str) -> None:
        """A paused sync of a pair whose folders changed would resume against the new folders;
        drop it. Nothing is lost: the next sync does whatever is still needed."""
        pj = paused_job.load()
        if pj is None or name not in pj.pairs:
            return
        pj.pairs = [n for n in pj.pairs if n != name]
        if pj.pairs:
            paused_job.save(pj)
        else:
            paused_job.clear()
        self._show_paused_record()

    def remove_pair(self) -> None:
        p = self._selected_pair()
        if p and QMessageBox.question(
            self, "Remove pair", f"Remove pair {p.name!r}?\n\nNo files are touched on either drive."
        ) == QMessageBox.StandardButton.Yes:
            config_mod.remove_pair(p.id)
            self.refresh()

    # ---------------------------------------------------------------- jobs
    def _start(self, fn, on_done, text: str, meta: dict | None = None) -> None:
        """Run ``fn`` on a worker thread. ``meta`` marks a sync job, which can be paused and,
        if FileSync closes meanwhile, resumed next time (see paused_job)."""
        if self.job is not None:
            QMessageBox.information(self, "FileSync", "Another operation is still running.")
            return
        self.job = Job(fn, self, meta)
        self.job.progress.connect(self._on_progress)
        self.job.paused.connect(self._on_paused)
        self.job.finished_with.connect(lambda res: self._job_done(res, on_done))
        for b in self.buttons:
            b.setEnabled(False)
        self.pause_btn.setText("Pause")
        self.pause_btn.setEnabled(True)
        self.pause_btn.setVisible(meta is not None)
        self.cancel_btn.setText("Cancel")
        self.cancel_btn.setToolTip("Stop after the current file. Files already copied stay in the backup.")
        self.cancel_btn.show()
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText(text)
        self.busy_changed.emit(True)
        self.job.start()

    def _on_progress(self, msg: str, done: int, total: int) -> None:
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        pausing = "Pausing after the current file…  " if self.job and self.job.pause_requested else ""
        self.status.setText(f"{pausing}{done:,}/{total:,}  {msg}")

    def _on_paused(self, paused: bool) -> None:
        if self.job is None or self.job.cancel.is_set():
            return
        if paused:
            msg, step, total = self.job.last
            done = max(step - 1, 0)
            self.pause_btn.setText("Resume")
            self.pause_btn.setEnabled(True)
            self.progress.setValue(done)
            self.status.setText(f"Paused after {done:,} of {total:,} changes. Next: {msg}. "
                                "Click Resume to continue, or Cancel to stop here. If you quit FileSync now, "
                                "you can resume next time.")
        else:
            self.pause_btn.setText("Pause")
            self.pause_btn.setEnabled(True)
        self.paused_changed.emit(paused)

    def toggle_pause(self) -> None:
        if self.job is not None:
            if self.job.pause_requested:
                self.job.resume()
                self.status.setText("Resuming…")
            else:
                self.job.request_pause()
                self.pause_btn.setText("Pausing…")
                self.pause_btn.setEnabled(False)
                self.status.setText("Pausing after the current file…")
        elif self.paused_record is not None:
            self.resume_paused()

    def _job_done(self, res, on_done) -> None:
        job, self.job = self.job, None
        for b in self.buttons:
            b.setEnabled(True)
        self.pause_btn.hide()
        self.cancel_btn.hide()
        self.progress.hide()
        self.busy_changed.emit(False)
        if self._quitting:
            self._record_pause(job)
            self.save_layout()
            QApplication.instance().quit()
            return
        if isinstance(res, Exception):
            self.status.setText(f"Error: {res}")
            QMessageBox.critical(self, "FileSync", f"Unexpected error:\n{res}")
        else:
            on_done(res)
        self.refresh()

    def cancel_job(self) -> None:
        if self.job:
            self.job.stop()
            self.status.setText("Cancelling after the current file…")
        elif self.paused_record is not None:
            self.discard_paused()

    # ------------------------------------------------------- paused across restarts
    def _record_pause(self, job: Job | None) -> None:
        """After a sync job stopped because FileSync is closing: remember what's left to do."""
        if job is None or job.meta is None:
            return
        meta = job.meta
        left = [n for n in meta["targets"] if n not in meta["finished"]]
        if not left:
            return
        outs = job.result if isinstance(job.result, list) else []
        paused = next((o for o in outs if o.status == history.PAUSED), None)
        res = paused.result if paused else None
        conn = db.connect()
        try:
            newest = history.recent(conn, 1)
        finally:
            conn.close()
        paused_job.save(paused_job.PausedJob(
            kind=meta["kind"], pairs=left, phase=meta["phase"], only=meta["only"], trigger=meta["trigger"],
            done=res.steps_done if res else 0, total=res.steps_total if res else 0,
            after_run_id=newest[0].id if newest else 0,
        ))

    def _show_paused_record(self) -> None:
        conn = db.connect()
        try:
            self.paused_record = paused_job.still_needed(paused_job.load(), self.cfg, conn)
        finally:
            conn.close()
        pj = self.paused_record
        if pj is None:
            if self.cancel_btn.text() == "Discard":  # the record was finished elsewhere
                self.pause_btn.hide()
                self.cancel_btn.hide()
                self.progress.hide()
            return
        self.pause_btn.setText("Resume")
        self.pause_btn.setEnabled(True)
        self.pause_btn.show()
        self.cancel_btn.setText("Discard")
        self.cancel_btn.setToolTip("Forget the paused sync. Nothing is undone: files already copied stay in the backup.")
        self.cancel_btn.show()
        if pj.total:
            self.progress.setRange(0, pj.total)
            self.progress.setValue(pj.done)
            self.progress.show()
        how = ("Resume opens a fresh preview with the same choices, because files may have changed while "
               "FileSync was closed." if pj.kind == paused_job.STAGED else "Resume picks up where it stopped.")
        self.status.setText(f"<b>Paused:</b> {pj.describe()}. {how} Discard forgets it.")

    def resume_paused(self) -> None:
        pj = self.paused_record
        if pj is None:
            return
        cfg = config_mod.load()
        names = [n for n in pj.pairs if any(p.name == n for p in cfg.pairs)]
        if not names:
            self.discard_paused()
            return
        if pj.kind == paused_job.STAGED:
            self._preview([cfg.get(names[0])], preselect=pj.only)
        else:
            # The record stays until a run finishes these pairs, so a resume that stops
            # (drive unplugged, paused again) can be retried.
            self._run(names, trigger=pj.trigger, only=pj.only, phase=pj.phase, text="Resuming the paused sync…")

    def discard_paused(self) -> None:
        paused_job.clear()
        self.paused_record = None
        self.pause_btn.hide()
        self.cancel_btn.hide()
        self.progress.hide()
        self.status.setText("Paused sync discarded. Nothing was undone: files already copied stay in the backup.")

    def request_quit(self) -> None:
        """Quit FileSync. A running sync stops after the current file and is kept as paused."""
        if self.job is None:
            self.save_layout()
            QApplication.instance().quit()
            return
        self._quitting = True
        self.job.stop(pausing=self.job.meta is not None)
        self.status.setText("Closing: stopping after the current file…")

    def shutdown(self) -> None:
        """Last step before the process exits, including Windows sign-out or shutdown."""
        self.save_layout()
        job = self.job
        if job is not None and job.isRunning():
            job.stop(pausing=job.meta is not None)
            job.wait()  # the current file finishes; nothing is left half-written
            self._record_pause(job)
            self.job = None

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
        dlg.deleteLater()  # as a child of this window it would stay in memory, with every file it listed

    # ------------------------------------------------------------ staged sync
    # Preview → stage 1 (quarantine, moves, folder removal) → review & delete → stage 2 (write).
    def _begin_sync(self, pr, signature, allow, only, batch, allow_update=False) -> None:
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
            allow_update=allow_update,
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
            self._run([s.name], s.signature, False, allow_mass_update=s.allow_update, only=s.write_cats, phase="write",
                      on_done=self._run_done, text="Step 3 of 3: writing new and updated files…")
        elif s.remaining_batches:
            self._preview([pair], preselect=s.only)

    def sync_selected(self) -> None:
        p = self._selected_pair()
        if p:
            self._run([p.name])

    def sync_all(self) -> None:
        self._run(None)

    def _run(self, names, expected_summary=None, allow_mass=False, allow_mass_update=False, trigger: str = "gui", only=None,
             quarantine_rels=None, phase: str = "all", on_done=None, text: str = "Syncing…") -> None:
        """Run engine.run on a worker thread. "Sync now" and "Sync all" use phase "all":
        both stages back to back with no review pause, like a scheduled run."""
        cfg = config_mod.load()
        targets = [p.name for p in cfg.pairs if p.enabled] if names is None else names
        only_set = set(only) if only else None
        # What to resume if FileSync closes mid-run. A run approved in a preview resumes
        # through a fresh preview; a plain "Sync now" / "Sync all" resumes directly.
        approved = expected_summary is not None or quarantine_rels is not None
        meta = {
            "kind": paused_job.STAGED if approved else paused_job.SYNC, "targets": list(targets),
            "finished": [], "phase": phase, "only": sorted(only_set) if only_set else None, "trigger": trigger,
        }

        def fn(conn, job):
            outs = []
            for n in targets:
                if job.cancel.is_set():
                    break
                out = engine.run(cfg.get(n), cfg, conn, trigger=trigger, allow_mass_delete=allow_mass,
                                 allow_mass_update=allow_mass_update,
                                 expected_summary=expected_summary, only=only_set, phase=phase,
                                 quarantine_rels=quarantine_rels, progress=job.report, cancel=job.cancel)
                outs.append(out)
                if out.status != history.PAUSED:
                    meta["finished"].append(n)
            return outs

        self._start(fn, on_done or self._run_done, text, meta=meta)

    def _run_done(self, outs) -> None:
        lines = [f"{o.preview.pair.name}: {o.status} — {o.message}" for o in outs]
        self.status.setText("  |  ".join(lines) or "Nothing to sync.")
        for o in outs:
            self.run_finished.emit(o)
        needs = [o for o in outs if o.status == history.NEEDS_REVIEW]
        if needs:
            QMessageBox.warning(self, "Needs review", "\n".join(f"{o.preview.pair.name}: {o.message}" for o in needs)
                                + "\n\nOpen Preview, check the lists and confirm.")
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
        elif self._quitting:
            event.ignore()  # already closing once the current file is done
        elif self.job is not None:
            event.ignore()
            if self.job.meta is None:
                QMessageBox.information(self, "FileSync", "Wait for the current operation to finish, or cancel it first.")
            elif QMessageBox.question(
                self, "FileSync", "A sync is running. Pause it and close FileSync?\n\n"
                "It stops after the current file. Next time you open FileSync, click Resume to continue.",
            ) == QMessageBox.StandardButton.Yes:
                self.request_quit()
        else:
            event.accept()
