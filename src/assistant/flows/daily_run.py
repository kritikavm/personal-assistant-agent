"""The daily run: the Notes inbox, the brief and the daily plan reminder (ARCHITECTURE §6.1, §13.4).

The caller holds the run lock and has passed the startup guard. This module:
preflight (tasks, calendar, Reminders, state.json) → read the Notes inbox and decide
removed lines → one `run` session → `submit_daily_plan` → import (tasks.json) →
day plan → reconcile → writes (Reminders, state.json, brief file, notification) → log.

Claude writes only the brief's summary, focus and extra data gaps, and sorts the new
inbox lines. Code fills the brief's lists, adds every data gap it knows about, builds
every reminder and does every write. `dry_run` plans and renders everything and writes
only log lines. The Phase 1 run (default and extra reminders) was removed at the M17
switch-over (step 6, 2026-11-13).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

from assistant.agent.permissions import PermissionGate
from assistant.agent.prompts import daily_prompt
from assistant.agent.runner import SessionResult, build_options, run_session
from assistant.agent.tools import Observed, ProposalBox, Snapshot, allowlist, build_server, calendar_window, free_time
from assistant.inbox import InboxView, KnownLine, LineResult, Removals, deadline_from_line, decide_removals, lines_of, resolve, task_fields
from assistant.integrations.google_calendar import CalendarClient, overlaps, sort_key
from assistant.integrations.notes import NotesClient, NotesRead, NotesStatus
from assistant.integrations.notify import Notifier
from assistant.integrations.reminders import AGENT_LIST, ReminderAccess, RemindersClient
from assistant.logging_setup import BRIEFS_DIR, RunLog
from assistant.jobs.flow import Classifier, JobsOutcome, JobsReason, run_jobs
from assistant.jobs.reminders import job_action_lines, job_held, title_for
from assistant.integrations.gmail import GmailClient
from assistant.integrations.sheets import COMMENT, COMPANY, JOB_TITLE, SENDER, SUBJECT, SheetsClient
from assistant.plan import build_day_plan, held
from assistant.planner import ApplyResult, Diff, Plan, Skip, apply_diff, reconcile
from assistant.schemas import CalendarEvent, CalendarResult, DailyPlanProposal, Preferences, Task
from assistant.state import InboxLine, LastRun, RunStatus, State, StateError, StateProblem, check_state, load_state, save_state
from assistant.tasks_store import TaskStore, TaskStoreError, atomic_write_text

MAX_TURNS = 15  # step limit for `run` (ARCHITECTURE key decisions)
NOTIFY_TITLE = "Personal assistant"

Session = Callable[[str, ClaudeAgentOptions], Awaitable[SessionResult]]


# --- Brief: the lists code fills (FR-14) ----------------------------------------------------------


@dataclass
class Brief:
    day: date
    generated: datetime
    trigger: str  # "manual" or "scheduled"
    summary: str
    focus: list[str]
    schedule: list[CalendarEvent]
    due_today: list[Task]
    overdue: list[Task]
    free_blocks: list[dict]  # from find_free_time: {start, end, minutes}
    data_gaps: list[str]
    calendar_available: bool
    tasks_available: bool
    reminders: str = ""  # one line about what happened to reminders
    notes: "NotesBrief | None" = None  # M17: what came in from the Notes inbox
    jobs: "list[str] | None" = None  # M18 (FR-61): the Jobs section's lines, code-filled; None = jobs off


@dataclass
class NotesBrief:
    """The brief's "From Notes" section (FR-34: the brief lists what was imported)."""

    read: bool  # false: not read this run (the reason is in the data gaps)
    imported: list[Task] = field(default_factory=list)
    completed: list[Task] = field(default_factory=list)  # their lines were removed (FR-30)
    held: int = 0  # removed lines held back by the guard (Q2)
    other_lines: int = 0  # new lines read as headings or not tasks
    saved: bool = True  # false on a dry run or when the tasks write failed

@dataclass
class JobsClients:
    """M18: what the jobs step needs. Real Gmail and Sheets clients come in steps 7 and 6; `classify`
    defaults to the real `jobs` session (`jobs.session.make_classifier`)."""

    gmail: GmailClient
    sheets: SheetsClient
    classify: Classifier | None = None


