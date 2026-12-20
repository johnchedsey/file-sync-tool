"""Schedule, safety thresholds, disk reserve, auto-purge and start-with-Windows."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt, QTime
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QSpinBox, QTimeEdit, QVBoxLayout, QWidget,
)

from .. import __version__, appdata, db, scheduler
from .. import config as config_mod

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "FileSync"


def _startup_command() -> str:
    exe = scheduler._pythonw()
    return f'"{exe}" -m filesync.gui.app --minimized'


def startup_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
            return True
    except OSError:
        return False


def set_startup(enabled: bool) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE)
            except FileNotFoundError:
                pass


class SettingsView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.cfg = config_mod.load()
        s = self.cfg.settings
        lay = QVBoxLayout(self)

        g = QGroupBox("Automatic sync (Windows Task Scheduler)")
        f = QFormLayout(g)
        self.kind = QComboBox()
        self.kind.addItems(["daily", "weekly"])
        self.kind.setCurrentText(s.schedule.kind)
        f.addRow("Frequency:", self.kind)
        self.day = QComboBox()
        self.day.addItems(list(scheduler.DAYS))
        self.day.setCurrentText(s.schedule.day)
        f.addRow("Day (weekly):", self.day)
        self.time = QTimeEdit(QTime.fromString(s.schedule.time, "HH:mm"))
        self.time.setDisplayFormat("HH:mm")
        f.addRow("Time:", self.time)
        row = QHBoxLayout()
        b = QPushButton("Install / update schedule")
        b.clicked.connect(self._install)
        row.addWidget(b)
        b = QPushButton("Remove schedule")
        b.clicked.connect(self._remove)
        row.addWidget(b)
        b = QPushButton("Run scheduled task now")
        b.clicked.connect(lambda: scheduler.run_now() or QMessageBox.warning(self, "Schedule", "No scheduled task installed."))
        row.addWidget(b)
        row.addStretch()
        f.addRow(row)
        self.sched_status = QLabel()
        self.sched_status.setWordWrap(True)
        f.addRow("Status:", self.sched_status)
        note = QLabel("If the PC is off at the scheduled time, the sync runs as soon as possible afterwards. "
                      "The task runs while you are signed in.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray")
        f.addRow(note)
        lay.addWidget(g)

        g = QGroupBox("Safety")
        f = QFormLayout(g)
        self.max_count = QSpinBox(maximum=1_000_000)
        self.max_count.setValue(s.max_delete_count)
        f.addRow("Stop for review if more files than this would be quarantined:", self.max_count)
        self.max_pct = QDoubleSpinBox(maximum=100, decimals=1, suffix=" % of backup")
        self.max_pct.setValue(s.max_delete_percent)
        f.addRow("…or more than (whichever is larger):", self.max_pct)
        self.max_upd_count = QSpinBox(maximum=1_000_000)
        self.max_upd_count.setValue(s.max_update_count)
        f.addRow("Stop for review if more backup files than this would be replaced by new versions:", self.max_upd_count)
        self.max_upd_pct = QDoubleSpinBox(maximum=100, decimals=1, suffix=" % of backup")
        self.max_upd_pct.setValue(s.max_update_percent)
        f.addRow("…or more than (whichever is larger):", self.max_upd_pct)
        self.reserve_pct = QDoubleSpinBox(maximum=90, decimals=1, suffix=" %")
        self.reserve_pct.setValue(s.reserve_percent)
        f.addRow("Warn if backup drive free space would drop below:", self.reserve_pct)
        self.reserve_gb = QDoubleSpinBox(maximum=100_000, decimals=0, suffix=" GB")
        self.reserve_gb.setValue(s.reserve_min_gb)
        f.addRow("…or below (whichever is larger):", self.reserve_gb)
        self.purge = QCheckBox("Automatically delete quarantined files older than")
        self.purge_days = QSpinBox(minimum=1, maximum=3650, suffix=" days")
        self.purge.setChecked(s.auto_purge_days is not None)
        self.purge_days.setValue(s.auto_purge_days or 90)
        prow = QHBoxLayout()
        prow.addWidget(self.purge)
        prow.addWidget(self.purge_days)
        prow.addStretch()
        f.addRow(prow)
        warn = QLabel("Off by default: quarantine is cleared only when you review it.")
        warn.setStyleSheet("color: gray")
        f.addRow(warn)
        lay.addWidget(g)

        g = QGroupBox("Tray app")
        f = QFormLayout(g)
        self.startup = QCheckBox("Start the FileSync tray icon when I sign in to Windows")
        self.startup.setChecked(startup_enabled())
        f.addRow(self.startup)
        lay.addWidget(g)

        save = QPushButton("Save settings")
        save.clicked.connect(self._save)
        lay.addWidget(save)
        lay.addStretch()
        about = QLabel(
            f"FileSync version {__version__} · database schema {db.SCHEMA_VERSION} · "
            f"settings, history and logs in {appdata.home()}"
        )
        about.setStyleSheet("color: gray")
        about.setTextInteractionFlags(about.textInteractionFlags() | Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(about)
        self._refresh_status()

    def _refresh_status(self) -> None:
        info = scheduler.query()
        if not info:
            self.sched_status.setText("Not installed")
            return
        keep = [ln for ln in info.splitlines() if ln.split(":")[0].strip() in ("Next Run Time", "Status", "Last Run Time", "Last Result")]
        self.sched_status.setText("\n".join(keep) or "Installed")

    def _collect(self) -> None:
        self.cfg = config_mod.load()
        s = self.cfg.settings
        s.schedule.kind = self.kind.currentText()
        s.schedule.day = self.day.currentText()
        s.schedule.time = self.time.time().toString("HH:mm")
        s.max_delete_count = self.max_count.value()
        s.max_delete_percent = self.max_pct.value()
        s.max_update_count = self.max_upd_count.value()
        s.max_update_percent = self.max_upd_pct.value()
        s.reserve_percent = self.reserve_pct.value()
        s.reserve_min_gb = self.reserve_gb.value()
        s.auto_purge_days = self.purge_days.value() if self.purge.isChecked() else None

    def _store(self) -> None:
        """Save the settings only: pairs on disk are left as they are."""
        s = self.cfg.settings
        config_mod.update_settings(**{k: getattr(s, k) for k in vars(s)})

    def _save(self) -> None:
        self._collect()
        self._store()
        if sys.platform == "win32":
            set_startup(self.startup.isChecked())
        QMessageBox.information(self, "Settings", "Saved.")

    def _install(self) -> None:
        self._collect()
        try:
            scheduler.install(self.cfg.settings.schedule)
        except RuntimeError as e:
            QMessageBox.warning(self, "Schedule", str(e))
            return
        self.cfg.settings.schedule.enabled = True
        self._store()
        self._refresh_status()

    def _remove(self) -> None:
        scheduler.remove()
        self._collect()
        self.cfg.settings.schedule.enabled = False
        self._store()
        self._refresh_status()
