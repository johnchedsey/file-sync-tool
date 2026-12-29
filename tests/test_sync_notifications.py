"""The tray shows one notification for a whole scheduled sync or "Sync all", not one per folder pair."""

from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from filesync import cli, engine  # noqa: E402
from filesync import config as config_mod  # noqa: E402
from filesync.config import FolderPair  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def wait_for(cond, timeout=15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


@pytest.fixture
def three_pairs(env):
    """``music``, ``photos`` and ``videos``, each with one new file. The sources all sit inside
    ``env.src``, so ``env.source_unchanged()`` covers every one of them."""
    pairs = []
    for name in ("music", "photos", "videos"):
        env.s(os.path.join(name, "a.jpg"), name.encode())
        backup = os.path.join(env.dst, name)
        os.makedirs(backup)
        pairs.append(FolderPair(name=name, source=os.path.join(env.src, name), backup=backup))
    env.cfg.pairs = pairs
    config_mod.save(env.cfg)
    return env


@pytest.fixture
def make_tray(qapp, env, monkeypatch):
    """Builds a tray whose notifications are collected in ``tray.notes`` as (title, text, icon)."""
    from filesync.gui.main_window import MainWindow
    from filesync.gui.tray import Tray

    windows = []

    def build():
        w = MainWindow()
        windows.append(w)
        tray = Tray(w)
        tray.timer.stop()  # the tests decide when it polls
        tray.notes = []
        monkeypatch.setattr(tray, "showMessage", lambda title, text, icon, ms: tray.notes.append((title, text, icon)))
        return tray

    yield build
    for w in windows:
        if w.job is not None:  # a test failed mid-sync: closing now would open a dialog and hang
            w.job.stop()
            wait_for(lambda w=w: w.job is None)
        w.keep_in_tray = False
        w.close()


def after_each_pair(monkeypatch, action) -> None:
    """Call ``action(pair name)`` each time a pair's run has ended, as the tray's timer would."""
    real = engine.run

    def run(pair, *a, **kw):
        out = real(pair, *a, **kw)
        action(pair.name)
        return out

    monkeypatch.setattr(engine, "run", run)


def scheduled_sync(env) -> int:
    with env.source_unchanged():
        return cli.main(["run", "--all", "--trigger", "scheduled", "--quiet"])


def icons():
    return QtWidgets.QSystemTrayIcon.MessageIcon


def test_scheduled_sync_shows_one_notification_when_it_ends(three_pairs, make_tray, monkeypatch):
    tray = make_tray()
    after_each_pair(monkeypatch, lambda _name: tray.poll())
    assert scheduled_sync(three_pairs) == 0
    assert tray.notes == []  # nothing while the sync was still going

    tray.poll()
    tray.poll()
    assert len(tray.notes) == 1
    title, text, icon = tray.notes[0]
    assert title == "FileSync: scheduled sync finished"
    assert "All 3 folder pairs are backed up" in text
    assert "3 new" in text
    assert icon == icons().Information


def _add_run(env, status, trigger="scheduled", name="music", pair_id="p1", message="") -> int:
    from filesync import history

    cur = env.conn.execute(
        "INSERT INTO runs(pair_id, pair_name, kind, trigger, started, status, message) VALUES (?,?,?,?,?,?,?)",
        (pair_id, name, "run", trigger, history._now(), status, message))
    env.conn.commit()
    return int(cur.lastrowid)


def test_summary_names_the_pairs_with_problems(three_pairs, make_tray):
    env = three_pairs
    os.rename(env.cfg.pairs[1].source, os.path.join(env.src, "elsewhere"))  # photos: source missing
    tray = make_tray()
    assert scheduled_sync(env) == 1
    tray.poll()
    assert len(tray.notes) == 1
    title, text, icon = tray.notes[0]
    assert title == "FileSync: scheduled sync needs attention"
    assert text.startswith("1 of 3 folder pairs had problems: photos (stopped)")
    assert "2 new" in text  # what the other two did
    assert "Open FileSync" in text
    assert icon == icons().Critical


def test_summary_puts_the_worst_problems_first_and_stays_short(env, make_tray):
    from filesync import history

    tray = make_tray()
    for i, status in enumerate([history.OK, history.WARNINGS, history.NEEDS_REVIEW, history.WARNINGS,
                                history.ERRORS, history.WARNINGS]):
        _add_run(env, status, name=f"pair{i}", pair_id=f"p{i}")
    tray.poll()
    (_title, text, icon), = tray.notes
    assert text.startswith("5 of 6 folder pairs had problems: "
                           "pair4 (errors), pair2 (needs review), pair1 (warnings) and 2 more")
    assert icon == icons().Critical


def test_summary_with_only_warnings_has_a_warning_icon(env, make_tray):
    from filesync import history

    tray = make_tray()
    _add_run(env, history.OK, name="a", pair_id="a")
    _add_run(env, history.WARNINGS, name="b", pair_id="b")
    tray.poll()
    assert [n[2] for n in tray.notes] == [icons().Warning]


def test_summary_says_when_nothing_changed(three_pairs, make_tray):
    scheduled_sync(three_pairs)
    tray = make_tray()
    scheduled_sync(three_pairs)
    tray.poll()
    (_title, text, _icon), = tray.notes
    assert text == "All 3 folder pairs are backed up.\nNo changes."


def test_summary_adds_up_every_kind_of_change(three_pairs, make_tray):
    env = three_pairs
    env.s("music/gone.mp3", b"gone")
    env.s("photos/old name.jpg", b"moved photo")
    scheduled_sync(env)
    tray = make_tray()
    os.remove(os.path.join(env.src, "music", "gone.mp3"))
    os.rename(os.path.join(env.src, "photos", "old name.jpg"), os.path.join(env.src, "photos", "new name.jpg"))
    env.s("videos/a.jpg", b"a longer version")
    env.s("videos/b.jpg")
    scheduled_sync(env)
    tray.poll()
    (_title, text, _icon), = tray.notes
    # like a run's own message, "quarantined" is files deleted from the source, not replaced versions
    assert text.endswith("\n1 new, 1 updated, 1 moved, 1 quarantined.")


def test_a_scheduled_sync_of_one_pair_keeps_its_own_notification(env, make_tray):
    env.s("a.jpg")
    tray = make_tray()
    scheduled_sync(env)
    tray.poll()
    assert [n[:2] for n in tray.notes] == [("FileSync: music — ok", "Backup is up to date")]


def test_other_syncs_still_notify_at_once_during_a_scheduled_sync(three_pairs, make_tray, monkeypatch):
    from filesync import history

    tray = make_tray()

    def meanwhile(name):
        if name == "music":
            _add_run(three_pairs, history.OK, trigger="gui", name="documents", pair_id="docs")
        tray.poll()

    after_each_pair(monkeypatch, meanwhile)
    scheduled_sync(three_pairs)
    assert [n[0] for n in tray.notes] == ["FileSync: documents — ok"]
    tray.poll()
    assert len(tray.notes) == 2
    assert "All 3 folder pairs" in tray.notes[1][1]


def test_a_run_that_ends_after_a_newer_one_is_still_counted(env, make_tray):
    """A big scheduled pair can still be running when a sync started later has already ended."""
    from filesync import history
    from filesync.lock import PairLock, scheduled_sync as hold

    tray = make_tray()
    with hold(), PairLock("big"):
        big = _add_run(env, history.RUNNING, name="big", pair_id="big")
        _add_run(env, history.OK, trigger="gui", name="documents", pair_id="docs")
        tray.poll()
        env.conn.execute("UPDATE runs SET status=? WHERE id=?", (history.OK, big))
        env.conn.commit()
    tray.poll()
    assert [n[0] for n in tray.notes] == ["FileSync: documents — ok", "FileSync: big — ok"]


def test_tray_started_during_a_scheduled_sync_reports_all_of_it(three_pairs, make_tray, monkeypatch):
    """After sign-in, Task Scheduler catches up on a missed sync while the tray app is starting."""
    from filesync import history

    old = _add_run(three_pairs, history.ERRORS, name="last night", pair_id="old")
    three_pairs.conn.execute("UPDATE runs SET started='2026-01-01T02:00:00' WHERE id=?", (old,))
    three_pairs.conn.commit()
    trays = []

    def start_tray(name):
        if name == "photos":  # music and photos are already done
            trays.append(make_tray())

    after_each_pair(monkeypatch, start_tray)
    scheduled_sync(three_pairs)
    trays[0].poll()
    (_title, text, _icon), = trays[0].notes
    assert text.startswith("All 3 folder pairs are backed up.")


def test_killed_scheduled_sync_is_reported(three_pairs, make_tray, monkeypatch):
    """Windows ends the task part-way (time limit, forced sign-out): no lock and a 'running' row are left."""
    from filesync import history

    tray = make_tray()

    class Killed(BaseException):
        pass

    def kill(name):
        if name == "photos":
            _add_run(three_pairs, history.RUNNING, name="videos", pair_id=three_pairs.cfg.pairs[2].id)
            raise Killed

    after_each_pair(monkeypatch, kill)
    with pytest.raises(Killed):
        scheduled_sync(three_pairs)
    tray.poll()
    (_title, text, icon), = tray.notes
    assert text.startswith("1 of 3 folder pairs had problems: videos (stopped)")
    assert icon == icons().Critical


def test_a_second_scheduled_sync_is_never_held_up_by_the_first(three_pairs, monkeypatch):
    from filesync import lock

    monkeypatch.setattr(lock.time, "sleep", lambda s: None)
    monkeypatch.setattr(lock, "SCHEDULED_WAIT", 0)
    with lock.scheduled_sync():
        assert scheduled_sync(three_pairs) == 0
        assert lock.scheduled_sync_started() is not None  # the first one still holds it
    assert lock.scheduled_sync_started() is None
    assert {os.path.join(p, "a.jpg") for p in ("music", "photos", "videos")} <= three_pairs.dst_files()


def test_a_manual_sync_does_not_count_as_scheduled(three_pairs, make_tray, monkeypatch):
    tray = make_tray()
    after_each_pair(monkeypatch, lambda _name: tray.poll())
    with three_pairs.source_unchanged():
        cli.main(["run", "--all", "--quiet"])
    assert [n[0] for n in tray.notes] == [f"FileSync: {n} — ok" for n in ("music", "photos", "videos")]


@pytest.mark.parametrize("broken", ["open", "utime"])
def test_trouble_with_the_scheduled_lock_file_never_stops_the_backup(three_pairs, monkeypatch, broken):
    real = getattr(os, broken)

    def refuse(path, *a, **kw):
        if "scheduled-sync" in str(path):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path, *a, **kw)

    monkeypatch.setattr(os, broken, refuse)
    assert scheduled_sync(three_pairs) == 0


