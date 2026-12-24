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
import time

import pytest

HOOK = os.path.join(os.path.dirname(__file__), "..", ".claude", "hooks", "test_gate.py")

PASSING = "from pkg import answer\n\ndef test_answer():\n    assert answer() == 42\n"


@pytest.fixture
def gate():
    spec = importlib.util.spec_from_file_location("test_gate_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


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
    code, message = gate.check({"cwd": str(project)})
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
