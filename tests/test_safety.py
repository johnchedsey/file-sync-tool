"""Safety guards and source protection."""

import os
import shutil
import subprocess

import pytest
from conftest import snapshot

from filesync import engine, history, safety
from filesync.config import FolderPair
from filesync.dest import DestWriter, PathGuardError


def test_missing_source_aborts_and_backup_untouched(env):
    env.s("a.jpg")
    env.run()
    before = snapshot(env.dst)
    shutil.rmtree(env.src)
    out = engine.run(env.pair, env.cfg, env.conn)
    assert out.status == history.ABORTED and "not found" in out.message
    assert snapshot(env.dst) == before


def test_empty_source_aborts(env):
    env.s("a.jpg")
    env.run()
    os.remove(os.path.join(env.src, "a.jpg"))
    out = env.run()
    assert out.status == history.ABORTED and "empty" in out.message
    assert env.dst_files() == {"a.jpg"}


def test_wrong_backup_marker_aborts(env):
    env.s("a.jpg")
    env.run()
    from conftest import set_attrs_for_test

    marker = os.path.join(env.dst, ".filesync-id")
    set_attrs_for_test(marker, 0x80)  # Windows refuses to overwrite a hidden file
    with open(marker, "w") as f:
        f.write("someone-else")
    out = env.run()
    assert out.status == history.ABORTED and "different folder pair" in out.message


def test_missing_backup_marker_after_init_aborts(env):
    env.s("a.jpg")
    env.run()
    os.remove(os.path.join(env.dst, ".filesync-id"))
    out = env.run()
    assert out.status == history.ABORTED


def test_source_volume_mismatch_aborts(env):
    env.s("a.jpg")
    env.run()
    env.pair.source_volume_serial = 0x12345678
    out = env.run()
    assert out.status == history.ABORTED and "volume serial" in out.message


def test_mass_delete_needs_review_then_confirm(env):
    for i in range(20):
        env.s(f"f{i}.jpg")
    env.run()
    for i in range(1, 20):
        os.remove(os.path.join(env.src, f"f{i}.jpg"))
    out = env.run()
    assert out.status == history.NEEDS_REVIEW
    assert len(env.dst_files()) == 20
    out = env.run(allow_mass_delete=True)
    assert out.status == history.OK and env.dst_files() == {"f0.jpg"}


@pytest.mark.parametrize("backup_rel", ["source/backup", "."])
def test_overlapping_pairs_refused(tmp_path, backup_rel):
    src = tmp_path / "source"
    src.mkdir()
    dst = (tmp_path / backup_rel).resolve() if backup_rel != "." else tmp_path
    pair = FolderPair(name="x", source=str(src), backup=str(dst))
    with pytest.raises(safety.SafetyError):
        safety.check_paths(pair, [str(src)])


def test_new_pair_source_inside_other_pairs_backup_refused(tmp_path):
    a_src, a_dst = tmp_path / "music", tmp_path / "backup"
    a_src.mkdir()
    a_dst.mkdir()
    existing = FolderPair(name="a", source=str(a_src), backup=str(a_dst))
    new = FolderPair(name="b", source=str(a_dst / "photos"), backup=str(tmp_path / "b2"))
    with pytest.raises(safety.SafetyError):
        safety.check_pair_against_all(new, [existing])
    new2 = FolderPair(name="c", source=str(tmp_path / "other"), backup=str(a_src / "x"))
    with pytest.raises(safety.SafetyError):
        safety.check_pair_against_all(new2, [existing])


def test_cli_csv_export_into_source_refused(env, capsys):
    from filesync import cli

    env.s("a.jpg")
    target = os.path.join(env.src, "report.csv")
    with env.source_unchanged():
        assert cli.main(["preview", "music", "--csv", target]) == 2
    assert not os.path.exists(target)


def test_writer_rejects_escaping_and_absolute_paths(env):
    w = DestWriter(env.dst, [env.src])
    for bad in ["..\\source\\x.txt", "../source/x.txt", env.src + "\\x.txt", "C:x.txt", ""]:
        with pytest.raises(PathGuardError):
            w.write_bytes(bad, b"nope")


def test_writer_rejects_junction_into_source(env):
    junction = os.path.join(env.dst, "sneaky")
    r = subprocess.run(["cmd", "/c", "mklink", "/J", junction, env.src], capture_output=True)
    assert r.returncode == 0, r.stderr
    env.s("a.jpg")
    w = DestWriter(env.dst, [env.src])
    with env.source_unchanged():
        with pytest.raises(PathGuardError):
            w.write_bytes("sneaky\\evil.txt", b"nope")
        with pytest.raises(PathGuardError):
            w.delete_file("sneaky\\a.jpg")
        with pytest.raises(PathGuardError):
            w.move("sneaky\\a.jpg", "stolen.jpg")
    os.rmdir(junction)


def test_junction_in_backup_is_not_scanned_or_emptied(env):
    """A junction inside the backup is skipped by the scan. Nothing behind it is quarantined."""
    other = os.path.join(env.base, "elsewhere")
    os.makedirs(other)
    with open(os.path.join(other, "x.txt"), "w") as f:
        f.write("x")
    subprocess.run(["cmd", "/c", "mklink", "/J", os.path.join(env.dst, "link"), other], check=True, capture_output=True)
    env.s("a.jpg")
    out = env.run()
    assert out.status in (history.OK, history.WARNINGS)
    assert os.path.exists(os.path.join(other, "x.txt"))
    os.rmdir(os.path.join(env.dst, "link"))


def test_source_reader_has_no_write_methods():
    from filesync.source import SourceReader

    public = {n for n in dir(SourceReader) if not n.startswith("_")}
    assert public == {"root", "exists", "is_empty", "scan", "stat", "open_read", "partial_hash", "full_hash", "volume"}


def test_no_module_outside_dest_and_appdata_calls_write_apis():
    """Static check: write-capable os/shutil calls only appear in dest.py and appdata.py (plus lock/history internals)."""
    import re

    pkg = os.path.join(os.path.dirname(__file__), "..", "src", "filesync")
    pattern = re.compile(r"\b(os\.(remove|unlink|rename|replace|rmdir|utime|chmod|makedirs|mkdir)|shutil\.(move|copy\w*|rmtree)|SetFileAttributes)\b")
    allowed = {"dest.py", "appdata.py", "lock.py", "history.py"}
    offenders = []
    for dp, _, fns in os.walk(pkg):
        for fn in fns:
            if fn.endswith(".py") and fn not in allowed:
                text = open(os.path.join(dp, fn), encoding="utf-8").read()
                for m in pattern.finditer(text):
                    offenders.append(f"{fn}: {m.group(0)}")
    assert offenders == []


def test_backup_without_write_permission_gives_clear_message(env, monkeypatch):
    """A backup folder the account can't write to (ACL from another PC): clear abort, not 'Unexpected error'."""
    from filesync import winfs

    env.s("a.jpg")
    target = os.path.join(env.dst, ".filesync-id.filesync-tmp")

    def denied(self, rel, data):
        raise PermissionError(13, "Permission denied", winfs.long_path(target))

    monkeypatch.setattr(DestWriter, "write_bytes", denied)
    out = env.run()
    assert out.status == history.ABORTED
    assert "write permission on the backup folder" in out.message and "icacls" in out.message
    assert "?\\" not in out.message  # long-path prefix stripped for display
    assert target in out.message
