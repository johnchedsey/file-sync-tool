"""Interrupted and failing operations leave the backup and the quarantine manifest consistent
(findings 8, 9, 10 and 14)."""

from __future__ import annotations

import json
import os
import threading

from conftest import T0

from filesync import history
from filesync.dest import DestWriter
from filesync.quarantine import MANIFEST, QuarantineStore


def _held(env) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in env.conn.execute(
        "SELECT original_rel, status FROM quarantine WHERE status != 'deleted' ORDER BY id")]


def _trash_files(env) -> list[str]:
    out = []
    trash = os.path.join(env.dst, "_SyncTrash")
    for dp, _, fns in os.walk(trash):
        out += [os.path.relpath(os.path.join(dp, f), trash) for f in fns if f != "manifest.json"]
    return out


# ---------------------------------------------------------------- finding 8


def test_failed_update_commit_puts_the_old_version_back(env, monkeypatch):
    env.s("song.mp3", b"version one")
    env.run()
    env.s("song.mp3", b"version two!", mtime=T0 + 100)

    def refuse(self, staged):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(DestWriter, "commit", refuse)
    out = env.run()
    assert out.status == history.ERRORS
    assert [rel for rel, _ in out.result.failed] == ["song.mp3"]
    assert env.read_dst("song.mp3") == b"version one"  # no hole in the backup
    assert _held(env) == []  # and no quarantine entry for a file that was never replaced
    assert _trash_files(env) == []
    assert not any(f.endswith(".filesync-tmp") for f in os.listdir(env.dst))


# ---------------------------------------------------------------- finding 9


def test_cancel_still_writes_the_manifest(env):
    for n in ("a.mp3", "b.mp3", "c.mp3"):
        env.s(n)
    env.run()
    for n in ("b.mp3", "c.mp3"):
        os.remove(os.path.join(env.src, n))
    cancel = threading.Event()

    def progress(msg, step, total):
        if step == 2:  # after the first quarantine
            cancel.set()

    out = env.run(progress=progress, cancel=cancel)
    assert out.status == history.ABORTED and out.result.done["quarantined"] == 1
    with open(os.path.join(env.dst, MANIFEST), encoding="utf-8") as f:
        manifest = json.load(f)
    assert [i["original_rel"] for i in manifest["held"]] == ["b.mp3"]


# ---------------------------------------------------------------- finding 10


class Crash(BaseException):
    """The process dies: no exception handler runs."""


def test_crash_between_move_and_manifest_row_is_recovered(env, monkeypatch):
    env.s("a.mp3")
    env.s("gone.mp3", b"precious")
    env.run()
    os.remove(os.path.join(env.src, "gone.mp3"))
    real_move = DestWriter.move

    def move_then_die(self, a, b):
        real_move(self, a, b)
        raise Crash

    monkeypatch.setattr(DestWriter, "move", move_then_die)
    try:
        env.run()
    except Crash:
        pass
    monkeypatch.setattr(DestWriter, "move", real_move)
    assert len(_trash_files(env)) == 1  # the file did move

    # The next run (or opening the quarantine) finds the record; nothing is orphaned.
    out = env.run()
    assert out.status == history.OK
    assert _held(env) == [("gone.mp3", "held")]
    store = QuarantineStore(env.conn, env.pair.id, DestWriter(env.dst, [env.src]))
    assert [i.original_rel for i in store.items()] == ["gone.mp3"]


def test_pending_row_for_a_move_that_never_happened_is_dropped(env):
    env.s("a.mp3")
    env.run()
    store = QuarantineStore(env.conn, env.pair.id, DestWriter(env.dst, [env.src]))
    env.conn.execute(
        "INSERT INTO quarantine(pair_id, run_id, original_rel, quarantine_rel, reason, size, mtime_ns, quarantined_at, status)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (env.pair.id, 1, "a.mp3", "_SyncTrash\\2026-12-20\\run-1\\a.mp3", "deleted from source", 4, 0,
         "2026-12-20T00:00:00", "pending"),
    )
    env.conn.commit()
    assert store.reconcile_pending() == 1
    assert _held(env) == []
    assert env.read_dst("a.mp3") == b"data"


# ---------------------------------------------------------------- finding 14


def _age_quarantine(env, days=30):
    env.conn.execute("UPDATE quarantine SET quarantined_at=datetime('now', ?)", (f"-{days} days",))
    env.conn.commit()


def test_auto_purge_skipped_when_cancelled_or_in_the_clear_step(env):
    for n in ("a.mp3", "b.mp3", "c.mp3"):
        env.s(n)
    env.run()
    os.remove(os.path.join(env.src, "b.mp3"))
    env.run()
    _age_quarantine(env)
    env.cfg.settings.auto_purge_days = 7
    os.remove(os.path.join(env.src, "c.mp3"))

    cancel = threading.Event()
    cancel.set()
    out = env.run(cancel=cancel)
    assert out.status == history.ABORTED
    assert ("b.mp3", "held") in _held(env)

    out = env.run(phase="clear")
    assert out.status == history.OK
    assert ("b.mp3", "held") in _held(env)

    out = env.run(phase="write")
    assert out.status == history.OK
    assert ("b.mp3", "held") not in _held(env)  # purged at the end of the sync
    assert ("c.mp3", "held") in _held(env)  # too recent
