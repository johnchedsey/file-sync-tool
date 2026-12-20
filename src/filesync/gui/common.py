"""Small shared GUI helpers."""

from __future__ import annotations

import os
import subprocess

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMessageBox, QTableWidgetItem

from .. import config as config_mod
from ..space import fmt_bytes  # noqa: F401  (re-export)

STATUS_COLORS = {
    "ok": "#2e9d57",
    "warnings": "#d39b16",
    "needs_review": "#d39b16",
    "paused": "#d39b16",
    "errors": "#c8402f",
    "aborted": "#c8402f",
    "running": "#2f74c8",
    "idle": "#8a8f98",
}
LEVEL_COLORS = {"green": "#2e9d57", "amber": "#d39b16", "red": "#c8402f"}  # icon/swatch fills only

# Text colours: chosen for at least 4.5:1 contrast. One set for light backgrounds, one for dark (Windows dark mode).
_TEXT_LIGHT_BG = {"green": "#1b6e3a", "amber": "#7a4d00", "red": "#a8241a", "blue": "#1f5fa8", "gray": "#5f6368"}
_TEXT_DARK_BG = {"green": "#6fd394", "amber": "#ffc857", "red": "#ff8a80", "blue": "#8ab4f8", "gray": "#b0b4ba"}
_STATUS_TO_TONE = {
    "ok": "green", "warnings": "amber", "needs_review": "amber", "errors": "red", "aborted": "red", "paused": "amber",
    "running": "blue", "idle": "gray", "green": "green", "amber": "amber", "red": "red",
}


def text_color(key: str, widget=None) -> str:
    """A readable text colour for a status ('ok', 'needs_review', …) or a level ('green', 'amber', 'red')."""
    from PySide6.QtWidgets import QApplication

    pal = widget.palette() if widget is not None else QApplication.palette()
    dark = pal.window().color().lightness() < 128
    tone = _STATUS_TO_TONE.get(key, "gray")
    return (_TEXT_DARK_BG if dark else _TEXT_LIGHT_BG)[tone]


def dot_icon(color: str, size: int = 64) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#ffffff"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(2, 2, size - 4, size - 4)
    p.setBrush(QColor(color))
    p.drawEllipse(8, 8, size - 16, size - 16)
    p.end()
    return QIcon(pm)


def item(text, sort_value=None, align_right: bool = False) -> QTableWidgetItem:
    it = QTableWidgetItem(str(text))
    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
    if sort_value is not None:
        it.setData(Qt.ItemDataRole.UserRole, sort_value)
    if align_right:
        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return it


def reveal_in_explorer(path: str) -> None:
    """Open Explorer at ``path``: the file selected if it exists, otherwise the nearest
    folder above it that does (so a file that vanished still lands you somewhere useful)."""
    path = os.path.normpath(path)
    if os.path.isfile(path):
        open_in_explorer(path, select=True)
        return
    folder = path
    while folder and not os.path.isdir(folder):
        parent = os.path.dirname(folder)
        if parent == folder:
            return
        folder = parent
    if folder:
        open_in_explorer(folder)


def open_in_explorer(path: str, select: bool = False) -> None:
    """Show a path in Explorer (read only, opens nothing for editing)."""
    if select:
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    else:
        os.startfile(os.path.normpath(path))  # noqa: S606


def show_config_error(err: config_mod.ConfigError, closing: bool = False, parent=None) -> None:
    """Explain that config.json can't be read. FileSync never rewrites it; the user fixes or restores it."""
    box = QMessageBox(QMessageBox.Icon.Critical, "FileSync", "FileSync can't read its settings file.", parent=parent)
    box.setInformativeText(str(err) + (" FileSync will close now." if closing else ""))
    show = box.addButton("Show file", QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Close if closing else QMessageBox.StandardButton.Ok)
    box.exec()
    if box.clickedButton() is show:
        open_in_explorer(config_mod.config_path(), select=True)
