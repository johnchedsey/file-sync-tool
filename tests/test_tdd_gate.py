"""The Claude Code Stop hook that keeps Claude working while tests fail.

These run the hook against throwaway projects in ``tmp_path``. They never touch
the engine, so they don't need the source-snapshot fixture.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time

import pytest

HOOK = os.path.join(os.path.dirname(__file__), "..", ".claude", "hooks", "test_gate.py")

PASSING = "from pkg import answer\n\ndef test_answer():\n    assert answer() == 42\n"


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)  # set when Claude runs pytest
    spec = importlib.util.spec_from_file_location("test_gate_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def git(cwd, *args):
    # An inherited GIT_DIR would send these commits to a real repository.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture
def project(tmp_path, gate, monkeypatch):
    root = tmp_path / "proj"
    write(root / "src" / "pkg.py", "def answer():\n    return 42\n")
    write(root / "tests" / "test_pkg.py", PASSING)
    write(root / "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    write(root / ".claude" / "hooks" / "test_gate.py", "# marks the project as gated\n")
    git(tmp_path, "init", "-q", str(root))
    monkeypatch.setattr(gate, "find_python", lambda root: sys.executable)
    return root


def break_code(root):
    write(root / "src" / "pkg.py", "def answer():\n    return 41  # wrong\n")


def count_runs(gate, monkeypatch):
    runs = []
    real = gate.run_tests
    monkeypatch.setattr(gate, "run_tests", lambda *a, **k: runs.append(1) or real(*a, **k))
    return runs


def test_passing_tests_let_claude_stop(gate, project):
    assert gate.check({"cwd": str(project)}) == (0, "")


def test_failing_tests_block_and_name_the_failure(gate, project):
    break_code(project)
    code, message = gate.check({"cwd": str(project)})
    assert code == gate.BLOCK == 2
    assert "test_answer" in message


def test_import_error_blocks_too(gate, project):
    write(project / "src" / "pkg.py", "def answer(:\n")
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_unchanged_code_that_passed_is_not_tested_again(gate, project, monkeypatch):
    runs = count_runs(gate, monkeypatch)
    gate.check({"cwd": str(project)})
    gate.check({"cwd": str(project)})
    assert len(runs) == 1


def test_an_edit_after_a_pass_is_tested_again(gate, project):
    gate.check({"cwd": str(project)})
    break_code(project)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_second_stop_on_the_same_failing_code_warns_instead_of_looping(gate, project):
    break_code(project)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK
    code, message = gate.check({"cwd": str(project), "stop_hook_active": True})
    assert code == 0
    assert "still fail" in message


def test_a_further_edit_that_still_fails_blocks_again(gate, project):
    break_code(project)
    gate.check({"cwd": str(project)})
    write(project / "src" / "pkg.py", "def answer():\n    return 40\n")
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_hanging_tests_are_stopped_and_block(gate, project, monkeypatch):
    write(project / "tests" / "test_pkg.py", "import time\n\ndef test_hang():\n    time.sleep(60)\n")
    monkeypatch.setattr(gate, "TEST_TIMEOUT", 3)
    started = time.monotonic()
    code, message = gate.check({"cwd": str(project)})
    assert time.monotonic() - started < 30
    assert code == gate.BLOCK
    assert "did not finish" in message


def test_missing_venv_is_reported_not_treated_as_a_pass(gate, project, monkeypatch):
    monkeypatch.setattr(gate, "find_python", lambda root: None)
    code, message = gate.check({"cwd": str(project)})
    assert code == 0
    assert "did not run" in message
    monkeypatch.setattr(gate, "find_python", lambda root: sys.executable)
    break_code(project)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_worktree_tests_its_own_code_with_the_main_checkouts_venv(gate, project, tmp_path, monkeypatch):
    monkeypatch.undo()
    venv_python = project / ".venv" / "Scripts" / "python.exe"
    write(venv_python, "")
    write(project / ".gitignore", ".venv/\n")
    git(project, "add", ".")
    git(project, "commit", "-qm", "x")
    tree = tmp_path / "tree"
    git(project, "worktree", "add", "-q", str(tree))
    assert gate.find_root(str(tree / "src")) == os.path.realpath(tree)
    assert os.path.samefile(gate.find_python(str(tree)), venv_python)

    monkeypatch.setattr(gate, "find_python", lambda root: sys.executable)
    # As with an editable install, the main checkout is importable already.
    monkeypatch.setenv("PYTHONPATH", str(project / "src"))
    break_code(tree)
    assert gate.check({"cwd": str(tree)})[0] == gate.BLOCK


def test_a_folder_outside_any_gated_project_is_left_alone(gate, tmp_path):
    assert gate.check({"cwd": str(tmp_path)}) == (0, "")


def test_hook_process_reports_a_warning_as_json(gate, project, monkeypatch, capsys):
    monkeypatch.setattr(gate, "find_python", lambda root: None)
    assert gate.main(json.dumps({"cwd": str(project)})) == 0
    assert "did not run" in json.loads(capsys.readouterr().out)["systemMessage"]


def test_hook_process_sends_a_block_to_stderr(gate, project, capsys):
    break_code(project)
    assert gate.main(json.dumps({"cwd": str(project)})) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "test_answer" in captured.err


def test_project_is_still_checked_when_claude_ends_in_another_folder(gate, project, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    break_code(project)
    assert gate.main(json.dumps({"cwd": str(tmp_path)})) == gate.BLOCK


def test_a_file_that_vanishes_while_being_read_does_not_skip_the_tests(gate, project, monkeypatch):
    break_code(project)
    real = os.walk

    def walk_with_ghost(path, *args, **kwargs):
        for folder, dirs, names in real(path, *args, **kwargs):
            yield folder, dirs, [*names, "gone.tmp"]

    monkeypatch.setattr(gate.os, "walk", walk_with_ghost)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_a_new_turn_or_session_is_blocked_by_an_old_failure(gate, project):
    break_code(project)
    gate.check({"cwd": str(project)})
    code, message = gate.check({"cwd": str(project), "stop_hook_active": False})
    assert code == gate.BLOCK
    assert "test_answer" in message


def add_worktree(project, tree):
    write(project / ".gitignore", ".venv/\n.claude/test-gate-state.json\n")
    git(project, "add", ".")
    git(project, "commit", "-qm", "x")
    git(project, "worktree", "add", "-q", str(tree))
    return tree


def test_worktree_without_the_gate_is_reported_not_swapped_for_the_main_checkout(gate, project):
    tree = add_worktree(project, project / ".claude" / "worktrees" / "old")
    (tree / ".claude" / "hooks" / "test_gate.py").unlink()
    break_code(tree)
    code, message = gate.check({"cwd": str(tree)}, str(project))
    assert code == 0
    assert "did not run" in message
    assert str(tree) in message


def test_broken_project_blocks_even_from_a_passing_worktree(gate, project, tmp_path):
    tree = add_worktree(project, tmp_path / "tree")
    break_code(project)
    assert gate.check({"cwd": str(tree)}, str(project))[0] == gate.BLOCK


def test_broken_worktree_blocks_even_when_the_project_passes(gate, project, tmp_path):
    tree = add_worktree(project, tmp_path / "tree")
    break_code(tree)
    assert gate.check({"cwd": str(tree)}, str(project))[0] == gate.BLOCK


def test_unwritable_state_file_still_blocks_and_never_loops(gate, project):
    (project / ".claude" / "test-gate-state.json").mkdir()  # can't be opened as a file
    break_code(project)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK
    code, message = gate.check({"cwd": str(project), "stop_hook_active": True})
    assert code == 0
    assert "still fail" in message


def test_a_hung_process_that_will_not_die_still_blocks(gate, project, monkeypatch):
    class Unkillable:
        pid = 0

        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("pytest", timeout)

        def kill(self):
            pass

    monkeypatch.setattr(gate.subprocess, "Popen", Unkillable)
    monkeypatch.setattr(gate.subprocess, "run", lambda *a, **k: None)
    passed, output = gate.run_tests(str(project), sys.executable, 1)
    assert not passed
    assert "did not finish" in output


@pytest.mark.parametrize("damaged", ["", "{not json", "[]", '{"code": 1}'])
def test_damaged_state_file_is_ignored(gate, project, damaged):
    write(project / ".claude" / "test-gate-state.json", damaged)
    break_code(project)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_upgrading_a_package_runs_the_tests_again(gate, project, tmp_path, monkeypatch):
    python = tmp_path / "venv" / "Scripts" / "python.exe"
    packages = tmp_path / "venv" / "Lib" / "site-packages"
    write(python, "")
    (packages / "pyside6-6.8.0.dist-info").mkdir(parents=True)
    runs = []
    monkeypatch.setattr(gate, "find_python", lambda root: str(python))
    monkeypatch.setattr(gate, "run_tests", lambda *a, **k: runs.append(1) or (True, ""))
    gate.check({"cwd": str(project)})
    gate.check({"cwd": str(project)})
    assert len(runs) == 1
    (packages / "pyside6-6.8.0.dist-info").rename(packages / "pyside6-6.9.0.dist-info")
    gate.check({"cwd": str(project)})
    assert len(runs) == 2


@pytest.fixture
def decoy(tmp_path):
    """A repository that GIT_DIR points at, as when pytest runs from a git hook."""
    root = tmp_path / "decoy"
    write(root / "file.txt", "x")
    git(tmp_path, "init", "-q", str(root))
    git(root, "add", ".")
    git(root, "commit", "-qm", "only commit")
    return root


def test_the_git_helper_never_commits_to_an_inherited_repository(project, decoy, monkeypatch):
    before = (decoy / ".git" / "logs" / "HEAD").read_text()
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    git(project, "add", ".")
    git(project, "commit", "-qm", "x")
    assert (decoy / ".git" / "logs" / "HEAD").read_text() == before


def test_an_inherited_git_dir_does_not_hide_the_main_checkouts_venv(gate, project, decoy, tmp_path, monkeypatch):
    tree = add_worktree(project, tmp_path / "tree")
    write(project / ".venv" / "Scripts" / "python.exe", "")
    monkeypatch.undo()
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    assert os.path.samefile(gate.find_python(str(tree)), project / ".venv" / "Scripts" / "python.exe")


def test_the_tests_never_see_the_sessions_project(gate, project, monkeypatch):
    """Otherwise these very tests would run the gate on the real project, which runs them again, and so on."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    write(project / "tests" / "test_env.py",
          "import os\n\ndef test_env():\n    assert 'CLAUDE_PROJECT_DIR' not in os.environ\n")
    assert gate.check({"cwd": str(project)}) == (0, "")


