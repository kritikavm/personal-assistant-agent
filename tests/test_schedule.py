"""M15 Layer A: the launchd plist, schedule install/uninstall and doctor's schedule line (FR-12), no launchctl."""
import json

import plistlib
import subprocess
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from assistant import cli, config, schedule
from tests.fakes import FakeReminders


TZ = ZoneInfo("America/Los_Angeles")  # the example preferences' time zone

class Launchctl:
    """Records launchctl calls; `print` answers `loaded`."""

    def __init__(self, bootstrap_code=0, loaded=True):
        self.calls, self.bootstrap_code, self.is_loaded = [], bootstrap_code, loaded

    def __call__(self, args):
        self.calls.append(list(args))
        code = {"bootstrap": self.bootstrap_code, "print": 0 if self.is_loaded else 113, "bootout": 0}[args[0]]
        return subprocess.CompletedProcess(args, code, "", "Bootstrap failed: 5: Input/output error" if code else "")


def test_rendered_plist(tmp_path):
    plist = plistlib.loads(schedule.render(time(7, 5), tmp_path / "data"))
    assert plist["Label"] == "com.assistant.daily"
    assert plist["ProgramArguments"] == [str(schedule.PROGRAM), "run", "scheduled"]
    assert plist["StartCalendarInterval"] == {"Hour": 7, "Minute": 5}
    assert plist["WorkingDirectory"] == str(schedule.REPO)
    assert plist["EnvironmentVariables"] == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}  # nothing else, no billing vars (S-7)
    assert plist["Umask"] == 0o077 and plist["RunAtLoad"] is False
    assert plist["StandardOutPath"] == "/dev/null"  # the brief isn't copied anywhere else
    assert plist["StandardErrorPath"] == str(tmp_path / "data" / "logs" / "launchd.err")


def test_paths_are_xml_escaped(tmp_path):
    plist = plistlib.loads(schedule.render(time(8, 0), tmp_path / "a&b<c>"))
    assert plist["StandardErrorPath"].startswith(str(tmp_path / "a&b<c>"))


def test_install_writes_644_and_reloads(tmp_path):
    lc = Launchctl()
    path = schedule.install(time(8, 0), tmp_path / "data", home=tmp_path, launchctl=lc)
    assert path == tmp_path / "Library/LaunchAgents/com.assistant.daily.plist"
    assert oct(path.stat().st_mode & 0o777) == "0o644"
    assert [c[0] for c in lc.calls] == ["bootout", "bootstrap"] and lc.calls[1][2] == str(path)
    assert schedule.installed(tmp_path) == schedule.Installed(8, 0, str(schedule.PROGRAM))


def test_install_creates_the_stderr_file_as_600(tmp_path):
    data = tmp_path / "data"
    schedule.install(time(8, 0), data, home=tmp_path, launchctl=Launchctl())
    err = data / "logs" / "launchd.err"
    assert err.exists() and oct(err.stat().st_mode & 0o777) == "0o600"
    err.chmod(0o644)  # e.g. created by launchd before this fix
    schedule.install(time(8, 0), data, home=tmp_path, launchctl=Launchctl())
    assert oct(err.stat().st_mode & 0o777) == "0o600"


def test_failed_bootstrap_is_an_error(tmp_path):
    with pytest.raises(schedule.ScheduleError, match="bootstrap failed"):
        schedule.install(time(8, 0), tmp_path / "data", home=tmp_path, launchctl=Launchctl(bootstrap_code=5))


def test_uninstall(tmp_path):
    lc = Launchctl()
    assert schedule.uninstall(home=tmp_path, launchctl=lc) is False
    schedule.install(time(8, 0), tmp_path / "data", home=tmp_path, launchctl=lc)
    assert schedule.uninstall(home=tmp_path, launchctl=lc) is True
    assert not schedule.plist_path(tmp_path).exists() and lc.calls[-1][0] == "bootout"


def test_mismatch():
    ok = schedule.Installed(8, 0, str(schedule.PROGRAM))
    assert schedule.mismatch(ok, time(8, 0)) == []
    assert "runs at 08:00 but morning_brief.time is 07:30" in schedule.mismatch(ok, time(7, 30))[0]
    moved = schedule.Installed(8, 0, "/old/place/.venv/bin/assistant")
    assert "not this project's" in schedule.mismatch(moved, time(8, 0))[0]


# --- CLI and doctor ------------------------------------------------------------------------------------------


