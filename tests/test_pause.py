"""Pause / resume of a running sync, including across closing and reopening FileSync."""

import os
import time

import pytest

from filesync import history
from filesync.engine import StopSignal

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

N = 12


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _files(env, n=N):
    for i in range(n):
        env.s(f"f{i:02d}.jpg", bytes([i]) * 100)


def _wait(qapp, cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def _last_status(env):
    return history.last_run(env.conn, env.pair.id).status


def _quiet_close(w):
    w.keep_in_tray = False
    if w.job is None:
        w.close()


def test_engine_records_a_pause_between_files(env):
    _files(env)
    stop = StopSignal()

    def progress(msg, step, total):
        if step == 4:
            stop.stop(pausing=True)

    out = env.run(progress=progress, cancel=stop)
    assert out.status == history.PAUSED
    assert out.message.startswith(f"Paused after 3 of {N} changes")
    assert len(env.dst_files()) == 3  # stopped cleanly between files
    out = env.run()  # resuming is simply running again
    assert out.status == history.OK and len(env.dst_files()) == N


def test_pause_and_resume_in_session(qapp, env):
    from filesync.gui.main_window import MainWindow

    _files(env)
    w = MainWindow()
    with env.source_unchanged():
        w.sync_selected()
        assert not w.pause_btn.isHidden() and w.pause_btn.text() == "Pause"
        w.toggle_pause()
        assert w.pause_btn.text() == "Pausing…" and not w.pause_btn.isEnabled()
        _wait(qapp, lambda: w.pause_btn.text() == "Resume")
        copied = len(env.dst_files())
        time.sleep(0.3)
        qapp.processEvents()
        assert len(env.dst_files()) == copied < N  # really stopped
        assert "Paused after" in w.status.text()
        w.toggle_pause()  # Resume
        _wait(qapp, lambda: w.job is None)
    assert len(env.dst_files()) == N and _last_status(env) == history.OK
    assert w.pause_btn.isHidden()
    _quiet_close(w)


def test_cancel_while_paused_stops_without_saving_a_resume(qapp, env, monkeypatch):
    from filesync.gui import main_window as mw
    from filesync.gui import paused_job

    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: None)
    _files(env)
    w = mw.MainWindow()
    with env.source_unchanged():
        w.sync_selected()
        w.toggle_pause()
        _wait(qapp, lambda: w.pause_btn.text() == "Resume")
        w.cancel_job()
        _wait(qapp, lambda: w.job is None)
    assert _last_status(env) == history.ABORTED
    assert paused_job.load() is None and w.pause_btn.isHidden()
    _quiet_close(w)


def test_quit_while_paused_then_resume_after_reopening(qapp, env):
    from filesync.gui import paused_job
    from filesync.gui.main_window import MainWindow

    _files(env)
    w = MainWindow()
    with env.source_unchanged():
        w.sync_selected()
        w.toggle_pause()
        _wait(qapp, lambda: w.pause_btn.text() == "Resume")
        copied = len(env.dst_files())
        w.shutdown()  # what happens when FileSync quits (also Windows sign-out)
    assert _last_status(env) == history.PAUSED
    pj = paused_job.load()
    assert pj.kind == paused_job.SYNC and pj.pairs == ["music"]
    assert (pj.done, pj.total) == (copied, N)
    assert len(env.dst_files()) == copied

    w2 = MainWindow()  # FileSync opened again
    assert not w2.pause_btn.isHidden() and w2.pause_btn.text() == "Resume"
    assert w2.cancel_btn.text() == "Discard"
    assert "Paused:" in w2.status.text() and "music" in w2.status.text()
    assert w2.progress.value() == copied
    with env.source_unchanged():
        w2.toggle_pause()  # Resume
        _wait(qapp, lambda: w2.job is None)
    assert len(env.dst_files()) == N and _last_status(env) == history.OK
    assert paused_job.load() is None and w2.pause_btn.isHidden()
    _quiet_close(w)
    _quiet_close(w2)


def test_tray_quit_during_a_sync_pauses_it_then_quits(qapp, env, monkeypatch):
    from filesync.gui import main_window as mw
    from filesync.gui import paused_job

    quits = []

    class FakeApp:
        @staticmethod
        def instance():
            return FakeApp

        @staticmethod
        def quit():
            quits.append(1)

    monkeypatch.setattr(mw, "QApplication", FakeApp)
    _files(env)
    w = mw.MainWindow()
    with env.source_unchanged():
        w.sync_selected()
        w.toggle_pause()  # make sure it is still mid-run when Quit is chosen
        _wait(qapp, lambda: w.pause_btn.text() == "Resume")
        w.request_quit()
        _wait(qapp, lambda: w.job is None)
    assert quits == [1]
    assert _last_status(env) == history.PAUSED
    assert paused_job.load().pairs == ["music"]
    _quiet_close(w)


def test_approved_sync_resumes_through_a_fresh_preview(qapp, env, monkeypatch):
    from filesync.gui import paused_job
    from filesync.gui.main_window import MainWindow

    _files(env, 2)
    paused_job.save(paused_job.PausedJob(kind=paused_job.STAGED, pairs=["music"], phase="write",
                                         only=["new"], done=1, total=2))
    w = MainWindow()
    assert "fresh preview" in w.status.text()
    previews = []
    monkeypatch.setattr(w, "_preview", lambda pairs, preselect=None: previews.append(([p.name for p in pairs], preselect)))
    w.toggle_pause()
    assert previews == [(["music"], ["new"])]
    assert w.job is None  # nothing runs until the new preview is approved
    _quiet_close(w)


def test_paused_record_dropped_once_another_run_finishes_the_pair(qapp, env):
    from filesync.gui import paused_job
    from filesync.gui.main_window import MainWindow

    _files(env, 2)
    paused_job.save(paused_job.PausedJob(kind=paused_job.SYNC, pairs=["music"]))
    env.run()  # e.g. the nightly scheduled task ran while FileSync was closed
    w = MainWindow()
    assert w.paused_record is None and paused_job.load() is None
    assert w.pause_btn.isHidden()
    _quiet_close(w)


def test_discard_forgets_the_paused_sync(qapp, env):
    from filesync.gui import paused_job
    from filesync.gui.main_window import MainWindow

    _files(env, 2)
    paused_job.save(paused_job.PausedJob(kind=paused_job.SYNC, pairs=["music"], done=1, total=2))
    w = MainWindow()
    w.cancel_job()  # the button reads "Discard" here
    assert paused_job.load() is None
    assert w.pause_btn.isHidden() and w.cancel_btn.isHidden()
    assert "discarded" in w.status.text()
    _quiet_close(w)
