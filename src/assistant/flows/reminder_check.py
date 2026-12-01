"""M19 reminder-time checks (PRD FR-64, FR-67, FR-69, §14.9 P6; ARCHITECTURE §15).

Plain code only: no Claude session, no calendar, no Gmail (a codebase test checks it). Each check decides a
reminder at its own time: a deadline's one reminder is sent only if the task is still open (its Notes line
still in the note; an `add` task not done), and the 16:00 job check reminds only rows still In progress.

Step 4 (2026-12-01): built, not switched on. Nothing calls this module yet; the 11:00/15:00 urgent re-checks
and the current reminders keep running until the step 5 switch-over.

Order of writes, as in the daily run: tasks.json (completions), Reminders, state.json.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from assistant.flows.urgent_check import _known, apply_removals, read_notes, reminder_deletes, reminders_gate
from assistant.inbox import Removals, decide_removals, lines_of
from assistant.integrations.notes import NotesClient, NotesStatus
from assistant.integrations.reminders import RemindersClient
from assistant.integrations.sheets import SheetsClient, SheetsError, SheetStatus
from assistant.logging_setup import RunLog
from assistant.plan import DeadlineCheck, category_label, reminder_checks
from assistant.planner import ApplyResult, Diff, PlannedReminder, Rule, apply_diff, apply_quiet_hours, in_quiet_hours, shift, whole_minute
from assistant.schemas import Preferences, Task
from assistant.state import DeadlineSent, ItemType, ReminderKind, SourceType, State, save_state
from assistant.tasks_store import TaskStore, TaskStoreError

LEAD = timedelta(minutes=1)  # a reminder fires 1 minute after its check
JOB_CHECK_AT = time(16, 0)  # FR-69, P10
KEEP_SENT = timedelta(days=120)  # how long a sent deadline is remembered
KEEP_JOB_DAYS = 7
SCHEDULE_DAYS = 7  # how far ahead the launchd schedule lists deadline checks


def _fire_at(now: datetime, anchor: datetime | None, prefs: Preferences) -> datetime | None:
    """Now + 1 minute (rounded up), out of quiet hours; None if quiet hours would move it before now."""
    tz = prefs.tz
    earliest = (now + LEAD).astimezone(tz)
    at = whole_minute(earliest)
    if at < earliest:
        at = shift(at, timedelta(minutes=1), tz)
    at, _ = apply_quiet_hours(at, anchor, prefs)
    return at if at > now else None


def already_sent(state: State, check: DeadlineCheck) -> bool:
    sent = state.deadline_sent.get(check.task_id)
    return sent is not None and sent.deadline == check.due


def deadline_reminder(check: DeadlineCheck, task: Task, now: datetime, prefs: Preferences) -> PlannedReminder | None:
    due = check.due
    anchor = due if isinstance(due, datetime) else datetime.combine(due + timedelta(days=1), time.min, tzinfo=prefs.tz)
    at = _fire_at(now, anchor, prefs)
    if at is None:
        return None
    return PlannedReminder(title=check.title, fire_at=at, source_type=SourceType.deadline, source_id=task.id, kind=ReminderKind.default,
                           rule=Rule.deadline_check, body=category_label(task.category), item_type=ItemType.task, anchor=anchor, due=due)  # fmt: skip


@dataclass
class DeadlineResult:
    status: str  # ok, partial, skipped, blocked, failed
    reason: str | None = None
    due: int = 0  # checks due at this time (incl. missed ones)
    sent: list[str] = field(default_factory=list)  # task IDs reminded
    skipped_done: int = 0  # due, but the task is done or its line is gone: nothing sent
    skipped_notes: int = 0  # due Notes tasks not decided because the notes couldn't be read
    skipped_quiet: int = 0
    completed: list[Task] = field(default_factory=list)
    held: int = 0
    open_tasks: list[Task] = field(default_factory=list)  # for the schedule refresh
    applied: ApplyResult | None = None


def check_deadlines(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    reminders: RemindersClient,
    notes: NotesClient,
    log: RunLog | None = None,
    clock: Callable[[], datetime] | None = None,
    lines: tuple[bool, set[str]] | None = None,
) -> DeadlineResult:
    """FR-67 at one scheduled time. `lines`: (notes read ok, task IDs whose line is present) from a read the caller
    already made (the daily run's catch-up): then the notes aren't read again and nothing is completed here. The caller holds the run lock. Reads the notes, completes removed lines
    (FR-30, Q2 guard), then sends each due deadline reminder whose task is still open. Notes unreadable: no
    completions and no Notes-task reminders; `add` tasks' reminders are still sent."""
    tz = prefs.tz
    clock = clock or (lambda: datetime.now(tz))
    today = now.astimezone(tz).date()

    def done(r: DeadlineResult) -> DeadlineResult:
        if log:
            log.event("reminder_check", status=r.reason or r.status, count=r.due, created=len(r.sent), skipped=r.skipped_done,
                      completed=len(r.completed), held=r.held)  # fmt: skip
            log.status = "ok" if r.status in ("ok", "skipped") else r.status
        return r

    gate = reminders_gate(data_dir, reminders)
    if gate.state is None:
        return done(DeadlineResult("blocked", gate.blocked))
    state = gate.state
    store = TaskStore(data_dir, tz, now=lambda: now)
    try:
        tasks = store.load_open()
    except TaskStoreError as e:
        if log:
            log.error(e)
        return done(DeadlineResult("blocked", "tasks_unavailable"))

    removals, present, notes_ok = Removals([], [], []), set(), False
    if lines is not None:
        notes_ok, present = lines
    elif prefs.notes_inbox.enabled:
        read = read_notes(prefs, notes, log)
        if read.status is NotesStatus.ok:
            notes_ok = True
            present_keys = {line.key for line in lines_of(read.notes, prefs.notes_inbox.task_note_prefix)}
            removals = decide_removals(present_keys, _known(state), {t.id for t in tasks})
            present = {e.task_id for k, e in state.inbox.items() if e.task_id and k in present_keys}

    completed: list[Task] = []
    if removals.complete:
        try:
            completed = store.apply_inbox(removals.complete, [])
        except (TaskStoreError, OSError) as e:
            if log:
                log.error(e)
            return done(DeadlineResult("failed", "tasks_not_saved"))
    done_ids = {t.id for t in completed}
    still_open = [t for t in tasks if t.id not in done_ids]
    by_id = {t.id: t for t in tasks}

    result = DeadlineResult("ok", completed=completed, held=len(removals.pending), open_tasks=still_open)
    current = whole_minute(now.astimezone(tz))
    due = [c for c in reminder_checks(tasks, prefs, now) if c.at <= current and not already_sent(state, c)]
    result.due = len(due)
    planned: list[PlannedReminder] = []
    for check in due:
        task = by_id[check.task_id]
        if task.source == "notes" and prefs.notes_inbox.enabled:
            if not notes_ok:
                result.skipped_notes += 1
                continue
            if check.task_id not in present:
                result.skipped_done += 1  # its line is gone (done before its reminder; just completed, or held by the guard)
                continue
        p = deadline_reminder(check, task, now, prefs)
        if p is None:
            result.skipped_quiet += 1
            continue
        planned.append(p)

    diff = Diff(create=planned, delete=reminder_deletes(state, done_ids, now))
    before = set(state.reminders)
    applied = apply_diff(diff, reminders, state, log, prefs=prefs, clock=clock)
    new_ids = {r.source_id for k, r in state.reminders.items() if k not in before and r.source_type is SourceType.deadline}
    for p in planned:
        if p.source_id in new_ids:
            state.deadline_sent[p.source_id] = DeadlineSent(deadline=p.due, sent_on=today)
            result.sent.append(p.source_id)
    state.deadline_sent = {k: v for k, v in state.deadline_sent.items() if v.sent_on > today - KEEP_SENT}
    if notes_ok and lines is None:  # with the caller's read, its own removals (and the Q2 guard) are left as they are
        apply_removals(state, removals)
    save_state(data_dir, state)
    result.applied = applied
    if applied.error:
        result.status, result.reason = "partial", "reminders_write_failed"
    elif prefs.notes_inbox.enabled and not notes_ok:
        result.status, result.reason = "partial", "notes_unavailable"
    return done(result)


# --- The 16:00 job check (FR-69) ---------------------------------------------------------------------------


@dataclass
class JobCheckResult:
    status: str
    reason: str | None = None
    rows: int = 0  # In progress rows found
    sent: list[str] = field(default_factory=list)  # row IDs reminded
    applied: ApplyResult | None = None


def job_check_due(now: datetime, prefs: Preferences) -> bool:
    """16:00 has passed today and quiet hours haven't started (a late check runs once, then not in quiet hours)."""
    local = now.astimezone(prefs.tz)
    return local.time() >= JOB_CHECK_AT and not in_quiet_hours(local.time(), prefs.quiet_hours)


def check_jobs(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    sheets: SheetsClient,
    reminders: RemindersClient,
    log: RunLog | None = None,
    clock: Callable[[], datetime] | None = None,
) -> JobCheckResult:
    """FR-69 once a day. The caller has confirmed both jobs scopes and holds the run lock. Reads the sheet only
    (no Gmail, no Claude, no jobs.json write): one reminder at 16:01 for each row with My action In progress."""
    from assistant.jobs.reminders import BODY, title_for
    from assistant.jobs.rules import IN_PROGRESS, MY_ACTION, SheetLayoutError, needs_action, parse_sheet
    from assistant.jobs.store import JobsStateError, load_jobs

    tz = prefs.tz
    clock = clock or (lambda: datetime.now(tz))
    today = now.astimezone(tz).date()

    def done(r: JobCheckResult) -> JobCheckResult:
        if log:
            log.event("job_check", status=r.reason or r.status, count=r.rows, created=len(r.sent))
            log.status = "ok" if r.status in ("ok", "skipped") else r.status
        return r

    if not prefs.jobs.enabled:
        return done(JobCheckResult("skipped", "jobs_disabled"))
    if not job_check_due(now, prefs):
        return done(JobCheckResult("skipped", "not_due"))
    gate = reminders_gate(data_dir, reminders)
    if gate.state is None:
        return done(JobCheckResult("blocked", gate.blocked))
    state = gate.state
    if today in state.job_checks:
        return done(JobCheckResult("skipped", "already_ran"))
    try:
        jobs = load_jobs(data_dir)
    except JobsStateError:
        return done(JobCheckResult("blocked", "jobs_state_invalid"))
    if jobs.spreadsheet_id is None:
        return done(JobCheckResult("skipped", "jobs_not_set_up"))
    try:
        status = sheets.status(jobs.spreadsheet_id)
        if status is not SheetStatus.ok:
            return done(JobCheckResult("blocked", status.value))
        rows = parse_sheet(sheets.read(jobs.spreadsheet_id), jobs)  # in memory only: jobs.json isn't saved here
    except SheetsError:
        return done(JobCheckResult("blocked", "sheet_error"))
    except SheetLayoutError:
        return done(JobCheckResult("blocked", "sheet_layout"))

    working = [r for r in rows.rows if needs_action(r, jobs) and r.get(MY_ACTION).strip() == IN_PROGRESS]
    planned = []
    for row in working:
        at = _fire_at(now, None, prefs)
        if at is None:
            continue
        meta = jobs.rows.get(row.row_id)
        planned.append(PlannedReminder(title=title_for(row), fire_at=at, source_type=SourceType.job, source_id=f"{row.row_id}:{today.isoformat()}:c",
                                       kind=ReminderKind.default, rule=Rule.job_check, body=BODY, item_type=ItemType.job,
                                       due=meta.deadline if meta else None))  # fmt: skip
    before = set(state.reminders)
    applied = apply_diff(Diff(create=planned), reminders, state, log, prefs=prefs, clock=clock)
    new = {r.source_id.split(":")[0] for k, r in state.reminders.items() if k not in before and r.source_type is SourceType.job}
    state.job_checks = {d: ids for d, ids in state.job_checks.items() if d > today - timedelta(days=KEEP_JOB_DAYS)}
    state.job_checks[today] = sorted(new)
    save_state(data_dir, state)
    result = JobCheckResult("partial" if applied.error else "ok", applied.error and "reminders_write_failed", len(working), sorted(new), applied)
    return done(result)


# --- The schedule (launchd entries) -------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckSchedule:
    """What the checks LaunchAgent should hold: one dated entry per future deadline check in the next
    SCHEDULE_DAYS days, and the daily job check time when jobs are on."""

    times: tuple[datetime, ...]
    daily: time | None


def check_schedule(tasks: list[Task], prefs: Preferences, now: datetime, *, jobs_on: bool, sent: dict[str, DeadlineSent] | None = None) -> CheckSchedule:
    """A check already due (a task saved after its check time, before its deadline) is scheduled one minute later
    (step 5, decided 2026-12-01), unless its reminder was already sent."""
    end = now + timedelta(days=SCHEDULE_DAYS)
    tz = prefs.tz
    current = whole_minute(now.astimezone(tz))
    sent = sent or {}
    times = set()
    for c in reminder_checks(tasks, prefs, now):
        if (s := sent.get(c.task_id)) is not None and s.deadline == c.due:
            continue
        if c.at <= current:
            times.add(shift(current, LEAD, tz))
        elif c.at <= end:
            times.add(c.at)
    return CheckSchedule(tuple(sorted(times)), JOB_CHECK_AT if jobs_on and prefs.jobs.enabled else None)