@pytest.fixture
def data(tmp_path, monkeypatch):
    import shutil

    d = tmp_path / "data"
    config.ensure_data_dir(d)
    shutil.copy(schedule.REPO / "examples" / "preferences.yaml", d / "preferences.yaml")
    (d / "preferences.yaml").chmod(0o600)
    monkeypatch.setattr(config, "default_data_dir", lambda: d)
    monkeypatch.setattr(cli, "reminders_client", FakeReminders)
    return d


def test_cli_install_and_uninstall(data, monkeypatch, no_launchd):
    lc = Launchctl()
    monkeypatch.setattr(schedule, "run_launchctl", lc)
    out = CliRunner().invoke(cli.app, ["schedule", "install"])
    assert out.exit_code == 0, out.output
    assert "every day at 08:00" in out.output and schedule.plist_path(no_launchd).exists()
    assert '"event": "schedule_installed"' in "".join(p.read_text() for p in (data / "logs").glob("*.jsonl"))
    assert "No reminder-time checks pending" in out.output  # no tasks with a deadline: no checks job (M19)
    schedule.refresh_checks([datetime(2026, 12, 2, 18, 0, tzinfo=TZ)], None, data, no_launchd, lc)  # one pending check
    out = CliRunner().invoke(cli.app, ["schedule", "uninstall"])
    assert out.exit_code == 0 and "Removed the morning brief job" in out.output and "Removed the reminder checks job" in out.output
    assert not schedule.plist_path(no_launchd).exists() and not schedule.plist_path(no_launchd, schedule.CHECKS_LABEL).exists()
    log = "".join(p.read_text() for p in (data / "logs").glob("*.jsonl"))
    assert '"flow": "schedule.uninstall"' in log and '"event": "schedule_uninstalled"' in log
    out = CliRunner().invoke(cli.app, ["schedule", "uninstall"])
    assert out.exit_code == 0 and "No morning brief job was installed" in out.output and "No reminder checks job was installed" in out.output
    assert '"event": "schedule_not_installed"' in "".join(p.read_text() for p in (data / "logs").glob("*.jsonl"))


def test_cli_uninstall_works_with_bad_preferences_and_logs_in_utc(data, monkeypatch, no_launchd):
    schedule.install(time(8, 0), data, home=no_launchd, launchctl=Launchctl())
    monkeypatch.setattr(schedule, "run_launchctl", Launchctl())
    (data / "preferences.yaml").write_text("not: [valid")
    out = CliRunner().invoke(cli.app, ["schedule", "uninstall"])
    assert out.exit_code == 0 and "Removed the morning brief job" in out.output and not schedule.plist_path(no_launchd).exists()
    lines = [json.loads(x) for p in (data / "logs").glob("*.jsonl") for x in p.read_text().splitlines()]
    (ev,) = [x for x in lines if x["event"] == "schedule_uninstalled"]
    assert ev["ts"].endswith("+00:00") and ev["kind"] == "daily"


def test_cli_uninstall_still_works_when_the_log_cant_be_written(data, monkeypatch, no_launchd):
    schedule.install(time(8, 0), data, home=no_launchd, launchctl=Launchctl())
    monkeypatch.setattr(schedule, "run_launchctl", Launchctl())

    def unwritable(*a, **k):
        raise PermissionError("logs")

    monkeypatch.setattr(cli.RunLog, "__enter__", unwritable)
    out = CliRunner().invoke(cli.app, ["schedule", "uninstall"])
    assert out.exit_code == 0 and "Removed the morning brief job" in out.output and not schedule.plist_path(no_launchd).exists()


def test_cli_uninstall_failure_is_logged(data, monkeypatch, no_launchd):
    def broken(home, label):
        raise OSError("plist")

    monkeypatch.setattr(schedule, "uninstall", broken)
    out = CliRunner().invoke(cli.app, ["schedule", "uninstall"])
    assert out.exit_code == 1 and "couldn't remove the daily job (OSError)" in out.output and "couldn't remove the checks job (OSError)" in out.output
    log = "".join(p.read_text() for p in (data / "logs").glob("*.jsonl"))
    assert '"error_code": "OSError"' in log and '"status": "failed"' in log


def test_cli_install_failure(data, monkeypatch):
    monkeypatch.setattr(schedule, "run_launchctl", Launchctl(bootstrap_code=5))
    out = CliRunner().invoke(cli.app, ["schedule", "install"])
    assert out.exit_code == 1 and "bootstrap failed" in out.output


def doctor_line(monkeypatch, lc=None):
    if lc:
        monkeypatch.setattr(schedule, "run_launchctl", lc)
    out = CliRunner().invoke(cli.app, ["doctor"])
    return [line for line in out.output.splitlines() if "Schedule:" in line]