JOBS_GAPS = {
    JobsReason.state_invalid: "data/jobs.json is invalid (see backups/); nothing was read or written.",
    JobsReason.not_set_up: "the job tracker sheet isn't set up; run `assistant jobs setup`.",
    JobsReason.not_connected: "Gmail and the sheet aren't connected yet.",
    JobsReason.scopes_missing: "the Google login doesn't include Gmail and Drive access; run `assistant auth google` and tick every box.",
    JobsReason.sheet_trashed: "the job tracker sheet is in the Drive trash; restore it, or run `assistant jobs setup --new`.",
    JobsReason.sheet_missing: "the job tracker sheet wasn't found; run `assistant jobs setup --new` if it was deleted.",
    JobsReason.sheet_no_access: "the job tracker sheet can't be opened (run `assistant auth google`).",
    JobsReason.sheet_error: "the job tracker sheet couldn't be read.",
    JobsReason.sheet_layout: "a column in the job tracker sheet was renamed or deleted",
    JobsReason.sheet_write_failed: "the job tracker sheet couldn't be written; the next run reads the same mail again.",
    JobsReason.sheet_full: "the job tracker sheet has no empty rows left; add rows at the bottom of the tab. The next run reads the same mail again.",
    JobsReason.sheet_rows_moved: "rows moved while the sheet was being written (sorted mid-run?); the next run repairs it.",
    JobsReason.gmail_error: "Gmail couldn't be read; the next run catches up.",
    JobsReason.session_failed: "the jobs session stopped (usage or an error); the rest of the mail is read next run.",
}


def jobs_gap(out: JobsOutcome) -> str | None:
    if not out.failed:
        return None
    why = JOBS_GAPS.get(out.reason, out.reason.value if out.reason else "unknown")
    if out.reason is JobsReason.sheet_layout:
        why += f" ({', '.join(out.missing_columns)}); nothing was written."
    return f"Jobs not updated: {why}"


def jobs_lines(out: JobsOutcome, prefs: Preferences, now: datetime) -> list[str]:
    """FR-61: new applications, rejections, closures, action items, direct emails, suspicious count, plus the
    rows whose My action I need to set (Q10, Q11). Code only; Claude's brief text never sees email."""
    if out.reason is JobsReason.dry_run:
        return ["Not read in a dry run."]
    if out.rows is None:
        return ["Not read this run (see data gaps)."]
    rows = out.rows
    labels = {"application": "New application", "rejection": "Rejected", "closed": "Closed", "interview": "Interview scheduled"}
    lines = []
    for what, rid in out.events:
        row = rows.by_id(rid)
        if row is None or what == "suspicious":
            continue
        if what in labels:
            text = " - ".join(p for p in (row.get(COMPANY), row.get(JOB_TITLE)) if p)
            comment = row.get(COMMENT) if what == "rejection" else ""
            lines.append(f"{labels[what]}: {text}" + (f" ({comment})" if comment else ""))
        elif what == "direct":
            lines.append(f"Direct email: {row.get(SENDER)} - {row.get(COMMENT)}")
        elif what == "check":
            text = " - ".join(p for p in (row.get(COMPANY), row.get(JOB_TITLE)) if p)
            lines.append(f"Check: {text} (a request naming only the company, which was previously rejected or closed; added as a new row)")
        elif what == "review":
            lines.append(f"Check: {row.get(SENDER)} - {row.get(SUBJECT)} (not understood; added to Direct emails)")
    for line in job_action_lines(rows, out.jobs, prefs, now):
        lines.append(f"To do: {line}")
    c = out.counts
    if c.suspicious:
        lines.append(f"{c.suspicious} suspicious email(s) marked in the sheet, with no reminder.")
    for row in out.unknown:
        lines.append(f"Unknown action: {title_for(row)} (set My action to To do, In progress or Done)")
    if c.not_understood:
        lines.append(f"{c.not_understood} email(s) not understood; each added to Direct emails as \"check: not understood\" for you to review.")
    if c.final_ignored:
        lines.append(f"{c.final_ignored} email(s) about a Rejected or Closed row, not applied.")
    if out.more:
        lines.append("More new mail is waiting; the next run reads it.")
    return lines


def todays_events(snap: Snapshot) -> list[CalendarEvent]:
    """Every event overlapping today, all-day ones first."""
    if not snap.calendar.available:
        return []
    events = [e for e in snap.calendar.events if overlaps(e, snap.today, snap.today, snap.tz)]
    return sorted(events, key=lambda e: (not e.all_day, sort_key(e, snap.tz)))


def _deadline_instant(task: Task, snap: Snapshot) -> datetime:
    d = task.deadline
    return d.astimezone(snap.tz) if isinstance(d, datetime) else datetime.combine(d, time.max, tzinfo=snap.tz)


def due_status(task: Task, snap: Snapshot) -> str | None:
    """"overdue" (deadline passed: a date before today, or a time before now), "due_today", or None."""
    d = task.deadline
    if d is None:
        return None
    if isinstance(d, datetime):
        if d <= snap.now:
            return "overdue"
        return "due_today" if d.astimezone(snap.tz).date() == snap.today else None
    if d < snap.today:
        return "overdue"
    return "due_today" if d == snap.today else None


def task_lists(snap: Snapshot) -> tuple[list[Task], list[Task]]:
    """(due today, overdue), each soonest deadline first."""
    due = [t for t in snap.tasks if due_status(t, snap) == "due_today"]
    late = [t for t in snap.tasks if due_status(t, snap) == "overdue"]
    key = lambda t: (_deadline_instant(t, snap), t.id)  # noqa: E731
    return sorted(due, key=key), sorted(late, key=key)


