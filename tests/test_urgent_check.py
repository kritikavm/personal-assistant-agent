"""M17 step 4 Layer A: `check urgent` and `inbox accept-removals` on fakes (no AI, no calendar).

PRD FR-30, FR-41, §12.7 Q2/Q8/Q13; ARCHITECTURE §13.5; EVALS §10.2 "Urgent re-checks". All data is invented.
"""

import ast
import json
import shutil
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from assistant import cli, config
from assistant.flows import urgent_check as U
from assistant.inbox import lines_of
from assistant.integrations.notes import NotesStatus
from assistant.integrations.reminders import ReminderAccess
from assistant.plan import held
from assistant.planner import reconcile
from assistant.state import InboxLine, InboxLineKind, ItemType, ReminderKind, ReminderRecord, SourceType, State, content_hash, load_state, save_state
from assistant.tasks_store import TaskStore
from tests.fakes.notes import FakeNote, FakeNotes, FakeRead
from tests.fakes.reminders import FakeReminders

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("America/Los_Angeles")
DAY = date(2026, 11, 4)
NOTE_ID = "x-coredata://0000/ICNote/p1"


def at(h, m=0, sec=0, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, sec, tzinfo=TZ)


def note(*lines: str) -> FakeNotes:
    return FakeNotes([FakeRead(NotesStatus.ok, (FakeNote(NOTE_ID, "\n".join(["Agent Inbox", *lines])),))])


class World:
    """A data folder with preferences, tasks imported from Notes lines, and state.json mapping them."""

    def __init__(self, tmp_path: Path, lines: list[tuple[str, dict]], cli_tasks: list[dict] = (), prefs_edit=None):
        self.data = tmp_path / "data"
        config.ensure_data_dir(self.data)
        text = (ROOT / "examples" / "preferences.yaml").read_text()
        if prefs_edit:
            text = prefs_edit(text)
        (self.data / config.PREFERENCES_FILE).write_text(text)
        self.prefs = config.load_preferences(self.data / config.PREFERENCES_FILE)
        self.store = TaskStore(self.data, TZ, now=lambda: at(8))
        self.rem = FakeReminders()
        self.notes = note(*(t for t, _ in lines))
        state = State()
        read = self.notes.read("Agent Inbox", "Task")
        self.notes.calls.clear()
        self.ids: dict[str, str] = {}
        for line, (text_, fields) in zip(lines_of(read.notes, "Task"), lines):
            task = self.store.add({"title": text_, "category": "personal", "priority": "medium", "source": "notes"} | fields)
            self.ids[text_] = task.id
            state.inbox[line.key] = InboxLine(kind=InboxLineKind.task, task_id=task.id, note_id=NOTE_ID, first_seen=DAY)
        for fields in cli_tasks:
            task = self.store.add({"category": "personal", "priority": "medium"} | fields)
            self.ids[fields["title"]] = task.id
        save_state(self.data, state)

    def check(self, now, notes=None, rem=None, clock=None):
        return U.check_urgent(self.data, self.prefs, now, reminders=rem or self.rem, notes=notes or self.notes, clock=clock or (lambda: now))

    def state(self) -> State:
        return load_state(self.data)

    def open_ids(self) -> set[str]:
        return {t.id for t in self.store.load_open()}

    def created(self) -> list[tuple]:
        return [c for c in self.rem.calls if c[0] == "create"]


URGENT = {"urgent": True, "priority": "high"}


# --- Which check is due (FR-41 late-start rules) ----------------------------------------------------


def prefs_with(**reminders):
    text = (ROOT / "examples" / "preferences.yaml").read_text()
    data = __import__("yaml").safe_load(text)
    data["reminders"] |= reminders
    return config.Preferences.model_validate(data)


@pytest.mark.parametrize(
    ("clock", "slot"),
    [((10, 59), None), ((11, 0), time(11)), ((14, 59), time(11)), ((15, 0), time(15)), ((15, 30), time(15)), ((21, 0), time(15))],
)
def test_due_check_is_the_latest_time_passed(clock, slot):
    assert U.due_check(at(*clock), prefs_with()) == slot


