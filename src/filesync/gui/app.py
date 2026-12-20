"""Entry point for the GUI and tray app: ``filesync-gui [--minimized]``."""

from __future__ import annotations

import sys

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from .. import appdata
from .. import config as config_mod


def install_error_hook() -> None:
    """Show a damaged config.json as a message instead of a silent failure. Qt passes an
    exception raised in a button or menu handler to sys.excepthook; other errors go on to the
    hook that was there before."""
    previous = sys.excepthook
    showing = False

    def hook(exc_type, exc, tb):
        nonlocal showing
        if not isinstance(exc, config_mod.ConfigError):
            previous(exc_type, exc, tb)
            return
        if showing:
            return  # one message at a time
        from .common import show_config_error

        showing = True
        try:
            show_config_error(exc)
        finally:
            showing = False

    sys.excepthook = hook


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("FileSync")
    app.setQuitOnLastWindowClosed(False)

    lock = QLockFile(appdata.path("gui.lock"))
    if not lock.tryLock(100):
        QMessageBox.information(None, "FileSync", "FileSync is already running. Look for its icon in the system tray.")
        return 0

    try:
        config_mod.load()  # damaged: explain and close rather than crash (or, under pythonw, vanish)
    except config_mod.ConfigError as e:
        from .common import show_config_error

        show_config_error(e, closing=True)
        lock.unlock()
        return 2
    install_error_hook()

    from .main_window import MainWindow
    from .tray import Tray

    window = MainWindow()
    # saves the layout and, if a sync is still running (e.g. Windows is shutting down), pauses it for next time
    app.aboutToQuit.connect(window.shutdown)
    tray = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray = Tray(window)
        tray.show()
        window.keep_in_tray = True
        if window.paused_record is not None:
            tray.showMessage("FileSync: sync paused", f"{window.paused_record.describe()}. Open FileSync and click "
                             "Resume to continue.", QSystemTrayIcon.MessageIcon.Information, 10000)
    else:
        app.setQuitOnLastWindowClosed(True)
    if "--minimized" not in sys.argv or tray is None:
        window.show()
    rc = app.exec()
    lock.unlock()
    return rc


if __name__ == "__main__":
    sys.exit(main())
