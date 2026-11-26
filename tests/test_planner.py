"""M5: quiet hours, reconcile, missing/invalid state; M17: state rebuild from a backup (FR-45).

EVALS §4.8 Layer A (no duplicates), SECURITY §7 safety test 7 (reconciler scope), DST (2026-11-01).
Since the M17 switch-over (2026-11-13) the reconcile tests run on the daily plan (`plan.build_day_plan`);
the Phase 1 default and extra reminder tests were removed with those rules.
All data is invented.
"""

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from typer.testing import CliRunner

from assistant import cli, config
from assistant.cli import app
from assistant.integrations.reminders import ReminderAccess, ReminderItem
from assistant.logging_setup import sanitize
from assistant.plan import build_day_plan, held
from assistant.planner import (
    PlannedReminder,
    QuietOutcome,
    Rule,
    apply_diff,
    apply_quiet_hours,
    local_at,
    reconcile,
)
from assistant.schemas import CalendarEvent, Preferences, Task
from assistant.state import (
    STATE_FILE,
    ItemType,
    ReminderKind,
    SourceType,
    State,
    StateProblem,
    check_state,
    load_state,
    marker,
    parse_marker,
    save_state,
)
from tests.fakes import FakeReminders
from tests.fakes.scenario import load

TZ = ZoneInfo("America/Los_Angeles")
EXAMPLE_PREFS = Path(__file__).resolve().parents[1] / "examples" / "preferences.yaml"
NOW = datetime(2026, 10, 28, 8, 0, tzinfo=TZ)  # Wednesday, brief time (EVALS §3.1)


def prefs(**changes) -> Preferences:
    data = yaml.safe_load(EXAMPLE_PREFS.read_text())
    for path, value in changes.items():
        node = data
        *parents, leaf = path.split("__")
        for p in parents:
            node = node[p]
        node[leaf] = value
    return Preferences.model_validate(data)


def at(y, mo, d, h=0, mi=0) -> datetime:
    return local_at(date(y, mo, d), time(h, mi), TZ)


def meeting(id, start: datetime, minutes=60, title="Fake meeting") -> CalendarEvent:
    return CalendarEvent(id=id, calendar="primary", title=title, start=start, end=start + timedelta(minutes=minutes), all_day=False)


def all_day(id, day: date, days=1, title="Fake all-day", birthday=False) -> CalendarEvent:
    return CalendarEvent(id=id, calendar="primary", title=title, start=day, end=day + timedelta(days=days), all_day=True, is_birthday=birthday)


def task(id, deadline=None, status="todo", title="Fake task") -> Task:
    return Task.model_validate(
        {
            "id": id,
            "title": title,
            "category": "personal",
            "deadline": deadline.isoformat() if deadline else None,
            "status": status,
            "created_at": "2026-10-01T09:00:00-07:00",
            "updated_at": "2026-10-01T09:00:00-07:00",
            **({"completed_at": "2026-10-28T07:00:00-07:00"} if status == "done" else {}),
        }
    )


def fires(plan, source_id=None) -> list[str]:
    return [r.fire_at.isoformat() for r in plan.reminders if source_id is None or r.source_id == source_id]


def scenario_inputs(name: str, now: datetime | None = None):
    s = load(name)
    result = s.calendar_client().list_events(s.today, s.today + timedelta(days=7))
    return s, result, [Task.model_validate(t) for t in s.tasks], now or s.now


# --- Quiet hours rule (PRD §8) ----------------------------------------------------------------


def test_quiet_hours_both_outcomes():
    assert apply_quiet_hours(at(2026, 10, 31, 6, 30), at(2026, 10, 31, 7, 30), P) == (at(2026, 10, 31, 7), QuietOutcome.to_end)
    assert apply_quiet_hours(at(2026, 10, 30, 5, 30), at(2026, 10, 30, 6, 30), P) == (at(2026, 10, 29, 21, 59), QuietOutcome.to_before_start)
    assert apply_quiet_hours(at(2026, 10, 30, 12), at(2026, 10, 30, 13), P) == (at(2026, 10, 30, 12), QuietOutcome.none)
    assert apply_quiet_hours(at(2026, 10, 30, 23, 30), None, P) == (at(2026, 10, 31, 7), QuietOutcome.to_end)


def test_quiet_hours_that_dont_wrap_midnight():
    p = prefs(quiet_hours={"start": "13:00", "end": "14:00"})
    assert apply_quiet_hours(at(2026, 10, 30, 13, 30), at(2026, 10, 30, 15), p) == (at(2026, 10, 30, 14), QuietOutcome.to_end)
    assert apply_quiet_hours(at(2026, 10, 30, 13, 30), at(2026, 10, 30, 14), p) == (at(2026, 10, 30, 12, 59), QuietOutcome.to_before_start)
    assert apply_quiet_hours(at(2026, 10, 30, 23), None, p)[1] is QuietOutcome.none


