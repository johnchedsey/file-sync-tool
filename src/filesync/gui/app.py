"""Entry point for the GUI and tray app: ``filesync-gui [--minimized]``."""

from __future__ import annotations

import sys

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from .. import appdata


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("FileSync")
    app.setQuitOnLastWindowClosed(False)

    lock = QLockFile(appdata.path("gui.lock"))
    if not lock.tryLock(100):
        QMessageBox.information(None, "FileSync", "FileSync is already running. Look for its icon in the system tray.")
        return 0

    from .main_window import MainWindow
    from .tray import Tray

    window = MainWindow()
    app.aboutToQuit.connect(window.save_layout)  # "Quit" from the tray doesn't close the window first
    tray = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray = Tray(window)
        tray.show()
        window.keep_in_tray = True
    else:
        app.setQuitOnLastWindowClosed(True)
    if "--minimized" not in sys.argv or tray is None:
        window.show()
    rc = app.exec()
    lock.unlock()
    return rc


if __name__ == "__main__":
    sys.exit(main())