def test_urgent_checks_preference_rules():
    assert prefs_with(urgent_checks=["15:00", "11:00"]).reminders.urgent_checks == [time(11), time(15)]  # sorted
    assert prefs_with(urgent_checks=[]).reminders.urgent_checks == []
    for bad in (["11:00", "11:00"], ["23:00"], ["06:30"], [f"{h}:00" for h in range(8, 15)]):
        with pytest.raises(Exception):
            prefs_with(urgent_checks=bad)


# --- The check itself -------------------------------------------------------------------------------


def test_line_present_gives_one_reminder(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT), ("buy oat milk", {})])
    r = w.check(at(11, 0, 20))
    assert r.status == "ok" and r.check_time == time(11) and [t.id for t in r.reminded] == [w.ids["urgent email to Sam"]]
    ((_, rid, title, fire_at, notes),) = w.created()
    assert title == "Urgent: email to Sam" and notes == "Personal"
    assert fire_at == at(11, 2)  # now + 1 min, rounded up to a whole minute
    record = w.state().reminders[f"urgent:{w.ids['urgent email to Sam']}:{fire_at.isoformat()}"]
    assert record.reminder_id == rid and record.item_type is ItemType.task and record.source_type is SourceType.urgent
    assert w.state().urgent_checks == {DAY: [time(11)]}


def test_on_the_minute_fires_one_minute_later(tmp_path):
    w = World(tmp_path, [("urgent call the bank", URGENT)])
    w.check(at(15, 0))
    assert w.created()[0][3] == at(15, 1)


def test_slow_check_moves_the_reminder_to_a_minute_after_the_write(tmp_path):
    """M17 open item (2026-11-20): the check started at 11:00 but the Mac slept until 11:16 before the write."""
    w = World(tmp_path, [("urgent call the bank", URGENT)])
    r = w.check(at(11), clock=lambda: at(11, 16))
    assert r.reminded and w.created()[0][3] == at(11, 17) and r.applied.moved == 1
    (record,) = w.state().reminders.values()
    assert record.fire_at == at(11, 17)


def test_line_gone_completes_the_task_and_reminds_nothing(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT), ("buy oat milk", {}), ("water the fern", {})])
    r = w.check(at(11), notes=note("buy oat milk", "water the fern"))
    assert r.status == "ok" and r.reminded == [] and [t.id for t in r.completed] == [w.ids["urgent email to Sam"]]
    assert w.ids["urgent email to Sam"] not in w.open_ids() and w.created() == []
    assert len(w.state().inbox) == 2  # the removed line is forgotten


