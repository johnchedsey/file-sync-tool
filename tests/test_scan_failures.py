"""Folder listings that fail part-way, on either side (CLAUDE.md rules 3, 5 and 6)."""

from __future__ import annotations

import errno
import os
import types

import pytest
from conftest import T0, snapshot

from filesync import history, scanner, winfs
from filesync.planner import build_plan
from filesync.scanner import R_ERROR, FileEntry, ScanResult, Skipped


class _PartialListing:
    """A scandir iterator that yields ``n`` entries, then fails like a dropped USB link."""

    def __init__(self, real, n: int):
        self._real, self._n = real, n

    def __iter__(self):
        return self

    def __next__(self):
        if self._n <= 0:
            raise OSError(errno.EIO, "simulated listing failure")
        self._n -= 1
        return next(self._real)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._real.close()


def fail_listing(monkeypatch, folder: str, after: int = 1) -> None:
    """Make the scanner's listing of ``folder`` fail after ``after`` entries.

    Only the scanner module sees the fake, so the test's own snapshots still list normally.
    """
    target = os.path.normcase(winfs.long_path(folder))
    real_scandir = os.scandir

    def scandir(path):
        it = real_scandir(path)
        return _PartialListing(it, after) if os.path.normcase(path) == target else it

    proxy = types.ModuleType("os_proxy")
    proxy.__getattr__ = lambda name: getattr(os, name)  # type: ignore[method-assign]
    proxy.scandir = scandir
    monkeypatch.setattr(scanner, "os", proxy)


def _entry(rel: str, size: int = 4) -> FileEntry:
    return FileEntry(rel, size, T0 * 10**9, 0)


# ---------------------------------------------------------------- finding 1: source root


def test_root_skip_protects_every_backup_file():
    """Backstop: a skipped root folder (rel "" or ".") protects everything below it."""
    for root_rel in (".", ""):
        src = ScanResult(root="S", files={"a.mp3": _entry("a.mp3")}, skipped=[Skipped(root_rel, R_ERROR, True)])
        dst = ScanResult(root="D", files={k: _entry(k) for k in ("a.mp3", "b.mp3", "c.mp3")}, dirs={"sub": "sub"})
        plan = build_plan(src, dst)
        assert plan.quarantines == []
        assert sorted(p.rel for p in plan.protected) == ["b.mp3", "c.mp3"]
        assert plan.rmdirs == []


def test_source_root_listing_failure_aborts(env, monkeypatch):
    for n in ("a.mp3", "b.mp3", "c.mp3"):
        env.s(n)
    assert env.run().status == history.OK
    backup_before = snapshot(env.dst)

    fail_listing(monkeypatch, env.src, after=1)
    pr = env.preview()
    assert pr.error is not None and pr.error.code == "scan_failed"
    out = env.run()
    assert out.status == history.ABORTED
    assert snapshot(env.dst) == backup_before


def test_source_subfolder_listing_failure_protects_that_folder(env, monkeypatch):
    for n in ("Album\\1.mp3", "Album\\2.mp3", "x.mp3"):
        env.s(n)
    assert env.run().status == history.OK

    fail_listing(monkeypatch, os.path.join(env.src, "Album"), after=1)
    out = env.run()
    assert out.status == history.WARNINGS
    assert env.dst_files() == {"Album\\1.mp3", "Album\\2.mp3", "x.mp3"}
    assert out.result.done["quarantined"] == 0


# ---------------------------------------------------------------- finding 2: backup side


def test_unreadable_backup_location_is_not_overwritten(env, monkeypatch):
    """A source file whose backup copy couldn't be listed is reported, never copied over it."""
    env.s("Album\\1.mp3", b"new one", mtime=T0 + 100)
    env.s("Album\\2.mp3", b"new two", mtime=T0 + 100)
    env.s("x.mp3")
    env.run()
    # the backup holds older versions of both album files
    env.d("Album\\1.mp3", b"old one")
    env.d("Album\\2.mp3", b"old two")

    fail_listing(monkeypatch, os.path.join(env.dst, "Album"), after=1)  # lists 1.mp3, then fails
    pr = env.preview()
    plan = pr.plan
    assert plan is not None
    assert [u.entry.rel for u in plan.updates] == ["Album\\1.mp3"]
    assert plan.copies == []
    assert [b.rel for b in plan.blocked] == ["Album\\2.mp3"]
    assert plan.summary()["files"]["blocked"] == [1, len(b"new two")]

    out = env.run()
    assert out.status == history.WARNINGS
    assert "backup" in out.message and "couldn't be read" in out.message
    assert env.read_dst("Album\\2.mp3") == b"old two"  # untouched, not overwritten
    assert env.read_dst("Album\\1.mp3") == b"new one"  # the readable one was updated normally


def test_backup_root_listing_failure_aborts(env, monkeypatch):
    for n in ("a.mp3", "b.mp3"):
        env.s(n)
    env.run()
    backup_before = snapshot(env.dst)
    fail_listing(monkeypatch, env.dst, after=1)
    out = env.run()
    assert out.status == history.ABORTED
    assert snapshot(env.dst) == backup_before


def test_blocked_files_not_moved_into_unreadable_backup_folder(env, monkeypatch):
    """Move detection mustn't target a backup folder that couldn't be listed either."""
    env.s("old\\song.mp3", b"tune")
    env.s("Album\\keep.mp3")
    env.run()
    # the user moves the song into the album folder (test setup, outside any engine call)
    os.replace(os.path.join(env.src, "old", "song.mp3"), os.path.join(env.src, "Album", "song.mp3"))
    fail_listing(monkeypatch, os.path.join(env.dst, "Album"), after=0)
    pr = env.preview()
    assert pr.plan.moves == [] and pr.plan.copies == []
    assert sorted(b.rel for b in pr.plan.blocked) == ["Album\\keep.mp3", "Album\\song.mp3"]
