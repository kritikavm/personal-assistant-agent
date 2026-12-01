"""Today's Plan reminder, timed reminders and birthday reminders, no AI (PRD FR-38–FR-40a, FR-42).

ARCHITECTURE §13.4 step 5. Code builds the plan title and notes, their order, the
timed reminders (2 h before each timed task today) and the birthday reminders
(20:00 the evening before, as in Phase 1). Decided 2026-11-15 (option B): calendar
events get no timed reminder and stay out of the title and the "Urgent and timed"
group; they're listed in their own "Schedule" group in the notes, because many are
daily blocks (breaks, lunch, a walk). Quiet hours, the reconciler and the
writes are reused from `planner.py`. Reminder notes are clean text with no
`[pa:]` marker; ownership is tracked in `state.json` only (FR-43).

Old-rule reminders (meeting, task, extra, brief) are never planned here, so the
reconciler deletes the future ones `state.json` tracks (FR-44) by its usual rule.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from assistant.inbox import by_time, deadline_from_line
from assistant.planner import (
    Plan,
    PlannedReminder,
    Rule,
    Skip,
    _birthday_date,
    _birthday_title,
    _sorted,
    apply_quiet_hours,
    local_at,
    shift,
    whole_minute,
    window_end,
)
from assistant.schemas import PLAN_REST, CalendarEvent, Preferences, Priority, Task, TaskStatus
from assistant.state import ItemType, ReminderKind, ReminderRecord, SourceType, clean_title

PLAN_TITLE = "Today's Plan"
TITLE_ITEMS = 4  # then "+N more" (PRD §12.7 Q7)
SEP = " - "
URGENT_GROUP = "Urgent and timed"
SCHEDULE_GROUP = "Schedule"
JOB_GROUP = "Job actions"  # M18 (FR-61, Q15): after Schedule, never in the title
BIRTHDAY_GROUP = "Birthdays"
OTHER = "other"  # shown as "Others"
NOTHING = "Nothing planned for today."

# --- Text ---------------------------------------------------------------------------------------


def day_label(day: date) -> str:
    """"Mon 2 Nov"."""
    return f"{day:%a} {day.day} {day:%b}"


def clock_text(moment: datetime) -> str:
    """"2 pm", "2:30 pm", "12 pm" (noon), "12 am" (midnight), as in the PRD examples."""
    hour = moment.hour % 12 or 12
    minutes = f":{moment.minute:02d}" if moment.minute else ""
    return f"{hour}{minutes} {'am' if moment.hour < 12 else 'pm'}"


def _one_line(text: str) -> str:
    """Untrusted text on one line, so it can't add lines or groups to the notes."""
    return " ".join((text or "").split()) or "(no title)"


# "urgent" as a word with any brackets around it and a separator after it ("Urgent: ", "(urgent) ", "URGENT - ").
_URGENT_WORD = re.compile(r"[(\[]?(?<![\w-])(?<!not )urgent(?![\w-])[)\]]?\s*[:\-–—,!]*", re.IGNORECASE)


def without_urgent(title: str) -> str:
    """The title with the word "urgent" taken out (FR-38). Kept as is if nothing would be left."""
    text = " ".join(_URGENT_WORD.sub(" ", title).split()).strip(" :-–—,")
    return text or _one_line(title)


def category_label(category: str) -> str:
    """First letter capitalised; `other` is shown as "Others" (PRD §12.4)."""
    if category.casefold() == OTHER:
        return "Others"
    return category[:1].upper() + category[1:]


# --- What's in today's plan ------------------------------------------------------------------------


@dataclass(frozen=True)
class TimedItem:
    """A timed task later today (FR-38). `text` is shown in the title, the notes and its reminder."""

    at: datetime
    text: str
    source_id: str  # event ID or task ID
    item_type: ItemType  # task (meetings stopped being timed items on 2026-11-15)