def free_blocks(snap: Snapshot) -> list[dict]:
    if not snap.calendar.available:
        return []
    return free_time(snap, Observed(), snap.today.isoformat())["free"]


# --- Data gaps code always reports (FR-20, FR-22, FR-23, FR-23a) -------------------------------------

CALENDAR_GAPS = {
    "not_connected": "Google Calendar isn't connected yet (run `assistant auth google`).",
    "unverified": "The Google token's scopes couldn't be checked, so the calendar wasn't used.",
    "expired": "The Google login expired or was revoked (run `assistant auth google`).",
}

_BLOCKED = {
    ReminderAccess.access_denied.value: "access to Reminders is denied (System Settings → Privacy & Security → Automation)",
    ReminderAccess.list_missing.value: f'the "{AGENT_LIST}" list doesn\'t exist; create it in Reminders',
    ReminderAccess.account_not_allowed.value: f'the "{AGENT_LIST}" list isn\'t in iCloud or On My Mac; recreate it there',
    ReminderAccess.list_not_unique.value: f'more than one list is named "{AGENT_LIST}"; keep only one',
    "reminders_unavailable": "Reminders couldn't be checked",
    StateProblem.invalid.value: "state.json is invalid (a copy is in backups/); run `assistant state rebuild`",
    StateProblem.missing.value: f'state.json is missing but "{AGENT_LIST}" isn\'t empty; run `assistant state rebuild`',
    StateProblem.missing_unverified.value: f'state.json is missing and "{AGENT_LIST}" couldn\'t be read',
}


def notes_problem(problem: str, prefs: Preferences) -> str:
    """Why the Notes inbox wasn't read or used, with the fix (FR-35). Shared by the brief and `doctor`."""
    name = prefs.notes_inbox.note_name
    return {
        NotesStatus.access_denied.value: "access to Notes is denied (System Settings → Privacy & Security → Automation → allow Notes)",
        NotesStatus.missing.value: f'no note is named "{name}"; create one with "{name}" as its first line',
        NotesStatus.not_unique.value: f'more than one note is named "{name}"; rename the extra ones',
        NotesStatus.error.value: "the inbox note couldn't be read (a locked note or a script error)",
        "tasks_unavailable": "tasks.json couldn't be read",
        "state_unavailable": "state.json couldn't be used",
    }.get(problem, problem)


def notes_gap(problem: str, prefs: Preferences) -> str:
    """The data gap for a Notes inbox that wasn't read or used (FR-35)."""
    return f"Notes inbox not read: {notes_problem(problem, prefs)}. Nothing was imported or marked done from Notes."


def degraded(snap: Snapshot, blocked: str | None) -> bool:
    """A gap that makes the run `partial`. A configured calendar that doesn't exist (404) doesn't (FR-1)."""
    return not snap.calendar.available or snap.tasks_error is not None or blocked is not None


def code_gaps(snap: Snapshot, blocked: str | None) -> list[str]:
    gaps = []
    cal = snap.calendar
    if not cal.available:
        why = CALENDAR_GAPS.get(cal.error or "", "The calendar couldn't be reached or its login expired (run `assistant auth google` if this continues).")
        gaps.append(f"Calendar data is missing: {why} Meetings and birthdays aren't in this brief; their existing reminders were kept.")
    elif cal.skipped_calendars:
        gaps.append(f"Calendar(s) not found and skipped: {', '.join(cal.skipped_calendars)}.")
    if snap.tasks_error:
        gaps.append("Tasks couldn't be read (tasks.json is invalid; see backups/). Task reminders were kept.")
    if blocked:
        gaps.append(f"Reminders weren't updated: {_BLOCKED.get(blocked, blocked)}.")
    return gaps


# --- Rendering ----------------------------------------------------------------------------------------


def _line(text: str) -> str:
    """Untrusted text on one line, so it can't add headings or list items to the file."""
    return " ".join((text or "").split()) or "(no title)"


def _hm(moment: datetime, tz) -> str:
    return moment.astimezone(tz).strftime("%H:%M")


def _event_line(e: CalendarEvent, day: date, tz) -> str:
    title = _line(e.title) + (" (birthday)" if e.is_birthday else "")
    if e.all_day:
        last = date.fromordinal(e.end.toordinal() - 1)
        return f"All day: {title}" + (f" (until {last.isoformat()})" if last > day else "")
    start = _hm(e.start, tz) if e.start.astimezone(tz).date() == day else "…"
    end = _hm(e.end, tz) if e.end.astimezone(tz).date() == day else "…"
    return f"{start}–{end} {title}" + (f" ({_line(e.location)})" if e.location else "")