def test_tray_still_works_when_the_scheduled_lock_file_cannot_be_opened(three_pairs, make_tray, monkeypatch):
    real = os.open

    def refuse(path, *a, **kw):
        if "scheduled-sync" in str(path):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "open", refuse)
    tray = make_tray()
    scheduled_sync(three_pairs)
    tray.poll()
    (_title, text, _icon), = tray.notes
    assert text.startswith("All 3 folder pairs are backed up.")


@pytest.mark.parametrize("last, expected", [
    ("music", "2 of 3 folder pairs had problems: 2 not run."),
    ("photos", "1 of 3 folder pairs had problems: 1 not run."),
])
def test_summary_says_when_the_sync_ended_before_every_pair_ran(three_pairs, make_tray, monkeypatch, last, expected):
    """Never "all backed up" when the task died between two pairs."""
    tray = make_tray()

    def fail(name):
        if name == last:
            raise RuntimeError("database is locked")

    after_each_pair(monkeypatch, fail)
    with pytest.raises(RuntimeError):
        scheduled_sync(three_pairs)
    tray.poll()
    (title, text, icon), = tray.notes
    assert title == "FileSync: scheduled sync needs attention"
    assert text.startswith(expected)
    assert icon == icons().Critical


# ---------------------------------------------------------------- Sync all


