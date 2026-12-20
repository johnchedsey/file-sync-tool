"""Config writes never lose changes made meanwhile by another process (finding 5)."""

from __future__ import annotations

import os
import threading

import pytest

from filesync import appdata, engine
from filesync import config as config_mod
from filesync.config import FolderPair


def _other_pair(env, name="photos") -> FolderPair:
    src = os.path.join(env.base, f"{name}-src")
    os.makedirs(src, exist_ok=True)
    return FolderPair(name=name, source=src, backup=os.path.join(env.base, f"{name}-bak"))


def test_init_pair_keeps_pairs_added_meanwhile(env):
    """`filesync run --all` loads the config once; pair N initialises hours later."""
    env.s("a.jpg")
    snapshot = config_mod.load()
    fresh = config_mod.load()
    fresh.pairs.append(_other_pair(env))
    config_mod.save(fresh)
    fresh.settings.max_delete_count = 42
    config_mod.save(fresh)

    with env.source_unchanged():
        engine.init_pair(snapshot.pairs[0], snapshot)

    on_disk = config_mod.load()
    assert [p.name for p in on_disk.pairs] == ["music", "photos"]
    assert on_disk.settings.max_delete_count == 42
    assert on_disk.pairs[0].backup_id == snapshot.pairs[0].backup_id is not None
    assert on_disk.pairs[0].source_volume_serial is not None


def test_run_all_keeps_pairs_added_during_the_run(env):
    env.s("a.jpg")
    cfg = config_mod.load()  # what `run --all` holds for the whole run
    config_mod.add_pair(_other_pair(env))  # the GUI adds a pair meanwhile
    with env.source_unchanged():
        engine.run(cfg.pairs[0], cfg, env.conn)
    assert [p.name for p in config_mod.load().pairs] == ["music", "photos"]


def test_update_pair_patches_by_id_only(env):
    env_pair_id = env.pair.id
    config_mod.add_pair(_other_pair(env))
    assert config_mod.update_pair(env_pair_id, verify=True, name="Music") is not None
    cfg = config_mod.load()
    assert (cfg.pairs[0].name, cfg.pairs[0].verify) == ("Music", True)
    assert (cfg.pairs[1].name, cfg.pairs[1].verify) == ("photos", False)
    assert config_mod.update_pair("no-such-id", verify=True) is None  # a removed pair isn't brought back
    with pytest.raises(AttributeError):
        config_mod.update_pair(env_pair_id, not_a_field=1)


def test_remove_pair_by_id(env):
    other = _other_pair(env)
    config_mod.add_pair(other)
    config_mod.remove_pair(env.pair.id)
    assert [p.id for p in config_mod.load().pairs] == [other.id]


def test_concurrent_updates_are_not_lost(env):
    other = _other_pair(env)
    config_mod.add_pair(other)
    errors: list[BaseException] = []

    def worker(pair_id: str) -> None:
        try:
            for i in range(25):
                cur = next(p for p in config_mod.load().pairs if p.id == pair_id)
                # read-modify-write must happen inside the lock, so use update_pair's callable form
                config_mod.update_pair(pair_id, extra_excludes=lambda old, i=i: [*old, f"x{i}"])
                assert cur is not None
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(pid,)) for pid in (env.pair.id, other.id)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    cfg = config_mod.load()
    assert [len(p.extra_excludes) for p in cfg.pairs] == [25, 25]
    leftovers = [f for f in os.listdir(appdata.home()) if f.endswith(".tmp")]
    assert leftovers == []


def test_temp_file_names_are_unique(env, monkeypatch):
    seen = []
    real_replace = os.replace

    def spy(a, b):
        seen.append(os.path.basename(a))
        return real_replace(a, b)

    monkeypatch.setattr(os, "replace", spy)
    config_mod.save(config_mod.load())
    config_mod.save(config_mod.load())
    assert len(seen) == 2 and seen[0] != seen[1]
    assert all(s.startswith("config.json.") and s.endswith(".tmp") and str(os.getpid()) in s for s in seen)


# ---------------------------------------------------------------- GUI

QtWidgets = None


@pytest.fixture(scope="module")
def qapp():
    global QtWidgets
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    yield QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_gui_edit_keeps_identity_recorded_meanwhile(qapp, env, monkeypatch):
    """A scheduled run records backup_id and the volume serial while the edit dialog is open."""
    from filesync.gui import main_window
    from filesync.gui.pair_dialog import PairDialog

    w = main_window.MainWindow()
    assert config_mod.load().pairs[0].backup_id is None

    def exec_(dlg):
        config_mod.update_pair(env.pair.id, backup_id="abc123", source_volume_serial=0x1234)  # the scheduled run
        dlg.verify.setChecked(True)
        dlg._accept()
        return True

    monkeypatch.setattr(PairDialog, "exec", exec_)
    w.edit_pair()
    p = config_mod.load().pairs[0]
    assert p.verify is True
    assert (p.backup_id, p.source_volume_serial) == ("abc123", 0x1234)
    w.keep_in_tray = False
    w.close()


def test_gui_remove_keeps_pairs_added_meanwhile(qapp, env, monkeypatch):
    from filesync.gui import main_window

    w = main_window.MainWindow()
    other = _other_pair(env)
    config_mod.add_pair(other)  # e.g. `filesync pair add` in a terminal
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
    w.table.selectRow(0)
    w.remove_pair()
    assert [p.id for p in config_mod.load().pairs] == [other.id]
    w.keep_in_tray = False
    w.close()


def test_gui_settings_save_keeps_pairs(qapp, env, monkeypatch):
    from filesync.gui.settings_view import SettingsView

    view = SettingsView()
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr("filesync.gui.settings_view.set_startup", lambda enabled: None)
    real_load = config_mod.load

    def load_then_someone_adds():
        cfg = real_load()
        if len(cfg.pairs) == 1:
            config_mod.add_pair(_other_pair(env))  # added between the settings tab's load and its save
        return cfg

    monkeypatch.setattr(config_mod, "load", load_then_someone_adds)
    import shiboken6

    try:
        view.max_count.setValue(77)
        view._save()
    finally:
        shiboken6.delete(view)  # a parentless widget must go before the QApplication does
    monkeypatch.setattr(config_mod, "load", real_load)
    cfg = config_mod.load()
    assert cfg.settings.max_delete_count == 77
    assert [p.name for p in cfg.pairs] == ["music", "photos"]
