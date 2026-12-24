"""The preview window for several folder pairs: which pairs have changes, without opening each one."""

import contextlib
import gc
import os
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from conftest import fake_usage, make, set_attrs_for_test, snapshot  # noqa: E402

from filesync import config as config_mod  # noqa: E402
from filesync import engine  # noqa: E402
from filesync.config import FolderPair  # noqa: E402
from filesync.gui.preview_dialog import PreviewDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class Pairs:
    """Any number of synced folder pairs, previewed together."""

    def __init__(self, env):
        self.env = env
        env.cfg.pairs.clear()

    def add(self, name) -> FolderPair:
        """A pair whose backup is up to date."""
        base = os.path.join(self.env.base, name)
        pair = FolderPair(name=name, source=os.path.join(base, "source"), backup=os.path.join(base, "backup"))
        make(pair.source, "synced.txt")
        os.makedirs(pair.backup)
        self.env.cfg.pairs.append(pair)
        config_mod.save(self.env.cfg)
        with self.sources_unchanged():
            engine.run(pair, self.env.cfg, self.env.conn)
        return pair

    @contextlib.contextmanager
    def sources_unchanged(self):
        before = [snapshot(p.source) for p in self.env.cfg.pairs]
        yield
        assert [snapshot(p.source) for p in self.env.cfg.pairs] == before, "SOURCE WAS MODIFIED"

    def window(self) -> PreviewDialog:
        with self.sources_unchanged():
            results = engine.preview_all(self.env.cfg, self.env.conn)
        return PreviewDialog(results, self.env.cfg.source_roots())


@pytest.fixture
def pairs(qapp, env):
    return Pairs(env)


def entries(window):
    return [window.pair_box.itemText(i) for i in range(window.pair_box.count())]


def test_the_list_shows_how_many_files_change_in_each_pair(pairs):
    pairs.add("quiet")
    one = pairs.add("one")
    make(one.source, "new.txt")
    many = pairs.add("many")
    for i in range(3):
        make(many.source, f"new{i}.txt", f"new file {i}")  # not the same as synced.txt, or it is a move
    os.remove(os.path.join(many.source, "synced.txt"))
    assert entries(pairs.window()) == ["quiet  (no changes)", "one  (1 change)", "many  (4 changes)"]


def test_the_list_points_out_pairs_that_need_attention(pairs):
    offline = pairs.add("offline")
    folders = pairs.add("folders")
    os.makedirs(os.path.join(folders.source, "empty folder"))
    cloud = pairs.add("cloud")
    set_attrs_for_test(make(cloud.source, "not downloaded.jpg"), 0x1000)  # FILE_ATTRIBUTE_OFFLINE
    listed = entries(pairs.window())
    assert listed[1:] == ["folders  (folders only)", "cloud  (no changes, 1 skipped)"]

    os.rename(offline.source, offline.source + "-unplugged")
    assert entries(pairs.window())[0] == "offline  (blocked)"


def test_a_full_backup_drive_is_shown_next_to_the_change_count(pairs, monkeypatch):
    make(pairs.add("music").source, "new.txt", b"x" * 5000)
    make(pairs.add("photos").source, "new.txt", b"x" * 5000)
    monkeypatch.setattr("shutil.disk_usage", fake_usage(100, 0))
    assert entries(pairs.window()) == ["music  (1 change, blocked)", "photos  (1 change, blocked)"]


def test_a_line_above_the_list_says_every_pair_was_checked(pairs):
    pairs.add("quiet")
    make(pairs.add("busy").source, "new.txt")
    offline = pairs.add("offline")
    os.rename(offline.source, offline.source + "-unplugged")
    window = pairs.window()
    assert "3 folder pairs checked" in window.overview.text()
    assert "1 with changes" in window.overview.text()
    assert "1 blocked" in window.overview.text()


def test_the_line_leaves_out_blocked_when_nothing_is(pairs):
    pairs.add("quiet")
    pairs.add("calm")
    window = pairs.window()
    text = window.overview.text()
    assert "2 folder pairs checked" in text and "none with changes" in text and "blocked" not in text


def test_the_window_opens_on_the_first_pair_with_changes(pairs):
    pairs.add("quiet")
    make(pairs.add("busy").source, "new.txt")
    make(pairs.add("also busy").source, "new.txt")
    window = pairs.window()
    assert window.pair_box.currentText().startswith("busy")
    assert window.current.pair.name == "busy"  # the list and the changes below it are about the same pair
    assert "busy" in window.header.text()
    assert window.detail.item(0, 2).text() == "new.txt"


def test_with_no_changes_the_window_opens_on_a_blocked_pair(pairs):
    pairs.add("quiet")
    offline = pairs.add("offline")
    os.rename(offline.source, offline.source + "-unplugged")
    window = pairs.window()
    assert window.current.pair.name == "offline" and window.pair_box.currentIndex() == 1


def test_with_nothing_to_do_the_window_opens_on_the_first_pair(pairs):
    pairs.add("quiet")
    pairs.add("calm")
    window = pairs.window()
    assert window.current.pair.name == "quiet" and window.pair_box.currentIndex() == 0


def test_files_that_cannot_be_copied_are_never_called_no_changes(pairs):
    """Their place in the backup can't be read, so the backup isn't complete."""
    pairs.add("quiet")
    stuck = pairs.add("stuck")
    make(stuck.source, "photo.jpg", "new version")
    set_attrs_for_test(make(stuck.backup, "photo.jpg"), 0x1000)  # cloud-only in the backup
    window = pairs.window()
    assert entries(window) == ["quiet  (no changes)", "stuck  (1 not copied)"]
    assert "1 with files that can't be read" in window.overview.text()
    assert window.current.pair.name == "stuck"


def test_a_full_drive_does_not_mark_pairs_with_nothing_to_copy_as_blocked(pairs, monkeypatch):
    pairs.add("quiet")
    make(pairs.add("busy").source, "new.txt", b"x" * 5000)
    cleanup = pairs.add("cleanup")
    make(cleanup.source, "other.txt", "not a move")
    with pairs.sources_unchanged():
        engine.run(cleanup, pairs.env.cfg, pairs.env.conn)
    os.remove(os.path.join(cleanup.source, "synced.txt"))
    monkeypatch.setattr("shutil.disk_usage", fake_usage(100, 0))
    window = pairs.window()
    assert entries(window) == ["quiet  (no changes)", "busy  (1 change, blocked)", "cleanup  (1 change)"]
    assert "2 with changes, 1 blocked" in window.overview.text()


def test_a_preview_window_is_freed_as_soon_as_it_is_dropped(pairs):
    """One kept alive by its own callbacks could outlive Qt and crash FileSync while it quits."""
    pairs.add("a")
    pairs.add("b")
    window = pairs.window()
    freed = weakref.ref(window)
    gc.disable()  # a reference cycle would wait for the garbage collector, perhaps until after Qt has gone
    try:
        del window
        assert freed() is None
    finally:
        gc.enable()


def test_the_main_window_does_not_keep_closed_previews(pairs, monkeypatch):
    from PySide6.QtCore import QCoreApplication, QEvent

    from filesync.gui.main_window import MainWindow

    pairs.add("a")
    pairs.add("b")
    with pairs.sources_unchanged():
        results = engine.preview_all(pairs.env.cfg, pairs.env.conn)
    monkeypatch.setattr(PreviewDialog, "exec", lambda self: 0)
    main = MainWindow()
    main._show_preview(results)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert main.findChildren(PreviewDialog) == []
    main.keep_in_tray = False
    main.close()
