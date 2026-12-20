"""Run history robustness: odd pair names, log failures and runs that never finished."""

from __future__ import annotations

import logging
import os

import pytest

from filesync import cli, history
from filesync import config as config_mod
from filesync.lock import PairLock

# ---------------------------------------------------------------- finding 3: pair names


@pytest.mark.parametrize("name", ["Photos?", "a/b", "c:d", 'x*<>|"', "trailing. ", "tab\tname", "...", "CON"])
def test_pair_name_with_invalid_filename_characters_still_runs(env, name):
    """Names from an existing config.json are never validated, so the run log must cope with them."""
    env.pair.name = name
    env.s("a.jpg")
    out = env.run()
    assert out.status == history.OK
    rec = history.last_run(env.conn, env.pair.id)
    assert rec.status == history.OK
    logs = os.path.join(os.environ["FILESYNC_HOME"], "logs")
    assert os.path.dirname(rec.log_path) == logs  # no subfolder from "/" or "\"
    assert os.path.isfile(rec.log_path)
    assert ":" not in os.path.basename(rec.log_path)  # no NTFS alternate data stream
    assert os.listdir(logs) == [os.path.basename(rec.log_path)]


def test_run_log_failure_ends_the_run_row(env, monkeypatch):
    env.s("a.jpg")

    def refuse(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(logging, "FileHandler", refuse)
    out = env.run()
    assert out.status == history.ERRORS
    assert "run log" in out.message
    rows = env.conn.execute("SELECT status FROM runs").fetchall()
    assert [r[0] for r in rows] == [history.ERRORS]
    assert env.dst_files() == set()  # nothing was synced without a log


@pytest.mark.parametrize("name, ok", [
    ("Photos", True), ("My Photos (2024)", True), ("Música & Fotos", True),
    ("Photos?", False), ("a/b", False), ("a\\b", False), ("c:d", False), ("x*", False), ("<x>", False),
    ('"q"', False), ("p|q", False), ("tab\tname", False), ("", False), ("   ", False), ("name.", False),
])
def test_pair_name_validation(name, ok):
    assert (config_mod.pair_name_problem(name) is None) is ok


def test_cli_pair_add_rejects_invalid_name(tmp_path, capsys):
    src, dst = tmp_path / "s", tmp_path / "d"
    src.mkdir()
    assert cli.main(["pair", "add", "Photos?", str(src), str(dst)]) == 2
    assert "Photos?" in capsys.readouterr().out
    assert config_mod.load().pairs == []


def test_existing_config_with_odd_name_still_loads(env):
    env.pair.name = "Photos?"
    config_mod.save(env.cfg)
    assert config_mod.load().pairs[0].name == "Photos?"


# ---------------------------------------------------------------- finding 4: killed runs


def _stale_row(conn, pair_id: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs(pair_id, pair_name, kind, trigger, started, status) VALUES (?,?,?,?,?,?)",
        (pair_id, "music", "run", "scheduled", "2026-12-01T02:00:00", history.RUNNING),
    )
    conn.commit()
    return int(cur.lastrowid)


def _status(conn, run_id: int) -> tuple[str, str | None, str | None]:
    r = conn.execute("SELECT status, message, finished FROM runs WHERE id=?", (run_id,)).fetchone()
    return r[0], r[1], r[2]


def test_running_row_without_lock_is_marked_interrupted(env):
    rid = _stale_row(env.conn, env.pair.id)
    assert history.reconcile_interrupted(env.conn) == 1
    status, message, finished = _status(env.conn, rid)
    assert status == history.ABORTED
    assert message.startswith("Interrupted")
    assert finished is not None


def test_running_row_with_lock_held_stays_running(env):
    rid = _stale_row(env.conn, env.pair.id)
    with PairLock(env.pair.id):
        assert history.reconcile_interrupted(env.conn) == 0
    assert _status(env.conn, rid)[0] == history.RUNNING


def test_next_run_of_the_pair_closes_its_stale_row(env):
    rid = _stale_row(env.conn, env.pair.id)
    env.s("a.jpg")
    assert env.run().status == history.OK
    assert _status(env.conn, rid)[0] == history.ABORTED


def test_a_live_run_is_never_reconciled(env):
    """The run row only exists while the pair lock is held, so another process polling the
    history (the tray) can't mistake a run that's starting up for an interrupted one."""
    env.s("a.jpg")
    seen = []

    def progress(msg, done, total):
        seen.append(history.reconcile_interrupted(env.conn))

    assert env.run(progress=progress).status == history.OK
    assert seen and set(seen) == {0}


def test_already_running_is_recorded_without_touching_the_live_row(env):
    env.s("a.jpg")
    live = _stale_row(env.conn, env.pair.id)
    with PairLock(env.pair.id):
        out = env.run()
    assert out.status == history.ABORTED and "already running" in out.message
    assert _status(env.conn, live)[0] == history.RUNNING
