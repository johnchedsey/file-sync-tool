"""Shared fixtures.

Every engine call in the tests goes through ``Env.run``, ``Env.preview`` or
``Env.source_unchanged()``. Each one snapshots the entire source tree (paths,
sizes, mtimes, attributes, SHA-256) before the call and asserts it is
byte-for-byte unchanged afterwards.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sqlite3
import time
from collections import namedtuple

import pytest

from filesync import config as config_mod
from filesync import db, engine, winfs
from filesync.config import AppConfig, FolderPair

T0 = 1_700_000_000  # fixed base mtime (seconds)


def make(root: str, rel: str, content: bytes | str = b"data", mtime: float | None = None, attrs: int = 0) -> str:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if isinstance(content, str):
        content = content.encode()
    with open(p, "wb") as f:
        f.write(content)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    if attrs:
        set_attrs_for_test(p, attrs)
    return p


def set_attrs_for_test(path: str, attrs: int) -> None:
    """Test setup helper only. The product never sets attributes on a source."""
    import ctypes

    ctypes.windll.kernel32.SetFileAttributesW(winfs.long_path(path), attrs)


def snapshot(root: str) -> dict:
    snap: dict = {}
    root = winfs.long_path(root)
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: snap.setdefault("__errors__", []).append(str(e.filename))):
        for d in dirnames:
            p = os.path.join(dirpath, d)
            st = os.stat(p, follow_symlinks=False)
            snap[("D", os.path.relpath(p, root))] = (st.st_mtime_ns, getattr(st, "st_file_attributes", 0))
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            st = os.stat(p, follow_symlinks=False)
            try:
                with open(p, "rb") as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
            except PermissionError:
                digest = "unreadable"
            snap[("F", os.path.relpath(p, root))] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, getattr(st, "st_file_attributes", 0), digest)
    return snap


class Env:
    def __init__(self, tmp_path):
        self.base = str(tmp_path)
        self.src = os.path.join(self.base, "source")
        self.dst = os.path.join(self.base, "backup")
        os.makedirs(self.src)
        os.makedirs(self.dst)
        self.pair = FolderPair(name="music", source=self.src, backup=self.dst)
        self.cfg = AppConfig(pairs=[self.pair])
        self.cfg.settings.reserve_min_gb = 0
        self.cfg.settings.reserve_percent = 0
        config_mod.save(self.cfg)
        self.conn: sqlite3.Connection = db.connect()

    @contextlib.contextmanager
    def source_unchanged(self):
        before = snapshot(self.src)
        yield
        after = snapshot(self.src)
        assert after == before, "SOURCE WAS MODIFIED"

    def run(self, **kw):
        with self.source_unchanged():
            return engine.run(self.pair, self.cfg, self.conn, **kw)

    def preview(self):
        with self.source_unchanged():
            return engine.preview(self.pair, self.cfg, self.conn)

    def s(self, rel, content=b"data", mtime=T0, attrs=0):
        return make(self.src, rel, content, mtime, attrs)

    def d(self, rel, content=b"data", mtime=T0, attrs=0):
        return make(self.dst, rel, content, mtime, attrs)

    def read_dst(self, rel) -> bytes:
        with open(os.path.join(self.dst, rel), "rb") as f:
            return f.read()

    def dst_files(self) -> set[str]:
        out = set()
        for dp, dns, fns in os.walk(self.dst):
            rel_dp = os.path.relpath(dp, self.dst)
            if rel_dp.split(os.sep)[0] == "_SyncTrash":
                continue
            for fn in fns:
                rel = os.path.normpath(os.path.join(rel_dp, fn))
                if rel != ".filesync-id":
                    out.add(rel)
        return out


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "_home"
    home.mkdir()
    monkeypatch.setenv("FILESYNC_HOME", str(home))
    # no real waiting in retry loops
    monkeypatch.setattr("filesync.source.RETRY_DELAYS", (0, 0, 0))
    monkeypatch.setattr("filesync.dest.RETRY_DELAYS", (0, 0, 0))


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.conn.close()
    # make sure nothing is left read-only/denied so tmp cleanup works
    for dp, dns, fns in os.walk(e.base):
        for n in fns:
            set_attrs_for_test(os.path.join(dp, n), 0x80)


Usage = namedtuple("Usage", "total used free")


def fake_usage(total_gb: float, free_gb: float):
    gb = 1024**3

    def _u(_path):
        return Usage(int(total_gb * gb), int((total_gb - free_gb) * gb), int(free_gb * gb))

    return _u