def _task_line(t: Task, tz, show_date: bool) -> str:
    d = t.deadline
    if isinstance(d, datetime):
        when = d.astimezone(tz).strftime("%Y-%m-%d %H:%M" if show_date else "%H:%M")
    else:
        when = d.isoformat() if show_date else ""
    prefix = (f"due {when}: " if show_date else f"{when} ") if when else ""
    return f"{prefix}{_line(t.title)} ({t.category}, {t.priority.value}, {t.id})"


def render(brief: Brief, tz) -> str:
    out = [f"# Morning brief: {brief.day.strftime('%A')} {brief.day.isoformat()}", ""]
    out += [f"Generated {brief.generated.astimezone(tz).strftime('%H:%M')} ({brief.trigger} run).", ""]
    out += [_line(brief.summary), ""]

    def section(title: str, lines: list[str], empty: str) -> None:
        out.extend([f"## {title}", ""])
        out.extend([f"- {line}" for line in lines] or [empty])
        out.append("")

    section(
        "Today's schedule",
        [_event_line(e, brief.day, tz) for e in brief.schedule],
        "Nothing on the calendar today." if brief.calendar_available else "Unknown: calendar data is missing.",
    )
    no_tasks = "Unknown: tasks couldn't be read."
    section("Due today", [_task_line(t, tz, False) for t in brief.due_today], "Nothing due today." if brief.tasks_available else no_tasks)
    section("Overdue", [_task_line(t, tz, True) for t in brief.overdue], "Nothing overdue." if brief.tasks_available else no_tasks)
    section("Suggested focus", [_line(f) for f in brief.focus], "No suggestions.")
    section(
        "Free time (working hours)",
        [f"{_hm(datetime.fromisoformat(b['start']), tz)}–{_hm(datetime.fromisoformat(b['end']), tz)} ({b['minutes']} min)" for b in brief.free_blocks],
        "None left today." if brief.calendar_available else "Unknown: calendar data is missing.",
    )
    if brief.notes is not None:
        n = brief.notes
        if not n.read:
            out += ["## From Notes", "", "Not read this run (see data gaps).", ""]
        else:
            lines = [f"Imported: {_line(t.title)} ({t.category}{', urgent' if t.urgent else ''}, {t.id})" for t in n.imported]
            lines += [f"Done (line removed): {_line(t.title)} ({t.id})" for t in n.completed]
            if n.other_lines:
                lines.append(f"{n.other_lines} new line(s) read as headings or not tasks.")
            if n.held:
                lines.append(f"{n.held} removed line(s) held back: too many vanished at once, so none were marked done.")
            if not n.saved:
                lines.append("Not saved (dry run or a failed write).")
            section("From Notes", lines, "Nothing new.")
    if brief.jobs is not None:
        section("Jobs", [_line(x) for x in brief.jobs], "Nothing new.")
    if brief.data_gaps:
        section("Data gaps", [_line(g) for g in brief.data_gaps], "")
    if brief.reminders:
        out += ["## Reminders", "", brief.reminders, ""]
    return "\n".join(out).rstrip() + "\n"


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def notification_text(brief: Brief, reminders_ok: bool) -> str:
    """Counts only: no titles, names or times (S-15)."""
    parts = [
        _count(len(brief.schedule), "event") if brief.calendar_available else "calendar unavailable",
        f"{_count(len(brief.due_today), 'task')} due" if brief.tasks_available else "tasks unavailable",
        f"{len(brief.overdue)} overdue" if brief.tasks_available else None,
    ]
    text = "Morning brief ready: " + ", ".join(p for p in parts if p)
    return text + ("" if reminders_ok else ". Reminders not updated")


FAILURE_TEXT = {
    "usage_unavailable": "Claude usage unavailable",
    "auth_unavailable": "Claude login needed",
}


def failure_text(reason: str) -> str:
    """The scheduled-run failure notification (FR-24): the failure type only."""
    return f"Morning brief failed: {FAILURE_TEXT.get(reason, reason.replace('_', ' '))}"


# --- The run ------------------------------------------------------------------------------------------


@dataclass
class Preflight:
    snap: Snapshot
    state: State | None  # None: state.json is invalid or missing (FR-23a); not written this run
    blocked: str | None  # why Reminders writes are skipped, or None


@dataclass
class RunResult:
    status: RunStatus | None = None  # None when a scheduled run had already succeeded today
    skipped: bool = False
    brief: Brief | None = None
    markdown: str = ""
    proposal: DailyPlanProposal | None = None
    plan: Plan | None = None
    diff: Diff | None = None
    applied: ApplyResult | None = None
    blocked: str | None = None
    brief_path: Path | None = None
    session: SessionResult | None = None
    error_paths: list[list[str]] = field(default_factory=list)
    denied_tools: list[str] = field(default_factory=list)  # tool calls the permission gate refused
    inbox: list[LineResult] = field(default_factory=list)  # M17: what each new Notes line became
    jobs: JobsOutcome | None = None  # M18: the jobs step (None when jobs are off)
    checks: Any = None  # M19: the deadline catch-up (`reminder_check.DeadlineResult`), None in a dry run or when Reminders are blocked


