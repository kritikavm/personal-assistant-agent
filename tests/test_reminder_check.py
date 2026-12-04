"""M19 step 4: reminder-time checks (PRD FR-64, FR-67, P6), the 16:00 job check (FR-69, P10) and the per-time
launchd schedule (ARCHITECTURE §15.1). On fakes; not switched on (nothing live calls this code yet)."""

import ast
import json
import plistlib
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from assistant import schedule
from assistant.flows import reminder_check as RC
from assistant.integrations.notes import NotesStatus
from assistant.integrations.reminders import ReminderAccess
from assistant.integrations.sheets import COMPANY, JOB_TITLE, MY_ACTION, ROW_ID, SENDER, STATUS, SUBJECT, SheetStatus, Tab
from assistant.jobs.store import JobRow, JobsState, RowOrigin, load_jobs, save_jobs
from assistant.logging_setup import RunLog
from assistant.plan import held
from assistant.state import SourceType
from tests.fakes.notes import FakeNotes, FakeRead
from tests.fakes.reminders import FakeReminders
from tests.fakes.sheets import SHEET_ID, FakeSheets
from tests.test_urgent_check import DAY, ROOT, TZ, URGENT, World, at, note

EVENING = at(20).isoformat()  # a "by 8 pm" deadline on DAY (Wed 4 Nov 2026)


def check(w: World, now, notes=None, rem=None, clock=None, log=None):
    return RC.check_deadlines(w.data, w.prefs, now, reminders=rem or w.rem, notes=notes or w.notes, clock=clock or (lambda: now), log=log)


def created(w: World):
    return [c for c in w.rem.calls if c[0] == "create"]


# --- check_deadlines: decided at its time -----------------------------------------------------------------------


def test_line_still_there_at_its_time_sends_one_reminder(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING}), ("buy oat milk", {})])
    r = check(w, at(18))
    assert r.status == "ok" and r.sent == [w.ids["call Sam by 8 pm"]] and r.due == 1
    ((_, rid, title, fire_at, notes_),) = created(w)
    assert title == "call Sam by 8 pm" and fire_at == at(18, 1) and notes_ == "Personal"
    assert w.rem.due[rid] == at(20)  # the deadline is the due date
    (record,) = w.state().reminders.values()
    assert record.source_type is SourceType.deadline and record.source_id == w.ids["call Sam by 8 pm"]
    assert w.state().deadline_sent[w.ids["call Sam by 8 pm"]].deadline == at(20)


def test_line_gone_at_its_time_sends_nothing_and_completes_the_task(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING}), ("buy oat milk", {}), ("water the fern", {})])
    r = check(w, at(18), notes=note("buy oat milk", "water the fern"))
    assert r.sent == [] and r.skipped_done == 1 and [t.id for t in r.completed] == [w.ids["call Sam by 8 pm"]]
    assert created(w) == [] and w.ids["call Sam by 8 pm"] not in w.open_ids()