def test_doctor_not_installed(data, monkeypatch):
    assert doctor_line(monkeypatch) == ["WARN  Schedule: not installed, so the morning brief won't run on its own; run `assistant schedule install`"]


def test_doctor_ok(data, monkeypatch, no_launchd):
    schedule.install(time(8, 0), data, home=no_launchd, launchctl=Launchctl())
    assert doctor_line(monkeypatch, Launchctl()) == ["OK    Schedule: launchd runs `assistant run scheduled` daily at 08:00"]


def test_doctor_time_changed(data, monkeypatch, no_launchd):
    schedule.install(time(7, 0), data, home=no_launchd, launchctl=Launchctl())
    (line,) = doctor_line(monkeypatch, Launchctl())
    assert line.startswith("WARN  Schedule: it runs at 07:00 but morning_brief.time is 08:00") and "schedule install" in line


def test_doctor_not_loaded(data, monkeypatch, no_launchd):
    schedule.install(time(8, 0), data, home=no_launchd, launchctl=Launchctl())
    assert doctor_line(monkeypatch, Launchctl(loaded=False)) == ["WARN  Schedule: installed but not loaded in launchd; run `assistant schedule install`"]


def test_doctor_unreadable_plist(data, monkeypatch, no_launchd):
    path = schedule.plist_path(no_launchd)
    path.parent.mkdir(parents=True)
    path.write_text("not a plist")
    (line,) = doctor_line(monkeypatch)
    assert line.startswith("WARN  Schedule: the installed plist can't be read")


def test_template_has_no_secrets_or_personal_values():
    text = schedule.TEMPLATE.read_text()
    assert "${" in text and "/Users/" not in text
    assert "ANTHROPIC" not in text and "API_KEY" not in text and "TOKEN" not in text.upper()


# --- M17 step 4: the urgent-checks job (FR-41, ARCHITECTURE §13.1) ----------------------------------------


def test_rendered_checks_plist(tmp_path):
    plist = plistlib.loads(schedule.render_checks([time(11, 0), time(15, 30)], tmp_path / "data"))
    assert plist["Label"] == "com.assistant.checks"
    assert plist["ProgramArguments"] == [str(schedule.PROGRAM), "check", "urgent"]
    assert plist["StartCalendarInterval"] == [{"Hour": 11, "Minute": 0}, {"Hour": 15, "Minute": 30}]
    assert plist["EnvironmentVariables"] == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    assert plist["Umask"] == 63 and plist["RunAtLoad"] is False and plist["StandardOutPath"] == "/dev/null"
    assert plist["StandardErrorPath"] == str(tmp_path / "data" / "logs" / "launchd.err")
    assert plist["WorkingDirectory"] == str(schedule.REPO)


def test_checks_plist_paths_are_escaped_in_one_pass(tmp_path):
    plist = plistlib.loads(schedule.render_checks([time(11, 0)], tmp_path / "a&b$intervals<c>"))
    assert plist["StandardErrorPath"].endswith("a&b$intervals<c>/logs/launchd.err")


def test_checks_plist_needs_a_time(tmp_path):
    with pytest.raises(ValueError):
        schedule.render_checks([], tmp_path)


def test_install_checks_and_empty_list_removes_the_job(tmp_path):
    lc = Launchctl()
    path = schedule.install_checks([time(11, 0), time(15, 0)], tmp_path / "data", home=tmp_path, launchctl=lc)
    assert path == schedule.plist_path(tmp_path, schedule.CHECKS_LABEL) and oct(path.stat().st_mode)[-3:] == "644"
    assert schedule.installed_checks(tmp_path) == schedule.InstalledChecks(((11, 0), (15, 0)), str(schedule.PROGRAM))
    assert ["bootstrap", schedule.domain(), str(path)] in lc.calls
    assert schedule.install_checks([], tmp_path / "data", home=tmp_path, launchctl=lc) is None
    assert not path.exists() and schedule.installed_checks(tmp_path) is None


def test_checks_mismatch():
    ok = schedule.InstalledChecks(((11, 0), (15, 0)), str(schedule.PROGRAM))
    assert schedule.checks_mismatch(ok, [time(11, 0), time(15, 0)]) == []
    assert "run at 11:00, 15:00 but reminders.urgent_checks is 12:00" in schedule.checks_mismatch(ok, [time(12, 0)])[0]
    assert "is none" in schedule.checks_mismatch(ok, [])[0]
    moved = schedule.InstalledChecks(((11, 0),), "/elsewhere/assistant")
    assert "not this project's" in schedule.checks_mismatch(moved, [time(11, 0)])[-1]


