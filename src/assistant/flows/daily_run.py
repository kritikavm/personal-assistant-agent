"""The daily run: brief and reminders (FR-12–FR-18, FR-22–FR-25, ARCHITECTURE §6.1).

The caller holds the run lock and has passed the startup guard. This module:
preflight (tasks, calendar, Reminders, state.json) → one `run` session →
`submit_daily_plan` → planner → reconcile → writes (Reminders, state.json,
brief file, notification) → log.

Claude writes only the brief's summary, focus and extra data gaps, and proposes
extra reminders. Code fills the schedule, due-today, overdue and free-time
lists from the same snapshot, adds every data gap it knows about, and does every
write. `dry_run` plans and renders everything and writes only log lines.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions

from assistant.agent.permissions import PermissionGate
from assistant.agent.prompts import daily_m17_prompt, daily_prompt
from assistant.agent.runner import SessionResult, build_options, run_session
from assistant.agent.tools import Observed, ProposalBox, Snapshot, allowlist, build_server, calendar_window, free_time
from assistant.inbox import InboxView, KnownLine, LineResult, Removals, decide_removals, lines_of, resolve, task_fields
from assistant.integrations.google_calendar import CalendarClient, overlaps, sort_key
from assistant.integrations.notes import NotesClient, NotesRead, NotesStatus
from assistant.integrations.notify import Notifier
from assistant.integrations.reminders import AGENT_LIST, ReminderAccess, RemindersClient
from assistant.logging_setup import BRIEFS_DIR, RunLog
from assistant.plan import build_day_plan, held
from assistant.planner import ApplyResult, Diff, Plan, apply_diff, build_plan, reconcile
from assistant.schemas import CalendarEvent, CalendarResult, DailyPlanProposal, Preferences, Task
from assistant.state import InboxLine, LastRun, RunStatus, SourceType, State, StateError, StateProblem, check_state, load_state, save_state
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


@dataclass
class NotesBrief:
    """The brief's "From Notes" section (FR-34: the brief lists what was imported)."""

    read: bool  # false: not read this run (the reason is in the data gaps)
    imported: list[Task] = field(default_factory=list)
    completed: list[Task] = field(default_factory=list)  # their lines were removed (FR-30)
    held: int = 0  # removed lines held back by the guard (Q2)
    other_lines: int = 0  # new lines read as headings or not tasks
    saved: bool = True  # false on a dry run or when the tasks write failed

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
    snap: Snapshot, *, cwd: Path, log: RunLog | None = None, session: Session = run_session, flow: str = "run"
) -> tuple[DailyPlanProposal, SessionResult, list[list[str]], list[str]]:
    """The `run` session: (proposal, session result, invalid attempts' field paths, denied tool names).

    `flow` is "run" (Phase 1) or "run_m17" (the Notes inbox and daily plan). Raises AgentFailure
    (usage, step limit, malformed output, no proposal, …).
    """
    seen, box = Observed(), ProposalBox()
    gate = PermissionGate(flow, allowlist(flow), snap.today, log)
    servers, names = build_server(flow, snap, seen, box)
    prompt = daily_m17_prompt if flow == "run_m17" else daily_prompt
    options = build_options(system_prompt=prompt(snap.now, snap.tz), max_turns=MAX_TURNS, cwd=cwd, allowed_tools=names, mcp_servers=servers, gate=gate)
    try:
        result = await session(f"Prepare my morning brief for {snap.today.strftime('%A')} {snap.today.isoformat()}.", options)
    finally:
        if log:
            for i, paths in enumerate(box.error_paths, 1):
                log.event("proposal_invalid", attempt=i, field_paths=paths)
    return box.result("submit_daily_plan"), result, box.error_paths, gate.denied


def unavailable_sources(snap: Snapshot) -> frozenset[SourceType]:
    """Source types whose reminders are kept, not deleted, because their data is missing this run (FR-22)."""
    out = set()
    if not snap.calendar.available:
        out |= {SourceType.meeting, SourceType.birthday}
    if snap.tasks_error:
        out.add(SourceType.task)
    return frozenset(out)


