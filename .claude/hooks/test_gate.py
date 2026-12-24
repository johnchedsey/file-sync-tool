"""Claude Code Stop hook: keep Claude working while the tests fail.

Runs pytest when Claude is about to finish. Exit code 2 sends the failures back
to Claude. If Claude then stops again without changing the code, it lets Claude
stop and warns the user instead, so a failure Claude can't fix never loops.
Code that already passed isn't tested again.

It tests the folder Claude ends in and the project the session started in, when
those are different checkouts.

This is a safety net for ordinary mistakes, not a security boundary. Accepted
limits, which reviews shouldn't raise again unless they start to cause trouble:

- It can't tell whether a test was written before the code. The ``tdd`` and
  ``tdd-review`` skills cover that.
- When it can't run the tests, or the code changes during a run, it warns the
  user instead of blocking.
- A worktree that Claude edited but didn't end in isn't tested.
- If this file is missing, Claude Code reports a hook error and lets Claude stop.

Standard library only.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

BLOCK = 2
TEST_TIMEOUT = 300  # seconds; keep it below the hook's timeout in settings.json
HELPER_TIMEOUT = 10  # seconds, for git and taskkill
MAX_BLOCKS = 5  # in a row, in case the tests themselves keep changing the files
OUTPUT_LINES = 40
MARKER = os.path.join(".claude", "hooks", "test_gate.py")
STATE = os.path.join(".claude", "test-gate-state.json")
WATCHED = ("src", "tests", "pyproject.toml", "CHANGELOG.md", os.path.join(".claude", "hooks"))


def find_root(start: str) -> str | None:
    """The checkout that ``start`` is in, or the nearest folder that uses this gate.

    It never climbs out of a checkout, so a worktree kept inside the main
    checkout is never mistaken for it.
    """
    folder = os.path.realpath(start)
    while not (has_gate(folder) or os.path.exists(os.path.join(folder, ".git"))):
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent
    return folder


def has_gate(folder: str) -> bool:
    return os.path.isfile(os.path.join(folder, MARKER))


def main_checkout(root: str) -> str | None:
    """The checkout that owns the worktree ``root``, or ``root`` itself if it isn't one."""
    # GIT_DIR and the like, set when run from a git hook, would name another repository.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    try:
        common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=root, env=env,
                                capture_output=True, encoding="utf-8", errors="replace", timeout=HELPER_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if common.returncode != 0:
        return None
    return os.path.dirname(os.path.realpath(os.path.join(root, common.stdout.strip())))


def find_python(root: str) -> str | None:
    """The project's venv Python. A worktree borrows the main checkout's."""
    for folder in (root, main_checkout(root)):
        for rel in (("Scripts", "python.exe"), ("bin", "python")):
            python = os.path.join(folder or root, ".venv", *rel)
            if os.path.isfile(python):
                return python
    return None


def installed_packages(python: str) -> list[str]:
    """Name and version of each package in the venv, plus its Python version."""
    venv = os.path.dirname(os.path.dirname(python))
    found = []
    for folder in glob.glob(os.path.join(glob.escape(venv), "[Ll]ib", "**", "site-packages"), recursive=True):
        found.extend(n for n in os.listdir(folder) if n.endswith((".dist-info", ".egg-info")))
    try:
        with open(os.path.join(venv, "pyvenv.cfg"), encoding="utf-8", errors="replace") as f:
            found.append(f.read())
    except OSError:
        pass
    return sorted(found)


def fingerprint(root: str, python: str) -> str:
    """A digest of the files and packages that can change the test result."""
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
    digest.update("\n".join(installed_packages(python)).encode())
    return digest.hexdigest()


def run_tests(root: str, python: str, timeout: float) -> tuple[bool, str]:
    env = dict(os.environ)
    # First on the path, so a worktree tests its own code, not the main checkout's.
    env["PYTHONPATH"] = os.pathsep.join(p for p in (os.path.join(root, "src"), env.get("PYTHONPATH")) if p)
    env["PYTHONIOENCODING"] = "utf-8"
    # The gate's own tests would run the gate on this project again, without end.
    env.pop("CLAUDE_PROJECT_DIR", None)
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
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=HELPER_TIMEOUT)
        else:
            proc.kill()
        proc.wait(HELPER_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        pass  # it won't die, but the failure must still be reported


def load_state(root: str) -> dict:
    try:
        with open(os.path.join(root, STATE), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(root: str, state: dict) -> bool:
    try:
        with open(os.path.join(root, STATE), "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        return False
    return True


def check_checkout(root: str, stopping_again: bool) -> tuple[int, str]:
    """Test one checkout. ``stopping_again``: a Stop hook already sent Claude back."""
    if not has_gate(root):
        owner = main_checkout(root)
        if owner and has_gate(owner):
            return 0, f"Test gate: the tests did not run in {root}, because its branch doesn't have the gate."
        return 0, ""  # some other project
    python = find_python(root)
    if python is None:
        return 0, f"Test gate: the tests did not run, because {root} has no .venv."
    code = fingerprint(root, python)
    last = load_state(root)
    if last.get("code") == code and last.get("passed") is True:
        return 0, ""
    passed, output = run_tests(root, python, TEST_TIMEOUT)
    if passed:
        if fingerprint(root, python) != code:
            return 0, f"Test gate: files in {root} changed while the tests ran, so the pass may be out of date."
        save_state(root, {"code": code, "passed": True})
        return 0, ""
    blocks = last.get("blocks", 0) if stopping_again else 0
    saved = save_state(root, {"code": code, "passed": False, "blocks": blocks + 1})
    unchanged = last.get("code") == code and last.get("passed") is False
    # Without a saved state there is no telling whether the code changed, so don't risk a loop.
    if stopping_again and (not saved or unchanged or blocks >= MAX_BLOCKS):
        return 0, f"Test gate: the tests in {root} still fail, and Claude stopped without fixing them."
    return BLOCK, (
        f"The tests in {root} fail, so the work isn't finished. Fix the cause. Don't delete, skip or weaken a test "
        "to get past this. If the failure is expected, or you can't fix it, say so plainly to the user and stop."
        "\n\n" + output
    )


def check_safely(root: str, stopping_again: bool) -> tuple[int, str]:
    """An error in one checkout must not lose the other's result."""
    try:
        return check_checkout(root, stopping_again)
    except Exception as e:
        return 0, f"Test gate: the tests did not run in {root}: {type(e).__name__}: {e}"


def check(payload: dict, project_dir: str | None = None) -> tuple[int, str]:
    """Return the exit code and a message: for Claude on a block, else for the user."""
    starts = [payload.get("cwd") or os.getcwd(), project_dir]
    roots = list(dict.fromkeys(root for root in (find_root(s) for s in starts if s) if root))
    if not roots:
        return 0, ""
    # At the same time, so that two checkouts still fit in the hook's timeout.
    with ThreadPoolExecutor(len(roots)) as pool:
        results = list(pool.map(lambda root: check_safely(root, bool(payload.get("stop_hook_active"))), roots))
    return max(code for code, _ in results), "\n\n".join(message for _, message in results if message)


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