@pytest.fixture
def boxes(monkeypatch):
    """Message boxes the window shows after a sync; none of them block."""
    from filesync.gui import main_window as mw

    shown = []
    for kind in ("warning", "critical", "information"):
        monkeypatch.setattr(mw.QMessageBox, kind, lambda *a, **k: shown.append(a[2]))
    return shown


def sync_all(env, tray, monkeypatch, after=None, meanwhile=None) -> None:
    """Run "Sync all" to its end. ``meanwhile()`` is called here, on the GUI thread, once the pair
    named ``after`` has been synced; the sync waits for it."""
    reached, go = threading.Event(), threading.Event()

    def hold(name):  # on the worker thread
        if name == after:
            reached.set()
            go.wait(15)

    after_each_pair(monkeypatch, hold)
    with env.source_unchanged():
        tray.window.sync_all()
        if after:
            wait_for(reached.is_set)
            try:
                meanwhile()
            finally:
                go.set()
        wait_for(lambda: tray.window.job is None)
    tray.poll()


def test_sync_all_shows_one_notification_when_it_ends(three_pairs, make_tray, monkeypatch, boxes):
    tray = make_tray()

    def meanwhile():
        tray.poll()
        assert tray.notes == []  # nothing while the sync was still going

    sync_all(three_pairs, tray, monkeypatch, "photos", meanwhile)
    assert tray.notes == [
        ("FileSync: Sync all finished", "All 3 folder pairs are backed up.\n3 new.", icons().Information)]


