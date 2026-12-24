"""Claude Code Stop hook: keep Claude working while the tests fail.

Runs pytest when Claude is about to finish. Exit code 2 sends the failures back
to Claude. If the code hasn't changed since the last failure, it lets Claude
stop and warns the user instead, so a failure Claude can't fix never loops.
Code that already passed isn't tested again.

It can't tell whether a test was written before the code. The ``tdd`` and
``tdd-review`` skills cover that. Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile

BLOCK = 2
TEST_TIMEOUT = 300  # seconds; keep it below the hook's timeout in settings.json
OUTPUT_LINES = 40
MARKER = os.path.join(".claude", "hooks", "test_gate.py")
STATE = os.path.join(".claude", "test-gate-state.json")
WATCHED = ("src", "tests", "pyproject.toml", "CHANGELOG.md", os.path.join(".claude", "hooks"))


def find_root(start: str) -> str | None:
    """The nearest folder at or above ``start`` that uses this gate."""
    folder = os.path.realpath(start)
    while not os.path.isfile(os.path.join(folder, MARKER)):
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent
    return folder


def find_python(root: str) -> str | None:
    """The project's venv Python. A worktree borrows the main checkout's."""
    roots = [root]
    try:
        common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=root, capture_output=True, text=True)
        if common.returncode == 0:
            roots.append(os.path.dirname(os.path.realpath(os.path.join(root, common.stdout.strip()))))
    except OSError:
        pass
    for folder in roots:
        for rel in (("Scripts", "python.exe"), ("bin", "python")):
            python = os.path.join(folder, ".venv", *rel)
            if os.path.isfile(python):
                return python
    return None


def fingerprint(root: str) -> str:
    """A digest of every file that can change the test result."""
    files = []
    for name in WATCHED:
        path = os.path.join(root, name)
        if os.path.isfile(path):
            files.append(path)
        for folder, dirs, names in os.walk(path):
            dirs[:] = [d for d in dirs if d != "__pycache__" and not d.endswith(".egg-info")]
            files.extend(os.path.join(folder, n) for n in names)
    digest = hashlib.sha256()
    for path in sorted(files):
        try:
            with open(path, "rb") as f:
                content = hashlib.sha256(f.read()).hexdigest()
        except OSError:  # locked, or deleted since it was listed: still run the tests
            content = "unreadable"
        digest.update(f"{os.path.relpath(path, root)}\0{content}\n".encode())
    return digest.hexdigest()


def run_tests(root: str, python: str, timeout: float) -> tuple[bool, str]:
    env = dict(os.environ)
    # First on the path, so a worktree tests its own code, not the main checkout's.
    env["PYTHONPATH"] = os.pathsep.join(p for p in (os.path.join(root, "src"), env.get("PYTHONPATH")) if p)
    env["PYTHONIOENCODING"] = "utf-8"
    # A file, not a pipe: a leftover child process could hold a pipe open forever.
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen([python, "-m", "pytest", "-q", "--tb=short"], cwd=root, env=env,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        try:
            passed, note = proc.wait(timeout) == 0, ""
        except subprocess.TimeoutExpired:
            stop_tree(proc)
            passed, note = False, f"\nThe tests did not finish within {timeout:g} seconds."
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    return passed, "\n".join(text.splitlines()[-OUTPUT_LINES:]) + note


def stop_tree(proc: subprocess.Popen) -> None:
    """A venv's python.exe starts the real Python as a child, so stop both."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()
    proc.wait(10)


def load_state(root: str) -> dict:
    try:
        with open(os.path.join(root, STATE), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(root: str, state: dict) -> None:
    with open(os.path.join(root, STATE), "w", encoding="utf-8") as f:
        json.dump(state, f)


def check(payload: dict, project_dir: str | None = None) -> tuple[int, str]:
    """Return the exit code and a message: for Claude on a block, else for the user."""
    root = find_root(payload.get("cwd") or os.getcwd())
    if root is None and project_dir:
        root = find_root(project_dir)
    if root is None:
        return 0, ""
    code = fingerprint(root)
    last = load_state(root)
    if last == {"code": code, "passed": True}:
        return 0, ""
    python = find_python(root)
    if python is None:
        return 0, f"Test gate: the tests did not run, because {root} has no .venv."
    passed, output = run_tests(root, python, TEST_TIMEOUT)
    save_state(root, {"code": code, "passed": passed})
    if passed:
        return 0, ""
    if last == {"code": code, "passed": False}:
        return 0, "Test gate: the tests still fail, and Claude stopped without changing the code further."
    return BLOCK, (
        "The tests fail, so the work isn't finished. Fix the cause. Don't delete, skip or weaken a test to get "
        "past this. If the failure is expected, or you can't fix it, say so plainly to the user and stop.\n\n" + output
    )


def main(stdin: str) -> int:
    code, message = check(json.loads(stdin), os.environ.get("CLAUDE_PROJECT_DIR"))
    if code == BLOCK:
        print(message, file=sys.stderr)
    elif message:
        print(json.dumps({"systemMessage": message}))
    return code


if __name__ == "__main__":
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.stdin.buffer.read().decode("utf-8")))
