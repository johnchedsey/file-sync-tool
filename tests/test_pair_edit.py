"""Changing an existing pair's source or backup folder (engine.check_folder_change / apply_folder_change)."""

import os
import shutil

import pytest

from conftest import make, snapshot

from filesync import engine, history, safety
from filesync.config import FolderPair
from filesync.dest import DestWriter
from filesync.quarantine import QuarantineStore


def _synced_with_quarantine(env):
    env.s("keep.jpg", b"K")
    env.s("gone.jpg", b"G")
    assert env.run().status == history.OK
    os.remove(os.path.join(env.src, "gone.jpg"))
    assert env.run().status == history.OK
    assert env.pair.backup_id is not None


def _change(env, source, backup):
    with env.source_unchanged():
        return engine.check_folder_change(env.pair, source, backup, env.cfg, env.conn)


def test_check_folder_change_writes_nothing(env):
    _synced_with_quarantine(env)
    other = os.path.join(env.base, "other-backup")
    os.makedirs(other)
    before = snapshot(env.dst), snapshot(other)
    _change(env, env.src, other)
    assert (snapshot(env.dst), snapshot(other)) == before


def test_same_backup_under_new_path_keeps_identity_and_quarantine(env):
    """Like a drive-letter change: the folder at the new path has this pair's marker."""
    _synced_with_quarantine(env)
    moved = os.path.join(env.base, "backup-moved")
    shutil.copytree(env.dst, moved)
    old_id, old_backup_id = env.pair.id, env.pair.backup_id

    ch = _change(env, env.src, moved)
    assert ch.backup_changed and not ch.source_changed
    assert ch.same_backup and not ch.new_backup
    engine.apply_folder_change(env.pair, ch)
    assert env.pair.backup == moved
    assert (env.pair.id, env.pair.backup_id) == (old_id, old_backup_id)

    out = env.run()
    assert out.status == history.OK, out.message
    assert out.preview.plan.is_empty
    held = QuarantineStore(env.conn, env.pair.id, DestWriter(moved, [env.src])).items()
    assert [q.original_rel for q in held] == ["gone.jpg"]
    assert os.path.exists(os.path.join(moved, held[0].quarantine_rel))


def test_different_backup_starts_a_new_backup(env):
    _synced_with_quarantine(env)
    fresh = os.path.join(env.base, "new-drive", "Backup")  # does not exist yet
    old_id = env.pair.id

    ch = _change(env, env.src, fresh)
    assert ch.new_backup and not ch.backup_exists
    assert (ch.held_files, ch.held_bytes) == (1, 1)
    notes = " ".join(ch.notes())
    assert "1 files" in notes and "_SyncTrash" in notes and "doesn't exist yet" in notes
    engine.apply_folder_change(env.pair, ch)
    assert env.pair.id != old_id and env.pair.backup_id is None

    pr = env.preview()  # the folder doesn't exist yet: planned as an empty backup, not created
    assert pr.error is None and pr.backup_created
    assert pr.plan.summary()["files"]["new"][0] == 1
    assert not os.path.exists(fresh)

    out = env.run()
    assert out.status == history.OK, out.message
    assert os.path.exists(os.path.join(fresh, "keep.jpg"))
    assert env.pair.backup_id is not None
    with open(os.path.join(fresh, ".filesync-id"), "rb") as f:
        assert f.read().decode() == env.pair.backup_id
    # The old backup and its quarantine are left exactly as they were.
    assert os.path.exists(os.path.join(env.dst, "keep.jpg"))
    assert QuarantineStore(env.conn, old_id, DestWriter(env.dst, [env.src])).held_totals() == (1, 1)


def test_backup_with_another_marker_is_not_the_same_backup(env):
    _synced_with_quarantine(env)
    foreign = os.path.join(env.base, "foreign")
    make(foreign, ".filesync-id", b"somebody-else")
    ch = _change(env, env.src, foreign)
    assert ch.new_backup


def test_new_source_on_another_drive_updates_recorded_identity(env):
    _synced_with_quarantine(env)
    env.pair.source_volume_serial = 0x12345678  # pretend it was set up on another drive
    new_src = os.path.join(env.base, "source2")
    make(new_src, "keep.jpg", b"K")

    ch = _change(env, new_src, env.dst)
    assert ch.source_changed and not ch.backup_changed
    assert ch.other_source_drive
    assert any("compares the new source" in n for n in ch.notes())
    engine.apply_folder_change(env.pair, ch)
    assert env.pair.source == new_src
    assert env.pair.source_volume_serial == ch.source_volume.serial != 0x12345678

    out = engine.run(env.pair, env.cfg, env.conn)
    assert out.status == history.OK, out.message


def test_unchanged_folders_are_not_a_change(env):
    _synced_with_quarantine(env)
    ch = _change(env, env.src.upper() + "\\", env.dst)
    assert not ch.changed


@pytest.mark.parametrize("backup_rel", ["backup", os.path.join("backup", "inner")])
def test_backup_overlapping_another_pairs_backup_refused(env, backup_rel):
    other_src = os.path.join(env.base, "photos")
    os.makedirs(other_src)
    other = FolderPair(name="photos", source=other_src, backup=os.path.join(env.base, "photos-backup"))
    env.cfg.pairs.append(other)
    with pytest.raises(safety.SafetyError):
        engine.check_folder_change(other, other_src, os.path.join(env.base, backup_rel), env.cfg, env.conn)
    with pytest.raises(safety.SafetyError):
        safety.check_pair_against_all(
            FolderPair(name="new", source=other_src, backup=os.path.join(env.base, backup_rel)), [env.pair]
        )


def test_backup_inside_source_still_refused(env):
    with pytest.raises(safety.SafetyError):
        engine.check_folder_change(env.pair, env.src, os.path.join(env.src, "bk"), env.cfg, env.conn)
