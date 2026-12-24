"""Echo behaviour end to end: copy, update, move, quarantine, folders, preview."""

import os

from conftest import T0, snapshot

from filesync import history, winfs
from filesync.quarantine import QuarantineStore
from filesync.dest import DestWriter
from filesync.planner import Q_DELETED, Q_REPLACED


def store(env):
    return QuarantineStore(env.conn, env.pair.id, DestWriter(env.dst, [env.src]))


def test_first_sync_copies_everything_and_second_is_noop(env):
    env.s("Artist/Album/01.mp3", b"a" * 1000)
    env.s("Artist/Album/02.mp3", b"b" * 2000)
    env.s("Photos/2024/img.jpg", b"jpg")
    os.makedirs(os.path.join(env.src, "Empty Folder"))

    out = env.run()
    assert out.status == history.OK, out.message
    assert env.dst_files() == {
        os.path.join("Artist", "Album", "01.mp3"),
        os.path.join("Artist", "Album", "02.mp3"),
        os.path.join("Photos", "2024", "img.jpg"),
    }
    assert os.path.isdir(os.path.join(env.dst, "Empty Folder"))
    assert os.stat(os.path.join(env.dst, "Artist/Album/01.mp3")).st_mtime == T0
    assert os.path.exists(os.path.join(env.dst, ".filesync-id"))

    pr = env.preview()
    assert pr.plan.is_empty
    assert pr.plan.summary()["files"]["unchanged"] == [3, 3003]


def test_changed_file_updates_and_old_version_is_quarantined(env):
    env.s("song.mp3", b"old")
    env.run()
    env.s("song.mp3", b"new version", mtime=T0 + 100)

    out = env.run()
    assert out.status == history.OK
    assert env.read_dst("song.mp3") == b"new version"
    held = store(env).items()
    assert len(held) == 1 and held[0].reason == Q_REPLACED
    with open(os.path.join(env.dst, held[0].quarantine_rel), "rb") as f:
        assert f.read() == b"old"


def test_deleted_from_source_goes_to_quarantine_not_deleted(env):
    env.s("keep.jpg")
    env.s("gone.jpg", b"precious")
    env.run()
    os.remove(os.path.join(env.src, "gone.jpg"))

    out = env.run()
    assert out.result.done["quarantined"] == 1
    assert "gone.jpg" not in env.dst_files()
    [item] = store(env).items()
    assert item.reason == Q_DELETED and item.original_rel == "gone.jpg"
    assert item.quarantine_rel.startswith("_SyncTrash")
    qpath = os.path.join(env.dst, item.quarantine_rel)
    assert open(qpath, "rb").read() == b"precious"
    # trash is hidden and has a manifest
    assert winfs.get_attributes(os.path.join(env.dst, "_SyncTrash")) & winfs.FILE_ATTRIBUTE_HIDDEN
    assert os.path.exists(os.path.join(env.dst, "_SyncTrash", "manifest.json"))
    # quarantine is invisible to the next sync
    assert env.preview().plan.is_empty


def test_quarantine_delete_and_export(env, tmp_path):
    env.s("a.jpg", b"A")
    env.s("b.jpg", b"B")
    env.run()
    os.remove(os.path.join(env.src, "a.jpg"))
    os.remove(os.path.join(env.src, "b.jpg"))
    env.s("c.jpg")  # keep source non-empty
    env.run()
    st = store(env)
    items = {i.original_rel: i for i in st.items()}

    with env.source_unchanged():
        written = st.export([items["a.jpg"].id], str(tmp_path / "recovered"), [env.src]).written
    assert open(written[0], "rb").read() == b"A"

    res = st.delete([items["b.jpg"].id])
    assert (res.count, res.bytes, res.failures) == (1, 1, [])
    assert not os.path.exists(os.path.join(env.dst, items["b.jpg"].quarantine_rel))
    assert [i.original_rel for i in st.items()] == ["a.jpg"]


def test_export_refuses_target_inside_source(env):
    env.s("a.jpg", b"AAA")
    env.run()
    os.remove(os.path.join(env.src, "a.jpg"))
    env.s("b.jpg", b"B")
    env.run()
    st = store(env)
    import pytest
    from filesync.dest import PathGuardError

    with pytest.raises(PathGuardError):
        st.export([st.items()[0].id], os.path.join(env.src, "restored"), [env.src])