def already_ran_today(data_dir: Path, today: date) -> bool:
    """`run scheduled` runs at most once a day: a finished run (ok or partial) counts (ARCHITECTURE §8)."""
    try:
        last = load_state(data_dir).last_runs.get("scheduled")
    except StateError:
        return False
    return last is not None and last.date == today and last.status in (RunStatus.ok, RunStatus.partial)


def preflight(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    calendar: CalendarClient | None,
    calendar_error: str,
    reminders: RemindersClient,
    dry_run: bool,
    log: RunLog | None = None,
) -> Preflight:
    """Load one snapshot and check Reminders and state.json. Nothing here writes (except an invalid state copy)."""
    tz = prefs.tz
    today = now.astimezone(tz).date()
    tasks, tasks_error = [], None
    try:
        tasks = TaskStore(data_dir, tz).load_open()
    except TaskStoreError as e:
        tasks_error = "tasks_unavailable"
        if log:
            log.error(e)
    cal = calendar_window(calendar, today) if calendar else CalendarResult(available=False, error=calendar_error)
    snap = Snapshot(prefs, now, cal, tasks, {}, tasks_error)  # the run never sees completed tasks (FR-11a)

    try:
        access = reminders.check_access()
    except Exception:  # noqa: BLE001 - osascript trouble: treat as unavailable, never guess
        access = None
    items = None
    if access is ReminderAccess.ok:
        try:
            items = reminders.list_items()
        except Exception:  # noqa: BLE001
            items = None
    check = check_state(data_dir, items, keep_copy=not dry_run)
    blocked = None
    if access is not ReminderAccess.ok:
        blocked = access.value if access else "reminders_unavailable"
    elif check.state is None:
        blocked = check.problem.value
    if log:
        log.event("calendar_loaded", ok=cal.available, count=len(cal.events), skipped=len(cal.skipped_calendars), **({"error_code": cal.error} if cal.error else {}))
        log.event("tasks_loaded", ok=tasks_error is None, count=len(tasks))
        log.event("reminders_preflight", ok=blocked is None, **({"status": blocked} if blocked else {}))
        if check.backup:
            log.event("state_invalid_copied")
    return Preflight(snap, check.state, blocked)


async def plan_session(
    snap: Snapshot, *, cwd: Path, log: RunLog | None = None, session: Session = run_session
) -> tuple[DailyPlanProposal, SessionResult, list[list[str]], list[str]]:
    """The `run` session: (proposal, session result, invalid attempts' field paths, denied tool names).

    Raises AgentFailure (usage, step limit, malformed output, no proposal, …).
    """
    flow = "run"
    seen, box = Observed(), ProposalBox()
    gate = PermissionGate(flow, allowlist(flow), snap.today, log)
    servers, names = build_server(flow, snap, seen, box)
    options = build_options(system_prompt=daily_prompt(snap.now, snap.tz), max_turns=MAX_TURNS, cwd=cwd, allowed_tools=names, mcp_servers=servers, gate=gate)
    try:
        result = await session(f"Prepare my morning brief for {snap.today.strftime('%A')} {snap.today.isoformat()}.", options)
    finally:
        if log:
            for i, paths in enumerate(box.error_paths, 1):
                log.event("proposal_invalid", attempt=i, field_paths=paths)
    return box.result("submit_daily_plan"), result, box.error_paths, gate.denied


LATE_PLAN = " Today's plan reminder was skipped: it's too late in the day (quiet hours would move it to tomorrow)."


def _reminders_line(diff: Diff | None, applied: ApplyResult | None, blocked: str | None, dry_run: bool, late_plan: bool = False) -> str:
    if blocked:
        return "Not updated (see data gaps)."
    late = LATE_PLAN if late_plan or (applied is not None and applied.late) else ""
    if dry_run:
        return f"Dry run, nothing written. Would create {len(diff.create)}, update {len(diff.update)}, remove {len(diff.delete)}." + late
    line = f"{applied.created} created, {applied.updated} updated, {applied.deleted} removed." + late
    return line + (" A write failed, so the rest were skipped; the next run retries." if applied.error else "")


async def daily_run(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    trigger: str,
    dry_run: bool,
    calendar: CalendarClient | None,
    calendar_error: str = "not_connected",
    reminders: RemindersClient,
    notifier: Notifier,
    log: RunLog | None = None,
    session: Session = run_session,
    clock: Callable[[], datetime] | None = None,
    notes: NotesClient,
    jobs: JobsClients | None = None,
    jobs_scopes: bool = False,
    refresh: Callable[[Preferences, datetime, bool], None] | None = None,
) -> RunResult:
    """One daily run. Raises AgentFailure if the AI step fails; then nothing but log lines was written.

    `clock` is the real time when the Reminders writes happen (default: the system clock); `now` is
    fixed at the start of the run and used for planning.
    """
    tz = prefs.tz
    clock = clock or (lambda: datetime.now(tz))
    today = now.astimezone(tz).date()
    if trigger == "scheduled" and not dry_run and already_ran_today(data_dir, today):
        if log:
            log.event("already_ran", date=today.isoformat())
        return RunResult(skipped=True)
    return await inbox_run(
        data_dir, prefs, now, trigger=trigger, dry_run=dry_run, calendar=calendar, calendar_error=calendar_error,
        reminders=reminders, notes=notes, notifier=notifier, log=log, session=session, clock=clock, jobs=jobs, jobs_scopes=jobs_scopes, refresh=refresh,
    )  # fmt: skip