def test_before_its_time_nothing_is_sent(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    assert check(w, at(17, 59)).due == 0 and created(w) == []


def test_ran_twice_sends_once(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    check(w, at(18))
    r = check(w, at(18, 30))
    assert r.due == 0 and len(created(w)) == 1


def test_missed_check_sends_when_the_mac_wakes_if_the_deadline_is_ahead(tmp_path):  # P3
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    r = check(w, at(19, 10))
    assert r.sent and created(w)[0][3] == at(19, 11)


def test_missed_check_after_the_deadline_sends_nothing(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    assert check(w, at(20, 5)).due == 0 and created(w) == []


def test_a_slow_check_moves_the_reminder_to_a_minute_after_the_write(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    r = check(w, at(18), clock=lambda: at(18, 12))
    assert r.sent and created(w)[0][3] == at(18, 13)


def test_add_tasks_need_no_note_and_a_done_one_gets_nothing(tmp_path):
    w = World(tmp_path, [], cli_tasks=[{"title": "Pay rent", "deadline": DAY.isoformat()}, {"title": "Book flights", "deadline": DAY.isoformat()}])
    w.store.complete(w.ids["Book flights"])
    r = check(w, at(12))
    assert r.sent == [w.ids["Pay rent"]] and [c[2] for c in created(w)] == ["Pay rent by 4 Nov"]


def test_notes_unreadable_sends_add_reminders_only(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})], cli_tasks=[{"title": "Send form", "deadline": EVENING}])
    unreadable = FakeNotes([FakeRead(NotesStatus.error, ())])
    r = check(w, at(18), notes=unreadable)
    assert r.status == "partial" and r.reason == "notes_unavailable" and r.skipped_notes == 1 and r.completed == []
    assert r.sent == [w.ids["Send form"]]
    assert w.ids["call Sam by 8 pm"] in w.open_ids()  # not completed, not reminded; its check isn't retried later today


@pytest.mark.parametrize("access", [ReminderAccess.access_denied, ReminderAccess.list_missing])
def test_reminders_blocked_does_nothing(tmp_path, access):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    rem = FakeReminders(access=access)
    r = check(w, at(18), rem=rem)
    assert r.status == "blocked" and r.reason == access.value and w.ids["call Sam by 8 pm"] in w.open_ids()


def test_a_new_deadline_gets_its_own_reminder(tmp_path):  # FR-64: one per deadline
    w = World(tmp_path, [], cli_tasks=[{"title": "Send form", "deadline": EVENING}])
    check(w, at(18))
    w.store.edit(w.ids["Send form"], {"deadline": at(20, day=DAY + timedelta(days=1)).isoformat()})
    check(w, at(18, day=DAY + timedelta(days=1)))
    assert len(created(w)) == 2


def test_urgent_without_a_deadline_never_gets_a_check(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    for h in (8, 11, 12, 15, 18):
        check(w, at(h))
    assert created(w) == []


def test_a_late_check_in_quiet_hours_sends_nothing(tmp_path):
    early = at(7, day=DAY + timedelta(days=1)).isoformat()  # due 07:00 tomorrow: check moved to 21:59 today
    w = World(tmp_path, [], cli_tasks=[{"title": "Send form", "deadline": early}])
    r = check(w, at(22, 30))
    assert r.due == 1 and r.skipped_quiet == 1 and created(w) == []


def test_lines_held_by_the_mass_removal_guard_get_no_reminder(tmp_path):
    lines = [(f"task {i} by 8 pm", {"deadline": EVENING}) for i in range(4)]
    w = World(tmp_path, lines)
    r = check(w, at(18), notes=note("task 0 by 8 pm"))  # 3 of 4 vanished: held, not completed
    assert r.held == 3 and r.completed == [] and r.sent == [w.ids["task 0 by 8 pm"]] and r.skipped_done == 3


def test_the_daily_reconcile_keeps_a_sent_deadline_reminder(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    check(w, at(18))
    (record,) = w.state().reminders.values()
    assert held(calendar_ok=True, tasks_ok=True)(record)


def test_the_log_holds_counts_only(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING})])
    with RunLog(w.data, "check.scheduled", TZ) as log:
        check(w, at(18), log=log)
    text = "".join(p.read_text() for p in (w.data / "logs").glob("*.jsonl"))
    (event,) = [json.loads(l) for l in text.splitlines() if json.loads(l)["event"] == "reminder_check"]
    assert event["count"] == 1 and event["created"] == 1 and "call Sam" not in text


def test_state_json_is_unchanged_until_something_is_sent(tmp_path):
    """The new state fields stay out of the file while empty, so the live state.json doesn't change before the switch-over."""
    w = World(tmp_path, [("buy oat milk", {})])
    before = (w.data / "state.json").read_text()
    from assistant.state import load_state, save_state

    save_state(w.data, load_state(w.data))
    assert "deadline_sent" not in (w.data / "state.json").read_text() and "job_checks" not in before


