"""Quarantine review: inspect held files, copy them out, or permanently delete them."""

from __future__ import annotations

import os

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QItemSelectionRange, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSplitter, QTableWidget, QVBoxLayout, QWidget,
)

from .. import config as config_mod
from .. import db
from ..config import FolderPair
from ..dest import DestWriter
from ..planner import Q_DELETED, Q_REPLACED
from ..quarantine import DeleteResult, QItem, QuarantineStore
from ..source import SourceReader
from . import ui_state
from .common import fmt_bytes, item, open_in_explorer
from .delete_failed_dialog import DeleteFailedDialog

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}
COLS = ["Original path", "Reason", "Size", "Quarantined", "Run", "Still in source?", "Folder pair"]
PAIR_COL = COLS.index("Folder pair")
ALL_PAIRS = "*"  # the "All folder pairs" entry's data, in place of a pair ID


class QuarantineView(QWidget):
    changed = Signal()  # emitted after a delete attempt, so quarantine counts elsewhere can refresh

    def __init__(self, parent=None, pair_id: str | None = None, run_ids: list[int] | None = None):
        """``pair_id`` fixes the folder pair. ``run_ids`` shows only those runs' files
        (the sync review step); the "Show all held files" box lifts the run filter."""
        super().__init__(parent)
        self.cfg = config_mod.load()
        self.items: list[QItem] = []
        self.fixed_pair = pair_id
        self.run_ids = run_ids
        self.layout_key = "quarantine" if run_ids is None else "review/quarantine"

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Folder pair:"))
        self.pair_box = QComboBox()
        self.pair_box.currentIndexChanged.connect(self.refresh)
        self.pair_box.setEnabled(pair_id is None)
        top.addWidget(self.pair_box, 1)
        self.all_held = QCheckBox("Show all held files")
        self.all_held.setVisible(run_ids is not None)
        self.all_held.toggled.connect(self.refresh)
        top.addWidget(self.all_held)
        top.addWidget(QLabel("Reason:"))
        self.reason_box = QComboBox()
        self.reason_box.addItems(["All", Q_DELETED, Q_REPLACED])
        self.reason_box.currentIndexChanged.connect(self._apply_filter)
        top.addWidget(self.reason_box)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by path or type (e.g. .jpg)…")
        self.search.textChanged.connect(self._apply_filter)
        top.addWidget(self.search, 1)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        top.addWidget(refresh)
        lay.addLayout(top)

        self.totals = QLabel()
        lay.addWidget(self.totals)

        self.split = split = QSplitter(Qt.Orientation.Horizontal)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        ui_state.draggable(self.table.horizontalHeader(), {0: 340, 1: 130, 2: 90, 3: 140, 4: 50, PAIR_COL: 130})
        self.table.horizontalHeader().moveSection(PAIR_COL, 1)  # next to the path, not scrolled out of sight
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.setSortingEnabled(True)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.doubleClicked.connect(lambda _: self._open_file())
        split.addWidget(self.table)
        self.preview = QLabel("Select a file to preview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumWidth(260)
        self.preview.setWordWrap(True)
        split.addWidget(self.preview)
        split.setSizes([800, 300])
        ui_state.restore_splitter(split, self.layout_key)
        ui_state.restore_header(self.table.horizontalHeader(), self.layout_key)
        lay.addWidget(split, 1)

        btns = QHBoxLayout()
        for label, fn in [
            ("Select all shown", self.table.selectAll),
            ("Open file", self._open_file),
            ("Show in folder", self._show_in_folder),
            ("Copy out to…", self._export),
        ]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            btns.addWidget(b)
        btns.addStretch()
        self.sel_label = QLabel()
        btns.addWidget(self.sel_label)
        self.delete_btn = QPushButton("Permanently delete selected…")
        self.delete_btn.setStyleSheet("QPushButton { color: #c8402f; font-weight: bold; }")
        self.delete_btn.clicked.connect(self._delete)
        btns.addWidget(self.delete_btn)
        lay.addLayout(btns)
        note = QLabel(
            "Quarantined files are never deleted automatically. To put a file back in your source, use "
            "“Copy out to…” or “Show in folder” and copy it yourself. FileSync never writes to a source."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: gray")
        lay.addWidget(note)
        self.reload_pairs()

    def save_layout(self) -> None:
        ui_state.save_splitter(self.split, self.layout_key)
        ui_state.save_header(self.table.horizontalHeader(), self.layout_key)

    # ------------------------------------------------------------------
    def reload_pairs(self) -> None:
        self.cfg = config_mod.load()
        current = self.pair_box.currentText()
        self.pair_box.blockSignals(True)
        self.pair_box.clear()
        if len(self.cfg.pairs) > 1:
            self.pair_box.addItem("All folder pairs", ALL_PAIRS)
        for p in self.cfg.pairs:
            self.pair_box.addItem(p.name, p.id)
        idx = self.pair_box.findData(self.fixed_pair) if self.fixed_pair else self.pair_box.findText(current)
        if idx < 0 and self.cfg.pairs:
            idx = self.pair_box.findData(self.cfg.pairs[0].id)  # not "All folder pairs": that reads every source
        self.pair_box.setCurrentIndex(max(idx, 0))
        self.pair_box.blockSignals(False)
        self.refresh()

    def _shown_pairs(self) -> list[FolderPair]:
        pid = self.pair_box.currentData()
        return [p for p in self.cfg.pairs if pid in (p.id, ALL_PAIRS)]

    def _store(self, conn, pair: FolderPair) -> QuarantineStore:
        return QuarantineStore(conn, pair.id, DestWriter(pair.backup, self.cfg.source_roots()))

    def refresh(self) -> None:
        self.table.clearSelection()  # it goes by row number, and the rows are about to hold other files
        pairs = {p.id: p for p in self._shown_pairs()}
        conn = db.connect()
        try:
            self.items = [i for p in pairs.values() for i in self._store(conn, p).items()]
        finally:
            conn.close()
        if self.run_ids is not None and not self.all_held.isChecked():
            wanted = set(self.run_ids)
            self.items = [i for i in self.items if i.run_id in wanted]
        readers = {p.id: SourceReader(p.source) for p in pairs.values()}
        online = {pid for pid, reader in readers.items() if reader.exists()}
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(self.items))
        for r, it in enumerate(self.items):
            still = "source offline"
            if it.pair_id in online:
                # read-only check
                still = "yes (renamed back?)" if readers[it.pair_id].stat(it.original_rel) else "no"
            cells = [
                item(it.original_rel, it.id),
                item(it.reason),
                item(fmt_bytes(it.size), align_right=True),
                item(it.quarantined_at.replace("T", " ")),
                item(it.run_id),
                item(still),
                item(pairs[it.pair_id].name),
            ]
            for c, cell in enumerate(cells):
                self.table.setItem(r, c, cell)
        self.table.setSortingEnabled(True)
        self.table.setColumnHidden(PAIR_COL, self.pair_box.currentData() != ALL_PAIRS)
        self._apply_filter()

    def _apply_filter(self) -> None:
        reason = self.reason_box.currentText()
        needle = self.search.text().lower()
        shown = count = size = 0
        for r in range(self.table.rowCount()):
            path = self.table.item(r, 0).text().lower()
            ok = (reason == "All" or self.table.item(r, 1).text() == reason) and needle in path
            self.table.setRowHidden(r, not ok)
            if ok:
                shown += 1
        for it in self.items:
            count += 1
            size += it.size
        self.totals.setText(f"<b>{count:,}</b> files held ({fmt_bytes(size)}). Showing {shown:,}.")
        self._selection_changed()

    def _selected(self) -> list[QItem]:
        by_id = {i.id: i for i in self.items}
        rows = {i.row() for i in self.table.selectionModel().selectedRows() if not self.table.isRowHidden(i.row())}
        return [by_id[self.table.item(r, 0).data(Qt.ItemDataRole.UserRole)] for r in sorted(rows)]

    def select_ids(self, ids: set[int]) -> None:
        """Select these files in one step: row by row, thousands of files would freeze the window."""
        model = self.table.model()
        selection = QItemSelection()
        for r in range(self.table.rowCount()):
            if self.table.item(r, 0).data(Qt.ItemDataRole.UserRole) in ids and not self.table.isRowHidden(r):
                selection.append(QItemSelectionRange(model.index(r, 0), model.index(r, len(COLS) - 1)))
        self.table.selectionModel().select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    def _by_pair(self, items: list[QItem]) -> list[tuple[FolderPair, list[QItem]]]:
        """Group files by folder pair: each pair has its own backup folder."""
        groups = [(p, [i for i in items if i.pair_id == p.id]) for p in self._shown_pairs()]
        return [(p, held) for p, held in groups if held]

    def _qpath(self, it: QItem) -> str:
        [(pair, _)] = self._by_pair([it])
        return os.path.join(pair.backup, it.quarantine_rel)

    def _selection_changed(self) -> None:
        sel = self._selected()
        self.sel_label.setText(f"{len(sel):,} selected ({fmt_bytes(sum(i.size for i in sel))})" if sel else "")
        self.delete_btn.setEnabled(bool(sel))
        if len(sel) == 1 and os.path.splitext(sel[0].original_rel)[1].lower() in IMAGE_EXT:
            pm = QPixmap(self._qpath(sel[0]))
            if not pm.isNull():
                self.preview.setPixmap(pm.scaled(280, 280, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
                return
        self.preview.setPixmap(QPixmap())
        self.preview.setText(sel[0].original_rel if len(sel) == 1 else "Select a file to preview")

    def _open_file(self) -> None:
        sel = self._selected()
        if sel:
            open_in_explorer(self._qpath(sel[0]))

    def _show_in_folder(self) -> None:
        sel = self._selected()
        if sel:
            open_in_explorer(self._qpath(sel[0]), select=True)

    @staticmethod
    def _problem(pair: FolderPair, items: list[QItem], reason: str) -> str:
        n = len(items)
        example = "for example " if n > 1 else ""
        return f"{pair.name}: {n:,} file{'s' if n != 1 else ''}, {example}{items[0].original_rel}\n{reason}"

    def _export(self) -> None:
        sel = self._selected()
        if not sel:
            return
        target = QFileDialog.getExistingDirectory(self, "Copy selected files to…")
        if not target:
            return
        written, problems = 0, []
        conn = db.connect()
        try:
            for pair, held in self._by_pair(sel):
                res = self._store(conn, pair).export([i.id for i in held], target, self.cfg.source_roots())
                written += len(res.written)
                if res.failures:
                    problems.append(self._problem(pair, [f.item for f in res.failures], res.failures[0].reason))
                if res.not_held:
                    problems.append(self._problem(pair, [i for i in held if i.id in res.not_held],
                                                  "Removed since the list was loaded, so no longer in quarantine. Click Refresh."))
        except Exception as e:  # noqa: BLE001  (PathGuardError if inside a source)
            before = f"\n\nCopied {written:,} files to {target} before that." if written else ""
            QMessageBox.warning(self, "Copy out", f"Not copied: {e}{before}")
            return
        finally:
            conn.close()
        if written < len(sel):
            QMessageBox.warning(self, "Copy out", "\n\n".join(
                [f"Copied {written:,} of {len(sel):,} files to {target}. These were not copied:", *problems]))
            return
        QMessageBox.information(self, "Copy out", f"Copied {written:,} files to {target}.")

    def _delete(self) -> None:
        sel = self._selected()
        if not sel:
            return
        size = sum(i.size for i in sel)
        groups = self._by_pair(sel)
        where = "the backup drive's quarantine"
        if len(groups) > 1:
            where = f"the quarantine of {len(groups)} backups: {', '.join(p.name for p, _ in groups)}"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Permanently delete")
        box.setText(f"Permanently delete {len(sel):,} quarantined files ({fmt_bytes(size)})?")
        box.setInformativeText(f"This cannot be undone. The files are removed from {where}. "
                               "Your source folders are not affected.")
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        res = DeleteResult()
        conn = db.connect()
        try:
            for pair, held in groups:
                done = self._store(conn, pair).delete([i.id for i in held])
                res.count += done.count
                res.bytes += done.bytes
                res.failures += done.failures
        except Exception as e:  # noqa: BLE001 - anything unexpected must still be shown, not lost
            QMessageBox.critical(
                self, "Delete failed",
                f"Deleting stopped because of an unexpected error:\n{e}\n\n"
                "Files deleted before the error are recorded; the rest are still in quarantine.",
            )
            res = None
        finally:
            conn.close()
        self.refresh()
        self.changed.emit()
        if res is None:
            return
        if res.failures:
            self.select_ids({f.item.id for f in res.failures})  # ready to retry once the problem is fixed
            DeleteFailedDialog(res, {p.id: p.backup for p, _ in groups}, self).exec()
        else:
            QMessageBox.information(self, "Deleted", f"Deleted {res.count:,} files ({fmt_bytes(res.bytes)}).")