def is_overdue(task: Task, now: datetime, prefs: Preferences) -> bool:
    """A time before now, or a date before today (as the brief's overdue list)."""
    d = task.deadline
    if d is None:
        return False
    if isinstance(d, datetime):
        return d <= now
    return d < now.astimezone(prefs.tz).date()


def _due_after_today(task: Task, today: date, prefs: Preferences) -> bool:
    d = task.deadline
    if d is None:
        return False
    return (d.astimezone(prefs.tz).date() if isinstance(d, datetime) else d) > today


def _timed_today(task: Task, now: datetime, prefs: Preferences) -> bool:
    d = task.deadline
    return isinstance(d, datetime) and d > now and d.astimezone(prefs.tz).date() == now.astimezone(prefs.tz).date()


def _urgent_text(text: str) -> str:
    return f"Urgent: {without_urgent(text)}"


def urgent_title(task: Task) -> str:
    """The re-check reminder's title (FR-41): "Urgent: <title>", one line, the word "urgent" taken out."""
    return _urgent_text(_one_line(task.title))


def due_after_today(task: Task, today: date, prefs: Preferences) -> bool:
    return _due_after_today(task, today, prefs)


def _timed_task_text(task: Task, prefs: Preferences) -> str:
    """A Notes task keeps "by 7 pm" in its own title; any other timed task gets "by <time>" added."""
    title = _one_line(task.title)
    if by_time(title) is None:
        title = f"{title} by {clock_text(task.deadline.astimezone(prefs.tz))}"
    return _urgent_text(title) if task.urgent else title


def timed_items(prefs: Preferences, events: list[CalendarEvent], tasks: list[Task], now: datetime) -> list[TimedItem]:
    """Timed tasks later today, by time (FR-38). Calendar events aren't timed items (option B, 2026-11-15):
    see `schedule_lines`. `events` is kept so callers pass one snapshot.
    """
    tz = prefs.tz
    items = [
        TimedItem(t.deadline.astimezone(tz), _timed_task_text(t, prefs), t.id, ItemType.task)
        for t in tasks
        if t.status is not TaskStatus.done and _timed_today(t, now, prefs)
    ]
    return sorted(items, key=lambda i: (i.at, i.text, i.source_id))


def schedule_lines(prefs: Preferences, events: list[CalendarEvent], now: datetime) -> list[str]:
    """Calendar events with a start time later today, by time, as "<title> at <time>" (the Schedule group)."""
    tz, today = prefs.tz, now.astimezone(prefs.tz).date()
    ahead = sorted(
        (e for e in events if not e.all_day and not e.is_birthday and e.start >= now and e.start.astimezone(tz).date() == today),
        key=lambda e: (e.start, e.id),
    )
    return [f"{_one_line(e.title)} at {clock_text(e.start.astimezone(tz))}" for e in ahead]


def _open(tasks: list[Task]) -> list[Task]:
    return [t for t in tasks if t.status is not TaskStatus.done]


def urgent_untimed(tasks: list[Task], now: datetime, prefs: Preferences) -> list[Task]:
    """Open urgent tasks that aren't timed items today, not due after today, in ID order."""
    today = now.astimezone(prefs.tz).date()
    return sorted(
        (t for t in _open(tasks) if t.urgent and not _timed_today(t, now, prefs) and not _due_after_today(t, today, prefs)),
        key=lambda t: t.id,
    )


def plan_title(day: date, timed: list[TimedItem], urgent: list[Task]) -> str:
    """FR-38: `Today's Plan - Mon 2 Nov - <timed by time> - <urgent>`, at most 4 items, then "+N more"."""
    items = [i.text for i in timed] + [_urgent_text(_one_line(t.title)) for t in urgent]
    shown = items[:TITLE_ITEMS] + ([f"+{len(items) - TITLE_ITEMS} more"] if len(items) > TITLE_ITEMS else [])
    return SEP.join([f"{PLAN_TITLE}{SEP}{day_label(day)}", *shown])


