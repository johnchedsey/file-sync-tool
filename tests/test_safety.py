"""Safety guards and source protection."""

import ast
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


# ---------------------------------------------------------------- static write check (CLAUDE.md rule 2)

PKG = os.path.join(os.path.dirname(__file__), "..", "src", "filesync")

#: Modules that may call write APIs directly: the backup writer and FileSync's own app-data state.
WRITE_ALLOWED = {"dest.py", "appdata.py", "history.py", "lock.py", "scheduler.py", "db.py", "gui/ui_state.py"}
#: User-chosen output files. Each must call safety.ensure_outside_sources before opening.
USER_EXPORTS = {("cli.py", "_write_csv"), ("gui/preview_dialog.py", "_export")}

OS_WRITES = {"remove", "unlink", "rename", "renames", "replace", "rmdir", "removedirs", "utime", "chmod", "lchmod",
             "chown", "makedirs", "mkdir", "truncate", "link", "symlink", "open", "system", "popen"}
SHUTIL_WRITES = {"move", "copy", "copy2", "copyfile", "copytree", "copymode", "copystat", "rmtree", "make_archive",
                 "unpack_archive", "chown"}
#: pathlib-only method names. rename/replace/unlink/mkdir/write_bytes also exist on str,
#: DestWriter or Plan, so pathlib itself may only be imported by allowed modules.
PATH_ONLY_METHODS = {"write_text", "touch", "symlink_to", "hardlink_to"}
WIN32_WRITES = {"DeleteFileW", "DeleteFileA", "MoveFileW", "MoveFileA", "MoveFileExW", "MoveFileExA",
                "MoveFileWithProgressW", "CopyFileW", "CopyFileA", "CopyFileExW", "CopyFile2", "ReplaceFileW",
                "SetFileAttributesW", "SetFileAttributesA", "SetFileTime", "RemoveDirectoryW", "CreateDirectoryW",
                "CreateHardLinkW", "CreateSymbolicLinkW", "WriteFile", "SetEndOfFile", "SetFileInformationByHandle",
                "GENERIC_WRITE", "GENERIC_ALL", "FILE_WRITE_DATA", "DELETE"}
FILE_CREATORS = {"FileHandler", "RotatingFileHandler", "TimedRotatingFileHandler", "sqlite3.connect", "QSettings",
                 "QFile", "QSaveFile", "QTemporaryFile", "tempfile.NamedTemporaryFile", "tempfile.mkstemp",
                 "tempfile.mkdtemp", "tempfile.TemporaryDirectory"}
SHELL_TOKENS = {"del", "erase", "rd", "rmdir", "move", "copy", "xcopy", "robocopy", "ren", "rename", "mklink",
                "attrib", "icacls", "takeown", "format", "cmd", "cmd.exe", "powershell", "pwsh", "fsutil", "cipher"}
SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
OPENERS = {"open", "io.open", "os.fdopen", "codecs.open"}


def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _strings(node):
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value


class _WriteFinder(ast.NodeVisitor):
    """Collects (line, what, enclosing function) for every write-capable call or reference."""

    def __init__(self):
        self.found: list[tuple[int, str, str | None]] = []
        self.safe_checks: dict[str | None, list[int]] = {}  # function -> lines calling ensure_outside_sources
        self._func: list[str] = []

    def _add(self, node, what):
        self.found.append((node.lineno, what, self._func[-1] if self._func else None))

    def visit_FunctionDef(self, node):
        self._func.append(node.name)
        self.generic_visit(node)
        self._func.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Import(self, node):
        for a in node.names:
            if a.name.split(".")[0] == "pathlib":
                self._add(node, "import pathlib")
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        mod = node.module or ""
        for a in node.names:
            if mod == "pathlib" or (mod == "os" and a.name in OS_WRITES) or (mod == "shutil" and a.name in SHUTIL_WRITES):
                self._add(node, f"from {mod} import {a.name}")
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in WIN32_WRITES:
            self._add(node, node.id)

    def visit_Attribute(self, node):
        if node.attr in WIN32_WRITES:
            self._add(node, node.attr)
        self.generic_visit(node)

    def visit_Call(self, node):
        name = _dotted(node.func)
        short = name.rsplit(".", 1)[-1]
        if short == "ensure_outside_sources":
            self.safe_checks.setdefault(self._func[-1] if self._func else None, []).append(node.lineno)
        if name.startswith("os.") and short in OS_WRITES:
            self._add(node, name)
        elif name.startswith("shutil.") and short in SHUTIL_WRITES:
            self._add(node, name)
        elif name in OPENERS:
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
            if mode is not None:
                if not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)):
                    self._add(node, f"{name} with a mode that isn't a literal")
                elif set(mode.value) & set("wax+"):
                    self._add(node, f"{name}(..., {mode.value!r})")
        elif isinstance(node.func, ast.Attribute) and node.func.attr in PATH_ONLY_METHODS:
            self._add(node, f".{node.func.attr}()")
        elif name in FILE_CREATORS or short in FILE_CREATORS:
            self._add(node, name)
        elif short == "CreateFileW":
            access = node.args[1] if len(node.args) > 1 else None
            read_only = (isinstance(access, ast.Name) and access.id == "_GENERIC_READ") or (
                isinstance(access, ast.Constant) and access.value == 0x80000000)
            if not read_only:
                self._add(node, "CreateFileW without GENERIC_READ-only access")
        elif name.startswith("subprocess.") and short in SUBPROCESS_CALLS:
            tokens = {t.lower().strip("/\"\'") for s in _strings(node) for t in s.split()}
            if tokens & SHELL_TOKENS or any(k.arg == "shell" for k in node.keywords):
                self._add(node, f"{name} running {sorted(tokens & SHELL_TOKENS) or 'a shell'}")
        self.generic_visit(node)


