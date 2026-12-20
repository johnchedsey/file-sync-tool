"""Windows Task Scheduler integration through schtasks.exe and a task XML definition."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from xml.sax.saxutils import escape

from . import appdata
from .config import Schedule

TASK_NAME = r"FileSync\Nightly"
DAYS = {"MON": "Monday", "TUE": "Tuesday", "WED": "Wednesday", "THU": "Thursday", "FRI": "Friday", "SAT": "Saturday", "SUN": "Sunday"}


def _pythonw() -> str:
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def task_xml(s: Schedule, command: str | None = None, arguments: str | None = None) -> str:
    hh, mm = (int(x) for x in s.time.split(":"))
    start = dt.datetime.combine(dt.date.today(), dt.time(hh, mm)).isoformat()
    if s.kind == "weekly":
        day = DAYS[s.day.upper()[:3]]
        schedule = f"<ScheduleByWeek><DaysOfWeek><{day} /></DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek>"
    else:
        schedule = "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"
    command = command or _pythonw()
    arguments = arguments or "-m filesync.cli run --all --trigger scheduled --quiet"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>FileSync: echo source folders to backup (never modifies sources)</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger><StartBoundary>{start}</StartBoundary><Enabled>true</Enabled>{schedule}</CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT72H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments></Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True)


def install(s: Schedule) -> None:
    path = appdata.path("scheduled-task.xml")  # kept for reference; overwritten each time
    with open(path, "w", encoding="utf-16") as f:
        f.write(task_xml(s))
    r = _schtasks("/Create", "/TN", TASK_NAME, "/XML", path, "/F")
    if r.returncode != 0:
        raise RuntimeError(f"schtasks failed: {r.stderr.strip() or r.stdout.strip()}")


def remove() -> None:
    _schtasks("/Delete", "/TN", TASK_NAME, "/F")


def query() -> str | None:
    r = _schtasks("/Query", "/TN", TASK_NAME, "/FO", "LIST")
    return r.stdout.strip() if r.returncode == 0 else None


def run_now() -> bool:
    return _schtasks("/Run", "/TN", TASK_NAME).returncode == 0
