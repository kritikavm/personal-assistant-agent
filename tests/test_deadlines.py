"""M19 step 3: dates in Notes lines (PRD FR-65, §14.9 P1-P2, P4) and deadline checks (FR-64, P3, P6).

Plain functions, not wired into the daily run yet (that happens at the M19 switch-over, step 5)."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.inbox import deadline_from_line, timed_deadline
from assistant.plan import deadline_check, deadline_title, reminder_checks
from tests.fakes.scenario import load
from tests.test_plan import task

TZ = ZoneInfo("America/Los_Angeles")
SEEN = date(2026, 11, 30)  # the day the line was first imported


def at(y, mo, d, h=0, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=TZ)


# --- P1: the formats -------------------------------------------------------------------------------------------

DATE_ONLY = [
    "by 2 Dec", "by 2 December", "by 2nd December", "by 2nd of December", "by Dec 2", "by December 2", "by Dec 2nd",
    "BY 2 DEC", "by 2 dec.", "pay rent by 2 Dec please", "by 2 Dec 2026", "by Dec 2, 2026", "by 2nd December, 2026",
]  # fmt: skip


@pytest.mark.parametrize("text", DATE_ONLY)
def test_date_formats(text):
    assert deadline_from_line(text, SEEN, TZ) == date(2026, 12, 2)


@pytest.mark.parametrize("text", [
    "by 8 pm on 2nd December", "by 8pm on 2 Dec", "by 2nd December at 8 pm", "by 2 Dec 20:00", "by 2 Dec, 8pm",
    "by Dec 2 at 8 p.m.", "by December 2nd, 8:00pm", "by 2 Dec 2026 at 8 pm",
])  # fmt: skip
def test_date_and_time_formats(text):
    assert deadline_from_line(text, SEEN, TZ) == at(2026, 12, 2, 20)


@pytest.mark.parametrize("month, number", [("Jan", 1), ("Feb", 2), ("Mar", 3), ("Apr", 4), ("May", 5), ("Jun", 6), ("July", 7), ("Aug", 8),
                                           ("Sept", 9), ("Sep", 9), ("September", 9), ("Oct", 10), ("Nov", 11), ("December", 12)])  # fmt: skip
def test_every_month_name(month, number):
    got = deadline_from_line(f"by 15 {month} 2027", SEEN, TZ)
    assert got == date(2027, number, 15)


def test_time_only_is_the_day_first_imported():  # P4, as FR-33
    assert deadline_from_line("call Sam by 7 pm", SEEN, TZ) == at(2026, 11, 30, 19)
    assert deadline_from_line("by 19:00", SEEN, TZ) == at(2026, 11, 30, 19)
    assert deadline_from_line("by 7 pm", SEEN, TZ) == timed_deadline("by 7 pm", SEEN, TZ)  # unchanged rule


@pytest.mark.parametrize("text", [
    "by 2/12", "by 12/2", "by 2-12", "by Friday", "by tomorrow", "by next week", "by end of month", "by 7pm Friday",
    "by 7pm tomorrow", "by 31 Nov", "by 29 Feb 2027", "by 0 Dec", "by 32 Dec", "by may", "by 7", "by 7:30", "2 Dec",
    "remove Sony Liv subscription", "by December",
])  # fmt: skip
def test_no_deadline(text):
    assert deadline_from_line(text, SEEN, TZ) is None


def test_a_number_that_isnt_a_time_leaves_the_date():
    assert deadline_from_line("by 2 Dec 9", SEEN, TZ) == date(2026, 12, 2)


def test_the_first_by_phrase_wins():
    assert deadline_from_line("by 3 Dec book tickets, pay by 5 Dec", SEEN, TZ) == date(2026, 12, 3)
    assert deadline_from_line("by 7 pm on 4 Dec and by 3 Dec", SEEN, TZ) == at(2026, 12, 4, 19)


def test_leap_day_with_a_year():
    assert deadline_from_line("by 29 Feb 2028", SEEN, TZ) == date(2028, 2, 29)


def test_the_sony_liv_line():
    assert deadline_from_line("Urgent: by 1st December remove Sony Liv subscription", SEEN, TZ) == date(2026, 12, 1)


# --- P2: a date with no year -----------------------------------------------------------------------------------


@pytest.mark.parametrize("seen, text, expected", [
    (date(2026, 11, 30), "by 28 Nov", date(2026, 11, 28)),  # just past: this year (overdue, P3)
    (date(2026, 11, 30), "by 31 Oct", date(2026, 10, 31)),  # exactly 30 days back: this year
    (date(2026, 11, 30), "by 30 Oct", date(2027, 10, 30)),  # 31 days back: next year
    (date(2026, 12, 30), "by 2 Jan", date(2027, 1, 2)),
    (date(2026, 12, 30), "by 20 Dec", date(2026, 12, 20)),
    (date(2026, 11, 30), "by 2 Sept", date(2027, 9, 2)),
    (date(2027, 3, 1), "by 29 Feb", None),  # 2027 has no 29 Feb: not a real date, no deadline
    (date(2028, 1, 15), "by 29 Feb", date(2028, 2, 29)),
])  # fmt: skip
def test_no_year(seen, text, expected):
    assert deadline_from_line(text, seen, TZ) == expected


# --- FR-64: when the check runs -------------------------------------------------------------------------------


@pytest.fixture
def prefs():
    return load("base").preferences  # quiet hours 22:00-07:00, timed_before 120m, date_only_at 12:00


NOW = at(2026, 11, 30, 8)


def test_date_and_time_check_is_two_hours_before(prefs):
    c = deadline_check(task("t-1", "Send the form", deadline=at(2026, 12, 2, 20)), prefs, NOW)
    assert c.at == at(2026, 12, 2, 18) and c.due == at(2026, 12, 2, 20) and c.key == "deadline:t-1"


def test_date_only_check_is_at_noon(prefs):
    c = deadline_check(task("t-1", "Pay rent", deadline=date(2026, 12, 2)), prefs, NOW)
    assert c.at == at(2026, 12, 2, 12) and c.due == date(2026, 12, 2)


def test_preferences_set_the_times(prefs):
    prefs = prefs.model_copy(update={"reminders": prefs.reminders.model_copy(update={"timed_before": timedelta(minutes=30), "date_only_at": time(9, 15)})})
    assert deadline_check(task("t-1", deadline=at(2026, 12, 2, 20)), prefs, NOW).at == at(2026, 12, 2, 19, 30)
    assert deadline_check(task("t-2", deadline=date(2026, 12, 2)), prefs, NOW).at == at(2026, 12, 2, 9, 15)


@pytest.mark.parametrize("deadline, expected", [
    (at(2026, 12, 2, 8), at(2026, 12, 2, 7)),  # 06:00 is in quiet hours: to their end, still before 08:00
    (at(2026, 12, 2, 7, 30), at(2026, 12, 2, 7)),
    (at(2026, 12, 2, 7), at(2026, 12, 1, 21, 59)),  # the end isn't before the deadline: just before quiet hours start
])  # fmt: skip
def test_quiet_hours_move_the_check(prefs, deadline, expected):
    assert deadline_check(task("t-1", deadline=deadline), prefs, NOW).at == expected


def test_a_missed_check_with_the_deadline_ahead_is_due_now(prefs):  # P3
    now = at(2026, 12, 2, 18, 30, )
    assert deadline_check(task("t-1", deadline=at(2026, 12, 2, 20)), prefs, now).at == now
    now = at(2026, 12, 2, 13, 5)
    assert deadline_check(task("t-2", deadline=date(2026, 12, 2)), prefs, now).at == now


@pytest.mark.parametrize("t", [
    task("t-1", deadline=at(2026, 11, 30, 7)),  # passed
    task("t-2", deadline=date(2026, 11, 29)),  # passed
    task("t-3"),  # no deadline
    task("t-4", urgent=True),  # urgent, no deadline: the plan only (FR-66)
    task("t-5", deadline=at(2026, 12, 2, 20), status="done"),
])  # fmt: skip
def test_no_check(prefs, t):
    assert deadline_check(t, prefs, NOW) is None


def test_today_date_only_deadline_still_checked_at_noon(prefs):
    assert deadline_check(task("t-1", deadline=date(2026, 11, 30)), prefs, NOW).at == at(2026, 11, 30, 12)


def test_reminder_checks_are_sorted_and_skip_what_has_none(prefs):
    tasks = [task("t-3", deadline=date(2026, 12, 2)), task("t-1", deadline=at(2026, 12, 1, 20)), task("t-2", urgent=True), task("t-4", deadline=date(2026, 11, 1))]
    assert [(c.task_id, c.at) for c in reminder_checks(tasks, prefs, NOW)] == [("t-1", at(2026, 12, 1, 18)), ("t-3", at(2026, 12, 2, 12))]


def test_titles(prefs):
    notes = task("t-1", "Urgent: by 1st December remove Sony Liv subscription", deadline=date(2026, 12, 1), urgent=True)
    assert deadline_title(notes, prefs) == "Urgent: by 1st December remove Sony Liv subscription"  # its own wording kept
    assert deadline_title(task("t-2", "Send the form", deadline=at(2026, 12, 2, 20)), prefs) == "Send the form by 8 pm"  # the clock style of today's timed reminders
    assert deadline_title(task("t-3", "Pay rent", deadline=date(2026, 12, 2)), prefs) == "Pay rent by 2 Dec"
    assert deadline_title(task("t-4", "Call Sam by 7 pm", deadline=at(2026, 11, 30, 19), urgent=True), prefs) == "Urgent: Call Sam by 7 pm"


def test_date_only_at_default_and_validation():
    from assistant.schemas import ReminderRules

    assert load("base").preferences.reminders.date_only_at == time(12, 0)
    rules = ReminderRules.model_validate({"birthdays": {"evening_before": "20:00"}, "date_only_at": "13:30"})
    assert rules.date_only_at == time(13, 30)
    with pytest.raises(ValueError):
        ReminderRules.model_validate({"birthdays": {"evening_before": "20:00"}, "date_only_at": "noon"})


def test_not_wired_in_yet():
    """Step 3 adds the functions only: the import and the daily run still use the current rules until step 5."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "assistant"
    users = [p.name for p in src.rglob("*.py") if "deadline_from_line(" in p.read_text() or "reminder_checks(" in p.read_text()]
    assert sorted(users) == ["inbox.py", "plan.py", "reminder_check.py"]  # step 4: the checks use them; nothing live does
    for name in ("flows.reminder_check", "import reminder_check", "refresh_checks(", "render_checks_v3(", "check_deadlines(", "check_jobs("):
        live = [p.name for p in src.rglob("*.py") if name in p.read_text() and p.name not in ("reminder_check.py", "schedule.py")]
        assert live == [], (name, live)  # not imported by the CLI, the daily run or the current checks until step 5