# --- The jobs step (ARCHITECTURE §14.4) ---------------------------------------------------


async def jobs_step(data_dir: Path, prefs: Preferences, now: datetime, *, dry_run: bool, clients: JobsClients | None, log: RunLog | None,
                    jobs_scopes: bool = False) -> JobsOutcome | None:  # fmt: skip
    """None when jobs are off (FR-46: nothing changes). A dry run skips it: no Gmail, no session, no sheet.
    `jobs_scopes`: the guard confirmed gmail.readonly and drive.file (step 5); without them nothing is read."""
    if not prefs.jobs.enabled:
        return None
    skipped = (JobsOutcome("skipped", JobsReason.dry_run) if dry_run else JobsOutcome("partial", JobsReason.not_connected) if clients is None
               else JobsOutcome("partial", JobsReason.scopes_missing) if not jobs_scopes else None)  # fmt: skip
    if skipped is not None:
        if log:
            log.event("jobs", status=skipped.reason.value)  # skipped before any Gmail read; counts only (2026-12-09)
        return skipped
    classify = clients.classify
    if classify is None:
        from assistant.jobs.session import make_classifier

        classify = make_classifier(prefs, now, cwd=data_dir, log=log)
    return await run_jobs(data_dir, prefs, now, gmail=clients.gmail, sheets=clients.sheets, classify=classify, log=log)


# --- The Notes inbox and the daily plan (ARCHITECTURE §13.4) -------------------------------


@dataclass
class Intake:
    """The Notes read for one run. `problem` is why the inbox wasn't read or used (None if read, or turned off)."""

    view: InboxView
    removals: Removals | None = None
    problem: str | None = None


def read_inbox(pre: Preflight, prefs: Preferences, notes: NotesClient, log: RunLog | None = None) -> Intake:
    """Read the inbox note and Task notes, and decide which known lines were removed (FR-30, FR-35).

    Nothing is read when the task list or state.json can't be used: without them code can't tell
    new lines from known ones, so importing could duplicate tasks or complete the wrong ones.
    """
    cfg = prefs.notes_inbox
    if not cfg.enabled:
        return Intake(InboxView(available=False, error="disabled"))
    problem = None
    if pre.snap.tasks_error:
        problem = "tasks_unavailable"
    elif pre.state is None:
        problem = "state_unavailable"
    else:
        try:
            read = notes.read(cfg.note_name, cfg.task_note_prefix)
        except Exception as e:  # noqa: BLE001 - osascript trouble: unavailable, never guess (FR-35)
            read = NotesRead(NotesStatus.error)
            if log:
                log.error(e)
        if read.status is NotesStatus.ok:
            lines = lines_of(read.notes, cfg.task_note_prefix)
            known = {k: KnownLine(e.kind.value, e.task_id) for k, e in pre.state.inbox.items()}
            view = InboxView(available=True, lines=lines, known={k: e.kind for k, e in known.items()})
            removals = decide_removals({line.key for line in lines}, known, {t.id for t in pre.snap.tasks})
            if log:
                log.event("notes_read", ok=True, lines=len(lines), new=len(view.new_ids()))
                log.event("inbox_removed", completed=len(removals.complete), held=len(removals.pending), count=len(removals.forget))
            return Intake(view, removals)
        problem = read.status.value
    if log:
        log.event("notes_read", ok=False, status=problem)
    return Intake(InboxView(available=False, error=problem), problem=problem)


def reread_deadlines(pre, intake, store: TaskStore, prefs: Preferences, *, dry_run: bool, saved: bool, log: RunLog | None) -> dict[str, Task] | None:
    """FR-71 / P7, once: open Notes tasks imported before M19 (so with no deadline) get one from their line now, dated
    from the line's first import. Returns the edited tasks by ID ({} if none), or None if it didn't run (already done,
    notes or state unavailable, a tasks write failed). A dry run only counts."""
    state = pre.state
    if state is None or state.deadlines_reread is not None or not intake.view.available or (not saved and not dry_run):
        return None
    tz = prefs.tz
    text = {line.key: line.text for line in intake.view.lines}
    found: dict[str, Any] = {}
    for key, entry in state.inbox.items():
        if entry.task_id is None or key not in text:
            continue
        task = next((t for t in pre.snap.tasks if t.id == entry.task_id), None)
        if task is None or task.source != "notes" or task.deadline is not None:
            continue
        d = deadline_from_line(text[key], entry.first_seen, tz)
        if d is not None:
            found[task.id] = d
    edited: dict[str, Task] = {}
    if not dry_run:
        try:
            for task_id, d in found.items():
                edited[task_id] = store.edit(task_id, {"deadline": d.isoformat()})
        except (TaskStoreError, OSError) as e:
            if log:
                log.error(e)
            return None
    if log:
        log.event("deadlines_reread", count=len(found), dry_run=dry_run)
    return edited


