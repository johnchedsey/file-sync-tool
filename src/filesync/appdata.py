"""Location of FileSync's own state (config, history DB, logs, locks).

This is the only place outside dest.py that writes files, and it may only
write inside the app-data folder: %APPDATA%\\FileSync, or %FILESYNC_HOME% if
set (tests use this).
"""

from __future__ import annotations

import os
import time
import uuid


def home() -> str:
    base = os.environ.get("FILESYNC_HOME") or os.path.join(
        os.environ.get("APPDATA") or os.path.expanduser("~"), "FileSync"
    )
    os.makedirs(base, exist_ok=True)
    return base


def path(*parts: str) -> str:
    p = os.path.join(home(), *parts)
    _assert_inside(p)
    return p


def _assert_inside(p: str) -> None:
    h = os.path.normcase(os.path.abspath(home()))
    if os.path.commonpath([os.path.normcase(os.path.abspath(p)), h]) != h:
        raise PermissionError(f"app-data write outside {h}: {p}")


def remove_file(p: str) -> None:
    """Delete one of FileSync's own state files (never anything outside the app-data folder)."""
    _assert_inside(p)
    try:
        os.remove(p)
    except FileNotFoundError:
        pass


def atomic_write_text(p: str, text: str) -> None:
    _assert_inside(p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    # A temp name of its own, so two writers never share (and clobber) one temp file.
    tmp = f"{p}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        for delay in (0.05, 0.2, 0.5, None):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:  # the target is open in another program (e.g. antivirus)
                if delay is None:
                    raise
                time.sleep(delay)
    finally:
        if os.path.lexists(tmp):
            os.remove(tmp)
