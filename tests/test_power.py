"""Keeping the PC awake while a sync runs (power.keep_awake)."""

import os
import threading

import pytest

from filesync import engine, history, power

AWAKE = power.ES_CONTINUOUS | power.ES_SYSTEM_REQUIRED
NORMAL = power.ES_CONTINUOUS


@pytest.fixture
def calls(monkeypatch):
    recorded: list[int] = []
    monkeypatch.setattr(power, "_set_thread_state", recorded.append)
    return recorded


def test_run_keeps_pc_awake_until_it_ends(env, calls):
    env.s("a.jpg", b"A")
    env.s("b.jpg", b"B")
    seen = []
    out = env.run(progress=lambda *a: seen.append(power.keeping_awake()))
    assert out.status == history.OK
    assert seen and all(seen)
    assert calls == [AWAKE, NORMAL]
    assert not power.keeping_awake()


def test_aborted_run_releases(env, calls):
    os.rmdir(env.src)
    assert env.run().status == history.ABORTED
    assert calls == [AWAKE, NORMAL]


def test_error_inside_run_releases(env, calls, monkeypatch):
    env.s("a.jpg", b"A")
    monkeypatch.setattr(engine, "execute", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert env.run().status == history.ERRORS
    assert calls == [AWAKE, NORMAL]


def test_preview_does_not_hold_the_pc_awake(env, calls):
    env.s("a.jpg", b"A")
    env.preview()
    assert calls == []


def test_nesting_and_allow_sleep(calls):
    with power.keep_awake():
        with power.keep_awake():  # e.g. Sync all: one request for the whole job
            pass
        assert power.keeping_awake()
        with power.allow_sleep():  # paused
            assert not power.keeping_awake()
        assert power.keeping_awake()
    assert not power.keeping_awake()
    assert calls == [AWAKE, NORMAL, AWAKE, NORMAL]


def test_allow_sleep_outside_a_run_does_nothing(calls):
    with power.allow_sleep():
        pass
    assert calls == []


def test_state_is_per_thread(calls):
    other = []
    with power.keep_awake():
        t = threading.Thread(target=lambda: other.append(power.keeping_awake()))
        t.start()
        t.join()
    assert other == [False]


def test_paused_gui_job_lets_the_pc_sleep(calls):
    pytest.importorskip("PySide6")
    from filesync.gui.worker import Job

    job = Job(lambda conn, j: None)
    seen = []
    job.paused.connect(lambda on: seen.append((on, power.keeping_awake())), )
    with power.keep_awake():
        job.request_pause()
        threading.Timer(0.3, job.resume).start()
        job.report("file", 1, 2)  # waits here until resumed
        assert power.keeping_awake()
    assert seen == [(True, True), (False, True)]
    assert calls == [AWAKE, NORMAL, AWAKE, NORMAL]


@pytest.mark.skipif(os.name != "nt", reason="Windows API")
def test_real_api_call_succeeds(caplog):
    with power.keep_awake():
        assert power.keeping_awake()
    assert not power.keeping_awake()
    assert "failed" not in caplog.text