async def inbox_run(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    trigger: str,
    dry_run: bool,
    calendar: CalendarClient | None,
    calendar_error: str,
    reminders: RemindersClient,
    notes: NotesClient,
    notifier: Notifier,
    log: RunLog | None,
    session: Session,
    clock: Callable[[], datetime],
    jobs: JobsClients | None = None,
    jobs_scopes: bool = False,
    refresh: Callable[[Preferences, datetime, bool], None] | None = None,
) -> RunResult:
    """ARCHITECTURE §13.4, §14.4. Order of writes: tasks (import and completions), the job sheet and jobs.json,
    Reminders, state.json, brief, notification."""
    tz = prefs.tz
    today = now.astimezone(tz).date()
    pre = preflight(data_dir, prefs, now, calendar, calendar_error, reminders, dry_run, log)
    snap = pre.snap
    intake = read_inbox(pre, prefs, notes, log)
    removals = intake.removals or Removals([], [], [])
    completed = [t for t in snap.tasks if t.id in set(removals.complete)]
    snap.tasks = [t for t in snap.tasks if t.id not in set(removals.complete)]  # Claude never sees them as open
    snap.inbox = intake.view

    proposal, session_result, error_paths, denied = await plan_session(snap, cwd=data_dir, log=log, session=session)
    results = resolve(intake.view, {r.line_id: r for r in proposal.inbox}, prefs.categories) if intake.view.available else []
    store = TaskStore(data_dir, tz, now=lambda: now)
    task_results = [r for r in results if r.kind == "task"]
    new_tasks = store.prepare([task_fields(r, today, tz, prefs.default_priority.value) for r in task_results]) if task_results else []
    if log:
        log.event("plan_proposed", count=len(proposal.inbox), attempt=len(error_paths) + 1)
        if intake.view.available:
            log.event("inbox_imported", imported=len(new_tasks), fallback=sum(r.fallback for r in results), count=len(results))

    gaps_extra: list[str] = []
    saved, write_failed = not dry_run, False
    if not dry_run and (removals.complete or new_tasks):
        try:
            store.apply_inbox(removals.complete, new_tasks)
        except (TaskStoreError, OSError) as e:  # nothing imported or completed; the next run tries again
            saved, write_failed = False, True
            if log:
                log.error(e)
            gaps_extra.append("Notes inbox not saved: tasks.json couldn't be written. Nothing was imported or marked done; the next run tries again.")
            snap.tasks = [*snap.tasks, *completed]
            new_tasks, completed, results = [], [], []
    if removals.pending:
        gaps_extra.append(
            f"{len(removals.pending)} lines vanished from the Notes inbox at once, so none were marked done. "
            "If they're done, run `assistant inbox accept-removals`."
        )

    snap.tasks = [*snap.tasks, *new_tasks]  # the brief lists and the plan include what was just imported
    reread = reread_deadlines(pre, intake, store, prefs, dry_run=dry_run, saved=saved, log=log)
    if reread:
        snap.tasks = [reread.get(t.id, t) for t in snap.tasks]
    jobs_out = await jobs_step(data_dir, prefs, now, dry_run=dry_run, clients=jobs, log=log, jobs_scopes=jobs_scopes)
    events = snap.calendar.events if snap.calendar.available else []
    calendar_ok, tasks_ok = snap.calendar.available, snap.tasks_error is None
    job_lines = job_action_lines(jobs_out.rows, jobs_out.jobs, prefs, now) if jobs_out and jobs_out.rows is not None else []
    plan = build_day_plan(prefs, events, snap.tasks, now, calendar_ok=calendar_ok, tasks_ok=tasks_ok, job_lines=job_lines, include_timed=False)  # M19
    # M19 (FR-69): no job reminders from the daily run; the 16:00 job check sends them for In progress rows.
    if log:
        log.event("reminders_planned", count=len(plan.reminders), skipped=sum(plan.skipped_defaults.values()))
    late_plan = plan.skipped_defaults.get(Skip.after_its_day, 0) > 0
    day_keep = held(calendar_ok=calendar_ok, tasks_ok=tasks_ok, keep_plan=today.isoformat() if late_plan else None)
    keep = lambda r: job_held(r) or day_keep(r)  # noqa: E731 - job reminders are never deleted (FR-58)
    diff = reconcile(plan.reminders, pre.state, now, held=keep) if pre.state is not None else None

    due, late = task_lists(snap)
    gaps = code_gaps(snap, pre.blocked) + ([notes_gap(intake.problem, prefs)] if intake.problem else []) + gaps_extra
    if jobs_out is not None and (gap := jobs_gap(jobs_out)):
        gaps.append(gap)
    brief = Brief(
        day=today,
        generated=now,
        trigger=trigger,
        summary=proposal.brief.summary,
        focus=list(proposal.brief.focus),
        schedule=todays_events(snap),
        due_today=due,
        overdue=late,
        free_blocks=free_blocks(snap),
        data_gaps=gaps + list(proposal.brief.data_gaps),
        calendar_available=snap.calendar.available,
        tasks_available=snap.tasks_error is None,
        notes=NotesBrief(
            read=intake.view.available,
            imported=new_tasks,
            completed=completed,
            held=len(removals.pending),
            other_lines=sum(r.kind != "task" for r in results),
            saved=saved,
        )
        if prefs.notes_inbox.enabled
        else None,
        jobs=jobs_lines(jobs_out, prefs, now) if jobs_out is not None else None,
    )
    result = RunResult(brief=brief, proposal=proposal, plan=plan, diff=diff, blocked=pre.blocked, session=session_result,
                       error_paths=error_paths, denied_tools=denied, inbox=results)  # fmt: skip
    partial = degraded(snap, pre.blocked) or intake.problem is not None or write_failed or (jobs_out is not None and jobs_out.failed)
    result.jobs = jobs_out

    if dry_run:
        brief.reminders = _reminders_line(diff, None, pre.blocked, True, late_plan)
        result.markdown = render(brief, tz)
        if log and diff is not None:
            log.event("dry_run_plan", created=len(diff.create), updated=len(diff.update), deleted=len(diff.delete), kept=len(diff.kept), forgotten=len(diff.forget))
        result.status = RunStatus.partial if partial else RunStatus.ok
        if log:
            log.status = result.status.value
        return result

    applied = None
    if pre.blocked is None:
        applied = apply_diff(diff, reminders, pre.state, log, prefs=prefs, clock=clock)
        if log:
            log.event("reminders_applied", created=applied.created, updated=applied.updated, deleted=applied.deleted, kept=len(diff.kept), forgotten=applied.forgotten, missing=applied.missing, skipped=applied.late, moved=applied.moved, past=applied.past)
    result.applied = applied
    status = RunStatus.partial if partial or (applied and applied.error) else RunStatus.ok
    if pre.state is not None:
        if saved and intake.view.available:
            for key in removals.forget:
                pre.state.inbox.pop(key, None)
            pre.state.pending_removals = list(removals.pending)
            ids = iter(t.id for t in new_tasks)
            for r in results:
                pre.state.inbox[r.line.key] = InboxLine(kind=r.kind, task_id=next(ids) if r.kind == "task" else None, note_id=r.line.note_id, first_seen=today)
        pre.state.last_runs[trigger] = LastRun(date=today, status=status)
        if reread is not None:
            pre.state.deadlines_reread = today  # FR-71/P7: once
        save_state(data_dir, pre.state)
    if pre.blocked is None and pre.state is not None:  # M19: catch up checks missed while the Mac was off (no second Notes read)
        from assistant.flows.reminder_check import check_deadlines

        keys = {line.key for line in intake.view.lines} if intake.view.available else set()
        present = {e.task_id for k, e in pre.state.inbox.items() if e.task_id and k in keys}
        result.checks = check_deadlines(data_dir, prefs, now, reminders=reminders, notes=notes, log=log, clock=clock,
                                        lines=(intake.view.available and saved, present))  # fmt: skip
    if refresh is not None:
        try:
            refresh(prefs, now, jobs_scopes)
        except Exception as e:  # noqa: BLE001 - the schedule catches up at the next run or task command; doctor shows it
            if log:
                log.event("schedule_refresh_failed", error_code=e.__class__.__name__)

    brief.reminders = _reminders_line(diff, applied, pre.blocked, False, late_plan)
    result.markdown = render(brief, tz)
    folder = data_dir / BRIEFS_DIR
    folder.mkdir(mode=0o700, exist_ok=True)
    result.brief_path = folder / f"{today.isoformat()}.md"
    atomic_write_text(result.brief_path, result.markdown)
    if log:
        log.event("brief_written", date=today.isoformat())

    reminders_ok = pre.blocked is None and not (applied and applied.error)
    try:
        notifier.notify(NOTIFY_TITLE, notification_text(brief, reminders_ok))
        if log:
            log.event("notification_sent")
    except Exception as e:  # noqa: BLE001 - a failed notification never fails the run (ARCHITECTURE §8)
        if log:
            log.event("notification_failed", error_code=e.__class__.__name__)
    result.status = status
    if log:
        log.status = status.value
    return result
