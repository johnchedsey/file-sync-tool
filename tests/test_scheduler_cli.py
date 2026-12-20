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


# ---------------------------------------------------------------- review findings 12 and 13

import pytest  # noqa: E402

from filesync import engine, scheduler  # noqa: E402


def test_task_time_limit_allows_a_long_first_backup():
    """A first full backup over USB can take more than 12 hours; the pair lock and IgnoreNew
    already prevent overlapping runs, and the limit still frees a hung run eventually."""
    root = ET.fromstring(task_xml(Schedule()).split("\n", 1)[1])
    assert root.find(".//t:ExecutionTimeLimit", NS).text == "PT72H"
    assert root.find(".//t:MultipleInstancesPolicy", NS).text == "IgnoreNew"


def test_cli_unknown_pair_message(env, capsys):
    assert cli.main(["run", "nosuch"]) == 2
    assert "no folder pair named 'nosuch'" in capsys.readouterr().out


def test_cli_does_not_hide_a_keyerror_from_the_engine(env, monkeypatch):
    def boom(*a, **k):
        raise KeyError("internal bug")

    monkeypatch.setattr(engine, "run", boom)
    with pytest.raises(KeyError, match="internal bug"):
        cli.main(["run", "music"])


def test_cli_corrupt_config_gives_a_clear_message_and_is_left_alone(env, capsys):
    path = config_mod.config_path()
    with open(path, "w", encoding="utf-8") as f:
        f.write('{"pairs": [ {"name": "x"')  # truncated
    with open(path, "rb") as f:
        before = f.read()
    for argv in (["status"], ["pair", "add", "y", env.src, env.dst + "2"], ["schedule", "show"]):
        assert cli.main(argv) == 2
        out = capsys.readouterr().out
        assert "config.json" in out and "can't be read" in out
    with open(path, "rb") as f:
        assert f.read() == before


def test_config_editing_never_overwrites_a_corrupt_file(env):
    with open(config_mod.config_path(), "w", encoding="utf-8") as f:
        f.write("not json")
    with pytest.raises(config_mod.ConfigError):
        config_mod.update_pair(env.pair.id, verify=True)
    with open(config_mod.config_path(), encoding="utf-8") as f:
        assert f.read() == "not json"


@pytest.mark.parametrize("argv", [
    ["schedule", "set", "daily", "25:00"], ["schedule", "set", "daily", "2am"], ["schedule", "set", "daily", "02:60"],
    ["schedule", "set", "weekly", "02:00", "--day", "XYZ"],
])
def test_cli_schedule_set_validates_input(env, monkeypatch, argv):
    installed = []
    monkeypatch.setattr(scheduler, "install", lambda s: installed.append(s))
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2  # argparse usage error, not a traceback
    assert installed == []


def test_cli_schedule_set_accepts_valid_input(env, monkeypatch, capsys):
    installed = []
    monkeypatch.setattr(scheduler, "install", lambda s: installed.append(s))
    assert cli.main(["schedule", "set", "weekly", "2:05", "--day", "sat"]) == 0
    assert (installed[0].time, installed[0].day) == ("02:05", "SAT")
    s = config_mod.load().settings.schedule
    assert (s.kind, s.time, s.day, s.enabled) == ("weekly", "02:05", "SAT", True)