def test_ran_twice_reminds_once(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    assert w.check(at(11, 0)).status == "ok"
    second = w.check(at(11, 40))
    assert (second.status, second.reason) == ("skipped", "already_ran") and len(w.created()) == 1
    assert w.check(at(15, 5)).status == "ok" and len(w.created()) == 2  # the next check time reminds again


def test_late_start_runs_once_as_the_latest_check(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    r = w.check(at(16, 30))  # the Mac slept through 11:00 and 15:00
    assert r.check_time == time(15) and len(w.created()) == 1
    assert w.check(at(16, 45)).reason == "already_ran" and len(w.created()) == 1
    assert w.state().urgent_checks == {DAY: [time(15)]}


def test_before_the_first_check_and_in_quiet_hours_nothing_happens(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    assert w.check(at(9)).reason == "no_check_due"
    assert w.check(at(22, 30)).reason == "quiet_hours"
    assert w.created() == [] and w.rem.calls == [] and w.notes.calls == [] and w.state().urgent_checks == {}


@pytest.mark.parametrize("status", [NotesStatus.missing, NotesStatus.not_unique, NotesStatus.access_denied, NotesStatus.error])
def test_notes_unreadable_does_nothing(tmp_path, status):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    before = (w.data / "tasks.json").read_text()
    r = w.check(at(11), notes=FakeNotes([FakeRead(status)]))
    assert (r.status, r.reason) == ("blocked", f"notes_{status.value}")
    assert w.created() == [] and (w.data / "tasks.json").read_text() == before and w.state().urgent_checks == {}


def test_notes_client_raising_does_nothing(tmp_path):
    class Broken:
        def read(self, *a):
            raise OSError("osascript")

    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    assert w.check(at(11), notes=Broken()).reason == "notes_error" and w.created() == []


@pytest.mark.parametrize("access", [ReminderAccess.access_denied, ReminderAccess.list_missing, ReminderAccess.list_not_unique])
def test_reminders_blocked_does_nothing(tmp_path, access):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    before = (w.data / "tasks.json").read_text()
    r = w.check(at(11), notes=note(), rem=FakeReminders(access))  # even the removal isn't applied
    assert (r.status, r.reason) == ("blocked", access.value)
    assert (w.data / "tasks.json").read_text() == before and w.notes.calls == [] and w.state().urgent_checks == {}


def test_invalid_state_does_nothing(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    (w.data / "state.json").write_text("{bad")
    r = w.check(at(11))
    assert (r.status, r.reason) == ("blocked", "state_invalid") and w.created() == []


def test_tasks_unreadable_does_nothing(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    (w.data / "tasks.json").write_text("[{bad")
    r = w.check(at(11))
    assert (r.status, r.reason) == ("blocked", "tasks_unavailable") and w.created() == [] and w.state().urgent_checks == {}


def test_tasks_write_failure_reminds_and_records_nothing(tmp_path, monkeypatch):
    w = World(tmp_path, [("urgent email to Sam", URGENT), ("urgent call the bank", URGENT), ("buy oat milk", {})])

    def broken(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(TaskStore, "apply_inbox", broken)
    r = w.check(at(11), notes=note("urgent call the bank", "buy oat milk"))
    assert (r.status, r.reason) == ("failed", "tasks_not_saved") and w.created() == []
    assert len(w.state().inbox) == 3 and w.state().urgent_checks == {}


def test_mass_removal_is_held_back_and_reminds_nothing_for_it(tmp_path):
    lines = [(f"urgent thing {i}", URGENT) for i in range(1, 5)] + [("buy oat milk", {})]
    w = World(tmp_path, lines)
    r = w.check(at(11), notes=note("buy oat milk"))
    assert r.status == "ok" and r.completed == [] and r.held == 4 and r.reminded == []
    assert len(w.state().pending_removals) == 4 and len(w.open_ids()) == 5


def test_which_urgent_tasks_are_reminded(tmp_path):
    w = World(
        tmp_path,
        [("urgent due today", URGENT | {"deadline": "2026-11-04"}), ("urgent due friday", URGENT | {"deadline": "2026-11-06"}),
         ("urgent overdue", URGENT | {"deadline": "2026-11-01"}), ("plain high", {"priority": "high"})],
        cli_tasks=[{"title": "Renew passport", **URGENT}, {"title": "Not urgent from add", "priority": "high"}],
    )  # fmt: skip
    r = w.check(at(11))
    names = {v: k for k, v in w.ids.items()}
    assert sorted(names[t.id] for t in r.reminded) == ["Renew passport", "urgent due today", "urgent overdue"]


def test_notes_task_with_no_line_mapping_is_skipped(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    stray = w.store.add({"title": "urgent stray", "category": "personal", "priority": "high", "urgent": True, "source": "notes"})
    r = w.check(at(11))
    assert stray.id not in {t.id for t in r.reminded} and len(r.reminded) == 1


def test_inbox_turned_off_reminds_add_tasks_only(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)], cli_tasks=[{"title": "Renew passport", **URGENT}],
              prefs_edit=lambda t: t + "notes_inbox:\n  enabled: false\n")  # fmt: skip
    r = w.check(at(11))
    assert [t.id for t in r.reminded] == [w.ids["Renew passport"]] and w.notes.calls == []
    assert len(w.state().inbox) == 1  # nothing completed or forgotten without a read


def test_completed_tasks_future_reminders_are_deleted(tmp_path):
    w = World(tmp_path, [("post on LinkedIn by 7 pm", {"deadline": "2026-11-04T19:00:00-08:00"}), ("buy oat milk", {}), ("water the fern", {})])
    tid = w.ids["post on LinkedIn by 7 pm"]
    state = w.state()
    keep_id = w.rem.create("Other", at(17), "")
    gone_id = w.rem.create("post on LinkedIn by 7 pm", at(17), "")
    past_id = w.rem.create("earlier", at(10), "")
    for rid, source_id, when in ((gone_id, tid, at(17)), (keep_id, w.ids["buy oat milk"], at(17)), (past_id, tid, at(10))):
        key = f"timed:{source_id}:{when.isoformat()}"
        state.reminders[key] = ReminderRecord(reminder_id=rid, title="x", fire_at=when, source_type=SourceType.timed, source_id=source_id,
                                              kind=ReminderKind.default, content_hash=content_hash("default", key, "x"), item_type=ItemType.task)  # fmt: skip
    save_state(w.data, state)
    w.rem.calls.clear()
    r = w.check(at(15), notes=note("buy oat milk", "water the fern"))
    assert [t.id for t in r.completed] == [tid] and w.rem.writes() == [("delete", gone_id)]
    assert past_id in w.rem.items and keep_id in w.rem.items  # past ones are never touched


def test_old_check_days_are_pruned(tmp_path):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    state = w.state()
    state.urgent_checks = {DAY - timedelta(days=8): [time(11)], DAY - timedelta(days=6): [time(15)]}
    save_state(w.data, state)
    w.check(at(11))
    assert w.state().urgent_checks == {DAY - timedelta(days=6): [time(15)], DAY: [time(11)]}


def test_reminders_write_failure_is_partial_and_state_matches(tmp_path):
    w = World(tmp_path, [("urgent one", URGENT), ("urgent two", URGENT)])
    real = w.rem.create
    calls = []

    def second_fails(*a):
        calls.append(a)
        if len(calls) == 2:
            raise OSError("osascript")
        return real(*a)

    w.rem.create = second_fails
    r = w.check(at(11))
    assert r.status == "partial" and len(r.reminded) == 1
    assert len([k for k in w.state().reminders if k.startswith("urgent:")]) == 1 and w.state().urgent_checks == {DAY: [time(11)]}


def test_urgent_reminder_obeys_quiet_hours():
    prefs = prefs_with()
    from assistant.schemas import Task

    task = Task.model_validate({"id": "t-0001", "title": "Urgent: x", "category": "personal", "priority": "high", "status": "todo",
                                "urgent": True, "created_at": at(8).isoformat(), "updated_at": at(8).isoformat()})  # fmt: skip
    p = U.urgent_reminder(task, at(21, 59, 30), prefs)  # would land at 22:01, inside quiet hours
    assert p.fire_at == at(7, 0, day=DAY + timedelta(days=1)) and p.title == "Urgent: x"  # end of quiet hours


# --- The daily run's reconciler keeps a pending urgent reminder ------------------------------------


def test_daily_run_reconcile_keeps_future_urgent_reminders():
    fire = at(11, 1)
    key = f"urgent:t-0001:{fire.isoformat()}"
    state = State(reminders={key: ReminderRecord(reminder_id="x-apple-reminder://A", title="Urgent: x", fire_at=fire, source_type=SourceType.urgent,
                                                 source_id="t-0001", kind=ReminderKind.default, content_hash=content_hash("default", key, "Urgent: x"),
                                                 item_type=ItemType.task)})  # fmt: skip
    diff = reconcile([], state, at(11, 0, 30), held=held(calendar_ok=True, tasks_ok=True))
    assert diff.kept == [key] and diff.delete == []
    later = reconcile([], state, at(11, 5), held=held(calendar_ok=True, tasks_ok=True))
    assert later.forget == [key] and later.delete == []  # past: left in the list, dropped from state


# --- inbox accept-removals (Q2) ------------------------------------------------------------------------


def held_world(tmp_path):
    lines = [(f"thing {i}", {}) for i in range(1, 5)] + [("buy oat milk", {})]
    w = World(tmp_path, lines)
    w.check(at(11), notes=note("buy oat milk"))
    assert len(w.state().pending_removals) == 4
    return w


def test_accept_completes_lines_still_gone_and_releases_lines_back(tmp_path):
    w = held_world(tmp_path)
    fresh = note("thing 1", "buy oat milk")  # thing 1 came back after a sync glitch
    plan = U.plan_accept(w.data, w.prefs, reminders=w.rem, notes=fresh)
    assert isinstance(plan, U.AcceptPlan) and len(plan.back) == 1 and len(plan.gone) == 3
    assert sorted(t.title for t in plan.complete) == ["thing 2", "thing 3", "thing 4"]
    U.accept_removals(w.data, w.prefs, plan, at(12), reminders=w.rem)
    state = w.state()
    assert state.pending_removals == [] and len(state.inbox) == 2
    assert w.ids["thing 1"] in w.open_ids() and w.ids["thing 2"] not in w.open_ids()


@pytest.mark.parametrize("status", [NotesStatus.missing, NotesStatus.access_denied, NotesStatus.error])
def test_accept_refuses_when_notes_are_unreadable(tmp_path, status):
    w = held_world(tmp_path)
    assert U.plan_accept(w.data, w.prefs, reminders=w.rem, notes=FakeNotes([FakeRead(status)])) == f"notes_{status.value}"


def test_accept_with_nothing_held(tmp_path):
    w = World(tmp_path, [("buy oat milk", {})])
    assert U.plan_accept(w.data, w.prefs, reminders=w.rem, notes=w.notes) == "nothing_held"


def test_accept_with_reminders_blocked_still_completes(tmp_path):
    w = held_world(tmp_path)
    blocked = FakeReminders(ReminderAccess.access_denied)
    plan = U.plan_accept(w.data, w.prefs, reminders=blocked, notes=note("buy oat milk"))
    assert plan.blocked_reminders == "access_denied" and len(plan.complete) == 4
    assert U.accept_removals(w.data, w.prefs, plan, at(12), reminders=blocked) is None
    assert w.state().pending_removals == [] and len(w.open_ids()) == 1


# --- CLI ---------------------------------------------------------------------------------------------------


@pytest.fixture
def cli_world(tmp_path, monkeypatch):
    w = World(tmp_path, [("urgent email to Sam", URGENT)])
    monkeypatch.setattr(config, "default_data_dir", lambda: w.data)
    monkeypatch.setattr(cli, "reminders_client", lambda: w.rem)
    monkeypatch.setattr(cli, "notes_client", lambda: w.notes)
    return w


def logged(w) -> list[dict]:
    return [json.loads(x) for p in (w.data / "logs").glob("*.jsonl") for x in p.read_text().splitlines()]


class _NowAt:
    def __init__(self, moment):
        self.moment = moment

    def now(self, tz=None):
        return self.moment

    def __getattr__(self, name):
        return getattr(datetime, name)


@pytest.fixture
def due_world(tmp_path, monkeypatch):
    w = World(tmp_path, [("call Sam by 8 pm", {"deadline": at(20).isoformat()}), ("urgent email to Sam", URGENT)],
              cli_tasks=[{"title": "Book flights", "deadline": at(15, day=DAY + timedelta(days=1)).isoformat()}])  # its check: 13:00 tomorrow
    monkeypatch.setattr(config, "default_data_dir", lambda: w.data)
    monkeypatch.setattr(cli, "reminders_client", lambda: w.rem)
    monkeypatch.setattr(cli, "notes_client", lambda: w.notes)
    return w


def test_cli_check_urgent_is_retired_and_does_nothing(cli_world, monkeypatch):
    monkeypatch.setattr(cli, "datetime", _NowAt(at(11, 0)))  # the old 11:00 check would have reminded "urgent email to Sam"
    out = CliRunner().invoke(cli.app, ["check", "urgent"])
    assert out.exit_code == 0 and "retired on 2026-12-01" in out.output and "schedule install" in out.output
    assert cli_world.created() == [] and cli_world.notes.calls == []


def test_cli_check_scheduled_sends_a_due_deadline_reminder_and_leaves_its_own_job_alone(due_world, monkeypatch, no_launchd):
    """2026-12-04: the check never rewrites or reloads the checks job it runs in (on 1 Dec its own `bootout` stopped
    it before `bootstrap`, leaving the job unloaded). The autouse `no_launchd` fails the test on any launchctl call."""
    from assistant import schedule

    w = due_world
    monkeypatch.setattr(cli, "datetime", _NowAt(at(18, 0, 5)))
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))
    out = CliRunner().invoke(cli.app, ["check", "scheduled"])
    assert out.exit_code == 0, out.output
    assert "Reminder check: 1 sent" in out.output and "Sam" not in out.output
    assert [c[2] for c in w.created()] == ["call Sam by 8 pm"]  # the urgent task without a deadline: nothing (FR-66)
    (ev,) = [e for e in logged(w) if e["event"] == "reminder_check"]
    assert ev["created"] == 1 and ev["count"] == 1
    assert schedule.installed_entries(no_launchd) is None  # nothing written: the next daily run or task command sets it
    assert not [e for e in logged(w) if e["event"] in ("schedule_installed", "schedule_refresh_failed")]


def test_cli_check_scheduled_blocked_exits_1(due_world, monkeypatch):
    monkeypatch.setattr(cli, "datetime", _NowAt(at(18)))
    due_world.rem = __import__("tests.fakes.reminders", fromlist=["FakeReminders"]).FakeReminders(access=ReminderAccess.access_denied)
    out = CliRunner().invoke(cli.app, ["check", "scheduled"])
    assert out.exit_code == 1 and "didn't run" in out.output and due_world.created() == []


def test_cli_check_scheduled_skips_when_locked(due_world):
    from assistant.guard import run_lock

    with run_lock(due_world.data):
        out = CliRunner().invoke(cli.app, ["check", "scheduled"])
    assert out.exit_code == 0 and "Skipped" in out.output
    assert any(e["event"] == "reminder_check" and e["status"] == "locked" for e in logged(due_world))


def test_cli_check_scheduled_refuses_a_billing_variable(due_world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    out = CliRunner().invoke(cli.app, ["check", "scheduled"])
    assert out.exit_code == 1 and due_world.created() == []


def test_cli_accept_removals_asks_first(tmp_path, monkeypatch):
    w = held_world(tmp_path)
    w.notes = note("buy oat milk")
    monkeypatch.setattr(config, "default_data_dir", lambda: w.data)
    monkeypatch.setattr(cli, "reminders_client", lambda: w.rem)
    monkeypatch.setattr(cli, "notes_client", lambda: w.notes)
    out = CliRunner().invoke(cli.app, ["inbox", "accept-removals"], input="n\n")
    assert out.exit_code == 0 and "Nothing changed" in out.output and len(w.state().pending_removals) == 4
    out = CliRunner().invoke(cli.app, ["inbox", "accept-removals"], input="y\n")
    assert out.exit_code == 0 and "Done: 4 task(s) completed" in out.output and w.state().pending_removals == []
    out = CliRunner().invoke(cli.app, ["inbox", "accept-removals"])
    assert out.exit_code == 0 and "No removals are held back" in out.output


# --- Q13: `add` marks urgent from my own words; `tasks edit --urgent/--not-urgent` ----------------------


def test_tasks_edit_urgent_flag(cli_world):
    tid = cli_world.ids["urgent email to Sam"]
    out = CliRunner().invoke(cli.app, ["tasks", "edit", tid, "--not-urgent"])
    assert out.exit_code == 0, out.output
    assert not next(t for t in cli_world.store.load_open() if t.id == tid).urgent
    CliRunner().invoke(cli.app, ["tasks", "edit", tid, "--urgent"])
    assert next(t for t in cli_world.store.load_open() if t.id == tid).urgent


# --- The re-check never uses Claude (FR-42) ---------------------------------------------------------------


def test_urgent_check_module_imports_no_agent_or_sdk():
    tree = ast.parse((ROOT / "src/assistant/flows/urgent_check.py").read_text())
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    assert names and not [m for m in names if m.startswith(("assistant.agent", "claude_agent_sdk", "assistant.flows.daily_run"))]
    assert not [m for m in names if "calendar" in m or "google" in m]


# --- 2026-12-09: a skipped job check is logged; a failed scope check keeps the 16:00 entry ---------------------------


def _jobs_start(w, scopes):
    from contextlib import contextmanager

    from assistant.guard import CalendarAccess, StartupResult

    prefs = w.prefs.model_copy(update={"jobs": w.prefs.jobs.model_copy(update={"enabled": True})})

    @contextmanager
    def guard(*a, **k):
        yield StartupResult(prefs=prefs, calendar=CalendarAccess.connected, sdk_env={}, scopes=frozenset(scopes))

    return guard


def test_cli_job_check_skipped_for_missing_scopes_is_logged(due_world, monkeypatch):
    w = due_world
    monkeypatch.setattr(cli, "datetime", _NowAt(at(16, 0, 5)))
    monkeypatch.setattr(cli, "startup_guard", _jobs_start(w, {"https://www.googleapis.com/auth/calendar.events.readonly"}))
    monkeypatch.setattr(cli, "sheets_client", lambda d: (_ for _ in ()).throw(AssertionError("no sheet read without the scopes")))
    out = CliRunner().invoke(cli.app, ["check", "scheduled"])
    assert out.exit_code == 0, out.output
    (ev,) = [e for e in logged(w) if e["event"] == "job_check"]
    assert ev["status"] == "scopes_missing" and set(ev) <= {"ts", "flow", "event", "status", "run_id"}


def test_jobs_schedule_keeps_the_16_00_entry_unless_jobs_are_off(due_world):
    w = due_world
    on = w.prefs.model_copy(update={"jobs": w.prefs.jobs.model_copy(update={"enabled": True})})
    off = w.prefs.model_copy(update={"jobs": w.prefs.jobs.model_copy(update={"enabled": False})})
    assert cli.jobs_schedule(on, True) is True
    assert cli.jobs_schedule(on, False) is None  # expired, unverified, not connected: keep what's installed
    assert cli.jobs_schedule(off, True) is False and cli.jobs_schedule(off, False) is False


def test_a_run_without_confirmed_scopes_keeps_the_installed_16_00_entry(due_world, monkeypatch, no_launchd):
    from assistant import schedule

    w = due_world
    monkeypatch.setattr(schedule, "PROGRAM", Path(__file__))
    lc = lambda args: type("R", (), {"returncode": 0, "stderr": ""})()  # noqa: E731 - loaded, every call ok
    monkeypatch.setattr(schedule, "run_launchctl", lc)
    on = w.prefs.model_copy(update={"jobs": w.prefs.jobs.model_copy(update={"enabled": True})})
    now = at(9, 0, day=DAY + timedelta(days=1))
    cli.refresh_schedule(w.data, on, now, True, None)
    assert (16, 0) in schedule.installed_entries(no_launchd)
    cli.refresh_schedule(w.data, on, now, cli.jobs_schedule(on, False), None)  # 2026-12-07: scopes "unverified"
    assert (16, 0) in schedule.installed_entries(no_launchd)
    off = w.prefs.model_copy(update={"jobs": w.prefs.jobs.model_copy(update={"enabled": False})})
    cli.refresh_schedule(w.data, off, now, cli.jobs_schedule(off, False), None)
    assert (16, 0) not in (schedule.installed_entries(no_launchd) or ())


def test_the_daily_run_refresh_and_schedule_install_use_jobs_schedule():
    import inspect

    src = inspect.getsource(cli)
    assert "refresh_schedule(data_dir, p, n, jobs_schedule(p, scopes), log)" in src
    assert "jobs_on = jobs_schedule(prefs, startup_checks(" in src
    assert "bool(p.jobs.enabled and scopes)" not in src
