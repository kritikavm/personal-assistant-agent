"""Job reminders (PRD FR-58, Q9; ARCHITECTURE §14.3). Built by code from the rows that need me.

Retired planner (FR-58, not called since M19); rows with an open ask and My action In progress: two reminders today, at
`jobs.reminders.first` and `.second`. A deadline today with a time moves the second to
`deadline_before` ahead of it; the first stays if it's still earlier, else it's 1 minute after the run.
A deadline is the reminders' due date. Quiet hours apply (towards the deadline). Keys are
`job:<row_id>:<date>:<slot>`, so a rerun the same day updates in place, a reminder I deleted
comes back only the next day, and a Done row plans none while the reconciler leaves its
existing ones alone (`job_held`).
"""

from datetime import date, datetime, time, timedelta

from assistant.integrations.sheets import COMMENT, COMPANY, SENDER, Tab
from assistant.jobs.rules import Row, Rows, open_rows, reminding_rows
from assistant.jobs.store import JobsState
from assistant.planner import PlannedReminder, Rule, apply_quiet_hours, local_at, shift, whole_minute
from assistant.schemas import Preferences
from assistant.state import ItemType, ReminderKind, ReminderRecord, SourceType, clean_title

BODY = "From the job tracker sheet. Set My action to Done (or Ignore on Direct emails) there to stop these."


def title_for(row: Row) -> str:
    """Q9: "Job: <company> - <comment>" / "Reply: <sender name> - <comment>"."""
    who = row.get(COMPANY) if row.tab is Tab.applications else row.get(SENDER)
    prefix = "Job" if row.tab is Tab.applications else "Reply"
    text = " - ".join(p for p in (who.removeprefix("'"), row.get(COMMENT).removeprefix("'")) if p)
    return clean_title(f"{prefix}: {text}")


def _times(deadline: date | datetime | None, today: date, now: datetime, prefs: Preferences) -> list[tuple[int, datetime]]:
    """Q9. With a deadline today that has a time: the second is `deadline_before` ahead of it, or 1 minute
    after the run if that's already past and the deadline isn't; the first stays if it's still earlier,
    else it's 1 minute after the run, or dropped if that isn't earlier either. Past times are dropped."""
    tz, rules = prefs.tz, prefs.jobs.reminders
    soon = shift(whole_minute(now.astimezone(tz)), timedelta(minutes=1), tz)
    first, second = local_at(today, rules.first, tz), local_at(today, rules.second, tz)
    if isinstance(deadline, datetime) and deadline.astimezone(tz).date() == today:
        second = shift(deadline, -rules.deadline_before, tz)
        if second <= now:
            second = soon if soon < deadline else second
        if first >= second:
            first = soon
    out = [(1, first), (2, second)]
    return [(slot, at) for slot, at in out if at > now and (slot == 2 or at < second)]


def plan_job_reminders(rows: Rows, jobs: JobsState, prefs: Preferences, now: datetime) -> list[PlannedReminder]:
    tz = prefs.tz
    today = now.astimezone(tz).date()
    planned = []
    for row in reminding_rows(rows, jobs):
        meta = jobs.rows[row.row_id]
        deadline = meta.deadline
        anchor = deadline if isinstance(deadline, datetime) and deadline > now else None
        day_end = local_at(today + timedelta(days=1), time.min, tz)  # today's reminders stay today: quiet hours move them earlier
        for slot, at in _times(deadline, today, now, prefs):
            fire_at, quiet = apply_quiet_hours(at, min(anchor, day_end) if anchor else day_end, prefs)
            if fire_at <= now or fire_at.astimezone(tz).date() != today:
                continue
            planned.append(PlannedReminder(
                title=title_for(row), fire_at=fire_at, source_type=SourceType.job, source_id=f"{row.row_id}:{today.isoformat()}:{slot}",
                kind=ReminderKind.default, rule=Rule.job_first if slot == 1 else Rule.job_second, quiet=quiet, body=BODY,
                item_type=ItemType.job, anchor=anchor, due=deadline,
            ))
    return planned


def job_held(record: ReminderRecord) -> bool:
    """For the reconciler: job reminders it doesn't plan are never deleted (a Done row's stay, FR-58)."""
    return record.source_type is SourceType.job


def job_action_lines(rows: Rows, jobs: JobsState, prefs: Preferences, now: datetime) -> list[str]:
    """The brief's "Action needed: …" lines (FR-61; the plan's "Job actions" group is gone, FR-61a): each row that needs me (FR-57b: Action needed, My action blank or
    In progress), with its deadline if it has one."""
    tz = prefs.tz
    today = now.astimezone(tz).date()
    lines = []
    for row in open_rows(rows, jobs):
        d = jobs.rows[row.row_id].deadline
        if isinstance(d, datetime):
            when = d.astimezone(tz)
            by = f" (by {when:%H:%M})" if when.date() == today else f" (by {when:%a %-d %b %H:%M})"
        elif isinstance(d, date):
            by = " (by today)" if d == today else f" (by {d:%a %-d %b})"
        else:
            by = ""
        lines.append(title_for(row) + by)
    return lines