_PRIORITY_RANK = {Priority.high: 0, Priority.medium: 1, Priority.low: 2}


def _group_order(names: list[str], prefs: Preferences) -> list[str]:
    """Category groups (casefolded names) in `plan.category_order`; "*" = the rest, A–Z."""
    order = [c.casefold() for c in prefs.plan.category_order]
    named = [c for c in order if c != PLAN_REST]
    rest = sorted(n for n in names if n not in named)
    out: list[str] = []
    for entry in order:
        out += rest if entry == PLAN_REST else [entry]
    return [n for n in out if n in names]


def plan_notes(
    prefs: Preferences,
    events: list[CalendarEvent],
    tasks: list[Task],
    now: datetime,
    *,
    calendar_ok: bool = True,
    tasks_ok: bool = True,
    job_lines: list[str] = (),
) -> str:
    """FR-39: one group per heading, empty groups left out, in the PRD order. Plain text, no markers.
    `job_lines` (M18): the "Job actions" group after Schedule, built by `jobs.reminders.job_action_lines`.

    Every open task except those due after today; overdue ones end with "(overdue)".
    """
    tz, today = prefs.tz, now.astimezone(prefs.tz).date()
    timed = timed_items(prefs, events, tasks, now)
    urgent = urgent_untimed(tasks, now, prefs)
    groups: list[tuple[str, list[str]]] = []

    def overdue(t: Task) -> str:
        return " (overdue)" if is_overdue(t, now, prefs) else ""

    groups.append((URGENT_GROUP, [i.text for i in timed] + [_urgent_text(_one_line(t.title)) + overdue(t) for t in urgent]))
    groups.append((SCHEDULE_GROUP, schedule_lines(prefs, events, now)))
    groups.append((JOB_GROUP, [_one_line(line) for line in job_lines]))
    birthdays = [e for e in events if e.is_birthday and _birthday_date(e, tz) == today]
    groups.append((BIRTHDAY_GROUP, [_one_line(_birthday_title(e).removeprefix("Tomorrow: ")) for e in birthdays]))

    shown = {i.source_id for i in timed} | {t.id for t in urgent}
    rest = [t for t in _open(tasks) if t.id not in shown and not _due_after_today(t, today, prefs)]
    spelled = {c.casefold(): c for c in prefs.categories}
    by_group: dict[str, list[Task]] = {}
    for t in rest:
        by_group.setdefault(t.category.casefold(), []).append(t)

    def rank(t: Task) -> tuple:
        late = is_overdue(t, now, prefs)
        due_today = not late and t.deadline is not None and not _due_after_today(t, today, prefs)
        return (not late, not due_today, _PRIORITY_RANK[t.priority], t.id)

    for name in _group_order(list(by_group), prefs):
        label = category_label(spelled.get(name, by_group[name][0].category))
        groups.append((label, [_one_line(t.title) + overdue(t) for t in sorted(by_group[name], key=rank)]))

    blocks = ["\n".join([heading, *(f"- {line}" for line in lines)]) for heading, lines in groups if lines]
    gaps = []
    if not calendar_ok:
        gaps.append("Calendar unavailable: meetings and birthdays may be missing.")
    if not tasks_ok:
        gaps.append("Tasks couldn't be read: tasks may be missing.")
    return "\n\n".join(blocks + (["\n".join(gaps)] if gaps else [])) or NOTHING


# --- Reminders -----------------------------------------------------------------------------------------


@dataclass
class _Candidate:
    title: str
    fire_at: datetime
    anchor: datetime | None
    source_type: SourceType
    source_id: str
    rule: Rule
    body: str
    item_type: ItemType


