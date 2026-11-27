"""Low-level Windows filesystem helpers (read-only queries + path handling).

Nothing in this module writes anything. The only attribute *setter* lives in
dest.py so it can be path-guarded.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from dataclasses import dataclass

# File attribute flags (winnt.h)
FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_ARCHIVE = 0x20
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_ENCRYPTED = 0x4000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000

#: Attributes mirrored from source to backup. Archive is deliberately excluded.
MIRRORED_ATTRS = FILE_ATTRIBUTE_READONLY | FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM
CLOUD_ATTRS = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_WRITE_PROTECT = 19
ERROR_NOT_READY = 21
ERROR_BAD_NETPATH = 53
ERROR_DEV_NOT_EXIST = 55
ERROR_DEVICE_NOT_CONNECTED = 1167
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33

IS_WINDOWS = sys.platform == "win32"


def long_path(path: str) -> str:
    r"""Return an absolute path with the \\?\ prefix so >260-char paths work."""
    if not IS_WINDOWS:
        return os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def plain_path(path: str) -> str:
    r"""Strip a \\?\ prefix (for display and comparisons)."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def resolved(path: str) -> str:
    """Fully resolved (junctions/symlinks/subst followed), normcased, no prefix."""
    return os.path.normcase(plain_path(os.path.realpath(plain_path(os.path.abspath(path)))))


def is_within(child: str, parent: str) -> bool:
    """True if resolved ``child`` equals or is inside resolved ``parent``."""
    c, p = resolved(child), resolved(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:  # different drives
        return False


def existing_ancestor(path: str) -> str | None:
    """The nearest folder at or above ``path`` that exists, or None when there is none
    (the drive or share isn't there) or the nearest existing item is a file."""
    p = os.path.abspath(path)
    while not os.path.exists(long_path(p)):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    return p if os.path.isdir(long_path(p)) else None


def rel_key(rel: str) -> str:
    """Case-insensitive key for a relative path (Windows semantics)."""
    return os.path.normcase(rel)


@dataclass(frozen=True)
class VolumeInfo:
    mount_point: str
    serial: int
    label: str
    fs_name: str


def volume_info(path: str) -> VolumeInfo | None:
    """Read-only query of the volume that holds ``path``."""
    if not IS_WINDOWS:
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_unicode_buffer(1024)
    if not k32.GetVolumePathNameW(wintypes.LPCWSTR(plain_path(os.path.abspath(path))), buf, 1024):
        return None
    mount = buf.value
    label = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD()
    max_len = wintypes.DWORD()
    flags = wintypes.DWORD()
    ok = k32.GetVolumeInformationW(
        wintypes.LPCWSTR(mount), label, 261, ctypes.byref(serial),
        ctypes.byref(max_len), ctypes.byref(flags), fs, 261,
    )
    if not ok:
        return None
    return VolumeInfo(mount, serial.value, label.value, fs.value)


def get_attributes(path: str) -> int | None:
    """Read file attributes (read-only query). None if the file is missing."""
    if not IS_WINDOWS:
        return 0
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileAttributesW.restype = wintypes.DWORD
    attrs = k32.GetFileAttributesW(wintypes.LPCWSTR(long_path(path)))
    if attrs == 0xFFFFFFFF:
        return None
    return attrs


def winerror(exc: OSError) -> int | None:
    return getattr(exc, "winerror", None)


def is_in_use(exc: OSError) -> bool:
    return winerror(exc) in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION)


def last_access_updates_enabled() -> str:
    """Describe the NTFS last-access-time setting (informational only)."""
    if not IS_WINDOWS:
        return "unknown"
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            value, _ = winreg.QueryValueEx(k, "NtfsDisableLastAccessUpdate")
    except OSError:
        return "unknown"
    # Low bit: 1 = disabled, 0 = enabled. 0x8000000x = system managed.
    disabled = value & 1
    managed = value & 0x80000000
    state = "disabled" if disabled else "enabled"
    return f"{state} ({'system managed' if managed else 'user set'})"
