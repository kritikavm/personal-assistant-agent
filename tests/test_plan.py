"""M17 step 2: Today's Plan reminder, timed and birthday reminders, old-rule cleanup (no AI).

PRD FR-38–FR-40a, FR-43, FR-44; ARCHITECTURE §13.3–§13.4; EVALS §10.2. All data is invented.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import ValidationError

from assistant import plan as P
from assistant.logging_setup import sanitize
from assistant.plan import build_day_plan, held, plan_notes, plan_title, timed_items, urgent_untimed
from assistant.planner import PlannedReminder, QuietOutcome, Rule, Skip, apply_diff, brief_not_past, local_at, reconcile
from assistant.schemas import CalendarEvent, Preferences, Task
from assistant.state import ItemType, ReminderKind, ReminderRecord, SourceType, State, content_hash, parse_marker
from tests.fakes import FakeReminders
from tests.fakes.scenario import load

TZ = ZoneInfo("America/Los_Angeles")


def at(y, mo, d, h=0, mi=0) -> datetime:
    return local_at(date(y, mo, d), time(h, mi), TZ)


def day_inputs(name: str = "plan_day", now: datetime | None = None):
    s = load(name)
    now = now or s.now
    today = now.astimezone(TZ).date()
    events = s.calendar_client().list_events(today, today + timedelta(days=7)).events
    return s.preferences, events, [Task.model_validate(t) for t in s.tasks], now


def task(id, title="Fake task", category="job", deadline=None, urgent=False, status="todo", priority="medium") -> Task:
    data = {"id": id, "title": title, "category": category, "priority": priority, "status": status,
            "created_at": "2026-10-20T09:00:00-07:00", "updated_at": "2026-10-20T09:00:00-07:00", "urgent": urgent}  # fmt: skip
    if deadline is not None:
        data["deadline"] = deadline.isoformat()
    if status == "done":
        data["completed_at"] = "2026-10-21T09:00:00-07:00"
    return Task.model_validate(data)


def meeting(id, start: datetime, title="Fake meeting") -> CalendarEvent:
    return CalendarEvent(id=id, calendar="primary", title=title, start=start, end=start + timedelta(hours=1), all_day=False)


PREFS, EVENTS, TASKS, NOW = day_inputs()  # Monday 2026-11-02 08:00 (after the DST change)


# --- Text helpers ------------------------------------------------------------------------------


def test_day_label():
    assert P.day_label(date(2026, 11, 2)) == "Mon 2 Nov" and P.day_label(date(2026, 10, 28)) == "Wed 28 Oct"


@pytest.mark.parametrize(
    ("h", "m", "text"),
    [(14, 0, "2 pm"), (14, 30, "2:30 pm"), (9, 5, "9:05 am"), (12, 0, "12 pm"), (0, 0, "12 am"), (0, 15, "12:15 am"), (23, 59, "11:59 pm")],
)
def test_clock_text(h, m, text):
    assert P.clock_text(at(2026, 11, 2, h, m)) == text


@pytest.mark.parametrize(
    ("title", "clean"),
    [
        ("urgent email to Sam", "email to Sam"),
        ("Urgent: renew passport form", "renew passport form"),
        ("email Mark URGENT", "email Mark"),
        ("Urgent - call bank", "call bank"),
        ("(urgent) reply to landlord", "reply to landlord"),
        ("call bank, urgent!", "call bank"),
        ("urgent", "urgent"),  # nothing would be left
        ("not urgent: sort photos", "not urgent: sort photos"),
    ],
)
def test_without_urgent(title, clean):
    assert P.without_urgent(title) == clean


@pytest.mark.parametrize(("category", "label"), [("job", "Job"), ("other", "Others"), ("Other", "Others"), ("On watch", "On watch"), ("learning", "Learning")])
def test_category_label(category, label):
    assert P.category_label(category) == label


# --- Title (FR-38) -------------------------------------------------------------------------------------

# Calendar events stay out of the title (option B, 2026-11-15): timed tasks by time, then urgent ones.
PLAN_DAY_TITLE = "Today's Plan - Mon 2 Nov - Call the clinic by 4:30 pm - LinkedIn post by 7 pm - Urgent: email to Sam - Urgent: renew passport form"


def test_plan_day_title():
    timed, urgent = timed_items(PREFS, EVENTS, TASKS, NOW), urgent_untimed(TASKS, NOW, PREFS)
    assert plan_title(NOW.date(), timed, urgent) == PLAN_DAY_TITLE


def test_title_with_nothing_timed_or_urgent():
    assert plan_title(date(2026, 11, 2), [], []) == "Today's Plan - Mon 2 Nov"


def test_title_shows_four_items_then_more():
    tasks = [task(f"t-{i}", f"thing {i}", urgent=True) for i in range(1, 6)]
    four = plan_title(date(2026, 11, 2), [], urgent_untimed(tasks[:4], NOW, PREFS))
    five = plan_title(date(2026, 11, 2), [], urgent_untimed(tasks, NOW, PREFS))
    assert four.endswith("Urgent: thing 4") and "more" not in four
    assert five == "Today's Plan - Mon 2 Nov - Urgent: thing 1 - Urgent: thing 2 - Urgent: thing 3 - Urgent: thing 4 - +1 more"


def test_timed_first_by_time_then_urgent_and_meetings_stay_out():
    tasks = [task("t-1", "urgent call bank", urgent=True), task("t-2", "post by 7 pm", deadline=at(2026, 11, 2, 19))]
    events = [meeting("m1", at(2026, 11, 2, 14), "Interview")]
    title = plan_title(NOW.date(), timed_items(PREFS, events, tasks, NOW), urgent_untimed(tasks, NOW, PREFS))
    assert title == "Today's Plan - Mon 2 Nov - post by 7 pm - Urgent: call bank"


def test_a_birthday_is_never_a_timed_item():
    timed_birthday = meeting("b1", at(2026, 11, 2, 18), "Robin Park").model_copy(update={"is_birthday": True})
    assert timed_items(PREFS, [timed_birthday], [], NOW) == []


def test_timed_items_rules():
    events = [
        meeting("past", at(2026, 11, 2, 7)),  # already over
        meeting("now", at(2026, 11, 2, 8)),  # starting now: still ahead
        meeting("tomorrow", at(2026, 11, 3, 9)),
        CalendarEvent(id="ad", calendar="primary", title="All day", start=date(2026, 11, 2), end=date(2026, 11, 3), all_day=True),
    ]
    tasks = [
        task("t-1", "Send invoice", deadline=at(2026, 11, 2, 17)),  # no time in the title: "by 5 pm" added
        task("t-2", "send deck by 19:00", deadline=at(2026, 11, 2, 19)),  # time already in the title
        task("t-3", "urgent pay ticket by 3 pm", deadline=at(2026, 11, 2, 15), urgent=True),  # urgent and timed: once, as timed
        task("t-4", "past", deadline=at(2026, 11, 2, 7, 30)),  # overdue, not timed
        task("t-5", "tomorrow", deadline=at(2026, 11, 3, 9)),
        task("t-6", "date only", deadline=date(2026, 11, 2)),
        task("t-7", "done", deadline=at(2026, 11, 2, 12), status="done"),
    ]
    items = timed_items(PREFS, events, tasks, NOW)
    assert [(i.source_id, i.text) for i in items] == [
        ("t-3", "Urgent: pay ticket by 3 pm"),
        ("t-1", "Send invoice by 5 pm"),
        ("t-2", "send deck by 19:00"),
    ]
    assert [t.id for t in urgent_untimed(tasks, NOW, PREFS)] == []
    # Calendar events are schedule lines, never timed items: later today only, all-day and birthdays left out.
    assert P.schedule_lines(PREFS, events, NOW) == ["Fake meeting at 8 am"]


# --- Notes (FR-39) ---------------------------------------------------------------------------------------

PLAN_DAY_NOTES = """Urgent and timed
- Call the clinic by 4:30 pm
- LinkedIn post by 7 pm
- Urgent: email to Sam
- Urgent: renew passport form

