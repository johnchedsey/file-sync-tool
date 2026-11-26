"""Add or edit a folder pair."""

from __future__ import annotations

import os

from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QWidget,
)

from .. import safety
from ..config import AppConfig, FolderPair


class PairDialog(QDialog):
    def __init__(self, cfg: AppConfig, pair: FolderPair | None = None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.pair = pair
        self.setWindowTitle("Edit folder pair" if pair else "Add folder pair")
        self.resize(640, 380)
        form = QFormLayout(self)
        self.name = QLineEdit(pair.name if pair else "")
        form.addRow("Name:", self.name)
        self.source = self._path_row(form, "Source (main drive):", pair.source if pair else "")
        self.backup = self._path_row(form, "Backup:", pair.backup if pair else "")
        if pair and pair.backup_id:
            # Changing folders of an initialised pair would break the drive-identity checks.
            self.source.setReadOnly(True)
            self.backup.setReadOnly(True)
            self.source.setToolTip("Remove and re-add the pair to change folders.")
            self.backup.setToolTip("Remove and re-add the pair to change folders.")
        self.excludes = QPlainTextEdit("\n".join(pair.extra_excludes) if pair else "")
        self.excludes.setPlaceholderText("Extra exclude patterns, one per line (e.g. *.lrdata or Cache\\*)")
        self.excludes.setMaximumHeight(90)
        form.addRow("Exclude:", self.excludes)
        self.skip_hidden = QCheckBox("Skip hidden and system files in the source")
        self.skip_hidden.setChecked(bool(pair and pair.skip_hidden_system))
        form.addRow("", self.skip_hidden)
        self.verify = QCheckBox("Verify contents by hash (much slower; catches silent changes)")
        self.verify.setChecked(bool(pair and pair.verify))
        form.addRow("", self.verify)
        self.enabled = QCheckBox("Include in scheduled and “Sync all” runs")
        self.enabled.setChecked(pair.enabled if pair else True)
        form.addRow("", self.enabled)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _path_row(self, form: QFormLayout, label: str, value: str) -> QLineEdit:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit(value)
        h.addWidget(edit, 1)
        b = QPushButton("Browse…")
        b.clicked.connect(lambda: self._browse(edit))
        h.addWidget(b)
        form.addRow(label, w)
        return edit

    def _browse(self, edit: QLineEdit) -> None:
        if edit.isReadOnly():
            return
        d = QFileDialog.getExistingDirectory(self, "Choose folder", edit.text() or os.path.expanduser("~"))
        if d:
            edit.setText(os.path.normpath(d))

    def _accept(self) -> None:
        name = self.name.text().strip()
        src, dst = self.source.text().strip(), self.backup.text().strip()
        if not name or not src or not dst:
            QMessageBox.warning(self, "Missing", "Name, source and backup are required.")
            return
        if any(p.name.lower() == name.lower() and p is not self.pair for p in self.cfg.pairs):
            QMessageBox.warning(self, "Duplicate", f"A pair named {name!r} already exists.")
            return
        if not os.path.isdir(src):
            QMessageBox.warning(self, "Source", f"Source folder not found:\n{src}")
            return
        candidate = self.pair or FolderPair(name=name, source=src, backup=dst)
        candidate.name, candidate.source, candidate.backup = name, os.path.abspath(src), os.path.abspath(dst)
        try:
            safety.check_pair_against_all(candidate, [p for p in self.cfg.pairs if p is not self.pair])
        except safety.SafetyError as e:
            QMessageBox.warning(self, "Not allowed", e.message)
            return
        candidate.extra_excludes = [x.strip() for x in self.excludes.toPlainText().splitlines() if x.strip()]
        candidate.skip_hidden_system = self.skip_hidden.isChecked()
        candidate.verify = self.verify.isChecked()
        candidate.enabled = self.enabled.isChecked()
        self.pair = candidate
        self.accept()