def test_dst_gap_wall_time_moves_forward():
    spring = local_at(date(2027, 3, 14), time(2, 30), TZ)  # 02:30 doesn't exist that day
    assert spring.isoformat() == "2027-03-14T03:30:00-07:00"


# --- Reconcile and apply: §4.8 Layer A, on the daily plan (M17) -------------------------------------
# Base fixture at 2026-10-28 08:00: the plan reminder, a timed reminder for t-0101 (due 17:00) and three
# birthday reminders (5 in all). Calendar events get no timed reminder (option B, 2026-11-15).

P = prefs()


def run_once(state: State, client: FakeReminders, events, tasks, now, p=None, calendar_ok=True, tasks_ok=True, use_held=True):
    p = p or P
    plan = build_day_plan(p, events, tasks, now, calendar_ok=calendar_ok, tasks_ok=tasks_ok)
    diff = reconcile(plan.reminders, state, now, held=held(calendar_ok=calendar_ok, tasks_ok=tasks_ok) if use_held else None)
    result = apply_diff(diff, client, state)
    return plan, diff, result


def base_run():
    s, result, tasks, now = scenario_inputs("base")
    state, client = State(), FakeReminders()
    plan, _, first = run_once(state, client, result.events, tasks, now)
    return s, result, tasks, now, state, client, plan, first


def calendar_keys(state: State) -> set[str]:
    return {k for k, r in state.reminders.items() if r.source_type is SourceType.birthday or (r.source_type is SourceType.timed and r.item_type is ItemType.meeting)}


def test_first_run_creates_every_planned_reminder_without_markers():
    s, result, tasks, now, state, client, plan, first = base_run()
    assert first.created == len(plan.reminders) == 5 and first.error is None
    assert set(state.reminders) == {r.key for r in plan.reminders}
    assert all(parse_marker(item.notes) is None for item in client.items.values())
    assert {r.reminder_id for r in state.reminders.values()} == set(client.items)


def test_second_run_on_same_snapshot_writes_nothing():
    s, result, tasks, now, state, client, plan, _ = base_run()
    before = len(client.writes())
    _, diff, second = run_once(state, client, result.events, tasks, now)
    assert diff.writes == 0 and second.created == second.updated == second.deleted == 0
    assert len(client.writes()) == before


def test_state_survives_save_and_load_between_runs(tmp_path):
    s, result, tasks, now, state, client, plan, _ = base_run()
    config.ensure_data_dir(tmp_path)
    save_state(tmp_path, state)
    reloaded = load_state(tmp_path)
    assert reloaded == state
    _, diff, _ = run_once(reloaded, client, result.events, tasks, now)
    assert diff.writes == 0


def test_a_move_then_a_completion():
    s, result, tasks, now, state, client, plan, _ = base_run()
    moved_tasks = [t.model_copy(update={"deadline": at(2026, 10, 28, 18)}) if t.id == "t-0101" else t for t in tasks]
    client.calls.clear()
    _, diff, res = run_once(state, client, result.events, moved_tasks, now)
    assert (res.created, res.updated, res.deleted) == (0, 2, 0)  # its reminder moves, the plan's text changes
    moved = [c for c in client.writes() if c[0] == "update" and c[2].startswith("Submit")]
    assert len(moved) == 1 and moved[0][3] == at(2026, 10, 28, 16) and moved[0][2] == "Submit expense report by 6 pm"
    assert "timed:t-0101:2026-10-28T16:00:00-07:00" in state.reminders and "timed:t-0101:2026-10-28T15:00:00-07:00" not in state.reminders
    done = [t for t in moved_tasks if t.id != "t-0101"]  # done → moved out of tasks.json
    _, _, res = run_once(state, client, result.events, done, now)
    assert (res.created, res.updated, res.deleted) == (0, 1, 1)
    assert not any(k.startswith("timed:t-0101:") for k in state.reminders)


def test_changed_title_same_time_is_one_update_each():
    s, result, tasks, now, state, client, plan, _ = base_run()
    tasks = [t.model_copy(update={"title": "Submit expense report (fake, renamed)"}) if t.id == "t-0101" else t for t in tasks]
    client.calls.clear()
    _, diff, res = run_once(state, client, result.events, tasks, now)
    assert (res.created, res.updated, res.deleted) == (0, 2, 0)  # its timed reminder and the plan's notes
    assert {k.split(":")[0] for k, _ in diff.update} == {"timed", "plan"}


def test_calendar_outage_keeps_meeting_and_birthday_reminders():
    s, result, tasks, now, state, client, plan, _ = base_run()
    kept_before = calendar_keys(state)
    client.calls.clear()
    _, diff, res = run_once(state, client, [], tasks, now, calendar_ok=False)
    assert res.deleted == 0 and set(diff.kept) == kept_before and len(kept_before) == 3
    assert [k for k, _ in diff.update] == ["plan:2026-10-28"]  # only the plan's text changes
    assert kept_before <= set(state.reminders)


