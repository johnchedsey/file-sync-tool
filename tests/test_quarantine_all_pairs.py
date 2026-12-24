"""The Quarantine tab's "All folder pairs" view: every pair's held files in one list.

Each pair has its own backup folder, so every action has to use the backup of the
file's own pair, never whichever pair happens to come first.
"""

import contextlib
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from conftest import make, snapshot  # noqa: E402

from filesync import config as config_mod  # noqa: E402
from filesync import engine  # noqa: E402
from filesync.config import FolderPair  # noqa: E402
from filesync.gui import quarantine_view  # noqa: E402

ALL = "All folder pairs"


@pytest.fixture(scope="module")
def qapp():
    yield QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class TwoPairs:
    """"music" and "photos", each holding ``same.jpg`` and one file of its own in quarantine."""

    def __init__(self, env):
        self.env = env
        self.music = env.pair
        self.photos = FolderPair(name="photos", source=os.path.join(env.base, "source2"),
                                 backup=os.path.join(env.base, "backup2"))
        os.makedirs(self.photos.source)
        os.makedirs(self.photos.backup)
        env.cfg.pairs.append(self.photos)
        config_mod.save(env.cfg)
        for pair, own in ((self.music, "song.mp3"), (self.photos, "beach.jpg")):
            for rel in ("same.jpg", own):
                make(pair.source, rel, f"{pair.name} {rel}")
            make(pair.source, "keep.txt")
            self._run(pair)
            os.remove(os.path.join(pair.source, "same.jpg"))
            os.remove(os.path.join(pair.source, own))
            self._run(pair)

    def _run(self, pair):
        with self.sources_unchanged():
            engine.run(pair, self.env.cfg, self.env.conn)

    @contextlib.contextmanager
    def sources_unchanged(self):
        before = [snapshot(p.source) for p in (self.music, self.photos)]
        yield
        assert [snapshot(p.source) for p in (self.music, self.photos)] == before, "SOURCE WAS MODIFIED"


@pytest.fixture
def pairs(qapp, env):
    return TwoPairs(env)


def choose(view, name):
    index = view.pair_box.findText(name)
    assert index >= 0, f"{name!r} is not in the folder pair list"
    view.pair_box.setCurrentIndex(index)


def column(view, label):
    return next(c for c in range(view.table.columnCount()) if view.table.horizontalHeaderItem(c).text() == label)


def listed(view):
    pair_col = column(view, "Folder pair")
    return sorted((view.table.item(r, pair_col).text(), view.table.item(r, 0).text())
                  for r in range(view.table.rowCount()))


def test_all_folder_pairs_lists_every_held_file_with_its_pair(pairs):
    view = quarantine_view.QuarantineView()
    with pairs.sources_unchanged():
        choose(view, ALL)
    assert listed(view) == [("music", "same.jpg"), ("music", "song.mp3"),
                            ("photos", "beach.jpg"), ("photos", "same.jpg")]
    assert "<b>4</b> files held" in view.totals.text()


def test_the_tab_still_opens_on_one_pair_and_remembers_all_folder_pairs(pairs):
    view = quarantine_view.QuarantineView()
    assert view.pair_box.currentText() == "music"
    assert view.table.isColumnHidden(column(view, "Folder pair"))  # it would say the same on every row

    choose(view, ALL)
    view.reload_pairs()  # what the main window does each time the tab is opened
    assert view.pair_box.currentText() == ALL
    assert not view.table.isColumnHidden(column(view, "Folder pair"))
    assert len(listed(view)) == 4


def select(view, *wanted):
    """Select rows by (pair, path)."""
    pair_col = column(view, "Folder pair")
    ids = {view.table.item(r, 0).data(quarantine_view.Qt.ItemDataRole.UserRole) for r in range(view.table.rowCount())
           if (view.table.item(r, pair_col).text(), view.table.item(r, 0).text()) in wanted}
    assert len(ids) == len(wanted)
    view.select_ids(ids)


def all_pairs_view():
    view = quarantine_view.QuarantineView()
    choose(view, ALL)
    return view


