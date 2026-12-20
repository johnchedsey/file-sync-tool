"""The GUI with a damaged config.json: a clear message, never a crash, and the file left alone."""

from __future__ import annotations

import os
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from filesync import config as config_mod  # noqa: E402

DAMAGED = b'{"pairs": [ {"name": "music"'  # cut off mid-write


@pytest.fixture(scope="module")
def qapp():
    yield QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def boxes(monkeypatch):
    """Every message box shown, as (title, text, informative text); none of them block."""
    shown = []

    def exec_(box):
        shown.append((box.windowTitle(), box.text(), box.informativeText()))
        return 0

    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", exec_)
    return shown


def _damage() -> None:
    with open(config_mod.config_path(), "wb") as f:
        f.write(DAMAGED)


def _config_bytes() -> bytes:
    with open(config_mod.config_path(), "rb") as f:
        return f.read()


def test_startup_with_damaged_config_explains_and_exits(qapp, env, boxes, monkeypatch):
    from PySide6.QtCore import QLockFile

    from filesync import appdata
    from filesync.gui import app

    _damage()
    monkeypatch.setattr(sys, "argv", ["filesync-gui"])
    assert app.main() == 2
    assert len(boxes) == 1
    title, text, info = boxes[0]
    assert "settings file" in text
    assert "config.json" in info and "won't change it" in info and "close" in info
    assert _config_bytes() == DAMAGED
    lock = QLockFile(appdata.path("gui.lock"))  # released, so FileSync can start once the file is fixed
    assert lock.tryLock(100)
    lock.unlock()


def test_damaged_config_in_a_handler_shows_a_message(qapp, env, boxes, monkeypatch):
    from filesync.gui import app

    passed_on = []
    # monkeypatch puts the real sys.excepthook back after the test. (Never call
    # monkeypatch.undo() here: it would also undo FILESYNC_HOME and point at the real app data.)
    monkeypatch.setattr(sys, "excepthook", lambda *a: passed_on.append(a[0]))
    app.install_error_hook()
    _damage()
    try:
        config_mod.load()
    except config_mod.ConfigError as e:
        sys.excepthook(type(e), e, e.__traceback__)
    assert len(boxes) == 1 and "config.json" in boxes[0][2]
    assert "close" not in boxes[0][2]  # FileSync keeps running

    err = RuntimeError("something else")
    sys.excepthook(RuntimeError, err, None)
    assert passed_on == [RuntimeError] and len(boxes) == 1  # other errors go to the usual hook
    assert _config_bytes() == DAMAGED


def test_tray_poll_survives_a_damaged_config(qapp, env, boxes, monkeypatch):
    from filesync.gui.main_window import MainWindow
    from filesync.gui.tray import Tray

    w = MainWindow()
    tray = Tray(w)
    notes = []
    monkeypatch.setattr(tray, "showMessage", lambda *a: notes.append(a))
    good = _config_bytes()

    _damage()
    tray.poll()
    tray.poll()
    assert "settings file" in tray.toolTip()
    assert len(notes) == 1  # one notification, not one every 5 seconds
    assert boxes == []  # the background poll never pops up a window
    assert _config_bytes() == DAMAGED

    with open(config_mod.config_path(), "wb") as f:
        f.write(good)
    tray.poll()
    assert "settings file" not in tray.toolTip()
    w.keep_in_tray = False
    w.close()