def _reminders_line(diff: Diff | None, applied: ApplyResult | None, blocked: str | None, dry_run: bool) -> str:
    if blocked:
        return "Not updated (see data gaps)."
    if dry_run:
        return f"Dry run, nothing written. Would create {len(diff.create)}, update {len(diff.update)}, remove {len(diff.delete)}."
    line = f"{applied.created} created, {applied.updated} updated, {applied.deleted} removed."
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
    notes: NotesClient | None = None,
) -> RunResult:
    """One daily run. Raises AgentFailure if the AI step fails; then nothing but log lines was written.

    `clock` is the real time when the Reminders writes happen (default: the system clock); `now` is
    fixed at the start of the run and used for planning. With a Notes client, the run is the M17 one
    (Notes inbox and daily plan, `inbox_run`); without, Phase 1 (until the switch-over, M17 step 6).
    """
    tz = prefs.tz
    clock = clock or (lambda: datetime.now(tz))
    today = now.astimezone(tz).date()
    if trigger == "scheduled" and not dry_run and already_ran_today(data_dir, today):
        if log:
            log.event("already_ran", date=today.isoformat())
        return RunResult(skipped=True)
    if notes is not None:
        return await inbox_run(
            data_dir, prefs, now, trigger=trigger, dry_run=dry_run, calendar=calendar, calendar_error=calendar_error,
            reminders=reminders, notes=notes, notifier=notifier, log=log, session=session, clock=clock,
        )  # fmt: skip

    pre = preflight(data_dir, prefs, now, calendar, calendar_error, reminders, dry_run, log)
    snap = pre.snap
    proposal, session_result, error_paths, denied = await plan_session(snap, cwd=data_dir, log=log, session=session)
    if log:
        log.event("plan_proposed", count=len(proposal.extra_reminders), attempt=len(error_paths) + 1)

    events = snap.calendar.events if snap.calendar.available else []
    plan = build_plan(prefs, events, snap.tasks, now, proposal.extra_reminders)
    if log:
        log.event("reminders_planned", count=len(plan.reminders), skipped=sum(plan.skipped_defaults.values()))
        for _, code in plan.dropped_extras:
            log.event("extra_dropped", status=code.value)
    diff = reconcile(plan.reminders, pre.state, now, unavailable_sources(snap)) if pre.state is not None else None

    due, late = task_lists(snap)
    gaps = code_gaps(snap, pre.blocked)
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
    )
    result = RunResult(brief=brief, proposal=proposal, plan=plan, diff=diff, blocked=pre.blocked, session=session_result, error_paths=error_paths, denied_tools=denied)

    if dry_run:
        brief.reminders = _reminders_line(diff, None, pre.blocked, True)
        result.markdown = render(brief, tz)
        if log and diff is not None:
            log.event("dry_run_plan", created=len(diff.create), updated=len(diff.update), deleted=len(diff.delete), kept=len(diff.kept), forgotten=len(diff.forget))
        result.status = RunStatus.partial if degraded(snap, pre.blocked) else RunStatus.ok
        if log:
            log.status = result.status.value
        return result

    # 1. Reminders (only if not blocked), 2. state.json, 3. brief file, 4. notification, 5. log.
    applied = None
    if pre.blocked is None:
        applied = apply_diff(diff, reminders, pre.state, log, prefs=prefs, clock=clock)
        if log:
            log.event("reminders_applied", created=applied.created, updated=applied.updated, deleted=applied.deleted, kept=len(diff.kept), forgotten=applied.forgotten, missing=applied.missing)
    result.applied = applied
    status = RunStatus.partial if degraded(snap, pre.blocked) or (applied and applied.error) else RunStatus.ok
    if pre.state is not None:
        pre.state.last_runs[trigger] = LastRun(date=today, status=status)
        save_state(data_dir, pre.state)

    brief.reminders = _reminders_line(diff, applied, pre.blocked, False)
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


# --- M17: the daily run with the Notes inbox and the daily plan (ARCHITECTURE §13.4) -------------------------------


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
) -> RunResult:
    """ARCHITECTURE §13.4. Order of writes: tasks (import and completions), Reminders, state.json, brief, notification."""
    tz = prefs.tz
    today = now.astimezone(tz).date()
    pre = preflight(data_dir, prefs, now, calendar, calendar_error, reminders, dry_run, log)
    snap = pre.snap
    intake = read_inbox(pre, prefs, notes, log)
    removals = intake.removals or Removals([], [], [])
    completed = [t for t in snap.tasks if t.id in set(removals.complete)]
    snap.tasks = [t for t in snap.tasks if t.id not in set(removals.complete)]  # Claude never sees them as open
    snap.inbox = intake.view

    proposal, session_result, error_paths, denied = await plan_session(snap, cwd=data_dir, log=log, session=session, flow="run_m17")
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
    events = snap.calendar.events if snap.calendar.available else []
    calendar_ok, tasks_ok = snap.calendar.available, snap.tasks_error is None
    plan = build_day_plan(prefs, events, snap.tasks, now, calendar_ok=calendar_ok, tasks_ok=tasks_ok)
    if log:
        log.event("reminders_planned", count=len(plan.reminders), skipped=sum(plan.skipped_defaults.values()))
    diff = reconcile(plan.reminders, pre.state, now, held=held(calendar_ok=calendar_ok, tasks_ok=tasks_ok)) if pre.state is not None else None

    due, late = task_lists(snap)
    gaps = code_gaps(snap, pre.blocked) + ([notes_gap(intake.problem, prefs)] if intake.problem else []) + gaps_extra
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
    )
    result = RunResult(brief=brief, proposal=proposal, plan=plan, diff=diff, blocked=pre.blocked, session=session_result,
                       error_paths=error_paths, denied_tools=denied, inbox=results)  # fmt: skip
    partial = degraded(snap, pre.blocked) or intake.problem is not None or write_failed

    if dry_run:
        brief.reminders = _reminders_line(diff, None, pre.blocked, True)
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
            log.event("reminders_applied", created=applied.created, updated=applied.updated, deleted=applied.deleted, kept=len(diff.kept), forgotten=applied.forgotten, missing=applied.missing)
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
        save_state(data_dir, pre.state)

    brief.reminders = _reminders_line(diff, applied, pre.blocked, False)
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
