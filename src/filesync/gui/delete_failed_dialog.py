"""Shown when some quarantined files couldn't be permanently deleted.

Lists each file with the reason, and opens Explorer at the file (or the quarantine
folder) so the user can look into it: close the program holding it, check
permissions, reconnect the drive. The files stay in quarantine; nothing is retried
automatically.
"""

from __future__ import annotations

import os

from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QTableWidget, QVBoxLayout,
)

from ..quarantine import DeleteFailure, DeleteResult
from ..scanner import TRASH_DIR
from . import ui_state
from .common import fmt_bytes, item, reveal_in_explorer

COLS = ["File", "Problem", "Location in quarantine"]


class DeleteFailedDialog(QDialog):
    def __init__(self, result: DeleteResult, backups: dict[str, str], parent=None):
        """``backups`` gives the backup folder of each pair, by pair ID."""
        super().__init__(parent)
        self.result = result
        self.backups = backups
        n = len(result.failures)
        self.setWindowTitle("Some files weren't deleted")
        self.resize(960, 420)

        lay = QVBoxLayout(self)
        done = f"Deleted {result.count:,} files ({fmt_bytes(result.bytes)}). " if result.count else ""
        head = QLabel(
            f"{done}<b>{n:,} file{'s' if n != 1 else ''} couldn't be deleted</b> and "
            f"{'are' if n != 1 else 'is'} still in quarantine. Nothing else was affected.<br>"
            "Use <b>Show in folder</b> to look at a file in Explorer. When you've fixed the problem "
            "(for example closed the program using it), delete again: these files are left selected in the list."
        )
        head.setWordWrap(True)
        lay.addWidget(head)

        self.table = QTableWidget(n, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setWordWrap(True)
        ui_state.draggable(self.table.horizontalHeader(), {0: 260, 1: 380})
        for r, f in enumerate(result.failures):
            self.table.setItem(r, 0, item(f.item.original_rel))
            reason = item(f.reason)
            reason.setToolTip(f.reason)
            self.table.setItem(r, 1, reason)
            self.table.setItem(r, 2, item(f.path))
        ui_state.restore_header(self.table.horizontalHeader(), "delete_failed")
        self.table.resizeRowsToContents()
        self.table.doubleClicked.connect(lambda _: self.show_in_folder())
        if n:
            self.table.selectRow(0)
        lay.addWidget(self.table, 1)

        btns = QHBoxLayout()
        show = QPushButton("Show in folder")
        show.setToolTip("Open Explorer with the selected file highlighted.")
        show.clicked.connect(self.show_in_folder)
        btns.addWidget(show)
        trash = QPushButton("Open quarantine folder")
        trash.setToolTip("Open the quarantine folder that holds the selected file.")
        trash.clicked.connect(self.open_quarantine_folder)
        btns.addWidget(trash)
        copy = QPushButton("Copy details")
        copy.setToolTip("Copy the list of files and problems, to paste into a note or a message.")
        copy.clicked.connect(self.copy_details)
        btns.addWidget(copy)
        btns.addStretch()
        close = QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self.accept)
        btns.addWidget(close)
        lay.addLayout(btns)
        ui_state.restore_geometry(self, "delete_failed")

    def done(self, result: int) -> None:
        ui_state.save_geometry(self, "delete_failed")
        ui_state.save_header(self.table.horizontalHeader(), "delete_failed")
        super().done(result)

    def _selected_failure(self) -> DeleteFailure | None:
        rows = self.table.selectionModel().selectedRows()
        row = rows[0].row() if rows else 0
        return self.result.failures[row] if self.result.failures else None

    def show_in_folder(self) -> None:
        failure = self._selected_failure()
        if failure:
            reveal_in_explorer(failure.path)

    def open_quarantine_folder(self) -> None:
        failure = self._selected_failure()
        if failure:
            reveal_in_explorer(os.path.join(self.backups[failure.item.pair_id], TRASH_DIR))

    def details_text(self) -> str:
        return "\n\n".join(f"{f.path}\n{f.reason}" for f in self.result.failures)

    def copy_details(self) -> None:
        QApplication.clipboard().setText(self.details_text())
