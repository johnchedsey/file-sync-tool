"""Recent runs with their status, summary and log file."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QTableWidget, QVBoxLayout, QWidget

from .. import db, history
from . import ui_state
from .common import fmt_bytes, item, open_in_explorer, text_color

MESSAGE_WIDTH = 420  # starting width cap for long run messages

COLS = ["Started", "Pair", "Trigger", "Status", "Message", "Copied", "Updated", "Moved", "Quarantined", "Written", "Version"]


class HistoryView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        ui_state.draggable(self.table.horizontalHeader())
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.doubleClicked.connect(lambda _: self._open_log())
        lay.addWidget(self.table)
        row = QHBoxLayout()
        b = QPushButton("Refresh")
        b.clicked.connect(self.refresh)
        row.addWidget(b)
        b = QPushButton("Open log")
        b.clicked.connect(self._open_log)
        row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        self.records: list[history.RunRecord] = []
        self._layout_set = ui_state.restore_header(self.table.horizontalHeader(), "history")
        self.refresh()

    def save_layout(self) -> None:
        if self._layout_set:  # not before the columns were first sized to real data
            ui_state.save_header(self.table.horizontalHeader(), "history")

    def refresh(self) -> None:
        conn = db.connect()
        try:
            self.records = history.recent(conn, 200)
        finally:
            conn.close()
        self.table.setRowCount(len(self.records))
        for r, rec in enumerate(self.records):
            done = (rec.summary or {}).get("done", {})
            cells = [
                rec.started.replace("T", " "), rec.pair_name, rec.trigger, rec.status, rec.message or "",
                done.get("copied", ""), done.get("updated", ""), done.get("moved", ""), done.get("quarantined", ""),
                fmt_bytes(done["bytes_copied"]) if "bytes_copied" in done else "",
                rec.app_version or "before 0.2.0",
            ]
            for c, v in enumerate(cells):
                it = item(v, rec.id if c == 0 else None, align_right=5 <= c <= 9)
                if c == 3:
                    it.setForeground(QColor(text_color(rec.status, self)))
                self.table.setItem(r, c, it)
        if not self._layout_set and self.records:
            # size the columns to the data once; after that the user's widths are kept
            self.table.resizeColumnsToContents()
            self.table.setColumnWidth(4, min(self.table.columnWidth(4), MESSAGE_WIDTH))
            self._layout_set = True

    def _open_log(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if rows:
            rec = self.records[rows[0].row()]
            if rec.log_path:
                open_in_explorer(rec.log_path)
