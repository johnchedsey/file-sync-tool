"""The review step between stage 1 (clear) and stage 2 (write) of a sync.

It shows the files just quarantined, plus the backup drive's free space against
what stage 2 will write. You can permanently delete some or all of the files to
make room, then continue to write new files, or stop.
"""

from __future__ import annotations

import os
import shutil

from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ..config import FolderPair
from . import ui_state
from .common import fmt_bytes, text_color
from .quarantine_view import QuarantineView

CONTINUE, STOP = 1, 0


class ReviewDialog(QDialog):
    def __init__(self, pair: FolderPair, run_ids: list[int], write_bytes: int, stage1_message: str,
                 has_write_stage: bool, parent=None):
        super().__init__(parent)
        self.pair = pair
        self.write_bytes = write_bytes
        self.has_write_stage = has_write_stage
        self.setWindowTitle(f"Review quarantine: {pair.name}")
        self.resize(1100, 720)

        lay = QVBoxLayout(self)
        steps = QLabel(
            "<b>1. Quarantine ✓</b>  →  <b>2. Review &amp; delete</b>  →  "
            + ("3. Write new files" if has_write_stage else "<span style='color:gray'>3. Nothing to write</span>")
        )
        lay.addWidget(steps)
        intro = QLabel(
            f"{stage1_message}.<br>Check the files below. Permanently delete the ones you're sure about to free space "
            "before new files are written. Anything you keep stays in quarantine for later review."
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        self.view = QuarantineView(pair_id=pair.id, run_ids=run_ids)
        self.view.changed.connect(self._update_space)
        lay.addWidget(self.view, 1)

        self.space = QLabel()
        self.space.setWordWrap(True)
        lay.addWidget(self.space)

        btns = QHBoxLayout()
        self.delete_all = QPushButton("Delete all shown…")
        self.delete_all.clicked.connect(self._delete_all)
        btns.addWidget(self.delete_all)
        btns.addStretch()
        stop = QPushButton("Stop here" if has_write_stage else "Done")
        stop.setToolTip("Nothing more is written. Run Preview again later to continue.")
        stop.clicked.connect(lambda: self.done(STOP))
        btns.addWidget(stop)
        self.continue_btn = QPushButton("Continue: write new files →")
        self.continue_btn.setDefault(True)
        self.continue_btn.clicked.connect(lambda: self.done(CONTINUE))
        self.continue_btn.setVisible(has_write_stage)
        btns.addWidget(self.continue_btn)
        lay.addLayout(btns)
        ui_state.restore_geometry(self, "review")
        self._update_space()

    def done(self, result: int) -> None:
        ui_state.save_geometry(self, "review")
        self.view.save_layout()
        super().done(result)

    def _free(self) -> int:
        try:
            return shutil.disk_usage(self.pair.backup).free
        except OSError:
            return 0

    def _update_space(self) -> None:
        free = self._free()
        drive = os.path.splitdrive(os.path.abspath(self.pair.backup))[0] or self.pair.backup
        if not self.has_write_stage:
            self.space.setText(f"Free space on {drive}: <b>{fmt_bytes(free)}</b>.")
            return
        enough = free >= self.write_bytes
        tone = text_color("green" if enough else "red", self)
        msg = (f"Free space on {drive}: <b>{fmt_bytes(free)}</b>. Writing new and updated files needs "
               f"<b>{fmt_bytes(self.write_bytes)}</b>. ")
        if enough:
            msg += f"<span style='color:{tone}'>Enough room. You can continue.</span>"
        else:
            msg += (f"<span style='color:{tone}'>Delete at least {fmt_bytes(self.write_bytes - free)} more of "
                    "quarantined files to continue.</span>")
        self.space.setText(msg)
        self.continue_btn.setEnabled(enough)

    def _delete_all(self) -> None:
        self.view.table.selectAll()
        self.view._delete()  # confirms with the exact count and size