def build_day_plan(
    prefs: Preferences,
    events: list[CalendarEvent],
    tasks: list[Task],
    now: datetime,
    *,
    include_plan: bool = True,
    calendar_ok: bool = True,
    tasks_ok: bool = True,
    job_lines: list[str] = (),
    include_timed: bool = True,
) -> Plan:
    """Every reminder the agent wants in "Agent Reminders" after this run (FR-38–FR-40a).

    `include_timed`: the M17 timed reminders (FR-40). Since the M19 switch-over (2026-12-01) the daily run passes
    False: each deadline's one reminder is decided at its own time by `check scheduled`. Kept for the generic
    reconciler tests that use timed reminders as sample data, and so a rollback stays one line.

    - today's plan reminder at the brief time, or now + 1 min on a later run (the M15
      not-in-the-past rule then applies when it's written, and to every reminder below too); skipped if quiet hours would move it
      to a later day (`Skip.after_its_day`, decided 2026-11-15)
    - one reminder `timed_before` each timed item today (only with `include_timed`; off in the daily run since M19)
    - birthday reminders at `evening_before` on the evening before, for the 7-day window
    Quiet hours apply to all. Events are the run's calendar window; tasks are the open ones.
    """
    tz, rules = prefs.tz, prefs.reminders
    today = now.astimezone(tz).date()
    candidates: list[_Candidate] = []
    if include_plan:
        at = local_at(today, prefs.morning_brief.time, tz)
        if at <= now:
            at = shift(whole_minute(now.astimezone(tz)), timedelta(minutes=1), tz)
        timed, urgent = timed_items(prefs, events, tasks, now), urgent_untimed(tasks, now, prefs)
        notes = plan_notes(prefs, events, tasks, now, calendar_ok=calendar_ok, tasks_ok=tasks_ok, job_lines=job_lines)
        candidates.append(_Candidate(plan_title(today, timed, urgent), at, None, SourceType.plan, today.isoformat(), Rule.plan, notes, ItemType.plan))
    if include_timed:  # M17 (FR-40); the daily run turns this off since M19 (timed items still go in the plan's title and notes)
        for item in timed_items(prefs, events, tasks, now):
            candidates.append(_Candidate(item.text, shift(item.at, -rules.timed_before, tz), item.at, SourceType.timed, item.source_id, Rule.timed_before, "", item.item_type))
    for e in events:
        if e.is_birthday:
            day = _birthday_date(e, tz)
            fire = local_at(day - timedelta(days=1), rules.birthdays.evening_before, tz)
            candidates.append(_Candidate(_birthday_title(e), fire, local_at(day, time.min, tz), SourceType.birthday, e.id, Rule.birthday_evening_before, "", ItemType.birthday))

    plan, end, seen, skipped = Plan(), window_end(now, tz), {}, Counter()
    for c in candidates:
        fire_at, outcome = apply_quiet_hours(c.fire_at, c.anchor, prefs)
        if c.source_type is SourceType.plan and fire_at.astimezone(tz).date() != today:
            skipped[Skip.after_its_day] += 1  # a late run: quiet hours would move today's plan to tomorrow
            continue
        if fire_at <= now and c.source_type is not SourceType.plan:
            skipped[Skip.past] += 1
            continue
        if fire_at >= end:
            skipped[Skip.beyond_window] += 1
            continue
        planned = PlannedReminder(clean_title(c.title), fire_at, c.source_type, c.source_id, ReminderKind.default, c.rule, outcome, body=c.body, item_type=c.item_type, anchor=c.anchor)
        if planned.key in seen:
            skipped[Skip.duplicate] += 1
            continue
        seen[planned.key] = planned
    plan.reminders, plan.skipped_defaults = _sorted(seen.values()), skipped
    return plan


# --- M19 deadline checks (PRD FR-64, §14.9 P3, P4, P6) ---------------------------------------------------------
# Not used by the daily run yet: the reminder-time checks (step 4) and the switch-over (step 5) wire them in.


