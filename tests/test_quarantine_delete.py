"""Permanent deletion from quarantine when some files can't be deleted.

A file held open by another program (here: this test, via plain ``open()``, which
doesn't share delete access on Windows) must not stop the other deletions, must
stay held in quarantine, and must be reported with its path and a clear reason.
"""

import json
import os

import pytest

from filesync import cli, winfs
from filesync.dest import DestWriter
from filesync.quarantine import MANIFEST, QuarantineStore, describe_delete_error

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytestmark = pytest.mark.skipif(not winfs.IS_WINDOWS, reason="relies on Windows delete-sharing semantics")


def _quarantine_two(env) -> tuple[QuarantineStore, dict]:
    env.s("a.jpg", b"A")
    env.s("b.jpg", b"BB")
    env.s("keep.jpg")
    env.run()
    os.remove(os.path.join(env.src, "a.jpg"))
    os.remove(os.path.join(env.src, "b.jpg"))
    env.run()
    st = QuarantineStore(env.conn, env.pair.id, DestWriter(env.dst, [env.src]))
    return st, {i.original_rel: i for i in st.items()}


def test_locked_file_is_reported_and_others_still_deleted(env):
    st, items = _quarantine_two(env)
    locked = os.path.join(env.dst, items["a.jpg"].quarantine_rel)
    with env.source_unchanged():
        with open(locked, "rb"):  # held open by "another program"
            res = st.delete([items["a.jpg"].id, items["b.jpg"].id])

    assert (res.count, res.bytes) == (1, 2)  # b.jpg went
    assert not os.path.exists(os.path.join(env.dst, items["b.jpg"].quarantine_rel))
    [f] = res.failures
    assert f.item.original_rel == "a.jpg"
    assert os.path.normcase(f.path) == os.path.normcase(locked)
    assert "open in another program" in f.reason
    # still held, file untouched, and the manifest mirror agrees
    assert [i.original_rel for i in st.items()] == ["a.jpg"]
    assert os.path.exists(locked)
    manifest = json.loads(open(os.path.join(env.dst, MANIFEST), encoding="utf-8").read())
    assert [i["original_rel"] for i in manifest["held"]] == ["a.jpg"]

    # once the other program lets go, deleting again works
    res = st.delete([items["a.jpg"].id])
    assert (res.count, res.failures) == (1, [])
    assert st.held_totals() == (0, 0)


def test_already_missing_file_counts_as_deleted(env):
    st, items = _quarantine_two(env)
    with env.source_unchanged():
        os.remove(os.path.join(env.dst, items["a.jpg"].quarantine_rel))  # user removed it in Explorer
        res = st.delete([items["a.jpg"].id])
    assert (res.count, res.failures) == (1, [])
    assert st.held_totals() == (1, 2)


def test_unplugged_backup_drive_keeps_the_files_held(env):
    """With the drive gone no file can be found, which must not be taken for "already deleted"."""
    st, items = _quarantine_two(env)
    unplugged = env.dst + "-unplugged"
    os.rename(env.dst, unplugged)
    with env.source_unchanged():
        res = st.delete([i.id for i in items.values()])
    os.rename(unplugged, env.dst)
    assert res.count == 0
    assert sorted(f.item.original_rel for f in res.failures) == ["a.jpg", "b.jpg"]
    assert "isn't connected" in res.failures[0].reason
    assert st.held_totals() == (2, 3)


def test_copy_out_carries_on_after_a_file_it_cannot_copy(env, tmp_path, capsys):
    env.s("album/a.jpg", b"A")
    env.s("b.jpg", b"BB")
    env.s("keep.jpg")
    env.run()
    os.remove(os.path.join(env.src, "album", "a.jpg"))
    os.remove(os.path.join(env.src, "b.jpg"))
    env.run()
    target = tmp_path / "recovered"
    target.mkdir()
    (target / "album").write_text("a file where the album folder should go")
    capsys.readouterr()
    with env.source_unchanged():
        rc = cli.main(["quarantine", "export", env.pair.name, "--all-held", "--to", str(target)])
    out = capsys.readouterr().out
    assert rc == 1
    assert (target / "b.jpg").read_bytes() == b"BB"
    assert "Copied 1 files" in out and "1 files could not be copied" in out
    assert os.path.join("album", "a.jpg") in out
    assert sorted(p.name for p in target.iterdir()) == ["album", "b.jpg"]  # no temp files left


