"""Folder pairs and app settings, stored as JSON in the app-data folder."""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, fields

from . import appdata
from .lock import config_lock
from .scanner import DEFAULT_EXCLUDES, ScanOptions

GB = 1024**3


class ConfigError(Exception):
    """config.json exists but can't be read. FileSync stops rather than overwrite it."""


class PairNotFound(KeyError):
    """No folder pair has this name or id."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else "no such folder pair"

#: Characters a pair name may not contain (they aren't allowed in Windows file names,
#: and the name is used in run log file names).
INVALID_NAME_CHARS = '<>:"/\\|?*'


def pair_name_problem(name: str) -> str | None:
    """Why ``name`` can't be used for a new or renamed pair, or None if it's fine.
    Only checked when a pair is added or edited: an existing config.json loads as it is."""
    if not name.strip():
        return "A name is required."
    bad = sorted({c for c in name if c in INVALID_NAME_CHARS or ord(c) < 32})
    if bad:
        shown = " ".join("(tab)" if c == "\t" else repr(c)[1:-1] if ord(c) < 32 else c for c in bad)
        return f"A pair name can't contain these characters: {shown}"
    if name != name.rstrip(". "):
        return "A pair name can't end with a dot or a space."
    return None


@dataclass
class FolderPair:
    name: str
    source: str
    backup: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    enabled: bool = True
    extra_excludes: list[str] = field(default_factory=list)
    skip_hidden_system: bool = False
    include_encrypted: bool = False
    verify: bool = False
    #: Recorded when the pair is first initialised. No file is written to the source.
    source_volume_serial: int | None = None
    source_volume_label: str | None = None
    #: The same ID is written to <backup>\.filesync-id.
    backup_id: str | None = None

    def scan_options(self, *, for_source: bool) -> ScanOptions:
        return ScanOptions(
            excludes=tuple(DEFAULT_EXCLUDES) + tuple(self.extra_excludes),
            skip_hidden_system=self.skip_hidden_system and for_source,
            include_encrypted=self.include_encrypted or not for_source,
        )


@dataclass
class Schedule:
    kind: str = "daily"  # daily | weekly
    time: str = "02:00"
    day: str = "SUN"  # weekly only
    enabled: bool = False


@dataclass
class Settings:
    reserve_percent: float = 10.0
    reserve_min_gb: float = 50.0
    max_delete_count: int = 500
    max_delete_percent: float = 5.0
    #: Updates (backup files replaced by a new version) one run may make without review.
    max_update_count: int = 500
    max_update_percent: float = 5.0
    auto_purge_days: int | None = None  # opt-in; None = never purge automatically
    schedule: Schedule = field(default_factory=Schedule)


@dataclass
class AppConfig:
    pairs: list[FolderPair] = field(default_factory=list)
    settings: Settings = field(default_factory=Settings)

    def get(self, name_or_id: str) -> FolderPair:
        for p in self.pairs:
            if p.id == name_or_id or p.name.lower() == name_or_id.lower():
                return p
        raise PairNotFound(f"no folder pair named {name_or_id!r}")

    def source_roots(self) -> list[str]:
        return [os.path.abspath(p.source) for p in self.pairs]


def config_path() -> str:
    return appdata.path("config.json")


def _load() -> AppConfig:
    p = config_path()
    if not os.path.exists(p):
        return AppConfig()
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        settings_raw = raw.get("settings", {})
        sched = Schedule(**settings_raw.pop("schedule", {}))
        return AppConfig(
            pairs=[FolderPair(**pr) for pr in raw.get("pairs", [])],
            settings=Settings(schedule=sched, **settings_raw),
        )
    except (ValueError, TypeError, AttributeError, UnicodeDecodeError) as e:  # JSONDecodeError is a ValueError
        raise ConfigError(
            f"FileSync's settings file {p} can't be read ({e}). FileSync won't change it. "
            "Fix it, or restore it from a backup, then try again."
        ) from None


def _write(cfg: AppConfig) -> None:
    appdata.atomic_write_text(config_path(), json.dumps(asdict(cfg), indent=2))


def load() -> AppConfig:
    with config_lock():
        return _load()


def save(cfg: AppConfig) -> None:
    """Write the whole config. This replaces pairs and settings that another process changed
    since ``cfg`` was loaded, so code that changes one thing uses ``update_pair``,
    ``add_pair``, ``remove_pair`` or ``update_settings`` instead."""
    with config_lock():
        _write(cfg)


@contextlib.contextmanager
def editing() -> Iterator[AppConfig]:
    """Load the config, let the caller change it, and save it, all under the config lock,
    so a change made meanwhile by another FileSync process (a scheduled run, the CLI,
    the GUI) is never overwritten. Nothing is saved if the block raises."""
    with config_lock():
        cfg = _load()
        yield cfg
        _write(cfg)


_PAIR_FIELDS = {f.name for f in fields(FolderPair)}
_SETTINGS_FIELDS = {f.name for f in fields(Settings)}


def _patch(obj, allowed: set[str], changes: dict) -> None:
    for k, v in changes.items():
        if k not in allowed:
            raise AttributeError(f"{type(obj).__name__} has no field {k!r}")
        # A callable gets the value on disk and returns the new one (read-modify-write under the lock).
        setattr(obj, k, v(getattr(obj, k)) if callable(v) else v)


def update_pair(pair_id: str, **changes) -> FolderPair | None:
    """Change some fields of one pair, found by id, in the config on disk. Returns the updated
    pair, or None if it no longer exists (a removed pair is never brought back)."""
    with editing() as cfg:
        pair = next((p for p in cfg.pairs if p.id == pair_id), None)
        if pair is not None:
            _patch(pair, _PAIR_FIELDS, changes)
    return pair


def add_pair(pair: FolderPair) -> None:
    with editing() as cfg:
        cfg.pairs.append(pair)


def remove_pair(pair_id: str) -> None:
    with editing() as cfg:
        cfg.pairs = [p for p in cfg.pairs if p.id != pair_id]


def update_settings(**changes) -> Settings:
    with editing() as cfg:
        _patch(cfg.settings, _SETTINGS_FIELDS, changes)
    return cfg.settings