def write_calls(source: str) -> _WriteFinder:
    finder = _WriteFinder()
    finder.visit(ast.parse(source))
    return finder


@pytest.mark.parametrize("code", [
    "import os\nos.remove(p)", "os.unlink(p)", "os.rename(a, b)", "os.replace(a, b)", "os.makedirs(p)",
    "os.utime(p)", "os.truncate(p, 0)", "os.link(a, b)", "os.symlink(a, b)", "os.open(p, os.O_RDWR)",
    "os.system('del x')", "shutil.move(a, b)", "shutil.copy2(a, b)", "shutil.rmtree(p)",
    "from shutil import move", "from os import remove",
    "open(p, 'w')", "open(p, 'wb')", "open(p, 'a')", "open(p, 'x')", "open(p, 'r+')", "open(p, mode='w')",
    "open(p, m)", "io.open(p, 'w')", "os.fdopen(fd, 'wb')",
    "import pathlib", "from pathlib import Path", "Path(p).write_text('x')", "q.touch()",
    "k32.DeleteFileW(p)", "k32.MoveFileExW(a, b, 1)", "k32.CopyFileW(a, b, 0)", "ctypes.windll.kernel32.SetFileAttributesW(p, 0)",
    "k32.CreateFileW(p, 0x40000000, 0, None, 3, 0, None)", "k32.CreateFileW(p, GENERIC_WRITE, 0, None, 3, 0, None)",
    "subprocess.run(['cmd', '/c', 'del', p])", "subprocess.run(['robocopy', a, b])", "subprocess.Popen('x', shell=True)",
    "logging.FileHandler(p)", "sqlite3.connect(p)", "QSettings(p, fmt)",
])
def test_write_finder_catches(code):
    assert write_calls(code).found, code


@pytest.mark.parametrize("code", [
    "open(p)", "open(p, 'rb')", "open(p, encoding='utf-8')", "os.fdopen(fd, 'rb')", "rel.replace('/', '\\\\')",
    "writer.rmdir(rel)", "writer.move(a, b)", "writer.write_bytes(r, b'')", "self.writer.delete_file(r)", "os.path.join(a, b)", "os.scandir(p)",
    "subprocess.Popen(['explorer', '/select,', p])", "subprocess.run(['schtasks', '/Query'])",
    "k32.CreateFileW(p, _GENERIC_READ, _SHARE_ALL, None, 3, 0, None)", "os.stat(p)",
])
def test_write_finder_allows(code):
    assert write_calls(code).found == [], code


def test_no_module_outside_dest_and_appdata_calls_write_apis():
    """Static check of CLAUDE.md rule 2: write APIs appear only in the backup writer, FileSync's
    own app-data modules, and the user-chosen exports (which check the target isn't in a source)."""
    offenders = []
    for dp, _, fns in os.walk(PKG):
        for fn in fns:
            if not fn.endswith(".py"):
                continue
            rel = os.path.relpath(os.path.join(dp, fn), PKG).replace(os.sep, "/")
            if rel in WRITE_ALLOWED:
                continue
            with open(os.path.join(dp, fn), encoding="utf-8") as f:
                finder = write_calls(f.read())
            for line, what, func in finder.found:
                if (rel, func) in USER_EXPORTS and what.startswith(("open(", "open with")):
                    checks = finder.safe_checks.get(func, [])
                    if any(c < line for c in checks):
                        continue
                    what += " without safety.ensure_outside_sources first"
                offenders.append(f"{rel}:{line} in {func}(): {what}")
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