def test_sync_all_names_the_pairs_with_problems(three_pairs, make_tray, monkeypatch, boxes):
    env = three_pairs
    os.rename(env.cfg.pairs[1].source, os.path.join(env.src, "elsewhere"))
    tray = make_tray()
    sync_all(env, tray, monkeypatch)
    (title, text, icon), = tray.notes
    assert title == "FileSync: Sync all needs attention"
    assert text.startswith("1 of 3 folder pairs had problems: photos (stopped).")
    assert icon == icons().Critical


def test_sync_all_that_fails_part_way_says_what_did_not_run(three_pairs, make_tray, monkeypatch, boxes):
    tray = make_tray()

    def fail(name):
        if name == "photos":
            raise RuntimeError("database is locked")

    after_each_pair(monkeypatch, fail)
    sync_all(three_pairs, tray, monkeypatch)
    (title, text, icon), = tray.notes
    assert title == "FileSync: Sync all needs attention"
    assert text.startswith("1 of 3 folder pairs had problems: 1 not run.")
    assert icon == icons().Critical


def test_cancelling_sync_all_is_not_reported_as_problems(three_pairs, make_tray, monkeypatch, boxes):
    tray = make_tray()
    sync_all(three_pairs, tray, monkeypatch, "music", tray.window.cancel_job)
    assert tray.notes == [
        ("FileSync: Sync all cancelled", "1 of 3 folder pairs were synced.\n1 new.", icons().Information)]


def _stop_inside_photos(env, tray, monkeypatch, stop) -> None:
    """Call ``stop()`` once "Sync all" is paused inside its second pair."""
    env.s("photos/b.jpg")
    real, paused = engine.run, []

    def run(pair, *a, **kw):
        if pair.name == "photos":
            tray.window.job.request_pause()
        return real(pair, *a, **kw)

    monkeypatch.setattr(engine, "run", run)
    tray.window.paused_changed.connect(paused.append)
    with env.source_unchanged():
        tray.window.sync_all()
        wait_for(lambda: paused)
        stop()
        wait_for(lambda: tray.window.job is None)
    tray.poll()