def test_uninstall_removes_the_checks_job_even_if_the_daily_one_fails(data, monkeypatch, no_launchd):
    schedule.install_checks([time(11, 0)], data, home=no_launchd, launchctl=Launchctl())
    real = schedule.uninstall

    def daily_broken(home, label):
        if label == schedule.LABEL:
            raise OSError("plist")
        return real(home, Launchctl(), label)

    monkeypatch.setattr(schedule, "uninstall", daily_broken)
    out = CliRunner().invoke(cli.app, ["schedule", "uninstall"])
    assert out.exit_code == 1 and "couldn't remove the daily job" in out.output and "Removed the reminder checks job" in out.output
    assert not schedule.plist_path(no_launchd, schedule.CHECKS_LABEL).exists()


def task_due(data, when):
    from assistant.tasks_store import TaskStore

    TaskStore(data, TZ).add({"title": "Send the form", "category": "personal", "priority": "medium", "deadline": when.isoformat()})


def test_cli_install_replaces_the_old_urgent_checks_job(data, monkeypatch, no_launchd):
    """M19: `schedule install` writes one dated entry per pending deadline check, in place of the 11:00/15:00 job."""
    schedule.install_checks([time(11, 0), time(15, 0)], data, home=no_launchd, launchctl=Launchctl())  # the old job
    later = (datetime.now(TZ) + timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)  # check 13:00, outside quiet hours
    task_due(data, later)
    monkeypatch.setattr(schedule, "run_launchctl", Launchctl())
    out = CliRunner().invoke(cli.app, ["schedule", "install"])
    assert out.exit_code == 0, out.output
    assert "Checks job: 1 reminder-time check(s) in the next 7 days" in out.output
    check = later - timedelta(hours=2)
    assert schedule.installed_entries(no_launchd) == ((check.month, check.day, check.hour, check.minute),)
    plist = plistlib.loads(schedule.plist_path(no_launchd, schedule.CHECKS_LABEL).read_bytes())
    assert plist["ProgramArguments"][1:] == ["check", "scheduled"]


def test_cli_install_with_no_check_times(data, monkeypatch, no_launchd):
    schedule.install_checks([time(11, 0)], data, home=no_launchd, launchctl=Launchctl())  # the old job is removed
    monkeypatch.setattr(schedule, "run_launchctl", Launchctl())
    out = CliRunner().invoke(cli.app, ["schedule", "install"])
    assert out.exit_code == 0, out.output
    assert "no checks job is installed" in out.output and not schedule.plist_path(no_launchd, schedule.CHECKS_LABEL).exists()
    assert checks_doctor_line(monkeypatch) == ["OK    Reminder checks: none pending, and no checks job is installed"]


def checks_doctor_line(monkeypatch, lc=None):
    if lc:
        monkeypatch.setattr(schedule, "run_launchctl", lc)
    out = CliRunner().invoke(cli.app, ["doctor"])
    return [line for line in out.output.splitlines() if "Reminder checks:" in line]


def test_doctor_checks_lines(data, monkeypatch, no_launchd):
    assert checks_doctor_line(monkeypatch) == ["OK    Reminder checks: none pending, and no checks job is installed"]
    schedule.install_checks([time(11, 0), time(15, 0)], data, home=no_launchd, launchctl=Launchctl())
    assert "the old urgent-checks job (11:00/15:00) is still installed" in checks_doctor_line(monkeypatch, Launchctl())[0]
    schedule.uninstall(no_launchd, Launchctl(), schedule.CHECKS_LABEL)
    later = (datetime.now(TZ) + timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)  # check 13:00, outside quiet hours
    task_due(data, later)
    assert "differ from the open tasks' deadlines" in checks_doctor_line(monkeypatch, Launchctl())[0]
    schedule.refresh_checks([later - timedelta(hours=2)], None, data, no_launchd, Launchctl())
    assert checks_doctor_line(monkeypatch, Launchctl()) == ["OK    Reminder checks: 1 pending in the next 7 days"]
    assert checks_doctor_line(monkeypatch, Launchctl(loaded=False)) == [
        "WARN  Reminder checks: installed but not loaded in launchd, so no check runs; run `assistant schedule install`"]  # 2026-12-04
    schedule.plist_path(no_launchd, schedule.CHECKS_LABEL).write_text("not a plist")
    assert "can't be read" in checks_doctor_line(monkeypatch)[0]


def test_checks_template_has_no_secrets_or_personal_values():
    text = schedule.CHECKS_TEMPLATE.read_text()
    assert "/Users/" not in text and "ANTHROPIC" not in text and "@" not in text
