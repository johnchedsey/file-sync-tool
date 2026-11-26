"""Scheduler XML and CLI smoke tests (no task is actually registered)."""

import os
import xml.etree.ElementTree as ET

from filesync import cli, config as config_mod
from filesync.config import Schedule
from filesync.scheduler import task_xml

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def test_task_xml_daily_and_weekly():
    root = ET.fromstring(task_xml(Schedule(kind="daily", time="02:30")).split("\n", 1)[1])
    assert root.find(".//t:StartWhenAvailable", NS).text == "true"
    assert root.find(".//t:ScheduleByDay", NS) is not None
    assert "run --all --trigger scheduled" in root.find(".//t:Arguments", NS).text
    root = ET.fromstring(task_xml(Schedule(kind="weekly", time="03:00", day="sat")).split("\n", 1)[1])
    assert root.find(".//t:Saturday", NS) is not None


def test_cli_pair_add_preview_run_quarantine(tmp_path, capsys):
    src, dst = tmp_path / "s", tmp_path / "b"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_text("a")
    (src / "b.txt").write_text("b")
    assert cli.main(["pair", "add", "test", str(src), str(dst)]) == 0
    assert cli.main(["pair", "add", "bad", str(src), str(src / "inner")]) == 2  # overlap refused
    assert cli.main(["preview", "test", "--csv", str(tmp_path / "p.csv")]) == 0
    assert "New files" in capsys.readouterr().out
    assert cli.main(["run", "test"]) == 0
    assert (dst / "a.txt").read_text() == "a"
    os.remove(src / "b.txt")
    assert cli.main(["run", "test"]) == 0
    capsys.readouterr()
    assert cli.main(["quarantine", "list", "test"]) == 0
    assert "b.txt" in capsys.readouterr().out
    assert cli.main(["quarantine", "delete", "test", "--all-held", "--yes"]) == 0
    assert cli.main(["status"]) == 0
    assert "0 files awaiting review" in capsys.readouterr().out
    assert [p.name for p in config_mod.load().pairs] == ["test"]
