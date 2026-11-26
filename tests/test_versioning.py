"""Version number, changelog and database schema versioning."""

import os
import re
import sqlite3

import pytest

import filesync
from filesync import db, history

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", filesync.__version__)


def test_changelog_has_an_entry_for_the_current_version():
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
        text = f.read()
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", text, re.M)
    assert released, "CHANGELOG.md has no released versions"
    assert released[0] == filesync.__version__, (
        f"__version__ is {filesync.__version__} but the newest CHANGELOG entry is {released[0]}"
    )


def test_pyproject_reads_version_from_package():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        text = f.read()
    assert 'dynamic = ["version"]' in text and "filesync.__version__" in text
    assert not re.search(r'^version\s*=\s*"', text, re.M), "don't hard-code the version in pyproject.toml"


def test_cli_version(capsys):
    from filesync import cli

    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == f"FileSync {filesync.__version__}"


def test_runs_record_app_version(env):
    env.s("a.jpg")
    out = env.run()
    rec = history.recent(env.conn, 1)[0]
    assert rec.id == out.run_id and rec.app_version == filesync.__version__
    with open(rec.log_path, encoding="utf-8") as f:
        assert f"FileSync {filesync.__version__}" in f.readline()


def test_old_database_is_upgraded_in_place(tmp_path, monkeypatch):
    """A database from before versioning (no app_version column, user_version 0) keeps its history."""
    home = tmp_path / "oldhome"
    home.mkdir()
    monkeypatch.setenv("FILESYNC_HOME", str(home))
    old = sqlite3.connect(home / "filesync.db")
    old.executescript("""
        CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, pair_id TEXT NOT NULL, pair_name TEXT NOT NULL,
            kind TEXT NOT NULL, trigger TEXT NOT NULL DEFAULT 'manual', started TEXT NOT NULL, finished TEXT,
            status TEXT NOT NULL, message TEXT, summary TEXT, log_path TEXT);
        INSERT INTO runs(pair_id, pair_name, kind, started, status, message) VALUES ('p', 'Music', 'run', '2026-11-26T10:00:00', 'ok', 'old run');
    """)
    old.commit()
    old.close()

    conn = db.connect()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    [rec] = history.recent(conn, 10)
    assert rec.message == "old run" and rec.app_version is None
    conn.close()
    db.connect().close()  # running again is a no-op


def test_newer_database_is_refused(tmp_path, monkeypatch):
    home = tmp_path / "newhome"
    home.mkdir()
    monkeypatch.setenv("FILESYNC_HOME", str(home))
    c = sqlite3.connect(home / "filesync.db")
    c.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    c.close()
    with pytest.raises(RuntimeError, match="newer version"):
        db.connect()