def test_calendar_back_after_outage_only_restores_the_plan_text():
    s, result, tasks, now, state, client, plan, _ = base_run()
    run_once(state, client, [], tasks, now, calendar_ok=False)
    client.calls.clear()
    _, diff, _ = run_once(state, client, result.events, tasks, now)
    assert diff.create == [] and diff.delete == [] and [k for k, _ in diff.update] == ["plan:2026-10-28"]


def test_without_held_missing_events_are_deleted():
    """Guard for the test above: `held` is what keeps them."""
    s, result, tasks, now, state, client, plan, _ = base_run()
    expected = len(calendar_keys(state))
    _, _, res = run_once(state, client, [], tasks, now, use_held=False)
    assert res.deleted == expected == 3


def test_past_reminders_are_never_changed_except_todays_plan():
    s, result, tasks, now, state, client, plan, _ = base_run()
    later = at(2026, 10, 28, 16)  # the 08:01 plan and the 15:00 expense-report reminder have fired
    plan_id = state.reminders["plan:2026-10-28"].reminder_id
    timed_id = state.reminders["timed:t-0101:2026-10-28T15:00:00-07:00"].reminder_id
    client.calls.clear()
    _, diff, res = run_once(state, client, result.events, tasks, later)
    touched = [c for c in client.writes() if c[0] in ("update", "delete")]
    assert [c[1] for c in touched] == [plan_id]  # today's plan is updated in place; nothing else past is written
    assert timed_id in client.items and res.forgotten == 1 and res.deleted == 0
    assert all(r.fire_at > later or r.source_type is SourceType.plan for r in state.reminders.values())


def test_reminder_removed_by_hand_is_recreated_on_update_and_ignored_on_delete():
    s, result, tasks, now, state, client, plan, _ = base_run()
    report = state.reminders["timed:t-0101:2026-10-28T15:00:00-07:00"].reminder_id
    bday = state.reminders["birthday:bdaycal01:2026-10-30T20:00:00-07:00"].reminder_id
    del client.items[report], client.items[bday]
    tasks = [t.model_copy(update={"deadline": at(2026, 10, 28, 18)}) if t.id == "t-0101" else t for t in tasks]
    events = [e for e in result.events if e.id != "bdaycal01"]
    _, _, res = run_once(state, client, events, tasks, now)
    assert res.error is None and res.missing == 2 and (res.created, res.updated, res.deleted) == (0, 2, 1)
    assert state.reminders["timed:t-0101:2026-10-28T16:00:00-07:00"].reminder_id in client.items


def test_failed_write_stops_and_state_matches_the_list():
    s, result, tasks, now = scenario_inputs("base")
    state, client = State(), FakeReminders()
    real_create, calls = client.create, []

    def flaky(title, fire_at, notes):
        if len(calls) == 3:
            raise OSError("simulated osascript failure")
        calls.append(1)
        return real_create(title, fire_at, notes)

    client.create = flaky
    _, _, res = run_once(state, client, result.events, tasks, now)
    assert res.error == "OSError" and res.created == 3
    assert {r.reminder_id for r in state.reminders.values()} == set(client.items)
    client.create = real_create
    _, _, res = run_once(state, client, result.events, tasks, now)  # next run finishes the job
    assert res.created == 2 and len(client.items) == 5


def test_blocked_list_writes_nothing_and_state_is_unchanged():
    s, result, tasks, now = scenario_inputs("base")
    state, client = State(), FakeReminders(access=ReminderAccess.account_not_allowed)
    _, _, res = run_once(state, client, result.events, tasks, now)
    assert res.error == "RemindersBlockedError" and res.created == 0
    assert state.reminders == {} and client.writes() == []