@pytest.mark.parametrize("name", ["music", "photos"])
def test_opening_a_file_uses_its_own_pairs_backup(pairs, monkeypatch, name):
    opened = []
    monkeypatch.setattr(quarantine_view, "open_in_explorer", lambda path, select=False: opened.append(path))
    view = all_pairs_view()
    select(view, (name, "same.jpg"))  # both pairs hold a file with this path
    view._open_file()
    view._show_in_folder()
    assert len(opened) == 2
    for path in opened:
        with open(path) as f:
            assert f.read() == f"{name} same.jpg"


def held_on_disk(pair):
    """Quarantined files that are really in the pair's backup, by file name."""
    trash = os.path.join(pair.backup, "_SyncTrash")
    return sorted(f for _, _, files in os.walk(trash) for f in files if f != "manifest.json")


@pytest.fixture
def confirm(monkeypatch):
    """Answer Yes to every question, and record what each message box said."""
    said = []
    Box = quarantine_view.QMessageBox
    monkeypatch.setattr(Box, "exec", lambda self: said.append(f"{self.text()} {self.informativeText()}") or Box.StandardButton.Yes)
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(Box, kind, lambda parent, title, text: said.append(text))
    return said


def test_deleting_from_several_pairs_deletes_only_the_selected_files(pairs, confirm):
    view = all_pairs_view()
    select(view, ("music", "song.mp3"), ("photos", "same.jpg"))
    with pairs.sources_unchanged():
        view._delete()
    assert held_on_disk(pairs.music) == ["same.jpg"]
    assert held_on_disk(pairs.photos) == ["beach.jpg"]
    assert listed(view) == [("music", "same.jpg"), ("photos", "beach.jpg")]
    question, result = confirm
    assert "music" in question and "photos" in question  # you can see that it reaches more than one backup
    assert "Deleted 2 files" in result


def test_a_file_that_cannot_be_deleted_is_shown_in_its_own_backup(pairs, confirm, monkeypatch):
    from filesync.gui import common, delete_failed_dialog

    shown, opened = [], []
    monkeypatch.setattr(delete_failed_dialog.DeleteFailedDialog, "exec", lambda self: shown.append(self) or 0)
    monkeypatch.setattr(common, "open_in_explorer", lambda path, select=False: opened.append(path))
    view = all_pairs_view()
    select(view, ("music", "same.jpg"), ("photos", "same.jpg"))
    with pairs.sources_unchanged(), open(view._qpath(next(i for i in view._selected() if i.pair_id == pairs.photos.id))):
        view._delete()  # the photos file is held open by "another program"

    assert held_on_disk(pairs.music) == ["song.mp3"]
    assert held_on_disk(pairs.photos) == ["beach.jpg", "same.jpg"]
    assert [i.pair_id for i in view._selected()] == [pairs.photos.id]  # left selected, ready to retry
    [dialog] = shown
    dialog.open_quarantine_folder()
    assert opened == [os.path.join(pairs.photos.backup, "_SyncTrash")]
    dialog.reject()


def test_copying_out_from_several_pairs_keeps_files_with_the_same_path(pairs, confirm, tmp_path, monkeypatch):
    target = tmp_path / "recovered"
    monkeypatch.setattr(quarantine_view.QFileDialog, "getExistingDirectory", lambda *a: str(target))
    view = all_pairs_view()
    select(view, ("music", "same.jpg"), ("photos", "same.jpg"), ("photos", "beach.jpg"))
    with pairs.sources_unchanged():
        view._export()
    assert sorted(p.read_text() for p in target.iterdir()) == ["music same.jpg", "photos beach.jpg", "photos same.jpg"]
    assert "Copied 3 files" in confirm[-1]