def test_an_error_in_one_checkout_does_not_hide_failures_in_the_other(gate, project, tmp_path, monkeypatch):
    tree = add_worktree(project, tmp_path / "tree")
    break_code(project)
    unusable = str(tmp_path / "no-such-python.exe")
    monkeypatch.setattr(gate, "find_python", lambda root: sys.executable if os.path.samefile(root, project) else unusable)
    code, message = gate.check({"cwd": str(tree)}, str(project))
    assert code == gate.BLOCK
    assert "test_answer" in message
    assert "did not run" in message


def test_a_pass_is_not_trusted_if_the_code_changed_during_the_run(gate, project, monkeypatch):
    def pass_while_someone_edits(*args):
        break_code(project)
        return True, ""

    real = gate.run_tests
    monkeypatch.setattr(gate, "run_tests", pass_while_someone_edits)
    code, message = gate.check({"cwd": str(project)})
    assert code == 0
    assert "changed while" in message
    monkeypatch.setattr(gate, "run_tests", real)
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK


def test_restoring_the_code_from_before_a_changed_run_is_tested_again(gate, project, monkeypatch):
    runs = []

    def pass_while_someone_edits(*args):
        runs.append(1)
        break_code(project)
        return True, ""

    monkeypatch.setattr(gate, "run_tests", pass_while_someone_edits)
    gate.check({"cwd": str(project)})
    write(project / "src" / "pkg.py", "def answer():\n    return 42\n")
    gate.check({"cwd": str(project)})
    assert len(runs) == 2