def test_cancelling_inside_a_pair_still_names_an_earlier_problem(three_pairs, make_tray, monkeypatch, boxes):
    env = three_pairs
    os.rename(env.cfg.pairs[0].source, os.path.join(env.src, "elsewhere"))  # music: source missing
    tray = make_tray()
    _stop_inside_photos(env, tray, monkeypatch, tray.window.cancel_job)
    (title, text, icon), = tray.notes
    assert title == "FileSync: Sync all cancelled"
    assert text.startswith("0 of 3 folder pairs were synced. Problems: music (stopped).")
    assert icon == icons().Critical


def test_quitting_during_sync_all_says_it_is_paused(three_pairs, make_tray, monkeypatch, boxes):
    from types import SimpleNamespace

    from filesync.gui import main_window as mw

    app = SimpleNamespace(quit=lambda: None)
    tray = make_tray()
    monkeypatch.setattr(mw, "QApplication", SimpleNamespace(instance=lambda: app))
    _stop_inside_photos(three_pairs, tray, monkeypatch, tray.window.request_quit)
    (title, text, icon), = tray.notes
    assert title == "FileSync: Sync all paused"
    assert text.startswith("1 of 3 folder pairs were synced.")
    assert "click Resume" in text
    assert icon == icons().Information
    tray.window._quitting = False  # let the fixture close it


def test_sync_all_with_one_pair_keeps_its_own_notification(env, make_tray, monkeypatch, boxes):
    env.s("a.jpg")
    tray = make_tray()
    sync_all(env, tray, monkeypatch)
    assert [n[:2] for n in tray.notes] == [("FileSync: music — ok", "Backup is up to date")]


def test_sync_now_after_sync_all_keeps_its_own_notification(three_pairs, make_tray, monkeypatch, boxes):
    tray = make_tray()
    sync_all(three_pairs, tray, monkeypatch)
    tray.notes.clear()
    tray.window.table.selectRow(0)
    with three_pairs.source_unchanged():
        tray.window.sync_selected()
        wait_for(lambda: tray.window.job is None)
    tray.poll()
    assert [n[0] for n in tray.notes] == ["FileSync: music — ok"]


def test_scheduled_sync_during_sync_all_gets_its_own_summary(three_pairs, make_tray, monkeypatch, boxes):
    from filesync import history

    tray = make_tray()

    def scheduled():
        for name in ("a", "b"):
            _add_run(three_pairs, history.OK, name=name, pair_id=name)
        tray.poll()

    sync_all(three_pairs, tray, monkeypatch, "music", scheduled)
    assert [n[0] for n in tray.notes] == ["FileSync: scheduled sync finished", "FileSync: Sync all finished"]
    assert "All 2 " in tray.notes[0][1] and "All 3 " in tray.notes[1][1]


def test_cancelling_after_the_last_pair_changes_nothing(three_pairs, make_tray, monkeypatch, boxes):
    tray = make_tray()
    sync_all(three_pairs, tray, monkeypatch, "videos", tray.window.cancel_job)
    assert [n[0] for n in tray.notes] == ["FileSync: Sync all finished"]


def test_a_removed_pair_no_longer_affects_the_tray(env, make_tray):
    from filesync import history

    tray = make_tray()
    _add_run(env, history.ERRORS, name="removed pair", pair_id="gone")
    _add_run(env, history.OK, name=env.pair.name, pair_id=env.pair.id)
    tray.poll()
    assert "music: ok" in tray.toolTip()
    assert "removed pair" not in tray.toolTip()
    from filesync.gui.common import STATUS_COLORS, dot_icon

    def pixels(icon):
        return icon.pixmap(16, 16).toImage()

    assert pixels(tray.icon()) == pixels(dot_icon(STATUS_COLORS["ok"]))
