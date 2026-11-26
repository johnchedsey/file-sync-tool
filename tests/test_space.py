"""Disk-space estimate, warning levels and multi-pair aggregation."""

import os

import pytest
from conftest import fake_usage

from filesync import engine, space, winfs
from filesync.config import FolderPair, Settings

GB = 1024**3


def _need(dst, needed, largest=0, big=()):
    return space.SpaceNeed(dst, needed, largest or needed, list(big))


def test_levels(monkeypatch, tmp_path):
    s = Settings(reserve_percent=10, reserve_min_gb=50)
    monkeypatch.setattr(space.shutil, "disk_usage", fake_usage(1000, 200))
    assert space.check([_need(str(tmp_path), 10 * GB, 1 * GB)], s).level == space.GREEN
    # leaves 200-120=80 GB < reserve of 100 GB (10% of 1000)
    assert space.check([_need(str(tmp_path), 120 * GB, 1 * GB)], s).level == space.AMBER
    r = space.check([_need(str(tmp_path), 199 * GB, 5 * GB)], s)  # peak 204 > 200 free
    assert r.level == space.RED and r.blocking and "Short by" in r.messages[0]


def test_needed_counts_new_and_updated_but_not_moves_or_quarantine(env):
    from conftest import T0

    env.s("new.bin", b"n" * 1000)
    env.s("upd.bin", b"u" * 300, mtime=T0 + 100)
    env.d("upd.bin", b"o" * 50)
    env.d("del.bin", b"d" * 5000)
    pr = env.preview()
    assert pr.space_need.needed == 1300
    assert pr.space_need.largest == 1000


def test_blocking_space_aborts_scheduled_run_before_copying(env, monkeypatch):
    env.s("big.bin", b"x" * 10)
    monkeypatch.setattr(space.shutil, "disk_usage", fake_usage(1, 0))
    out = env.run()
    assert out.status == "aborted" and "Not enough space" in out.message
    assert env.dst_files() == set()


def test_fat32_big_file_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(space.shutil, "disk_usage", fake_usage(10000, 9000))
    monkeypatch.setattr(space.winfs, "volume_info", lambda p: winfs.VolumeInfo("E:\\", 1, "USB", "FAT32"))
    r = space.check([_need(str(tmp_path), 5 * GB, 5 * GB, ["movie.mkv"])], Settings(reserve_min_gb=0))
    assert r.level == space.RED and "FAT32" in r.messages[0]


def test_pairs_sharing_a_drive_are_added_together(env, monkeypatch):
    env.s("a.bin", b"a" * 600)
    src2 = os.path.join(env.base, "photos")
    dst2 = os.path.join(env.base, "backup2")
    os.makedirs(dst2)
    from conftest import make

    make(src2, "p.bin", b"p" * 600)
    env.cfg.pairs.append(FolderPair(name="photos", source=src2, backup=dst2))
    usage = fake_usage(1, 0)

    def u(path):
        x = usage(path)
        return type(x)(x.total, x.total - 1000, 1000)  # 1000 bytes free

    monkeypatch.setattr(space.shutil, "disk_usage", u)
    with env.source_unchanged():
        results = engine.preview_all(env.cfg, env.conn)
    assert len(results) == 2
    for r in results:
        assert r.space.needed == 1200
        assert r.space.level == space.RED  # each fits alone (600 < 1000), together they don't
        assert "2 folder pairs" in r.space.messages[0]