def test_rename_and_move_are_detected(env):
    env.s("Photos/IMG_001.jpg", b"x" * 5000)
    env.s("Photos/IMG_002.jpg", b"y" * 5000, mtime=T0 + 10)
    env.run()
    os.makedirs(os.path.join(env.src, "Photos/Paris"))
    os.rename(os.path.join(env.src, "Photos/IMG_001.jpg"), os.path.join(env.src, "Photos/Paris/IMG_001.jpg"))
    os.rename(os.path.join(env.src, "Photos/IMG_002.jpg"), os.path.join(env.src, "Photos/Eiffel.jpg"))

    pr = env.preview()
    assert len(pr.plan.moves) == 2 and not pr.plan.copies and not pr.plan.quarantines
    out = env.run()
    assert out.result.done["moved"] == 2
    assert env.dst_files() == {os.path.join("Photos", "Paris", "IMG_001.jpg"), os.path.join("Photos", "Eiffel.jpg")}
    assert store(env).items() == []


def test_same_size_different_content_is_not_a_move(env):
    env.s("a.bin", b"1" * 100)
    env.run()
    os.remove(os.path.join(env.src, "a.bin"))
    env.s("b.bin", b"2" * 100)  # same size and mtime, different bytes
    pr = env.preview()
    assert not pr.plan.moves and len(pr.plan.copies) == 1 and len(pr.plan.quarantines) == 1


def test_mtime_within_two_seconds_is_unchanged(env):
    env.s("a.flac", b"z")
    env.d("a.flac", b"z", mtime=T0 + 1.5)
    pr = env.preview()
    assert pr.plan.unchanged_files == 1 and not pr.plan.updates


def test_attribute_only_change_does_not_recopy(env):
    p = env.s("a.jpg", b"img")
    env.run()
    from conftest import set_attrs_for_test

    set_attrs_for_test(p, winfs.FILE_ATTRIBUTE_READONLY)
    pr = env.preview()
    assert len(pr.plan.attrs) == 1 and not pr.plan.updates
    env.run()
    assert winfs.get_attributes(os.path.join(env.dst, "a.jpg")) & winfs.FILE_ATTRIBUTE_READONLY


def test_removed_folders_are_cleaned_but_folders_with_excluded_files_kept(env):
    env.s("keep/a.mp3")
    env.s("old/b.mp3")
    env.s("old2/c.mp3")
    env.run()
    env.d("old2/Thumbs.db", b"junk")  # excluded file left behind in backup
    import shutil

    shutil.rmtree(os.path.join(env.src, "old"))
    shutil.rmtree(os.path.join(env.src, "old2"))
    out = env.run()
    assert not os.path.exists(os.path.join(env.dst, "old"))
    assert os.path.exists(os.path.join(env.dst, "old2", "Thumbs.db"))
    assert out.result.kept_dirs == ["old2"]


def test_file_replaced_by_folder_and_back(env):
    env.s("X", b"file")
    env.s("other.txt")
    env.run()
    os.remove(os.path.join(env.src, "X"))
    env.s("X/inner.txt", b"inner")
    out = env.run()
    assert out.status == history.OK, out.message
    assert env.read_dst(os.path.join("X", "inner.txt")) == b"inner"


def test_preview_changes_nothing_on_either_side(env):
    env.s("new.jpg", b"NNNN")
    env.s("changed.jpg", b"v2", mtime=T0 + 50)
    env.d("changed.jpg", b"v1")
    env.d("deleted.jpg", b"DDDD", mtime=T0 + 999)
    before_dst = snapshot(env.dst)
    pr = env.preview()
    assert snapshot(env.dst) == before_dst
    s = pr.plan.summary()["files"]
    assert s["new"] == [1, 4]
    assert s["updated"] == [1, 2]
    assert s["quarantine_deleted"] == [1, 4]
    assert s["quarantine_replaced"] == [1, 2]


def test_run_refuses_if_files_changed_since_preview(env):
    env.s("a.jpg")
    pr = env.preview()
    env.s("b.jpg")
    out = env.run(expected_summary=pr.plan.signature())
    assert out.status == history.ABORTED
    assert env.dst_files() == set()


def test_stale_temp_file_from_interrupted_run_is_cleaned(env):
    env.s("a.jpg")
    env.d("a.jpg.filesync-tmp", b"partial")
    env.run()
    assert not os.path.exists(os.path.join(env.dst, "a.jpg.filesync-tmp"))
    assert env.read_dst("a.jpg") == b"data"
