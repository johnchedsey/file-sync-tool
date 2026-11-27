"""Remembered window sizes, splitter positions and table column layouts.

Stored in ``gui.ini`` in FileSync's app-data folder (never the registry, and never
near a source or backup). A saved column layout is only restored when the table
still has the same columns, so a new or renamed column falls back to the defaults.
"""

from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QHeaderView, QSplitter, QWidget

from .. import appdata

#: bump when the column behaviour changes, so layouts saved by an older version are ignored
LAYOUT_VERSION = 2


def _settings() -> QSettings:
    return QSettings(appdata.path("gui.ini"), QSettings.Format.IniFormat)


def _columns(header: QHeaderView) -> str:
    model = header.model()
    labels = (str(model.headerData(i, header.orientation())) for i in range(header.count()))
    return "|".join([f"v{LAYOUT_VERSION}", *labels])


def draggable(header: QHeaderView, widths: dict[int, int] | None = None) -> None:
    """Let the user drag every column's width; the last column fills whatever width is left.
    ``widths`` are the starting widths, used until the user's own layout has been saved."""
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    header.setStretchLastSection(True)
    for col, w in (widths or {}).items():
        header.resizeSection(col, w)


def save_geometry(widget: QWidget, key: str) -> None:
    s = _settings()
    s.setValue(f"{key}/geometry", widget.saveGeometry())
    s.sync()


def restore_geometry(widget: QWidget, key: str) -> bool:
    data = _settings().value(f"{key}/geometry")
    return bool(data) and widget.restoreGeometry(data)


def save_header(header: QHeaderView, key: str) -> None:
    s = _settings()
    s.setValue(f"{key}/columns", _columns(header))
    s.setValue(f"{key}/header", header.saveState())
    s.sync()


def restore_header(header: QHeaderView, key: str) -> bool:
    s = _settings()
    data = s.value(f"{key}/header")
    if not data or s.value(f"{key}/columns") != _columns(header):
        return False
    return header.restoreState(data)


def save_splitter(splitter: QSplitter, key: str) -> None:
    s = _settings()
    s.setValue(f"{key}/splitter", splitter.saveState())
    s.sync()


def restore_splitter(splitter: QSplitter, key: str) -> bool:
    data = _settings().value(f"{key}/splitter")
    return bool(data) and splitter.restoreState(data)