def test_a_copy_that_stops_part_way_says_some_files_were_copied(pairs, confirm, tmp_path, monkeypatch):
    target = tmp_path / "recovered"
    monkeypatch.setattr(quarantine_view.QFileDialog, "getExistingDirectory", lambda *a: str(target))
    real = quarantine_view.QuarantineStore.export

    def export(self, *args):
        if self.pair_id == pairs.photos.id:
            raise OSError("drive gone")
        return real(self, *args)

    monkeypatch.setattr(quarantine_view.QuarantineStore, "export", export)
    view = all_pairs_view()
    select(view, ("music", "same.jpg"), ("photos", "beach.jpg"))
    view._export()
    assert "drive gone" in confirm[-1]
    assert "Copied 1 files" in confirm[-1]


def test_a_single_folder_pair_does_not_offer_all_folder_pairs(qapp, env):
    view = quarantine_view.QuarantineView()
    assert [view.pair_box.itemText(i) for i in range(view.pair_box.count())] == ["music"]


def test_an_offline_source_is_reported_only_for_its_own_pair(pairs):
    os.rename(pairs.photos.source, pairs.photos.source + "-unplugged")
    view = all_pairs_view()
    pair_col, still_col = column(view, "Folder pair"), column(view, "Still in source?")
    seen = {(view.table.item(r, pair_col).text(), view.table.item(r, still_col).text())
            for r in range(view.table.rowCount())}
    assert seen == {("music", "no"), ("photos", "source offline")}


def test_the_folder_pair_is_shown_next_to_the_path(pairs):
    """At the far right it would be scrolled out of sight in a normal-sized window."""
    view = all_pairs_view()
    header = view.table.horizontalHeader()
    assert header.visualIndex(column(view, "Folder pair")) == header.visualIndex(column(view, "Original path")) + 1


def test_switching_folder_pair_never_selects_other_files(pairs):
    view = quarantine_view.QuarantineView()
    choose(view, "photos")
    view.table.selectRow(0)
    choose(view, "music")  # the row numbers now belong to files the user didn't pick
    assert view._selected() == []
    assert not view.delete_btn.isEnabled()


def test_going_from_all_pairs_to_one_with_files_selected(pairs, monkeypatch):
    errors = []
    monkeypatch.setattr("sys.excepthook", lambda kind, error, tb: errors.append(repr(error)))  # errors in Qt slots
    view = all_pairs_view()
    view.table.selectAll()
    choose(view, "photos")
    assert errors == []
    assert view._selected() == []


def test_copying_out_says_which_pairs_files_were_not_copied(pairs, confirm, tmp_path, monkeypatch):
    monkeypatch.setattr(quarantine_view.QFileDialog, "getExistingDirectory", lambda *a: str(tmp_path / "recovered"))
    view = all_pairs_view()
    view.table.selectAll()
    os.rename(pairs.photos.backup, pairs.photos.backup + "-unplugged")
    with pairs.sources_unchanged():
        view._export()
    assert "Copied 2 of 4 files" in confirm[-1]
    assert "photos: 2 files" in confirm[-1] and "isn't connected" in confirm[-1]
    assert "music" not in confirm[-1].split("not copied")[1]


def test_reselecting_many_files_updates_the_window_once(pairs):
    """Once per file froze the window when a whole backup's files couldn't be deleted."""
    view = all_pairs_view()
    updates = []
    view.table.itemSelectionChanged.connect(lambda: updates.append(1))
    view.select_ids({i.id for i in view.items})
    assert len(view._selected()) == 4
    assert len(updates) == 1


def test_copying_out_a_file_that_left_quarantine_says_so(pairs, confirm, tmp_path, monkeypatch):
    monkeypatch.setattr(quarantine_view.QFileDialog, "getExistingDirectory", lambda *a: str(tmp_path / "recovered"))
    view = all_pairs_view()
    select(view, ("music", "song.mp3"), ("photos", "beach.jpg"))
    song = next(i for i in view.items if i.original_rel == "song.mp3")
    with pairs.env.conn as conn:  # deleted meanwhile, for example from the command line
        conn.execute("UPDATE quarantine SET status='deleted' WHERE id=?", (song.id,))
    with pairs.sources_unchanged():
        view._export()
    assert "Copied 1 of 2 files" in confirm[-1]
    assert "music: 1 file, song.mp3" in confirm[-1] and "no longer in quarantine" in confirm[-1]
