"""Mass-update guard (finding 6): an unattended run stops for review when it would replace
too many backup files with new versions (ransomware, a tag editor rewriting every file)."""

from __future__ import annotations

import os

import pytest
from conftest import T0, snapshot

from filesync import cli, engine, history, safety
from filesync import config as config_mod
from filesync.planner import Plan


def _library(env, n=20):
    for i in range(n):
        env.s(f"f{i:02d}.mp3", f"song {i}".encode())
    assert env.run().status == history.OK


def _rewrite(env, count, start=0):
    """Every file rewritten with new content, as ransomware or a tag editor would."""
    for i in range(start, start + count):
        env.s(f"f{i:02d}.mp3", f"ENCRYPTED {i} !!".encode(), mtime=T0 + 3600)


def test_update_limit_mirrors_quarantine_limit():
    s = config_mod.Settings()
    assert (s.max_update_count, s.max_update_percent) == (500, 5.0)
    plan = Plan(backup_file_count=30_000)
    assert safety.update_limit(plan, s) == 1500  # 5% beats 500
    plan.backup_file_count = 2_000
    assert safety.update_limit(plan, s) == 500
    plan.backup_file_count = 20
    assert safety.update_limit(plan, s) == 10  # never more than half the backup


def test_mass_update_needs_review_then_confirm(env):
    _library(env)
    _rewrite(env, 19)
    pr = env.preview()
    assert pr.mass_update and "19" in pr.mass_update and pr.mass_delete is None

    before = snapshot(env.dst)
    out = env.run(trigger="scheduled")
    assert out.status == history.NEEDS_REVIEW
    assert "replaced" in out.message
    assert snapshot(env.dst) == before  # nothing touched

    out = env.run(allow_mass_delete=True)  # approving removals doesn't approve replacements
    assert out.status == history.NEEDS_REVIEW

    out = env.run(allow_mass_update=True)
    assert out.status == history.OK and out.result.done["updated"] == 19
    assert env.read_dst("f00.mp3") == b"ENCRYPTED 0 !!"
    # the old versions are in quarantine, as always
    assert out.summary["quarantine_held"][0] == 19


def test_updates_under_the_limit_run(env):
    _library(env)
    _rewrite(env, 9)
    assert env.preview().mass_update is None
    out = env.run(trigger="scheduled")
    assert out.status == history.OK and out.result.done["updated"] == 9


def test_mass_update_check_only_when_updates_are_approved(env):
    _library(env)
    _rewrite(env, 19)
    env.s("new.mp3", b"brand new")
    assert env.run(only={"new"}).status == history.OK
    assert env.run(phase="clear").status == history.OK  # stage 1 replaces nothing
    assert env.run(phase="write").status == history.NEEDS_REVIEW
    assert env.read_dst("f00.mp3") == b"song 0"


def test_cli_confirm_mass_update(env, capsys):
    _library(env)
    _rewrite(env, 19)
    with env.source_unchanged():
        assert cli.main(["preview", "music"]) == 0
        assert "NEEDS REVIEW" in capsys.readouterr().out
        assert cli.main(["run", "music", "--trigger", "scheduled"]) == 1
        assert "NEEDS_REVIEW" in capsys.readouterr().out
        assert cli.main(["run", "music", "--confirm-mass-update"]) == 0
    assert env.read_dst("f05.mp3") == b"ENCRYPTED 5 !!"


# ---------------------------------------------------------------- GUI

@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    qtw = pytest.importorskip("PySide6.QtWidgets")
    yield qtw.QApplication.instance() or qtw.QApplication([])


def _row(dlg, key):
    from filesync.gui.preview_dialog import KEY_ROLE

    return next(r for r in range(dlg.summary.rowCount()) if dlg.summary.item(r, 0).data(KEY_ROLE) == key)


def test_preview_box_approves_mass_update(qapp, env):
    from filesync.gui.preview_dialog import PreviewDialog

    _library(env)
    _rewrite(env, 19)
    pr = env.preview()
    dlg = PreviewDialog([pr], [env.src])
    emitted = []
    dlg.run_requested.connect(lambda *a: emitted.append(a))
    assert "large replacement" in dlg.reviewed.text()
    assert "Needs review" in dlg.space_label.text()

    dlg.summary.selectRow(_row(dlg, "updated"))
    assert not dlg.run_btn.isEnabled()  # selecting Updated alone isn't enough
    dlg._set_view("__quarantine__")
    dlg.reviewed.setChecked(True)
    assert dlg.run_btn.isEnabled()
    dlg.run_btn.click()
    _pr, _sig, allow_delete, only, batch, allow_update = emitted[0]
    assert only == ["updated"] and allow_delete is False and allow_update is True


def test_staged_gui_sync_passes_update_approval_to_the_write_step(qapp, env, monkeypatch):
    from test_gui_smoke import _wait_idle

    from filesync.gui.main_window import MainWindow

    _library(env)
    _rewrite(env, 19)
    w = MainWindow()
    with env.source_unchanged():
        pr = engine.preview(env.pair, env.cfg, env.conn)
        w._begin_sync(pr, pr.plan.signature(), False, None, None, True)
        _wait_idle(qapp, w)
        _wait_idle(qapp, w)
    assert history.last_run(env.conn, env.pair.id).status == history.OK
    assert env.read_dst("f00.mp3") == b"ENCRYPTED 0 !!"
    w.keep_in_tray = False
    w.close()


def test_settings_tab_saves_update_limits(qapp, env, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from filesync.gui.settings_view import SettingsView

    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr("filesync.gui.settings_view.set_startup", lambda enabled: None)
    import shiboken6

    view = SettingsView()
    try:
        view.max_upd_count.setValue(123)
        view.max_upd_pct.setValue(2.5)
        view._save()
    finally:
        shiboken6.delete(view)  # a parentless widget must go before the QApplication does
    s = config_mod.load().settings
    assert (s.max_update_count, s.max_update_percent) == (123, 2.5)
