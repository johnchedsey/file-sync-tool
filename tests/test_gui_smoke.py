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
    pair, summary, allow, only, batch, allow_update = emitted[0]
    assert only == ["new", "quarantine_deleted"] and allow is False and batch is None and allow_update is False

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
    _pair, _summary, allow, only, batch, _allow_update = emitted[0]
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


def test_preview_shows_quarantine_list_and_actions(qapp, env):
    from conftest import T0

    from filesync.gui.preview_dialog import A_QUARANTINE, V_ALL, V_QUARANTINE, PreviewDialog

    env.s("keep.jpg", b"K")
    env.s("gone.jpg", b"GONE")
    env.s("changed.jpg", b"v1")
    env.run()
    os.remove(os.path.join(env.src, "gone.jpg"))
    env.s("changed.jpg", b"v2!", mtime=T0 + 100)
    env.s("new.jpg", b"NEW!!")
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
    dlg = PreviewDialog([pr], [env.src])

    def rows():
        return [(dlg.detail.item(r, 1).text(), dlg.detail.item(r, 2).text(), dlg.detail.item(r, 4).text())
                for r in range(dlg.detail.rowCount())]

    # opens on the quarantine list: deleted file + old version of the updated file
    assert dlg.current_key == V_QUARANTINE and dlg.view_box.currentData() == V_QUARANTINE
    assert "Quarantine list: 2 files" in dlg.detail_title.text()
    assert sorted(rows()) == [
        (A_QUARANTINE, "changed.jpg", "old version of an updated file"),
        (A_QUARANTINE, "gone.jpg", "deleted from source"),
    ]
    assert dlg.reviewed.isEnabled() and "quarantine list (2 files)" in dlg.reviewed.text()
    steps = {dlg.detail.item(r, 2).text(): dlg.detail.item(r, 0).text() for r in range(dlg.detail.rowCount())}
    assert steps == {"gone.jpg": "1", "changed.jpg": "3"}  # old versions move only after the new copy (step 3)

    # all changes, in run order, each with its action
    dlg._set_view(V_ALL)
    acts = [(a, p) for a, p, _ in rows()]
    assert acts == [(A_QUARANTINE, "gone.jpg"), ("Replace with newer version", "changed.jpg"), ("Copy to backup", "new.jpg")]
    assert [dlg.detail.item(r, 0).text() for r in range(3)] == ["1", "3", "3"]

    # the review box stays disabled until the quarantine list has been shown
    dlg.quarantine_seen = False
    dlg._update_buttons()
    assert not dlg.reviewed.isEnabled()
    dlg._set_view(V_QUARANTINE)
    assert dlg.reviewed.isEnabled()


def test_preview_without_quarantine_opens_all_changes(qapp, env):
    from filesync.gui.preview_dialog import V_ALL, PreviewDialog

    env.s("a.jpg", b"A")
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
    dlg = PreviewDialog([pr], [env.src])
    assert dlg.current_key == V_ALL and dlg.reviewed.isEnabled()
    assert "I have reviewed the changes" in dlg.reviewed.text()


def test_preview_says_when_list_is_capped(qapp, env, monkeypatch):
    from filesync.gui import preview_dialog as pd

    for i in range(5):
        env.s(f"f{i}.jpg", f"{i}".encode())
    monkeypatch.setattr(pd, "MAX_ROWS", 3)
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
    dlg = pd.PreviewDialog([pr], [env.src])
    assert dlg.detail.rowCount() == 3 and "first 3 of 5" in dlg.cap_label.text()


def test_window_and_column_layout_is_remembered(qapp, env):
    """Window geometry, column widths and splitters survive closing and reopening the app."""
    from filesync import appdata
    from filesync.gui import ui_state
    from filesync.gui.main_window import MainWindow
    from filesync.gui.preview_dialog import PreviewDialog

    env.s("a.jpg", b"A")
    env.run()

    w = MainWindow()
    w.resize(640, 420)
    w.move(40, 30)
    w.table.setColumnWidth(0, 211)
    w.history.table.setColumnWidth(0, 177)
    w.quarantine.table.setColumnWidth(2, 133)
    w.close()  # hides to the tray or closes: both save
    assert os.path.exists(appdata.path("gui.ini"))

    w2 = MainWindow()
    assert (w2.width(), w2.height()) == (640, 420)
    assert w2.table.columnWidth(0) == 211  # not re-sized to contents on refresh
    w2.history.refresh()
    assert w2.history.table.columnWidth(0) == 177
    assert w2.quarantine.table.columnWidth(2) == 133
    w2.close()

    with env.source_unchanged():
        results = [engine.preview(config_mod.load().pairs[0], config_mod.load(), env.conn)]
    dlg = PreviewDialog(results, [env.src])
    dlg.resize(620, 520)
    dlg.detail.setColumnWidth(0, 99)
    dlg.split.setSizes([100, 400])
    sizes = dlg.split.sizes()
    dlg.reject()
    dlg2 = PreviewDialog(results, [env.src])
    assert (dlg2.width(), dlg2.height()) == (620, 520)
    assert dlg2.detail.columnWidth(0) == 99  # not re-sized to contents when filled
    assert dlg2.split.sizes() == sizes
    assert dlg2.detail.horizontalHeader().sortIndicatorSection() == -1  # still opens in run order
    dlg2.reject()

    # a table whose columns changed ignores the old layout instead of misapplying it
    t = QtWidgets.QTableWidget(0, 2)
    t.setHorizontalHeaderLabels(["Name", "Other"])
    assert not ui_state.restore_header(t.horizontalHeader(), "main/pairs")