def test_failing_tests_that_rewrite_files_never_loop(gate, project, monkeypatch):
    runs = []

    def fail_and_write(*args):
        runs.append(1)
        write(project / "tests" / "output.txt", str(len(runs)))
        return False, "failed"

    monkeypatch.setattr(gate, "run_tests", fail_and_write)
    codes = [gate.check({"cwd": str(project), "stop_hook_active": n > 0})[0] for n in range(gate.MAX_BLOCKS + 1)]
    assert codes == [gate.BLOCK] * gate.MAX_BLOCKS + [0]
    assert gate.check({"cwd": str(project)})[0] == gate.BLOCK  # a new turn starts counting again


def test_a_stalled_git_or_taskkill_does_not_stall_the_gate(gate, project, monkeypatch):
    def stall(*args, timeout=None, **kwargs):
        assert timeout, "no time limit"
        raise subprocess.TimeoutExpired(args[0], timeout)

    class Hung:
        pid = 0

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("pytest", timeout)

        def kill(self):
            pass

    monkeypatch.setattr(gate.subprocess, "run", stall)
    assert gate.main_checkout(str(project)) is None
    gate.stop_tree(Hung())


def test_worktree_of_a_repository_with_an_accented_path_finds_its_venv(gate, tmp_path):
    root = tmp_path / "Álbum"
    write(root / "file.txt", "x")
    write(root / ".venv" / "Scripts" / "python.exe", "")
    git(tmp_path, "init", "-q", str(root))
    git(root, "add", "file.txt")
    git(root, "commit", "-qm", "x")
    git(root, "worktree", "add", "-q", str(tmp_path / "tree"))
    assert os.path.samefile(gate.find_python(str(tmp_path / "tree")), root / ".venv" / "Scripts" / "python.exe")


def test_two_checkouts_are_tested_at_the_same_time(gate, project, tmp_path, monkeypatch):
    tree = add_worktree(project, tmp_path / "tree")
    both_running = threading.Barrier(2, timeout=5)
    monkeypatch.setattr(gate, "run_tests", lambda *a: both_running.wait() is None or (True, ""))
    assert gate.check({"cwd": str(tree)}, str(project)) == (0, "")
    assert not both_running.broken


def test_a_different_python_version_runs_the_tests_again(gate, tmp_path):
    python = tmp_path / "venv" / "Scripts" / "python.exe"
    write(python, "")
    write(tmp_path / "venv" / "pyvenv.cfg", "version = 3.14.1\n")
    before = gate.fingerprint(str(tmp_path), str(python))
    write(tmp_path / "venv" / "pyvenv.cfg", "version = 3.14.2\n")
    assert gate.fingerprint(str(tmp_path), str(python)) != before