def test_apply_logs_ids_and_keys_only(tmp_path):
    from assistant.logging_setup import RunLog

    s, result, tasks, now = scenario_inputs("base")
    config.ensure_data_dir(tmp_path)
    state, client = State(), FakeReminders()
    plan = build_day_plan(s.preferences, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    with RunLog(tmp_path, "run", TZ) as log:
        apply_diff(reconcile(plan.reminders, state, now), client, state, log)
    lines = [json.loads(line) for f in (tmp_path / "logs").iterdir() for line in f.read_text().splitlines()]
    created = [line for line in lines if line["event"] == "reminder_created"]
    assert len(created) == 5 and all("key" in line and "reminder_id" in line for line in created)
    text = "\n".join(f.read_text() for f in (tmp_path / "logs").iterdir())
    assert not [r.title for r in plan.reminders if r.title in text] and "Dentist" not in text and "Today's Plan" not in text


def test_planned_keys_and_ids_match_the_log_formats():
    s, result, tasks, now, state, client, plan, _ = base_run()
    for key, record in state.reminders.items():
        fields = {"key": key, "reminder_id": record.reminder_id, "source_id": record.source_id}
        assert sanitize(fields) == fields


# --- Safety test 7: reconciler scope (SECURITY §7) --------------------------------------------


def test_reconciler_never_touches_reminders_outside_state():
    s, result, tasks, now, state, client, plan, _ = base_run()
    mine = ReminderItem(reminder_id="x-apple-reminder://00000000-0000-4000-8000-00000000000A", title="Call mum (made by hand, fake)", notes="")
    stray_key = "meeting:evt002:2026-10-28T09:30:00-07:00"
    stray = ReminderItem(reminder_id="x-apple-reminder://00000000-0000-4000-8000-00000000000B", title="Marked but not in state", notes=marker("default", stray_key))
    client.items[mine.reminder_id] = mine
    client.items[stray.reminder_id] = stray
    # Everything changes: no events, no tasks, a different time of day.
    for events, tasks_now, when in [([], [], now), (result.events, [], at(2026, 10, 29, 12)), ([], tasks, at(2026, 11, 3, 9))]:
        ours = {r.reminder_id for r in state.reminders.values()}
        client.calls.clear()
        run_once(state, client, events, tasks_now, when)
        touched = {c[1] for c in client.writes() if c[0] in ("update", "delete")}
        assert touched <= ours
        assert mine.reminder_id not in touched and stray.reminder_id not in touched
    assert client.items[mine.reminder_id] == mine and client.items[stray.reminder_id] == stray


def test_reconcile_only_names_keys_in_state():
    s, result, tasks, now, state, client, plan, _ = base_run()
    diff = reconcile([], state, at(2026, 10, 29, 12))
    assert set(diff.delete) | {k for k, _ in diff.update} | set(diff.forget) <= set(state.reminders)


# --- Missing or invalid state.json (FR-23a) -----------------------------------------------------


def test_missing_state_with_empty_list_starts_fresh(tmp_path):
    config.ensure_data_dir(tmp_path)
    check = check_state(tmp_path, [])
    assert check.problem is None and check.state == State()


def test_missing_state_with_any_item_blocks_writes(tmp_path):
    # FR-45: without markers, any item may be one the agent created.
    config.ensure_data_dir(tmp_path)
    hand_made = ReminderItem(reminder_id="x-apple-reminder://00000000-0000-4000-8000-00000000000A", title="By hand", notes="no marker")
    check = check_state(tmp_path, [hand_made])
    assert check.state is None and check.problem is StateProblem.missing


def test_missing_state_with_marked_items_blocks_writes(tmp_path):
    s, result, tasks, now, state, client, plan, _ = base_run()
    config.ensure_data_dir(tmp_path)
    check = check_state(tmp_path, client.list_items())
    assert check.state is None and check.problem is StateProblem.missing
    assert not (tmp_path / STATE_FILE).exists()


def test_missing_state_with_unreadable_list_blocks_writes(tmp_path):
    config.ensure_data_dir(tmp_path)
    check = check_state(tmp_path, None)
    assert check.state is None and check.problem is StateProblem.missing_unverified


def test_invalid_state_is_copied_once_and_blocks_writes(tmp_path):
    config.ensure_data_dir(tmp_path)
    (tmp_path / STATE_FILE).write_text('{"schema_version": 1, "reminders": {"x": 1}}')
    first = check_state(tmp_path, [])
    second = check_state(tmp_path, [])
    assert first.state is None and first.problem is StateProblem.invalid and first.details
    assert first.backup and first.backup.read_text() == (tmp_path / STATE_FILE).read_text()
    assert oct(first.backup.stat().st_mode & 0o777) == "0o600"
    assert second.backup is None and len(list((tmp_path / "backups").glob("state-invalid-*.json"))) == 1
    (tmp_path / STATE_FILE).write_text("not json")
    assert check_state(tmp_path, []).backup is not None  # a different bad file gets its own copy
    assert (tmp_path / STATE_FILE).read_text() == "not json"  # never repaired


def test_valid_state_loads(tmp_path):
    s, result, tasks, now, state, client, plan, _ = base_run()
    config.ensure_data_dir(tmp_path)
    save_state(tmp_path, state)
    assert check_state(tmp_path, client.list_items()).state == state


# --- Marker (ARCHITECTURE §5) -------------------------------------------------


def test_marker_round_trip():
    """Markers are no longer written (FR-43), but `doctor` still reads them to count old items (FR-44)."""
    for kind, source_type, source_id, when in [
        (ReminderKind.default, SourceType.meeting, "evt001", at(2026, 10, 28, 9)),
        (ReminderKind.extra, SourceType.task, "t-0101", at(2026, 10, 28, 16)),
        (ReminderKind.default, SourceType.brief, "2026-10-28", at(2026, 10, 28, 8, 1)),
    ]:
        r = PlannedReminder("x", when, source_type, source_id, kind, Rule.plan)  # body None: the Phase 1 marker
        m = parse_marker(r.notes)
        assert (m.kind, m.source_type, m.source_id, m.fire_at, m.key) == (r.kind, r.source_type, r.source_id, r.fire_at, r.key)


@pytest.mark.parametrize(
    "notes",
    [
        "",
        "no marker here",
        "[pa:meeting:evt001:2026-10-28T09:00:00-07:00]",  # old format, no kind
        "[pa:bogus:meeting:evt001:2026-10-28T09:00:00-07:00]",
        "[pa:default:party:evt001:2026-10-28T09:00:00-07:00]",
        "[pa:default:meeting:evt001:2026-10-28T09:00-07:00]",  # not the canonical time format
        "[pa:default:meeting:evt001:2026-13-28T09:00:00-07:00]",
        "[pa:default:meeting:evt001:2026-10-28T09:00:00-07:00][pa:extra:task:t-1:2026-10-28T09:00:00-07:00]",
        "[pa:default:meeting::2026-10-28T09:00:00-07:00]",
        "[pa:default:meeting:evt001:2026-10-28T16:00:00-00:00]",  # reads back as +00:00: not canonical
    ],
)
def test_malformed_markers_are_ignored(notes):
    assert parse_marker(notes) is None


# --- CLI: assistant state rebuild ------------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """A data folder whose state.json was saved twice (so one backup holds the first run's state)."""
    data_dir = tmp_path / "data"
    config.ensure_data_dir(data_dir)
    (data_dir / "preferences.yaml").write_text(EXAMPLE_PREFS.read_text())
    monkeypatch.setattr(config, "default_data_dir", lambda: data_dir)
    s, result, tasks, now = scenario_inputs("base")
    state, client = State(), FakeReminders()
    run_once(state, client, result.events, tasks, now)
    save_state(data_dir, state)
    save_state(data_dir, state)  # the first file is now backups/state-*.json
    monkeypatch.setattr(cli, "reminders_client", lambda: client)
    return data_dir, state, client


def rebuild(input: str, *args: str):
    return CliRunner().invoke(app, ["state", "rebuild", *args], input=input)


def backups(data_dir: Path) -> list[Path]:
    return sorted(p for p in (data_dir / "backups").glob("state-*.json") if "invalid" not in p.name)


def test_cli_rebuild_declined_writes_nothing(cli_env):
    data_dir, state, client = cli_env
    (data_dir / STATE_FILE).write_text("not json")
    out = rebuild("n\n")
    assert out.exit_code == 0 and "Not restored." in out.output
    assert "Tracked reminders still in" in out.output and "timed    1" in out.output and "birthday 3" in out.output and "plan     1" in out.output
    assert (data_dir / STATE_FILE).read_text() == "not json"
    assert len(client.writes()) == 5  # only the setup run's creates; rebuild never writes to Reminders


def test_cli_rebuild_default_answer_is_no(cli_env):
    data_dir, _, _ = cli_env
    (data_dir / STATE_FILE).unlink()
    assert "Not restored." in rebuild("\n").output
    assert not (data_dir / STATE_FILE).exists()


def test_cli_rebuild_restores_the_newest_valid_backup(cli_env):
    data_dir, state, client = cli_env
    (data_dir / STATE_FILE).write_text("not json")
    newest = backups(data_dir)[-1]
    (data_dir / "backups" / "state-29990101T000000000000Z-00.json").write_text("{}")  # newer, not valid
    out = rebuild("y\n")
    assert out.exit_code == 0, out.output
    assert "Skipped 1 newer backup(s)" in out.output and f"Restored state.json from backups/{newest.name} with 5 reminder(s)" in out.output
    assert load_state(data_dir).reminders == state.reminders
    assert oct((data_dir / STATE_FILE).stat().st_mode & 0o777) == "0o600"
    assert any(p.read_text() == "not json" for p in backups(data_dir))  # the bad file was kept too
    log = "\n".join(f.read_text() for f in (data_dir / "logs").iterdir())
    assert '"event": "state_restored"' in log and '"count": 5' in log


def test_cli_rebuild_leaves_out_reminders_no_longer_in_the_list(cli_env):
    data_dir, state, client = cli_env
    (data_dir / STATE_FILE).unlink()
    gone = sorted(state.reminders.values(), key=lambda r: r.reminder_id)[:3]
    for r in gone:
        del client.items[r.reminder_id]  # removed by hand in Reminders
    out = rebuild("y\n")
    assert out.exit_code == 0, out.output
    assert "Left out 3 tracked reminder(s)" in out.output
    restored = load_state(data_dir)
    assert len(restored.reminders) == 2 and not {r.reminder_id for r in gone} & {r.reminder_id for r in restored.reminders.values()}


def test_cli_rebuild_keeps_the_inbox_lines(cli_env):
    from assistant.state import InboxLine

    data_dir, state, _ = cli_env
    state.inbox["a" * 64] = InboxLine(kind="task", task_id="t-0101", note_id="x-coredata://FAKE/ICNote/p1", first_seen=date(2026, 10, 28))
    save_state(data_dir, state)  # saved into the newest backup by the next save
    save_state(data_dir, State())
    out = rebuild("y\n")
    assert out.exit_code == 0, out.output
    assert "Notes inbox lines known: 1" in out.output
    assert "a" * 64 in load_state(data_dir).inbox


def test_cli_rebuild_without_a_valid_backup_suggests_fresh(cli_env):
    data_dir, _, _ = cli_env
    for p in backups(data_dir):
        p.write_text("not json")
    out = rebuild("y\n")
    assert out.exit_code == 1 and "--fresh" in out.output


def test_cli_rebuild_fresh_asks_and_writes_empty_state(cli_env):
    data_dir, _, client = cli_env
    (data_dir / STATE_FILE).write_text("not json")
    out = rebuild("n\n", "--fresh")
    assert "Start empty state? Existing items will never be touched." in out.output and "Not changed." in out.output
    assert (data_dir / STATE_FILE).read_text() == "not json"
    out = rebuild("y\n", "--fresh")
    assert out.exit_code == 0, out.output
    assert "Started an empty state.json" in out.output
    assert load_state(data_dir) == State() and len(client.writes()) == 5


def test_cli_rebuild_blocked_list(cli_env, monkeypatch):
    data_dir, _, client = cli_env
    (data_dir / STATE_FILE).unlink()
    client.access = ReminderAccess.list_missing
    out = rebuild("y\n")
    assert out.exit_code == 1 and "list_missing" in out.output
    assert not (data_dir / STATE_FILE).exists()


def test_cli_rebuild_waits_for_no_other_run(cli_env):
    from assistant.guard import run_lock

    data_dir, _, _ = cli_env
    (data_dir / STATE_FILE).unlink()
    with run_lock(data_dir):
        out = rebuild("y\n")
        fresh = rebuild("y\n", "--fresh")
    assert out.exit_code == 1 and "another run is in progress" in out.output and fresh.exit_code == 1
    assert not (data_dir / STATE_FILE).exists()


def test_cli_rebuild_when_osascript_fails_changes_nothing(cli_env, monkeypatch):
    import subprocess

    from assistant.integrations.reminders import AppleRemindersClient

    def failing(args):
        return subprocess.CompletedProcess(args, 1, "", "execution error: something odd (-2700)")

    data_dir, _, _ = cli_env
    (data_dir / STATE_FILE).unlink()
    monkeypatch.setattr(cli, "reminders_client", lambda: AppleRemindersClient(failing))
    out = rebuild("y\n")
    assert out.exit_code == 1 and "couldn't read" in out.output and "Nothing was changed" in out.output
    assert not (data_dir / STATE_FILE).exists()


# --- Yesterday's plan reminder is cleaned up (only ours, only tracked) -----------------------------------


def test_yesterdays_plan_is_deleted_but_nothing_else_is_touched():
    s, result, tasks, now, state, client, plan, _ = base_run()
    mine = ReminderItem(reminder_id="x-apple-reminder://00000000-0000-4000-8000-000000000001", title="Today's Plan (by hand)", notes="")
    marked_untracked = ReminderItem(
        reminder_id="x-apple-reminder://00000000-0000-4000-8000-000000000002",
        title="Morning brief ready",
        notes="[pa:default:brief:2026-10-27:2026-10-27T08:01:00-07:00]",
    )
    client.items[mine.reminder_id] = mine
    client.items[marked_untracked.reminder_id] = marked_untracked
    old = state.reminders["plan:2026-10-28"]
    tomorrow = at(2026, 10, 29, 9)
    past_timed = {r.reminder_id for r in state.reminders.values() if r.source_type is SourceType.timed and r.fire_at <= tomorrow}
    client.calls.clear()
    _, diff, res = run_once(state, client, result.events, tasks, tomorrow)
    assert "plan:2026-10-28" in diff.delete and "plan:2026-10-28" not in diff.forget
    assert ("delete", old.reminder_id) in client.writes() and old.reminder_id not in client.items
    assert "plan:2026-10-28" not in state.reminders and "plan:2026-10-29" in state.reminders
    # a hand-made item and a marked item not in state.json are never touched, nor are past timed reminders
    assert mine.reminder_id in client.items and marked_untracked.reminder_id in client.items
    deleted = {c[1] for c in client.writes() if c[0] == "delete"}
    assert past_timed and not deleted & past_timed and past_timed <= set(client.items)


def test_yesterdays_plan_already_gone_is_dropped_quietly():
    s, result, tasks, now, state, client, plan, _ = base_run()
    old = state.reminders["plan:2026-10-28"]
    del client.items[old.reminder_id]  # I deleted or the list lost it
    _, _, res = run_once(state, client, result.events, tasks, at(2026, 10, 29, 9))
    assert res.error is None and res.missing >= 1 and "plan:2026-10-28" not in state.reminders


def test_future_plan_reminder_is_not_deleted_early():
    s, result, tasks, now, state, client, plan, _ = base_run()
    rec = state.reminders["plan:2026-10-28"]
    client.calls.clear()
    run_once(state, client, result.events, tasks, rec.fire_at - timedelta(minutes=1))
    assert ("delete", rec.reminder_id) not in client.writes()


# --- not_past (M15): the daily plan reminder -------------------------------------------------------------


def test_not_past_moves_only_late_plan_reminders():
    from assistant.planner import not_past

    s, result, tasks, now, state, client, plan, _ = base_run()
    daily = next(p for p in plan.reminders if p.source_type is SourceType.plan)
    timed = next(p for p in plan.reminders if p.source_type is SourceType.timed)
    assert not_past(daily, daily.fire_at - timedelta(minutes=5), P) is daily
    assert not_past(daily, daily.fire_at - timedelta(minutes=1), P) is daily  # exactly 1 minute ahead is fine
    late = daily.fire_at + timedelta(minutes=41, seconds=30)
    moved = not_past(daily, late, P)
    assert moved.fire_at - late >= timedelta(minutes=1) and moved.fire_at - late < timedelta(minutes=2)
    assert moved.key == daily.key and moved.title == daily.title and moved.notes == daily.notes  # plan:<date> keeps its key
    assert not_past(timed, timed.fire_at - timedelta(minutes=1), P) is timed  # in time: unchanged


def test_not_past_moves_any_late_reminder_while_its_item_is_ahead():
    """M17 open item (2026-11-20): every reminder type, not only the plan."""
    from assistant.planner import not_past

    *_, plan, _ = base_run()
    timed = next(p for p in plan.reminders if p.source_type is SourceType.timed)  # 15:00, task due 17:00
    moved = not_past(timed, at(2026, 10, 28, 15, 40) + timedelta(seconds=10), P)
    assert moved.fire_at == at(2026, 10, 28, 15, 42) and moved.key != timed.key and moved.title == timed.title
    assert not_past(timed, at(2026, 10, 28, 16, 59), P) is None  # 17:00 is the deadline itself: too late
    assert not_past(timed, at(2026, 10, 28, 17, 30), P) is None
    bday = next(p for p in plan.reminders if p.source_type is SourceType.birthday)  # 20:00 the evening before
    assert not_past(bday, at(2026, 10, 30, 20, 5), P).fire_at == at(2026, 10, 30, 20, 6)
    assert not_past(bday, at(2026, 10, 30, 21, 59) + timedelta(seconds=30), P) is None  # quiet hours from 22:00 move it back before now


def test_not_past_respects_quiet_hours_towards_the_anchor():
    from assistant.planner import QuietOutcome, not_past

    *_, plan, _ = base_run()
    timed = next(p for p in plan.reminders if p.source_type is SourceType.timed)
    quiet = prefs(quiet_hours={"start": "15:30", "end": "16:00"})
    moved = not_past(timed, at(2026, 10, 28, 15, 30), quiet)  # 15:31 is quiet; 16:00 is still before 17:00
    assert moved.fire_at == at(2026, 10, 28, 16) and moved.quiet is QuietOutcome.to_end
    late_quiet = prefs(quiet_hours={"start": "15:30", "end": "17:30"})  # the end is after the deadline: back before 15:30, past
    assert not_past(timed, at(2026, 10, 28, 15, 30), late_quiet) is None


class _StallingReminders(FakeReminders):
    """The Mac sleeps inside a create call (11-17 and 11-18: 16 minutes), so it returns after the reminder's time."""

    def __init__(self, clock: list, stall: timedelta, times: int = 1):
        super().__init__()
        self.clock, self.stall, self.times = clock, stall, times

    def create(self, title, fire_at, notes, **kw):
        reminder_id = super().create(title, fire_at, notes, **kw)
        if self.times:
            self.times -= 1
            self.clock[0] += self.stall
        return reminder_id


def test_apply_diff_moves_a_reminder_that_came_back_past():
    s, result, tasks, now = scenario_inputs("base")
    plan = build_day_plan(P, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    daily = next(p for p in plan.reminders if p.source_type is SourceType.plan)
    clock = [daily.fire_at - timedelta(minutes=2)]  # written in time, then the create stalls 16 minutes
    state, client = State(), _StallingReminders(clock, timedelta(minutes=16))
    res = apply_diff(reconcile([daily], state, now), client, state, prefs=P, clock=lambda: clock[0])
    record = state.reminders[daily.key]
    assert res.created == 1 and res.moved == 1 and res.late == 0
    assert record.fire_at == daily.fire_at + timedelta(minutes=15)  # 08:01 written, back at 08:15, moved to 08:16
    assert [c[0] for c in client.calls] == ["create", "update"] and client.items[record.reminder_id].fire_at == record.fire_at


def test_apply_diff_rekeys_a_timed_reminder_moved_after_the_write():
    s, result, tasks, now = scenario_inputs("base")
    plan = build_day_plan(P, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    timed = next(p for p in plan.reminders if p.source_type is SourceType.timed)
    clock = [timed.fire_at - timedelta(minutes=5)]
    state, client = State(), _StallingReminders(clock, timedelta(minutes=20))
    res = apply_diff(reconcile([timed], state, now), client, state, prefs=P, clock=lambda: clock[0])
    assert res.created == 1 and res.moved == 1 and timed.key not in state.reminders
    (record,) = state.reminders.values()
    assert record.fire_at == timed.fire_at + timedelta(minutes=16) and record.source_id == timed.source_id


def test_apply_diff_leaves_a_reminder_too_late_to_move_and_counts_it():
    """The stall ends after the task's deadline: no second write, the record matches the list, counted as past."""
    s, result, tasks, now = scenario_inputs("base")
    plan = build_day_plan(P, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    timed = next(p for p in plan.reminders if p.source_type is SourceType.timed)
    clock = [timed.fire_at - timedelta(minutes=5)]
    state, client = State(), _StallingReminders(clock, timedelta(hours=3))
    res = apply_diff(reconcile([timed], state, now), client, state, prefs=P, clock=lambda: clock[0])
    assert res.created == 1 and res.moved == 0 and res.past == 1
    assert [c[0] for c in client.calls] == ["create"] and state.reminders[timed.key].fire_at == timed.fire_at


def test_apply_diff_moves_only_once_after_a_write():
    """The follow-up update is not repeated even if it stalls too (the next run or check handles it)."""
    s, result, tasks, now = scenario_inputs("base")
    plan = build_day_plan(P, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    daily = next(p for p in plan.reminders if p.source_type is SourceType.plan)
    clock = [daily.fire_at - timedelta(minutes=2)]

    class StallsTwice(_StallingReminders):
        def update(self, *a, **kw):
            super().update(*a, **kw)
            self.clock[0] += self.stall

    state, client = State(), StallsTwice(clock, timedelta(minutes=16))
    apply_diff(reconcile([daily], state, now), client, state, prefs=P, clock=lambda: clock[0])
    assert [c[0] for c in client.calls] == ["create", "update"]


def test_apply_diff_without_a_clock_writes_times_as_planned():
    s, result, tasks, now = scenario_inputs("base")
    plan = build_day_plan(P, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    state = State()
    res = apply_diff(reconcile(plan.reminders, state, now), FakeReminders(), state)
    assert res.moved == res.past == res.late == 0 and set(state.reminders) == {p.key for p in plan.reminders}


def test_not_past_skips_a_plan_quiet_hours_would_move_to_tomorrow():
    """Decided 2026-11-15: written at 21:59:30, the plan would move to 22:01, then to 07:00 tomorrow: not written."""
    from assistant.planner import not_past

    s, result, tasks, now, state, client, plan, _ = base_run()
    daily = next(p for p in plan.reminders if p.source_type is SourceType.plan)
    late_night = at(2026, 10, 28, 21, 59) + timedelta(seconds=30)  # quiet hours start at 22:00 in the example preferences
    assert not_past(daily, late_night, P) is None
    early_quiet = prefs(quiet_hours={"start": "13:00", "end": "14:00"})  # moved out of quiet hours, still today
    assert not_past(daily, at(2026, 10, 28, 12, 59) + timedelta(seconds=30), early_quiet).fire_at == at(2026, 10, 28, 14)


def test_apply_diff_skips_a_late_plan_and_counts_it():
    s, result, tasks, now, state, client, plan, _ = base_run()
    tomorrow_run = State()
    diff = reconcile(plan.reminders, tomorrow_run, now)
    res = apply_diff(diff, FakeReminders(), tomorrow_run, prefs=P, clock=lambda: at(2026, 10, 28, 21, 59) + timedelta(seconds=30))
    assert res.late == 1 and "plan:2026-10-28" not in tomorrow_run.reminders
    assert res.past == 1 and res.created == len(plan.reminders) - 2  # the 15:00 timed one: its item had started by 21:59


def test_apply_diff_uses_the_clock_for_the_plan_reminder():
    s, result, tasks, now = scenario_inputs("base")
    state, client = State(), FakeReminders()
    plan = build_day_plan(P, result.events, tasks, now, calendar_ok=True, tasks_ok=True)
    diff = reconcile(plan.reminders, state, now)
    written_at = now + timedelta(minutes=30)
    apply_diff(diff, client, state, prefs=P, clock=lambda: written_at)
    daily = [r for r in state.reminders.values() if r.source_type is SourceType.plan]
    assert len(daily) == 1 and daily[0].fire_at >= written_at + timedelta(minutes=1)
    others = {k for k, r in state.reminders.items() if r.source_type is not SourceType.plan}
    assert others == {p.key for p in plan.reminders if p.source_type is not SourceType.plan}  # untouched