def test_every_column_is_draggable(qapp, env):
    """No column is locked to a fixed or stretched width; only the last one fills the leftover space."""
    from PySide6.QtWidgets import QHeaderView

    from filesync.gui.main_window import MainWindow
    from filesync.gui.preview_dialog import PreviewDialog

    env.s("a.jpg", b"A")
    env.run()
    w = MainWindow()
    with env.source_unchanged():
        results = [engine.preview(config_mod.load().pairs[0], config_mod.load(), env.conn)]
    dlg = PreviewDialog(results, [env.src])
    for table in (w.table, w.history.table, w.quarantine.table, dlg.summary, dlg.detail):
        h = table.horizontalHeader()
        assert h.stretchLastSection()
        for col in range(h.count()):
            assert h.sectionResizeMode(col) == QHeaderView.ResizeMode.Interactive
    dlg.reject()
    w.keep_in_tray = False
    w.close()



def test_pair_dialog_changes_folders_of_synced_pair(qapp, env, monkeypatch):
    from filesync.gui.pair_dialog import PairDialog

    env.s("a.jpg", b"A")
    env.run()
    cfg = config_mod.load()
    pair = cfg.pairs[0]
    old = (pair.id, pair.source, pair.backup, pair.backup_id)
    new_backup = os.path.join(env.base, "elsewhere")

    dlg = PairDialog(cfg, pair)
    assert not dlg.source.isReadOnly() and dlg._backup_browse.isEnabled()
    dlg.backup.setText(new_backup)
    asked = []
    monkeypatch.setattr(dlg, "_confirm_folder_change", lambda ch: asked.append(ch) or False)
    dlg._accept()  # cancelled at the confirmation: nothing changes
    assert len(asked) == 1 and asked[0].new_backup
    assert (pair.id, pair.source, pair.backup, pair.backup_id) == old
    assert dlg.result() != QtWidgets.QDialog.DialogCode.Accepted

    monkeypatch.setattr(dlg, "_confirm_folder_change", lambda ch: True)
    dlg._accept()
    assert dlg.result() == QtWidgets.QDialog.DialogCode.Accepted
    assert dlg.folder_change is not None
    assert pair.backup == new_backup and pair.backup_id is None and pair.id != old[0]
    assert not os.path.exists(new_backup)  # nothing is written until the next sync


def test_pair_dialog_refusal_leaves_pair_unchanged(qapp, env, monkeypatch):
    from filesync.gui.pair_dialog import PairDialog

    cfg = config_mod.load()
    pair = cfg.pairs[0]
    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a))
    dlg = PairDialog(cfg, pair)
    dlg.name.setText("renamed")
    dlg.backup.setText(os.path.join(env.src, "inside"))
    dlg._accept()
    assert warned and warned[0][1] == "Not allowed"
    assert pair.name == "music" and pair.backup == env.dst


def test_preview_says_backup_folder_will_be_created(qapp, env):
    from filesync.gui.preview_dialog import PreviewDialog

    env.s("a.jpg", b"A")
    env.pair.backup = os.path.join(env.base, "not-yet")
    pr = env.preview()
    assert pr.backup_created
    dlg = PreviewDialog([pr], [env.src])
    assert "doesn't exist yet" in dlg.space_label.text()


def test_pairs_status_text_for_ok_and_warning_runs():
    from types import SimpleNamespace

    from filesync import history
    from filesync.gui.main_window import _status_text

    ok = SimpleNamespace(status=history.OK, message="Writes completed: 3 New, 1 Updated, 1.5 GB Written")
    assert _status_text(ok) == "ok: Writes completed: 3 New, 1 Updated, 1.5 GB Written"

    warn = SimpleNamespace(status=history.WARNINGS, message="Writes completed: 3 New, 1 Updated, 1.5 GB Written"
                           ". Warning: 2 source items skipped because they couldn't be read")
    assert _status_text(warn) == "Warning: 2 source items skipped because they couldn't be read"

    assert engine.split_warning("Backup is up to date") == ("Backup is up to date", None)


def test_tray_and_window_close_runs_that_never_finished(qapp, env):
    """A run killed mid-sync (power loss, Task Scheduler's time limit) left a 'running' row.
    The tray shouldn't show 'running' forever."""
    from filesync import history
    from filesync.gui.main_window import MainWindow
    from filesync.gui.tray import Tray

    env.conn.execute(
        "INSERT INTO runs(pair_id, pair_name, kind, trigger, started, status) VALUES (?,?,?,?,?,?)",
        (env.pair.id, env.pair.name, "run", "scheduled", "2026-12-01T02:00:00", history.RUNNING),
    )
    env.conn.commit()
    w = MainWindow()
    assert history.last_run(env.conn, env.pair.id).status == history.ABORTED
    assert "Interrupted" in w.table.item(0, 4).text()
    tray = Tray(w)
    assert "running" not in tray.toolTip()
    w.keep_in_tray = False
    w.close()


def test_pair_dialog_rejects_invalid_name_but_keeps_an_existing_one(qapp, env, monkeypatch):
    from filesync.gui.pair_dialog import PairDialog

    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a))
    dlg = PairDialog(config_mod.load())
    dlg.name.setText("Photos?")
    dlg.source.setText(env.src)
    dlg.backup.setText(os.path.join(env.base, "b2"))
    dlg._accept()
    assert warned and warned[0][1] == "Name" and "?" in warned[0][2]
    assert dlg.result() != QtWidgets.QDialog.DialogCode.Accepted

    # a pair saved by an older version with such a name can still be edited without renaming
    cfg = config_mod.load()
    cfg.pairs[0].name = "Old?"
    dlg = PairDialog(cfg, cfg.pairs[0])
    dlg.verify.setChecked(True)
    dlg._accept()
    assert dlg.result() == QtWidgets.QDialog.DialogCode.Accepted
