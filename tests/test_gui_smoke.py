"""GUI smoke tests, run offscreen: build every view and drive a preview -> run -> quarantine cycle."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from filesync import config as config_mod  # noqa: E402
from filesync import engine  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    yield app


def test_views_build_and_show_data(qapp, env):
    from filesync.gui.main_window import MainWindow
    from filesync.gui.preview_dialog import PreviewDialog
    from filesync.gui.tray import Tray

    env.s("a.jpg", b"A")
    env.s("b.jpg", b"BB")
    env.run()
    os.remove(os.path.join(env.src, "b.jpg"))
    env.s("c.jpg", b"CCC")

    w = MainWindow()
    assert w.table.rowCount() == 1
    tray = Tray(w)
    tray.poll()

    with env.source_unchanged():
        results = [engine.preview(config_mod.load().pairs[0], config_mod.load(), env.conn)]
    dlg = PreviewDialog(results, [env.src])
    counts = {dlg.summary.item(r, 0).text(): dlg.summary.item(r, 1).text() for r in range(dlg.summary.rowCount())}
    assert counts["New files (copy)"] == "1"
    assert counts["To quarantine: deleted from source"] == "1"
    assert not dlg.run_btn.isEnabled()  # no rows selected and box not ticked

    env.run()
    w.quarantine.reload_pairs()
    assert w.quarantine.table.rowCount() == 1
    assert w.quarantine.table.item(0, 0).text() == "b.jpg"
    assert w.quarantine.table.item(0, 5).text() == "no"
    w.history.refresh()
    assert w.history.table.rowCount() == 2
    w.keep_in_tray = False
    w.close()


def _row(dlg, key):
    from PySide6.QtCore import Qt

    return next(r for r in range(dlg.summary.rowCount()) if dlg.summary.item(r, 0).data(Qt.ItemDataRole.UserRole) == key)


def test_preview_granular_approval(qapp, env):
    from filesync.gui.preview_dialog import PreviewDialog

    env.s("a.jpg", b"A")
    env.s("b.jpg", b"BB")
    env.run()
    os.remove(os.path.join(env.src, "b.jpg"))
    env.s("c.jpg", b"CCC")
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
    dlg = PreviewDialog([pr], [env.src])
    emitted = []
    dlg.run_requested.connect(lambda *a: emitted.append(a))

    # nothing selected: needs the checkbox, then approves everything
    assert dlg.run_btn.text() == "Sync all changes" and not dlg.run_btn.isEnabled()
    dlg.reviewed.setChecked(True)
    assert dlg.run_btn.isEnabled()
    dlg.reviewed.setChecked(False)

    # select rows: only those are approved; zero-count and info rows can't be selected
    dlg.summary.selectRow(_row(dlg, "new"))
    dlg.summary.selectRow(_row(dlg, "quarantine_deleted"))
    dlg.summary.selectRow(_row(dlg, "updated"))  # count 0: ignored
    dlg.summary.selectRow(_row(dlg, "unchanged"))  # info row: ignored
    assert dlg.selected_categories() == ["new", "quarantine_deleted"]
    assert dlg.run_btn.isEnabled() and dlg.run_btn.text() == "Sync selected (2 changes)"
    dlg.run_btn.click()
    pair, summary, allow, only, batch = emitted[0]
    assert only == ["new", "quarantine_deleted"] and allow is False and batch is None

    # toggling a row off again
    dlg2 = PreviewDialog([pr], [env.src])
    r = _row(dlg2, "new")
    dlg2.summary.selectRow(r)
    dlg2.summary.selectRow(r)  # MultiSelection: second click deselects
    assert dlg2.selected_categories() == []


def test_preview_quarantine_batches(qapp, env):
    from filesync.gui.preview_dialog import PreviewDialog

    for i in range(40):
        env.s(f"Folder{i // 5}\\f{i}.jpg", f"content {i}".encode())
    env.run()
    for i in range(1, 40):
        os.remove(os.path.join(env.src, f"Folder{i // 5}\\f{i}.jpg"))
    env.cfg.settings.max_delete_count = 10
    env.cfg.settings.max_delete_percent = 0
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
    dlg = PreviewDialog([pr], [env.src])
    emitted = []
    dlg.run_requested.connect(lambda *a: emitted.append(a))
    assert not dlg.batch_bar.isHidden()
    assert dlg.batch_box.count() == len(dlg.batches) + 1  # batches + "all at once"

    dlg.summary.selectRow(_row(dlg, "quarantine_deleted"))
    assert dlg.run_btn.isEnabled()  # a batch needs no review box
    assert "batch 1 of" in dlg.run_btn.text()
    assert dlg.detail.rowCount() == len(dlg.batches[0]) <= 10

    dlg.batch_box.setCurrentIndex(dlg.batch_box.count() - 1)  # all at once
    assert not dlg.run_btn.isEnabled()
    dlg.reviewed.setChecked(True)
    assert dlg.run_btn.isEnabled()

    dlg.batch_box.setCurrentIndex(1)
    dlg.run_btn.click()
    _pair, _summary, allow, only, batch = emitted[0]
    assert only == ["quarantine_deleted"] and allow is False
    assert batch == {q.old.rel for q in dlg.batches[1]}


def _wait_idle(qapp, w, timeout=20):
    import time

    end = time.time() + timeout
    while time.time() < end:
        qapp.processEvents()
        if w.job is None:
            qapp.processEvents()
            if w.job is None:
                return
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_staged_sync_flow_review_then_write(qapp, env, monkeypatch):
    from filesync.gui import main_window as mw
    from filesync.gui.main_window import MainWindow
    from filesync.gui.review_dialog import CONTINUE

    env.s("keep.jpg", b"K")
    env.s("gone.bin", b"G" * 500)
    env.run()
    os.remove(os.path.join(env.src, "gone.bin"))
    env.s("new.bin", b"N" * 300)

    reviews = []

    def fake_exec(self):
        reviews.append({
            "rows": self.view.table.rowCount(),
            "new_written_yet": "new.bin" in env.dst_files(),
            "continue_enabled": self.continue_btn.isEnabled(),
        })
        return CONTINUE

    monkeypatch.setattr(mw.ReviewDialog, "exec", fake_exec)
    w = MainWindow()
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
        w._begin_sync(pr, pr.plan.signature(), False, None, None)
        _wait_idle(qapp, w)  # stage 1, then review (auto-continue), then stage 2
        _wait_idle(qapp, w)

    assert reviews == [{"rows": 1, "new_written_yet": False, "continue_enabled": True}]
    assert "new.bin" in env.dst_files() and "gone.bin" not in env.dst_files()
    runs = [r["status"] + ":" + (r["summary"] or "") for r in env.conn.execute("SELECT status, summary FROM runs ORDER BY id")]
    assert '"phase": "clear"' in runs[1] and '"phase": "write"' in runs[2]
    w.keep_in_tray = False
    w.close()


def test_review_stop_skips_write(qapp, env, monkeypatch):
    from filesync.gui import main_window as mw
    from filesync.gui.main_window import MainWindow
    from filesync.gui.review_dialog import STOP

    env.s("keep.jpg", b"K")
    env.s("gone.bin", b"G" * 500)
    env.run()
    os.remove(os.path.join(env.src, "gone.bin"))
    env.s("new.bin", b"N" * 300)
    monkeypatch.setattr(mw.ReviewDialog, "exec", lambda self: STOP)
    w = MainWindow()
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
        w._begin_sync(pr, pr.plan.signature(), False, None, None)
        _wait_idle(qapp, w)
    assert "gone.bin" not in env.dst_files() and "new.bin" not in env.dst_files()
    assert "stopped after review" in w.status.text()
    w.keep_in_tray = False
    w.close()