def test_copy_out_reports_a_file_that_is_no_longer_there(env, tmp_path, capsys):
    st, items = _quarantine_two(env)
    os.remove(os.path.join(env.dst, items["a.jpg"].quarantine_rel))
    capsys.readouterr()
    with env.source_unchanged():
        rc = cli.main(["quarantine", "export", env.pair.name, "--all-held", "--to", str(tmp_path / "recovered")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Copied 1 files" in out and "a.jpg" in out and "no longer in the quarantine folder" in out


def test_copy_out_reports_an_id_that_is_not_in_quarantine(env, tmp_path, capsys):
    st, items = _quarantine_two(env)
    capsys.readouterr()
    ids = f"{items['a.jpg'].id},9999"
    with env.source_unchanged():
        rc = cli.main(["quarantine", "export", env.pair.name, "--ids", ids, "--to", str(tmp_path / "recovered")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Copied 1 files" in out and "Not in quarantine: 9999" in out


def test_error_descriptions():
    assert "open in another program" in describe_delete_error(PermissionError(13, "x", None, 32))
    assert "denied access" in describe_delete_error(PermissionError(13, "x", None, 5))
    assert "write-protected" in describe_delete_error(OSError(13, "x", None, 19))
    assert "isn't connected" in describe_delete_error(OSError(2, "x", None, 21))
    assert "Windows reported: Something odd" in describe_delete_error(OSError(22, "Something odd"))


def test_cli_reports_failures_with_path(env, capsys):
    st, items = _quarantine_two(env)
    locked = os.path.join(env.dst, items["a.jpg"].quarantine_rel)
    capsys.readouterr()
    with env.source_unchanged():
        with open(locked, "rb"):
            rc = cli.main(["quarantine", "delete", env.pair.name, "--all-held", "--yes"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Deleted 1 files" in out and "1 files could not be deleted" in out
    assert locked in out and "explorer /select," in out


def test_gui_shows_failures_offers_explorer_and_refreshes_counts(env, monkeypatch):
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from filesync.gui import common, delete_failed_dialog, main_window, quarantine_view

    st, items = _quarantine_two(env)
    locked = os.path.join(env.dst, items["a.jpg"].quarantine_rel)
    w = main_window.MainWindow()
    assert w.table.item(0, 5).text().startswith("2 files")

    monkeypatch.setattr(quarantine_view.QMessageBox, "exec", lambda self: quarantine_view.QMessageBox.StandardButton.Yes)
    shown = []
    monkeypatch.setattr(delete_failed_dialog.DeleteFailedDialog, "exec", lambda self: shown.append(self) or 0)
    opened = []
    monkeypatch.setattr(common, "open_in_explorer", lambda path, select=False: opened.append((path, select)))

    q = w.quarantine
    q.reload_pairs()
    q.table.selectAll()
    with env.source_unchanged():
        with open(locked, "rb"):
            q._delete()

    [dlg] = shown
    assert dlg.table.rowCount() == 1 and dlg.table.item(0, 0).text() == "a.jpg"
    assert "open in another program" in dlg.table.item(0, 1).text()
    assert "a.jpg" in dlg.details_text()
    dlg.show_in_folder()
    assert opened[-1] == (os.path.normpath(locked), True)  # Explorer with the file selected
    dlg.open_quarantine_folder()
    assert opened[-1] == (os.path.join(env.dst, "_SyncTrash"), False)
    dlg.reject()

    assert [i.original_rel for i in q._selected()] == ["a.jpg"]  # left selected, ready to retry
    assert w.table.item(0, 5).text().startswith("1 files")  # Folder pairs count refreshed right away
    w.keep_in_tray = False
    w.close()


def test_reveal_falls_back_to_nearest_existing_folder(tmp_path, monkeypatch):
    from filesync.gui import common

    opened = []
    monkeypatch.setattr(common, "open_in_explorer", lambda path, select=False: opened.append((path, select)))
    (tmp_path / "trash").mkdir()
    common.reveal_in_explorer(str(tmp_path / "trash" / "gone" / "x.jpg"))
    assert opened == [(str(tmp_path / "trash"), False)]
