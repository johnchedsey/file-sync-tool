"""Read-only, hidden, locked, access-denied, offline and read-only-backup files."""

import ctypes
import getpass
import os
import subprocess
from ctypes import wintypes

import pytest
from conftest import T0, set_attrs_for_test

from filesync import history, winfs
from filesync.scanner import R_ACCESS, R_CLOUD, R_IN_USE

RO, HID = winfs.FILE_ATTRIBUTE_READONLY, winfs.FILE_ATTRIBUTE_HIDDEN


def test_readonly_and_hidden_source_files_copied_with_attributes(env):
    env.s("ro.jpg", b"r", attrs=RO)
    env.s("hidden.jpg", b"h", attrs=HID)
    env.s(".dotfile", b"d")
    out = env.run()  # snapshot proves source attributes unchanged
    assert out.status == history.OK
    assert winfs.get_attributes(os.path.join(env.dst, "ro.jpg")) & RO
    assert winfs.get_attributes(os.path.join(env.dst, "hidden.jpg")) & HID
    assert env.dst_files() == {"ro.jpg", "hidden.jpg", ".dotfile"}


def test_archive_bit_on_source_is_never_cleared(env):
    p = env.s("a.jpg", b"a", attrs=winfs.FILE_ATTRIBUTE_ARCHIVE)
    env.run()
    assert winfs.get_attributes(p) & winfs.FILE_ATTRIBUTE_ARCHIVE


def test_skip_hidden_option_protects_existing_backup_copies(env):
    env.s("hidden.jpg", b"h", attrs=HID)
    env.s("a.jpg")
    env.run()
    env.pair.skip_hidden_system = True
    pr = env.preview()
    assert not pr.plan.quarantines
    assert [p.rel for p in pr.plan.protected] == ["hidden.jpg"]


def test_readonly_backup_file_can_be_updated_and_quarantined(env):
    env.s("a.jpg", b"v2", mtime=T0 + 100)
    env.s("b.jpg")
    env.d("a.jpg", b"v1", attrs=RO)
    env.d("gone.jpg", b"g", attrs=RO)
    out = env.run()
    assert out.status == history.OK, out.result.failed
    assert env.read_dst("a.jpg") == b"v2"
    assert out.result.done["quarantined"] == 1 and out.result.done["updated"] == 1


def _lock_exclusively(path):
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    h = k32.CreateFileW(path, 0x80000000, 0, None, 3, 0x80, None)  # GENERIC_READ, no sharing, OPEN_EXISTING
    assert h != wintypes.HANDLE(-1).value
    return h


def test_locked_source_file_is_skipped_and_backup_copy_kept(env):
    p = env.s("catalog.lrcat", b"v1")
    env.s("other.jpg")
    env.run()
    env.s("catalog.lrcat", b"v2-changed", mtime=T0 + 500)
    h = _lock_exclusively(p)
    try:
        out = env.run()
    finally:
        ctypes.windll.kernel32.CloseHandle(h)
    assert out.status == history.WARNINGS
    assert ("catalog.lrcat", R_IN_USE) in out.result.skipped
    assert env.read_dst("catalog.lrcat") == b"v1"  # old backup untouched, nothing quarantined
    assert out.result.done["quarantined"] == 0


def test_locked_new_source_file_is_skipped(env):
    p = env.s("new.lrcat", b"x")
    env.s("other.jpg")
    h = _lock_exclusively(p)
    try:
        out = env.run()
    finally:
        ctypes.windll.kernel32.CloseHandle(h)
    assert ("new.lrcat", R_IN_USE) in out.result.skipped
    assert "new.lrcat" not in env.dst_files()
    assert not os.path.exists(os.path.join(env.dst, "new.lrcat.filesync-tmp"))


@pytest.fixture
def denied_folder(env):
    folder = os.path.join(env.src, "Private")
    os.makedirs(folder)
    with open(os.path.join(folder, "secret.jpg"), "wb") as f:
        f.write(b"s")
    yield folder
    subprocess.run(["icacls", folder, "/remove:d", getpass.getuser()], capture_output=True)


def test_access_denied_folder_leaves_backup_subtree_untouched(env, denied_folder):
    env.s("a.jpg")
    env.run()
    assert os.path.join("Private", "secret.jpg") in env.dst_files()
    r = subprocess.run(["icacls", denied_folder, "/deny", f"{getpass.getuser()}:(RD)"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr

    out = env.run()
    assert os.path.join("Private", "secret.jpg") in env.dst_files()
    assert out.result.done["quarantined"] == 0
    assert any(s.rel == "Private" and s.reason == R_ACCESS for s in out.preview.plan.skipped)
    assert out.status == history.WARNINGS


def test_offline_cloud_placeholder_is_skipped_and_backup_kept(env):
    p = env.s("cloud.jpg", b"c")
    env.s("a.jpg")
    env.run()
    set_attrs_for_test(p, winfs.FILE_ATTRIBUTE_OFFLINE)
    pr = env.preview()
    assert any(s.rel == "cloud.jpg" and s.reason == R_CLOUD for s in pr.plan.skipped)
    assert not pr.plan.quarantines and [x.rel for x in pr.plan.protected] == ["cloud.jpg"]
    set_attrs_for_test(p, 0x80)


def test_long_paths_work(env):
    deep = "\\".join(["a_fairly_long_folder_name_for_testing"] * 8) + "\\track.flac"
    assert len(os.path.join(env.dst, deep)) > 260
    env.s("x.jpg")
    make_long = winfs.long_path(os.path.join(env.src, deep))
    os.makedirs(os.path.dirname(make_long), exist_ok=True)
    with open(make_long, "wb") as f:
        f.write(b"deep")
    out = env.run()
    assert out.status in (history.OK, history.WARNINGS), out.message
    with open(winfs.long_path(os.path.join(env.dst, deep)), "rb") as f:
        assert f.read() == b"deep"


def test_open_read_closes_the_handle_if_wrapping_it_fails(tmp_path, monkeypatch):
    """CreateFileW succeeded but turning the handle into a file object failed: no handle leaks."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    from conftest import make, snapshot

    from filesync.source import SourceReader

    src = str(tmp_path / "src")
    make(src, "a.mp3", b"tune")
    before = snapshot(src)
    reader = SourceReader(src)

    def refuse(*a):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(msvcrt, "open_osfhandle", refuse)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

    def handles() -> int:
        n = wintypes.DWORD()
        assert k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(n))
        return n.value

    start = handles()
    for _ in range(50):
        with pytest.raises(OSError):
            reader.open_read("a.mp3", retries=0)
    assert handles() - start < 10  # a leak would add 50
    assert snapshot(src) == before