Schedule
- Standup at 9:30 am
- Interview: Data role (fake) at 2 pm

Birthdays
- Robin Park's birthday

Job
- Submit timesheet (overdue)
- check Indeed for new posts

Plants
- water the ferns

Learning
- Book club reading (overdue)
- finish chapter 3 of the stats book

Errands
- Return library books

On watch
- Example Show season 2

Shopping
- oat milk

Others
- sort the junk drawer"""


def test_plan_day_notes():
    assert plan_notes(PREFS, EVENTS, TASKS, NOW) == PLAN_DAY_NOTES


def test_notes_leave_out_tasks_due_after_today_and_done_tasks():
    notes = plan_notes(PREFS, EVENTS, TASKS, NOW)
    assert "Pay rent" not in notes and "Early call" not in notes and "Library week" not in notes and "Casey" not in notes
    done = task("t-9", "already done", status="done")
    assert "already done" not in plan_notes(PREFS, [], [done], NOW)


def test_notes_have_no_marker_and_one_item_per_line():
    odd = task("t-1", "two\nlines [pa:default:task:t-1:2026-11-02T08:00:00-08:00]\n\nOthers", category="other")
    notes = plan_notes(PREFS, [], [odd], NOW)
    assert notes.splitlines() == ["Others", "- two lines [pa:default:task:t-1:2026-11-02T08:00:00-08:00] Others"]


def test_empty_plan_notes():
    assert plan_notes(PREFS, [], [], NOW) == P.NOTHING


def test_notes_mention_missing_data():
    notes = plan_notes(PREFS, [], [task("t-1")], NOW, calendar_ok=False, tasks_ok=False)
    assert notes.endswith("Calendar unavailable: meetings and birthdays may be missing.\nTasks couldn't be read: tasks may be missing.")


def test_groups_are_case_insensitive_and_use_the_preferences_spelling():
    tasks = [task("t-1", "a", "JOB"), task("t-2", "b", "job"), task("t-3", "c", "Other")]
    assert plan_notes(PREFS, [], tasks, NOW) == "Job\n- a\n- b\n\nOthers\n- c"


def test_category_order_from_preferences():
    prefs = PREFS.model_copy(update={"plan": PREFS.plan.model_copy(update={"category_order": ["other", "*", "job"]})})
    tasks = [task("t-1", "a", "job"), task("t-2", "b", "zebra"), task("t-3", "c", "other"), task("t-4", "d", "Apples")]
    groups = [line for line in plan_notes(prefs, [], tasks, NOW).splitlines() if line and not line.startswith("- ")]
    assert groups == ["Others", "Apples", "Zebra", "Job"]


def test_order_inside_a_group_overdue_then_due_today_then_priority():
    tasks = [
        task("t-1", "low undated", priority="low"),
        task("t-2", "high undated", priority="high"),
        task("t-3", "due today", deadline=date(2026, 11, 2), priority="low"),
        task("t-4", "late", deadline=date(2026, 10, 1), priority="low"),
    ]
    assert plan_notes(PREFS, [], tasks, NOW) == "Job\n- late (overdue)\n- due today\n- high undated\n- low undated"


def test_urgent_overdue_task_stays_in_urgent_group_with_overdue():
    tasks = [task("t-1", "urgent: renew card", deadline=date(2026, 10, 30), urgent=True)]
    assert plan_notes(PREFS, [], tasks, NOW) == "Urgent and timed\n- Urgent: renew card (overdue)"
    assert plan_title(NOW.date(), [], urgent_untimed(tasks, NOW, PREFS)) == "Today's Plan - Mon 2 Nov - Urgent: renew card"


def test_urgent_task_due_after_today_waits():
    tasks = [task("t-1", "urgent: book flights", deadline=date(2026, 11, 5), urgent=True)]
    assert urgent_untimed(tasks, NOW, PREFS) == [] and plan_notes(PREFS, [], tasks, NOW) == P.NOTHING


# --- Reminders (FR-38, FR-40, FR-40a) ------------------------------------------------------------------------


def by_type(plan, source_type):
    return [r for r in plan.reminders if r.source_type is source_type]


def test_plan_day_reminders():
    plan = build_day_plan(PREFS, EVENTS, TASKS, NOW)
    (daily,) = by_type(plan, SourceType.plan)
    assert daily.key == "plan:2026-11-02" and daily.title == PLAN_DAY_TITLE and daily.notes == PLAN_DAY_NOTES
    assert daily.fire_at.isoformat() == "2026-11-02T08:01:00-08:00"  # brief time is now: now + 1 min
    assert [(r.source_id, r.fire_at.isoformat(), r.title) for r in by_type(plan, SourceType.timed)] == [
        ("t-0212", "2026-11-02T14:30:00-08:00", "Call the clinic by 4:30 pm"),
        ("t-0201", "2026-11-02T17:00:00-08:00", "LinkedIn post by 7 pm"),
    ]
    assert [(r.source_id, r.fire_at.isoformat(), r.title) for r in by_type(plan, SourceType.birthday)] == [
        ("bday202", "2026-11-02T20:00:00-08:00", "Tomorrow: Casey Nguyen's birthday"),
    ]
    assert plan.skipped_defaults == {Skip.past: 1}  # Robin's (last night); the standup is a schedule line, not a timed item
    assert {r.kind for r in plan.reminders} == {ReminderKind.default}
    assert all(r.notes == "" for r in plan.reminders if r.source_type is not SourceType.plan)
    assert not any(parse_marker(r.notes) or "[pa:" in r.notes for r in plan.reminders)


def test_no_old_rule_reminders_are_planned():
    plan = build_day_plan(PREFS, EVENTS, TASKS, NOW)
    assert {r.source_type for r in plan.reminders} <= {SourceType.plan, SourceType.timed, SourceType.birthday}


def test_plan_reminder_at_brief_time_before_it():
    plan = build_day_plan(PREFS, [], [], at(2026, 11, 2, 7, 15))
    assert by_type(plan, SourceType.plan)[0].fire_at == at(2026, 11, 2, 8)


def test_plan_reminder_on_a_later_run():
    plan = build_day_plan(PREFS, [], [], at(2026, 11, 2, 15, 20, ) + timedelta(seconds=30))
    (daily,) = by_type(plan, SourceType.plan)
    assert daily.fire_at == at(2026, 11, 2, 15, 21) and daily.key == "plan:2026-11-02"


def test_plan_reminder_can_be_left_out():
    assert by_type(build_day_plan(PREFS, [], [], NOW, include_plan=False), SourceType.plan) == []


def test_meetings_get_no_timed_reminder():
    """Option B (2026-11-15): calendar events (often daily blocks) get no 2-hours-before reminder."""
    plan = build_day_plan(PREFS, [meeting("m1", at(2026, 11, 2, 14), "Lunch break"), meeting("m2", at(2026, 11, 2, 16), "Walk")], [], NOW)
    assert by_type(plan, SourceType.timed) == [] and "Lunch break" not in by_type(plan, SourceType.plan)[0].title
    assert "Schedule\n- Lunch break at 2 pm\n- Walk at 4 pm" in by_type(plan, SourceType.plan)[0].notes


def test_timed_reminder_moves_out_of_quiet_hours():
    # 08:30 item: 2 h before is 06:30 (quiet until 07:00) → moved to 07:00, still before the item.
    plan = build_day_plan(PREFS, [], [task("t-1", "send form by 8:30 am", deadline=at(2026, 11, 3, 8, 30))], at(2026, 11, 3, 6))
    (timed,) = by_type(plan, SourceType.timed)
    assert timed.fire_at == at(2026, 11, 3, 7) and timed.quiet is QuietOutcome.to_end


def test_timed_before_from_preferences():
    rules = PREFS.reminders.model_copy(update={"timed_before": timedelta(minutes=30)})
    prefs = PREFS.model_copy(update={"reminders": rules})
    (timed,) = by_type(build_day_plan(prefs, [], [task("t-1", deadline=at(2026, 11, 2, 14))], NOW), SourceType.timed)
    assert timed.fire_at == at(2026, 11, 2, 13, 30) and timed.rule is Rule.timed_before


def test_timed_reminders_only_for_today():
    plan = build_day_plan(PREFS, [meeting("m1", at(2026, 11, 3, 14))], [task("t-1", deadline=at(2026, 11, 3, 14))], NOW)
    assert by_type(plan, SourceType.timed) == []


def test_birthday_reminders_cover_the_window():
    prefs, events, tasks, now = day_inputs("base")
    plan = build_day_plan(prefs, events, tasks, now)
    # The same keys and titles the Phase 1 rule gave (checked against it before it was removed, 2026-11-13).
    assert {(r.key, r.title) for r in by_type(plan, SourceType.birthday)} == {
        ("birthday:bdaycal01:2026-10-30T20:00:00-07:00", "Tomorrow: Alex Morgan's birthday"),
        ("birthday:bdaytype01:2026-11-01T20:00:00-08:00", "Tomorrow: Jordan Lee's birthday"),
        ("birthday:evt019:2026-11-02T20:00:00-08:00", "Tomorrow: Grandpa Joe's Birthday"),
    }


# --- Reconcile, cleanup and idempotency (FR-43, FR-44) ----------------------------------------------------


def run(state: State, client: FakeReminders, now: datetime, events=EVENTS, tasks=TASKS, prefs=PREFS, **kw):
    plan = build_day_plan(prefs, events, tasks, now, **kw)
    diff = reconcile(plan.reminders, state, now, held=held(calendar_ok=kw.get("calendar_ok", True), tasks_ok=kw.get("tasks_ok", True)))
    return plan, diff, apply_diff(diff, client, state)


def test_first_run_then_rerun_writes_nothing():
    state, client = State(), FakeReminders()
    _, _, first = run(state, client, NOW)
    assert first.created == 4 and first.error is None
    assert all(item.notes == "" or item.notes == PLAN_DAY_NOTES for item in client.items.values())
    client.calls.clear()
    _, diff, _ = run(state, client, NOW)
    assert diff.writes == 0 and client.calls == []


def test_later_run_updates_todays_plan_in_place():
    state, client = State(), FakeReminders()
    run(state, client, NOW)
    plan_id = state.reminders["plan:2026-11-02"].reminder_id
    client.calls.clear()
    _, diff, result = run(state, client, at(2026, 11, 2, 15))  # the 08:01 plan reminder is past now
    assert result.created == 0 and state.reminders["plan:2026-11-02"].reminder_id == plan_id
    assert state.reminders["plan:2026-11-02"].fire_at == at(2026, 11, 2, 15, 1)
    assert len([i for i in client.items.values() if i.title.startswith("Today's Plan")]) == 1


def test_next_day_deletes_yesterdays_plan_and_creates_todays():
    state, client = State(), FakeReminders()
    run(state, client, NOW)
    old_id = state.reminders["plan:2026-11-02"].reminder_id
    run(state, client, at(2026, 11, 3, 8))
    assert old_id not in client.items and "plan:2026-11-02" not in state.reminders and "plan:2026-11-03" in state.reminders


def test_a_changed_task_updates_the_plan_notes():
    state, client = State(), FakeReminders()
    run(state, client, NOW)
    renamed = [t.model_copy(update={"title": "water the big ferns"}) if t.id == "t-0207" else t for t in TASKS]
    _, diff, _ = run(state, client, NOW, tasks=renamed)
    assert [k for k, _ in diff.update] == ["plan:2026-11-02"] and diff.create == [] and diff.delete == []
    assert "water the big ferns" in client.items[state.reminders["plan:2026-11-02"].reminder_id].notes


def test_a_moved_timed_task_moves_its_reminder():
    state, client = State(), FakeReminders()
    run(state, client, NOW)
    moved = [t.model_copy(update={"deadline": at(2026, 11, 2, 18)}) if t.id == "t-0212" else t for t in TASKS]
    old = next(r for r in state.reminders.values() if r.source_id == "t-0212")
    _, diff, _ = run(state, client, NOW, tasks=moved)
    new = next(r for r in state.reminders.values() if r.source_id == "t-0212")
    assert new.reminder_id == old.reminder_id and new.fire_at == at(2026, 11, 2, 16) and diff.create == []


def test_a_completed_timed_task_loses_its_reminder():
    state, client = State(), FakeReminders()
    run(state, client, NOW)
    rid = next(r.reminder_id for r in state.reminders.values() if r.source_id == "t-0201")
    run(state, client, NOW, tasks=[t for t in TASKS if t.id != "t-0201"])
    assert rid not in client.items


def test_held_keeps_reminders_whose_data_is_missing():
    state, client = State(), FakeReminders()
    run(state, client, NOW)
    before = dict(state.reminders)
    _, diff, _ = run(state, client, NOW, events=[], calendar_ok=False)
    kept = {state.reminders[k].source_id for k in diff.kept}
    assert kept == {"bday202"}  # the birthday; timed tasks still planned (meetings get no timed reminder)
    _, diff, _ = run(state, client, NOW, tasks=[], tasks_ok=False)
    assert {before[k].source_id for k in diff.kept} == {"t-0212", "t-0201"}


def record(source_type, source_id, item_type=None) -> ReminderRecord:
    return ReminderRecord(reminder_id="x-apple-reminder://00000000-0000-4000-8000-000000000001", title="x", fire_at=at(2026, 11, 2, 12),
                          source_type=source_type, source_id=source_id, kind="default", content_hash="0" * 64, item_type=item_type)  # fmt: skip


@pytest.mark.parametrize(
    ("source_type", "item_type", "calendar_ok", "tasks_ok", "kept"),
    [
        (SourceType.timed, ItemType.meeting, False, True, True),
        (SourceType.timed, ItemType.meeting, True, False, False),
        (SourceType.timed, ItemType.task, True, False, True),
        (SourceType.timed, ItemType.task, False, True, False),
        (SourceType.birthday, ItemType.birthday, False, True, True),
        (SourceType.birthday, None, False, True, True),  # a Phase 1 birthday record
        (SourceType.meeting, None, False, True, True),  # old-rule ones too, until the data is back
        (SourceType.task, None, True, False, True),
        (SourceType.task, None, True, True, False),
        (SourceType.brief, None, False, False, False),
        (SourceType.plan, ItemType.plan, False, False, False),
    ],
)
def test_held_rules(source_type, item_type, calendar_ok, tasks_ok, kept):
    source_id = "2026-11-02" if source_type in (SourceType.plan, SourceType.brief) else "x1"
    assert held(calendar_ok=calendar_ok, tasks_ok=tasks_ok)(record(source_type, source_id, item_type)) is kept


@pytest.mark.parametrize("source_id", ["t-0001", "evt1"])
def test_held_uses_the_recorded_item_type_not_the_id_format(source_id):
    # Decided 2026-11-02: an ID that looks like a task ID is still a meeting if state.json says so, and vice versa.
    meeting_rec, task_rec = record(SourceType.timed, source_id, ItemType.meeting), record(SourceType.timed, source_id, ItemType.task)
    calendar_down, tasks_down = held(calendar_ok=False, tasks_ok=True), held(calendar_ok=True, tasks_ok=False)
    assert calendar_down(meeting_rec) and not calendar_down(task_rec)
    assert tasks_down(task_rec) and not tasks_down(meeting_rec)


def test_item_type_is_recorded_in_state_json(tmp_path):
    from assistant import config
    from assistant.state import load_state, save_state

    state, client = State(), FakeReminders()
    run(state, client, NOW)
    types = {(r.source_type, r.source_id): r.item_type for r in state.reminders.values()}
    assert types == {
        (SourceType.plan, "2026-11-02"): ItemType.plan,
        (SourceType.timed, "t-0212"): ItemType.task,
        (SourceType.timed, "t-0201"): ItemType.task,
        (SourceType.birthday, "bday202"): ItemType.birthday,
    }
    config.ensure_data_dir(tmp_path)
    save_state(tmp_path, state)
    assert load_state(tmp_path) == state
    assert '"item_type": "task"' in (tmp_path / "state.json").read_text()


def test_phase1_records_leave_item_type_out():
    assert "item_type" not in record(SourceType.meeting, "evt1").model_dump(mode="json")


@pytest.mark.parametrize(
    ("source_type", "item_type", "error"),
    [
        (SourceType.timed, None, "item_type is required"),
        (SourceType.plan, None, "item_type is required"),
        (SourceType.timed, ItemType.birthday, "doesn't fit"),
        (SourceType.plan, ItemType.task, "doesn't fit"),
        (SourceType.meeting, ItemType.meeting, "doesn't fit"),  # Phase 1 types carry none
    ],
)
def test_item_type_must_fit_the_source_type(source_type, item_type, error):
    with pytest.raises(ValidationError, match=error):
        record(source_type, "2026-11-02" if source_type is SourceType.plan else "x1", item_type)


def phase1_reminders(events) -> list[PlannedReminder]:
    """Old-rule reminders as the removed Phase 1 planner wrote them (body None = `[pa:]` marker notes)."""
    bday = next(e for e in events if e.id == "bday202")
    title = bday.title if "birthday" in bday.title.lower() else f"{bday.title}'s birthday"
    rows = [
        ("Fake meeting at 07:00", at(2026, 11, 1, 21, 59), SourceType.meeting, "evt201", ReminderKind.default),  # past by NOW
        ("Fake meeting at 09:30", at(2026, 11, 2, 8, 30), SourceType.meeting, "evt202", ReminderKind.default),
        ("Due at 19:00: LinkedIn post by 7 pm", at(2026, 11, 2, 18), SourceType.task, "t-0201", ReminderKind.default),
        ("Due today: Pay rent", at(2026, 11, 3, 8), SourceType.task, "t-0205", ReminderKind.default),
        ("Prep for the 14:00", at(2026, 11, 2, 13), SourceType.meeting, "evt203", ReminderKind.extra),
        ("Morning brief ready (briefs/2026-11-01.md)", at(2026, 11, 1, 8, 1), SourceType.brief, "2026-11-01", ReminderKind.default),
        (f"Tomorrow: {title}", at(2026, 11, 2, 20), SourceType.birthday, "bday202", ReminderKind.default),
    ]
    return [PlannedReminder(t, when, st, sid, kind, Rule.plan) for t, when, st, sid, kind in rows]


def test_old_rule_cleanup_on_the_first_m17_run():
    """FR-44: a Phase 1 run, then the first M17 run the next morning."""
    prefs, events, tasks, _ = day_inputs()
    state, client = State(), FakeReminders()
    yesterday = at(2026, 11, 1, 8)
    old = phase1_reminders(events)  # what a Phase 1 run on 2026-11-01 left tracked, with [pa:] markers
    apply_diff(reconcile(old, state, yesterday), client, state)
    hand_made = client.create("Hand-made [pa:default:task:t-0201:2026-11-02T08:00:00-08:00]", at(2026, 11, 2, 9), "[pa:default:task:t-0201:2026-11-02T08:00:00-08:00]")
    old_types = {r.source_type for r in state.reminders.values()}
    assert {SourceType.meeting, SourceType.task, SourceType.birthday, SourceType.brief} <= old_types
    birthday_id = state.reminders[next(k for k in state.reminders if k.startswith("birthday:bday202:"))].reminder_id

    _, diff, result = run(state, client, NOW, events=events, tasks=tasks, prefs=prefs)
    assert result.error is None
    assert {r.source_type for r in state.reminders.values()} == {SourceType.plan, SourceType.timed, SourceType.birthday}
    assert state.reminders[next(k for k in state.reminders if k.startswith("birthday:bday202:"))].reminder_id == birthday_id
    assert client.items[birthday_id].notes == ""  # updated in place, marker removed
    assert hand_made in client.items  # untracked: never touched, even with a marker
    tracked_ids = {r.reminder_id for r in state.reminders.values()}
    assert all("[pa:" not in i.notes for rid, i in client.items.items() if rid in tracked_ids)
    deleted = {c[1] for c in client.calls if c[0] == "delete"}
    assert deleted and hand_made not in deleted
    assert set(diff.forget) and all(k.split(":")[0] in {"meeting", "task", "birthday"} for k in diff.forget)  # past ones left alone


def test_brief_not_past_also_moves_the_plan_reminder():
    plan = build_day_plan(PREFS, [], [], NOW)
    (daily,) = by_type(plan, SourceType.plan)
    late = brief_not_past(daily, at(2026, 11, 2, 8, 5), PREFS)
    assert late.fire_at == at(2026, 11, 2, 8, 6) and late.key == daily.key


# --- State, hash, preferences, logs -------------------------------------------------------------------------


def test_plan_record_needs_a_date_source_id():
    with pytest.raises(ValidationError, match="must be its date"):
        ReminderRecord(reminder_id="x-apple-reminder://00000000-0000-4000-8000-000000000001", title="x", fire_at=NOW,
                       source_type="plan", source_id="t-0001", kind="default", content_hash="0" * 64, item_type="plan")  # fmt: skip


def test_clean_notes_hash_covers_time_and_notes():
    base = content_hash("default", "plan:2026-11-02", "T", fire_at=NOW, notes="a")
    assert base != content_hash("default", "plan:2026-11-02", "T", fire_at=NOW + timedelta(minutes=1), notes="a")
    assert base != content_hash("default", "plan:2026-11-02", "T", fire_at=NOW, notes="b")
    assert content_hash("default", "k", "T") != content_hash("default", "k", "T", notes="")  # Phase 1 hashes differ


def test_preferences_without_m17_keys_still_load():
    data = yaml.safe_load(load("base").preferences_text)
    prefs = Preferences.model_validate(data)
    assert prefs.reminders.timed_before == timedelta(hours=2)
    assert prefs.plan.category_order == ["job", "plants", "learning", "*", "other"]


@pytest.mark.parametrize(("order", "error"), [(["job", "other"], 'must contain "\\*"'), (["job", "JOB", "*"], "duplicates")])
def test_category_order_is_checked(order, error):
    data = yaml.safe_load(load("base").preferences_text) | {"plan": {"category_order": order}}
    with pytest.raises(ValidationError, match=error):
        Preferences.model_validate(data)


def test_plan_and_timed_keys_are_allowed_in_logs():
    plan = build_day_plan(PREFS, EVENTS, TASKS, NOW)
    for r in plan.reminders:
        assert sanitize({"key": r.key, "source_type": r.source_type.value, "source_id": r.source_id})["key"] == r.key
    assert "key" not in sanitize({"key": "plan:LinkedIn post"})


# --- A plan reminder never lands on a later day (decided 2026-11-15) ---------------------------------------------


def test_late_run_skips_a_plan_quiet_hours_would_move_to_tomorrow():
    plan = build_day_plan(PREFS, [], [], at(2026, 11, 2, 23, 3))  # now + 1 min is 23:04: quiet hours → 07:00 tomorrow
    assert by_type(plan, SourceType.plan) == [] and plan.skipped_defaults[Skip.after_its_day] == 1
    evening = build_day_plan(PREFS, [], [], at(2026, 11, 2, 21, 30))  # outside quiet hours: still today
    assert by_type(evening, SourceType.plan)[0].fire_at == at(2026, 11, 2, 21, 31)


def test_late_run_keeps_the_mornings_plan_reminder():
    state, client = State(), FakeReminders()
    run(state, client, NOW)  # the 08:01 plan
    morning = state.reminders["plan:2026-11-02"]
    late = at(2026, 11, 2, 23, 3)
    plan = build_day_plan(PREFS, EVENTS, TASKS, late)
    diff = reconcile(plan.reminders, state, late, held=held(calendar_ok=True, tasks_ok=True, keep_plan="2026-11-02"))
    assert "plan:2026-11-02" in diff.kept and "plan:2026-11-02" not in diff.delete
    apply_diff(diff, client, state)
    assert state.reminders["plan:2026-11-02"] == morning and morning.reminder_id in client.items
    # Without keep_plan it would be deleted (the guard for the rule above).
    assert "plan:2026-11-02" in reconcile(plan.reminders, state, late, held=held(calendar_ok=True, tasks_ok=True)).delete