# --- check_jobs: 16:00, In progress only -------------------------------------------------------------------------


def jobs_world(tmp_path, rows_app, rows_dir, enabled=True):
    def edit(text):
        jobs = (ROOT / "evals/fixtures/mail_base/jobs.yaml").read_text()
        return text + "\n" + (jobs if enabled else jobs.replace("enabled: true", "enabled: false"))

    w = World(tmp_path, [], prefs_edit=edit)
    w.sheets = FakeSheets.from_rows(rows_app, rows_dir)
    meta = {r[ROW_ID]: JobRow(tab=Tab.applications, origin=RowOrigin.run, deadline=date(2026, 11, 6) if r.get("deadline") else None) for r in rows_app}
    meta |= {r[ROW_ID]: JobRow(tab=Tab.direct, origin=RowOrigin.run, action_since=DAY, thread_id=f"7a11ce000000000{i}") for i, r in enumerate(rows_dir)}
    save_jobs(w.data, JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1}, rows=meta))
    return w


def app(rid, action, status="Action needed", **kw):
    return {COMPANY: "Umbrella", JOB_TITLE: "Research Scientist", STATUS: status, "Comment": "complete online assessment", MY_ACTION: action, ROW_ID: rid, **kw}


def direct(rid, action):
    return {SENDER: "Priya Raman", SUBJECT: "Data role", "Comment": "asking for resume", MY_ACTION: action, ROW_ID: rid}


def jcheck(w, now):
    return RC.check_jobs(w.data, w.prefs, now, sheets=w.sheets, reminders=w.rem, clock=lambda: now)


def test_job_check_reminds_in_progress_rows_only(tmp_path):
    w = jobs_world(tmp_path, [app("r-000001", "In progress", deadline=True), app("r-000002", "To do"), app("r-000003", "Done"), app("r-000004", ""),
                              app("r-000005", "In progress", status="Applied")],  # not an open ask
                   [direct("r-000006", "In progress"), direct("r-000007", "To do")])  # fmt: skip
    w.sheets.tabs[Tab.applications].append(["", "", "Analyst", "Hand Co", "Applied", "", "", ""])  # a row I added: an ID in memory only
    before = (w.data / "jobs.json").read_text()
    r = jcheck(w, at(16, 0, 5))
    assert r.status == "ok" and r.sent == ["r-000001", "r-000006"] and r.rows == 2
    titles = sorted(c[2] for c in created(w))
    assert titles == ["Job: Umbrella - complete online assessment", "Reply: Priya Raman - asking for resume"]  # Q9 titles
    assert {c[3] for c in created(w)} == {at(16, 2)}  # a minute after the 16:00:05 check, rounded up (as the urgent checks)
    job = next(c for c in created(w) if c[2].startswith("Job:"))
    assert w.rem.due[job[1]] == date(2026, 11, 6)
    assert w.state().job_checks == {DAY: ["r-000001", "r-000006"]}
    assert (w.data / "jobs.json").read_text() == before  # the check never writes jobs.json
    assert not [p for p in (w.data / "backups").glob("*") if p.name.startswith("jobs")]  # nor backs it up


def test_job_check_once_a_day_and_again_tomorrow(tmp_path):
    w = jobs_world(tmp_path, [app("r-000001", "In progress")], [])
    jcheck(w, at(16))
    assert jcheck(w, at(17)).reason == "already_ran" and len(created(w)) == 1
    jcheck(w, at(16, day=DAY + timedelta(days=1)))
    assert len(created(w)) == 2  # P10: every day while In progress


@pytest.mark.parametrize("now, reason", [(at(15, 59), "not_due"), (at(22, 30), "not_due")])
def test_job_check_not_before_16_or_in_quiet_hours(tmp_path, now, reason):
    w = jobs_world(tmp_path, [app("r-000001", "In progress")], [])
    assert jcheck(w, now).reason == reason and created(w) == []


