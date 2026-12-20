"""Add or edit a folder pair."""

from __future__ import annotations

import html
import os

from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QWidget,
)

from .. import db, engine, safety
from ..config import AppConfig, FolderPair, pair_name_problem


class PairDialog(QDialog):
    def __init__(self, cfg: AppConfig, pair: FolderPair | None = None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.pair = pair
        #: Set on OK when an existing pair now points at different folders.
        self.folder_change: engine.FolderChange | None = None
        self.setWindowTitle("Edit folder pair" if pair else "Add folder pair")
        self.resize(640, 380)
        form = QFormLayout(self)
        self.name = QLineEdit(pair.name if pair else "")
        form.addRow("Name:", self.name)
        self.source, self._source_browse = self._path_row(form, "Source (main drive):", pair.source if pair else "")
        self.backup, self._backup_browse = self._path_row(form, "Backup:", pair.backup if pair else "")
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

    def _path_row(self, form: QFormLayout, label: str, value: str) -> tuple[QLineEdit, QPushButton]:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit(value)
        h.addWidget(edit, 1)
        b = QPushButton("Browse…")
        b.clicked.connect(lambda: self._browse(edit))
        h.addWidget(b)
        form.addRow(label, w)
        return edit, b

    def _browse(self, edit: QLineEdit) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose folder", edit.text() or os.path.expanduser("~"))
        if d:
            edit.setText(os.path.normpath(d))

    def _confirm_folder_change(self, change: engine.FolderChange) -> bool:
        what = " and ".join(x for x, on in (("source", change.source_changed), ("backup", change.backup_changed)) if on)
        box = QMessageBox(QMessageBox.Icon.Question, "Change folders", f"Change the {what} folder of this pair?", parent=self)
        box.setInformativeText("".join(f"<p>{html.escape(n)}</p>" for n in change.notes()))
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Ok).setText("Change folders")
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Ok

    def _accept(self) -> None:
        # Validate everything before touching self.pair, so Cancel after a refusal leaves it as it was.
        name = self.name.text().strip()
        src, dst = self.source.text().strip(), self.backup.text().strip()
        if not name or not src or not dst:
            QMessageBox.warning(self, "Missing", "Name, source and backup are required.")
            return
        # An existing pair keeps a name it already had (older versions didn't check names).
        problem = pair_name_problem(name) if self.pair is None or name != self.pair.name else None
        if problem:
            QMessageBox.warning(self, "Name", problem)
            return
        if any(p.name.lower() == name.lower() and p is not self.pair for p in self.cfg.pairs):
            QMessageBox.warning(self, "Duplicate", f"A pair named {name!r} already exists.")
            return
        if not os.path.isdir(src):
            QMessageBox.warning(self, "Source", f"Source folder not found:\n{src}")
            return
        src, dst = os.path.abspath(src), os.path.abspath(dst)
        change = None
        try:
            if self.pair is None:
                candidate = FolderPair(name=name, source=src, backup=dst)
                safety.check_pair_against_all(candidate, self.cfg.pairs)
            else:
                candidate = self.pair
                conn = db.connect()
                try:
                    change = engine.check_folder_change(self.pair, src, dst, self.cfg, conn)
                finally:
                    conn.close()
        except safety.SafetyError as e:
            QMessageBox.warning(self, "Not allowed", e.message)
            return
        if change is not None and change.changed:
            # A pair that never synced has nothing to carry over, so there is nothing to confirm.
            if change.initialised and not self._confirm_folder_change(change):
                return
            engine.apply_folder_change(candidate, change)
            self.folder_change = change
        candidate.name = name
        candidate.extra_excludes = [x.strip() for x in self.excludes.toPlainText().splitlines() if x.strip()]
        candidate.skip_hidden_system = self.skip_hidden.isChecked()
        candidate.verify = self.verify.isChecked()
        candidate.enabled = self.enabled.isChecked()
        self.pair = candidate
        self.accept()

    def changed_fields(self) -> dict:
        """The fields this dialog decides, to patch into the config on disk by the pair's old id.
        Drive identity is only included when the folders changed, so a backup ID or volume serial
        that a scheduled run recorded while the dialog was open is kept."""
        p = self.pair
        assert p is not None
        out = {k: getattr(p, k) for k in ("name", "source", "backup", "extra_excludes", "skip_hidden_system",
                                          "verify", "enabled")}
        ch = self.folder_change
        if ch is not None and ch.source_changed:
            out.update(source_volume_serial=p.source_volume_serial, source_volume_label=p.source_volume_label)
        if ch is not None and ch.new_backup:
            out.update(id=p.id, backup_id=p.backup_id)
        return out
