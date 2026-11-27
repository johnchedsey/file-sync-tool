"""Preview of a pair whose backup folder doesn't exist yet (the first sync creates it)."""

import os

from conftest import make

from filesync import engine, history, winfs


def _point_at(env, backup):
    env.pair.backup = backup
    env.dst = backup


def test_preview_of_new_pair_with_missing_backup_plans_full_copy(env):
    env.s("a.jpg", b"A")
    env.s("Album/b.jpg", b"BB")
    _point_at(env, os.path.join(env.base, "not-yet", "Backup"))

    pr = env.preview()
    assert pr.error is None, pr.error and pr.error.message
    assert pr.backup_created
    assert pr.plan.summary()["files"]["new"] == [2, 3]
    assert pr.space is not None and not pr.blocking
    assert not os.path.exists(os.path.join(env.base, "not-yet"))  # preview writes nothing


def test_staged_sync_after_preview_creates_backup(env):
    env.s("a.jpg", b"A")
    _point_at(env, os.path.join(env.base, "not-yet", "Backup"))
    sig = env.preview().plan.signature()

    assert env.run(phase="clear", expected_summary=sig).status == history.OK
    out = env.run(phase="write", expected_summary=sig)
    assert out.status == history.OK, out.message
    assert env.dst_files() == {"a.jpg"}
    assert os.path.exists(os.path.join(env.dst, ".filesync-id"))
    assert not env.preview().backup_created


def test_missing_backup_of_synced_pair_still_aborts(env):
    env.s("a.jpg", b"A")
    assert env.run().status == history.OK
    _point_at(env, os.path.join(env.base, "gone"))
    pr = env.preview()
    assert pr.error is not None and pr.error.code == "backup_missing"
    assert env.run().status == history.ABORTED


def test_missing_drive_is_not_treated_as_new_backup(env, monkeypatch):
    env.s("a.jpg", b"A")
    _point_at(env, os.path.join(env.base, "not-yet"))
    monkeypatch.setattr(winfs, "existing_ancestor", lambda path: None)  # as if the drive isn't connected
    pr = env.preview()
    assert pr.error is not None and pr.error.code == "backup_missing"


def test_backup_path_under_a_file_is_refused(env):
    env.s("a.jpg", b"A")
    make(env.base, "afile.txt", b"x")
    _point_at(env, os.path.join(env.base, "afile.txt"))
    assert env.preview().error.code == "backup_not_folder"
    _point_at(env, os.path.join(env.base, "afile.txt", "Backup"))
    assert env.preview().error.code == "backup_missing"
    assert not os.path.isdir(os.path.join(env.base, "afile.txt"))


def test_existing_ancestor(tmp_path):
    make(str(tmp_path), "f.txt", b"x")
    assert winfs.existing_ancestor(str(tmp_path / "a" / "b")) == str(tmp_path)
    assert winfs.existing_ancestor(str(tmp_path)) == str(tmp_path)
    assert winfs.existing_ancestor(str(tmp_path / "f.txt" / "x")) is None