def test_a_late_job_check_runs_once(tmp_path):
    w = jobs_world(tmp_path, [app("r-000001", "In progress")], [])
    r = jcheck(w, at(19, 40))
    assert r.sent == ["r-000001"] and created(w)[0][3] == at(19, 41)


def test_job_check_with_jobs_off_does_nothing(tmp_path):
    w = jobs_world(tmp_path, [app("r-000001", "In progress")], [], enabled=False)
    assert jcheck(w, at(16)).reason == "jobs_disabled" and w.sheets.calls == []


@pytest.mark.parametrize("status", [SheetStatus.trashed, SheetStatus.not_found, SheetStatus.no_access])
def test_job_check_sheet_unavailable_sends_nothing(tmp_path, status):
    w = jobs_world(tmp_path, [app("r-000001", "In progress")], [])
    w.sheets.state = status
    r = jcheck(w, at(16))
    assert r.status == "blocked" and r.reason == status.value and created(w) == [] and DAY not in w.state().job_checks


def test_job_check_sheet_read_error_sends_nothing(tmp_path):
    w = jobs_world(tmp_path, [app("r-000001", "In progress")], [])
    w.sheets.fail_read = True
    assert jcheck(w, at(16)).reason == "sheet_error" and created(w) == []


# --- The schedule -------------------------------------------------------------------------------------------------


def test_schedule_lists_future_checks_in_the_next_7_days_and_the_daily_job_check(tmp_path):
    w = World(tmp_path, [], cli_tasks=[
        {"title": "A", "deadline": EVENING},  # check 18:00 today
        {"title": "B", "deadline": (DAY + timedelta(days=2)).isoformat()},  # 12:00 in 2 days
        {"title": "C", "deadline": (DAY + timedelta(days=9)).isoformat()},  # beyond 7 days
        {"title": "D", "deadline": at(9).isoformat()},  # check 07:00 today: already passed (due now, not scheduled)
    ])  # fmt: skip
    tasks = w.store.load_open()
    s = RC.check_schedule(tasks, w.prefs, at(8), jobs_on=True)
    assert s.times == (at(8, 1), at(18), at(12, day=DAY + timedelta(days=2))) and s.daily is None  # D is due now: a minute later; jobs off
    jobs_prefs = w.prefs.model_copy(update={"jobs": w.prefs.jobs.model_copy(update={"enabled": True})})
    assert RC.check_schedule(tasks, jobs_prefs, at(8), jobs_on=True).daily == time(16)
    assert RC.check_schedule(tasks, jobs_prefs, at(8), jobs_on=False).daily is None  # scopes missing: no job check


def test_render_checks_v3_has_one_dated_entry_per_check_and_the_daily_one(tmp_path):
    data = schedule.render_checks_v3([at(18), at(12, day=date(2026, 11, 6))], time(16), tmp_path)
    plist = plistlib.loads(data)
    assert plist["Label"] == schedule.CHECKS_LABEL and plist["ProgramArguments"][1:] == ["check", "scheduled"]
    assert plist["StartCalendarInterval"] == [
        {"Month": 11, "Day": 4, "Hour": 18, "Minute": 0}, {"Month": 11, "Day": 6, "Hour": 12, "Minute": 0}, {"Hour": 16, "Minute": 0},
    ]  # fmt: skip
    with pytest.raises(ValueError):
        schedule.render_checks_v3([], None, tmp_path)


class Launchctl:
    def __init__(self, loaded=True):
        self.calls, self.loaded = [], loaded

    def __call__(self, args):
        self.calls.append(args[0])
        if args[0] == "bootstrap":
            self.loaded = True
        if args[0] == "bootout":
            self.loaded = False
        code = 113 if args[0] == "print" and not self.loaded else 0
        return type("R", (), {"returncode": code, "stderr": ""})()