@dataclass(frozen=True)
class DeadlineCheck:
    """When a task's one extra reminder is decided (P6): at `at`, the check sends `title` only if the task is still open."""

    task_id: str
    at: datetime  # local, whole minute; never before `now` (a missed time is due at once, P3)
    title: str
    due: date | datetime  # the deadline (also the reminder's due date)

    @property
    def key(self) -> str:
        return f"deadline:{self.task_id}"  # one reminder per task, ever


def deadline_title(task: Task, prefs: Preferences) -> str:
    """The task title, with "by <time>" or "by <date>" added unless the title already says it (a Notes line keeps
    its own wording); "Urgent: " in front when the task is urgent (the word itself taken out)."""
    title, d, tz = _one_line(task.title), task.deadline, prefs.tz
    said = deadline_from_line(title, (d.astimezone(tz).date() if isinstance(d, datetime) else d), tz) is not None
    if not said:
        title = f"{title} by {clock_text(d.astimezone(tz))}" if isinstance(d, datetime) else f"{title} by {d.day} {d:%b}"
    return _urgent_text(title) if task.urgent else title


def deadline_check(task: Task, prefs: Preferences, now: datetime) -> DeadlineCheck | None:
    """FR-64: date and time → `timed_before` earlier; date only → `date_only_at` on the date; quiet hours by the §8
    rule. None for a done task, no deadline, or a deadline already passed (the plan shows it overdue, P3). A check
    time already passed with the deadline still ahead is due now (P3)."""
    d, tz, rules = task.deadline, prefs.tz, prefs.reminders
    if task.status is TaskStatus.done or d is None or is_overdue(task, now, prefs):
        return None
    if isinstance(d, datetime):
        at, anchor = shift(d.astimezone(tz), -rules.timed_before, tz), d
    else:
        at, anchor = local_at(d, rules.date_only_at, tz), local_at(d + timedelta(days=1), time.min, tz)
    at, _ = apply_quiet_hours(at, anchor, prefs)
    current = whole_minute(now.astimezone(tz))
    return DeadlineCheck(task.id, max(at, current), deadline_title(task, prefs), d)


def reminder_checks(tasks: list[Task], prefs: Preferences, now: datetime) -> list[DeadlineCheck]:
    """Every open task's deadline check, by time (urgent tasks without a deadline have none, FR-66)."""
    checks = [c for t in tasks if (c := deadline_check(t, prefs, now)) is not None]
    return sorted(checks, key=lambda c: (c.at, c.task_id))


def held(*, calendar_ok: bool, tasks_ok: bool, keep_plan: str | None = None) -> Callable[[ReminderRecord], bool]:
    """Which tracked reminders the reconciler keeps when their data is missing this run (FR-22, FR-35).

    Calendar down: meeting-based ones (timed meetings, birthdays, and old-rule meeting ones).
    Tasks down: task-based ones (timed tasks, and old-rule task ones).
    Timed reminders go by the `item_type` recorded in state.json, never by the ID's format.
    Future urgent re-check reminders (FR-41) are always kept: the daily run never plans them, and one
    fires a minute after its check, so a run in that minute mustn't delete it. A done task's urgent
    reminder is deleted by the check or `inbox accept-removals` that completes it.
    `keep_plan` (a date, YYYY-MM-DD): a late run that skipped today's plan keeps the one an earlier run
    wrote today, unchanged, instead of deleting it.
    """

    def keep(r: ReminderRecord) -> bool:
        if r.source_type in (SourceType.urgent, SourceType.deadline):  # M19: a check wrote it; the daily run never plans it
            return True
        if r.source_type is SourceType.plan:
            return keep_plan is not None and r.source_id == keep_plan
        if r.source_type is SourceType.timed:
            return not calendar_ok if r.item_type is ItemType.meeting else not tasks_ok if r.item_type is ItemType.task else False
        if r.source_type in (SourceType.meeting, SourceType.birthday):
            return not calendar_ok
        if r.source_type is SourceType.task:
            return not tasks_ok
        return False

    return keep
