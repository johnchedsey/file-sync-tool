"""Folder pairs and app settings, stored as JSON in the app-data folder."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field

from . import appdata
from .scanner import DEFAULT_EXCLUDES, ScanOptions

GB = 1024**3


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
        raise KeyError(f"no folder pair named {name_or_id!r}")

    def source_roots(self) -> list[str]:
        return [os.path.abspath(p.source) for p in self.pairs]


def config_path() -> str:
    return appdata.path("config.json")


def load() -> AppConfig:
    p = config_path()
    if not os.path.exists(p):
        return AppConfig()
    with open(p, encoding="utf-8") as f:
        raw = json.load(f)
    settings_raw = raw.get("settings", {})
    sched = Schedule(**settings_raw.pop("schedule", {}))
    return AppConfig(
        pairs=[FolderPair(**pr) for pr in raw.get("pairs", [])],
        settings=Settings(schedule=sched, **settings_raw),
    )


def save(cfg: AppConfig) -> None:
    appdata.atomic_write_text(config_path(), json.dumps(asdict(cfg), indent=2))