def test_refresh_rewrites_only_when_the_times_change(tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))  # exists
    home, lc = tmp_path / "home", Launchctl(loaded=False)
    assert schedule.refresh_checks([at(18)], time(16), tmp_path, home, lc) is True
    assert lc.calls == ["bootout", "bootstrap"]
    assert schedule.installed_entries(home) == ((11, 4, 18, 0), (16, 0))
    assert schedule.refresh_checks([at(18)], time(16), tmp_path, home, lc) is False and lc.calls == ["bootout", "bootstrap", "print"]
    assert schedule.refresh_checks([at(18), at(19)], time(16), tmp_path, home, lc) is True
    assert schedule.refresh_checks([], None, tmp_path, home, lc) is True and schedule.installed_entries(home) is None  # nothing pending: removed


def test_refresh_loads_an_unloaded_job_with_the_same_times(tmp_path, monkeypatch):
    """2026-12-04: the plist held the right times but the job wasn't loaded (it had unloaded itself on 1 Dec), and
    the refresh saw no change, so it stayed unloaded for three days. Now the refresh loads it again."""
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))
    home, lc = tmp_path / "home", Launchctl(loaded=False)
    schedule.refresh_checks([at(18)], time(16), tmp_path, home, lc)
    before = schedule.plist_path(home, schedule.CHECKS_LABEL).read_bytes()
    lc.loaded, lc.calls = False, []  # launchd lost the job; the plist is unchanged
    assert schedule.refresh_checks([at(18)], time(16), tmp_path, home, lc) is True
    assert lc.calls == ["print", "bootout", "bootstrap"] and lc.loaded
    assert schedule.plist_path(home, schedule.CHECKS_LABEL).read_bytes() == before


@pytest.mark.parametrize("change", ["rewrite", "reload", "remove"])
def test_nothing_reloads_or_removes_the_checks_job_from_inside_it(tmp_path, monkeypatch, change):
    """Defence in depth: inside the checks job (launchd sets XPC_SERVICE_NAME to its label) no launchctl call is made
    on that label, and the plist is left as it was."""
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))
    home = tmp_path / "home"
    schedule.refresh_checks([at(18)], time(16), tmp_path, home, Launchctl(loaded=False))
    before = schedule.plist_path(home, schedule.CHECKS_LABEL).read_bytes()
    monkeypatch.setenv("XPC_SERVICE_NAME", schedule.CHECKS_LABEL)
    lc = Launchctl(loaded=change != "reload")
    times = {"rewrite": [at(18), at(19)], "reload": [at(18)], "remove": []}[change]
    with pytest.raises(schedule.ScheduleError, match="from inside its own job"):
        schedule.refresh_checks(times, time(16) if times else None, tmp_path, home, lc)
    assert [c for c in lc.calls if c != "print"] == []
    assert schedule.plist_path(home, schedule.CHECKS_LABEL).read_bytes() == before


def test_another_job_may_reload_the_checks_job(tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))
    monkeypatch.setenv("XPC_SERVICE_NAME", schedule.LABEL)  # the daily run
    lc = Launchctl(loaded=False)
    assert schedule.refresh_checks([at(18)], time(16), tmp_path, tmp_path / "home", lc) is True and lc.calls == ["bootout", "bootstrap"]


def test_the_check_command_never_calls_the_schedule_refresh():
    import inspect

    from assistant import cli

    src = inspect.getsource(cli.check_scheduled_command)
    assert "refresh_schedule(" not in src and "refresh_checks(" not in src and "schedule.install" not in src and "_write_and_load" not in src


def test_deadline_keys_are_logged():
    from assistant.logging_setup import _allowed

    assert _allowed("key", "deadline:t-abc123")
    assert not _allowed("key", "deadline:streaming trial")


def test_entries_compare_by_launchd_fields_only():
    assert schedule.schedule_entries([at(18, 0, 30)], None) == schedule.schedule_entries([at(18)], None)
    assert schedule.schedule_entries([at(18), at(18)], time(16)) == ((11, 4, 18, 0), (16, 0))


# --- Plain code only ----------------------------------------------------------------------------------------------


def test_the_checks_never_import_the_agent_or_the_sdk():
    tree = ast.parse((ROOT / "src/assistant/flows/reminder_check.py").read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not {m for m in mods if m.startswith(("assistant.agent", "claude_agent_sdk", "assistant.integrations.gmail", "assistant.integrations.google_calendar"))}
    assert "claude_agent_sdk" not in names


# --- Step 5: switched on --------------------------------------------------------------------------------------------


def test_a_sent_check_isnt_rescheduled(tmp_path):
    """No loop: a check due now is scheduled a minute later only until its reminder is sent."""
    w = World(tmp_path, [], cli_tasks=[{"title": "Send form", "deadline": EVENING}])
    tasks = w.store.load_open()
    assert RC.check_schedule(tasks, w.prefs, at(18, 30), jobs_on=False).times == (at(18, 31),)
    check(w, at(18, 30))
    assert RC.check_schedule(tasks, w.prefs, at(18, 31), jobs_on=False, sent=w.state().deadline_sent).times == ()


def test_with_the_callers_notes_read_nothing_is_read_or_completed(tmp_path):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": EVENING}), ("water the fern", {})])
    w.notes.calls.clear()
    present = {w.ids["call Sam by 8 pm"]}
    r = RC.check_deadlines(w.data, w.prefs, at(18), reminders=w.rem, notes=w.notes, clock=lambda: at(18), lines=(True, present))
    assert w.notes.calls == [] and r.completed == [] and r.sent == [w.ids["call Sam by 8 pm"]]
    assert w.ids["water the fern"] in w.open_ids()  # not present in `lines`, but never completed here


def test_task_commands_refresh_the_schedule(tmp_path, monkeypatch, no_launchd):
    from typer.testing import CliRunner

    from assistant import cli, config

    w = World(tmp_path, [], cli_tasks=[{"title": "Send form"}])
    monkeypatch.setattr(config, "default_data_dir", lambda: w.data)
    monkeypatch.setattr(schedule, "run_launchctl", lambda args: type("R", (), {"returncode": 0, "stderr": ""})())
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))
    later = (datetime.now(TZ) + timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
    out = CliRunner().invoke(cli.app, ["tasks", "edit", w.ids["Send form"], "--deadline", later.strftime("%Y-%m-%d %H:%M")])
    assert out.exit_code == 0, out.output
    check_at = later - timedelta(hours=2)
    assert schedule.installed_entries(no_launchd) == ((check_at.month, check_at.day, check_at.hour, check_at.minute),)
    out = CliRunner().invoke(cli.app, ["tasks", "done", w.ids["Send form"]])
    assert out.exit_code == 0 and schedule.installed_entries(no_launchd) is None  # nothing pending: removed


def test_a_task_command_refresh_failure_never_fails_the_command(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from assistant import cli, config

    w = World(tmp_path, [], cli_tasks=[{"title": "Send form", "deadline": (datetime.now(TZ) + timedelta(days=1)).replace(hour=15).isoformat()}])
    monkeypatch.setattr(config, "default_data_dir", lambda: w.data)
    out = CliRunner().invoke(cli.app, ["tasks", "done", w.ids["Send form"]])  # launchctl is blocked in tests
    assert out.exit_code == 0 and "Done:" in out.output


def test_retired_preference_keys_are_warned(tmp_path):
    from assistant import config

    prefs = config.Preferences.model_validate(__import__("yaml").safe_load((ROOT / "examples/preferences.yaml").read_text())
                                              | {"reminders": {"birthdays": {"evening_before": "20:00"}, "urgent_checks": ["11:00", "15:00"]}})  # fmt: skip
    assert "reminders.urgent_checks" in prefs.retired_keys()
    assert "urgent_checks" not in (ROOT / "examples/preferences.yaml").read_text()
    assert "urgent_checks" not in prefs.model_dump_json()  # never shown to Claude
