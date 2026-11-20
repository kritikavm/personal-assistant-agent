"""`assistant check urgent` and `assistant inbox accept-removals` (ARCHITECTURE §13.5, FR-41, PRD §12.7 Q2).

Plain code only: no Claude session, no calendar. This module must never import the agent
or the SDK (a codebase test checks it).

Order of writes, as in the daily run: tasks.json (completions), Reminders, state.json.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from assistant.inbox import KnownLine, Removals, decide_removals, lines_of
from assistant.integrations.notes import NotesClient, NotesRead, NotesStatus
from assistant.integrations.reminders import ReminderAccess, RemindersClient
from assistant.logging_setup import RunLog
from assistant.plan import category_label, due_after_today, urgent_title
from assistant.planner import ApplyResult, Diff, PlannedReminder, Rule, apply_diff, apply_quiet_hours, in_quiet_hours, shift, whole_minute
from assistant.schemas import Preferences, Task
from assistant.state import ItemType, ReminderKind, SourceType, State, check_state, save_state
from assistant.tasks_store import TaskStore, TaskStoreError

LEAD = timedelta(minutes=1)  # an urgent reminder fires 1 minute after the check (PRD §12.7 Q8)
KEEP_DAYS = 7  # days of `state.urgent_checks` kept


def due_check(now: datetime, prefs: Preferences) -> time | None:
    """The latest check time already reached today, or None. A late start (Mac asleep) counts as the
    latest time it has passed, so a missed 11:00 check that starts at 15:30 is the 15:00 check: one run.
    """
    clock = now.astimezone(prefs.tz).time()
    passed = [t for t in prefs.reminders.urgent_checks if t <= clock]
    return passed[-1] if passed else None


@dataclass
class Gate:
    """Reminders access and state.json, checked before anything is read or written."""

    state: State | None
    blocked: str | None


def reminders_gate(data_dir: Path, reminders: RemindersClient) -> Gate:
    try:
        access = reminders.check_access()
    except Exception:  # noqa: BLE001 - osascript trouble: unavailable, never guess
        access = None
    items = None
    if access is ReminderAccess.ok:
        try:
            items = reminders.list_items()
        except Exception:  # noqa: BLE001
            access = None
    if access is not ReminderAccess.ok:
        return Gate(None, access.value if access else "reminders_unavailable")
    check = check_state(data_dir, items)
    return Gate(check.state, None if check.state is not None else check.problem.value)


def read_notes(prefs: Preferences, notes: NotesClient, log: RunLog | None) -> NotesRead:
    cfg = prefs.notes_inbox
    try:
        return notes.read(cfg.note_name, cfg.task_note_prefix)
    except Exception as e:  # noqa: BLE001 - osascript trouble: unavailable (FR-35)
        if log:
            log.error(e)
        return NotesRead(NotesStatus.error)


def _known(state: State) -> dict[str, KnownLine]:
    return {k: KnownLine(e.kind.value, e.task_id) for k, e in state.inbox.items()}


def reminder_deletes(state: State, task_ids: set[str], now: datetime) -> list[str]:
    """Future tracked reminders about these tasks (FR-30: a done task's future reminders are deleted)."""
    return [
        key
        for key, r in state.reminders.items()
        if r.fire_at > now and r.source_id in task_ids and (r.item_type is ItemType.task or r.source_type is SourceType.task)
    ]


def apply_removals(state: State, removals: Removals) -> None:
    for key in removals.forget:
        state.inbox.pop(key, None)
    state.pending_removals = list(removals.pending)


def urgent_reminder(task: Task, now: datetime, prefs: Preferences) -> PlannedReminder:
    tz = prefs.tz
    earliest = (now + LEAD).astimezone(tz)
    at = whole_minute(earliest)
    if at < earliest:  # round up, never down
        at = shift(at, timedelta(minutes=1), tz)
    at, quiet = apply_quiet_hours(at, None, prefs)
    return PlannedReminder(
        title=urgent_title(task),
        fire_at=at,
        source_type=SourceType.urgent,
        source_id=task.id,
        kind=ReminderKind.default,
        rule=Rule.urgent_check,
        quiet=quiet,
        body=category_label(task.category),
        item_type=ItemType.task,
    )


def urgent_candidates(tasks: list[Task], present_task_ids: set[str] | None, today: date, prefs: Preferences) -> list[Task]:
    """Open urgent tasks not due after today (decided 2026-11-13). A Notes task counts only if its line is
    still present; with the inbox turned off (`present_task_ids` None), Notes tasks are skipped.
    """
    out = []
    for t in tasks:
        if not t.urgent or due_after_today(t, today, prefs):
            continue
        if t.source == "notes" and (present_task_ids is None or t.id not in present_task_ids):
            continue
        out.append(t)
    return sorted(out, key=lambda t: t.id)


@dataclass
class CheckResult:
    status: str  # ok, partial, skipped, blocked, failed
    reason: str | None = None
    check_time: time | None = None
    reminded: list[Task] = field(default_factory=list)
    completed: list[Task] = field(default_factory=list)
    held: int = 0
    applied: ApplyResult | None = None


def check_urgent(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    reminders: RemindersClient,
    notes: NotesClient,
    log: RunLog | None = None,
    clock: Callable[[], datetime] | None = None,
) -> CheckResult:
    """ARCHITECTURE §13.5. The caller holds the run lock. `clock` is the real time at the Reminders
    writes (default: the system clock), so a re-check reminder whose time passed during a slow check
    moves to now + 1 min (`planner.not_past`)."""
    tz = prefs.tz
    clock = clock or (lambda: datetime.now(tz))
    today = now.astimezone(tz).date()
    slot = due_check(now, prefs)

    def done(result: CheckResult) -> CheckResult:
        if log:
            extra = {"check_time": f"{slot:%H:%M}"} if slot else {}
            log.event("urgent_check", status=result.reason or result.status, created=len(result.reminded), completed=len(result.completed), held=result.held, **extra)
            log.status = "ok" if result.status in ("ok", "skipped") else result.status
        return result

    if slot is None:
        return done(CheckResult("skipped", "no_check_due"))
    if in_quiet_hours(now.astimezone(tz).time(), prefs.quiet_hours):
        return done(CheckResult("skipped", "quiet_hours", slot))

    gate = reminders_gate(data_dir, reminders)
    if gate.state is None:
        return done(CheckResult("blocked", gate.blocked, slot))
    state = gate.state
    if slot in state.urgent_checks.get(today, []):
        return done(CheckResult("skipped", "already_ran", slot))

    store = TaskStore(data_dir, tz, now=lambda: now)
    try:
        tasks = store.load_open()
    except TaskStoreError as e:
        if log:
            log.error(e)
        return done(CheckResult("blocked", "tasks_unavailable", slot))

    removals, present = Removals([], [], []), None
    if prefs.notes_inbox.enabled:
        read = read_notes(prefs, notes, log)
        if read.status is not NotesStatus.ok:
            return done(CheckResult("blocked", f"notes_{read.status.value}", slot))
        present_keys = {line.key for line in lines_of(read.notes, prefs.notes_inbox.task_note_prefix)}
        removals = decide_removals(present_keys, _known(state), {t.id for t in tasks})
        present = {e.task_id for k, e in state.inbox.items() if e.task_id and k in present_keys}

    completed: list[Task] = []
    if removals.complete:
        try:
            completed = store.apply_inbox(removals.complete, [])
        except (TaskStoreError, OSError) as e:  # nothing completed or reminded; the next check tries again
            if log:
                log.error(e)
            return done(CheckResult("failed", "tasks_not_saved", slot))
    done_ids = {t.id for t in completed}
    still_open = [t for t in tasks if t.id not in done_ids]

    urgent = urgent_candidates(still_open, present, today, prefs)
    pairs = [(t, p) for t, p in ((t, urgent_reminder(t, now, prefs)) for t in urgent) if p.key not in state.reminders]
    diff = Diff(create=[p for _, p in pairs], delete=reminder_deletes(state, done_ids, now))
    before = set(state.reminders)
    applied = apply_diff(diff, reminders, state, log, prefs=prefs, clock=clock)
    new_ids = {r.source_id for k, r in state.reminders.items() if k not in before and r.source_type is SourceType.urgent}

    apply_removals(state, removals)
    state.urgent_checks = {d: ts for d, ts in state.urgent_checks.items() if d > today - timedelta(days=KEEP_DAYS)}
    state.urgent_checks[today] = sorted({*state.urgent_checks.get(today, []), slot})
    save_state(data_dir, state)

    reminded = [t for t, _ in pairs if t.id in new_ids]  # by task: a move at write time changes the key
    status = "partial" if applied.error else "ok"
    return done(CheckResult(status, applied.error and "reminders_write_failed", slot, reminded, completed, len(removals.pending), applied))


# --- inbox accept-removals (PRD §12.7 Q2) ---------------------------------------------------------------


@dataclass
class AcceptPlan:
    """What accepting would do, from a fresh read: lines still gone are completed; lines back are released."""

    state: State
    complete: list[Task]  # open tasks whose lines are still gone
    back: list[str]  # held keys whose lines are present again (their tasks stay open)
    gone: list[str]  # held keys still missing (forgotten once accepted)
    blocked_reminders: str | None


def plan_accept(data_dir: Path, prefs: Preferences, *, reminders: RemindersClient, notes: NotesClient, log: RunLog | None = None) -> AcceptPlan | str:
    """Read everything again. Returns a problem code instead if it can't be decided safely."""
    if not prefs.notes_inbox.enabled:
        return "notes_disabled"
    gate = reminders_gate(data_dir, reminders)
    state = gate.state
    if state is None:
        if gate.blocked in {a.value for a in ReminderAccess} | {"reminders_unavailable"}:
            # Reminders can't be used, but state.json still says which lines are held; read it without the list check.
            check = check_state(data_dir, None, keep_copy=False)
            state = check.state
        if state is None:
            return gate.blocked or "state_unavailable"
    if not state.pending_removals:
        return "nothing_held"
    try:
        tasks = TaskStore(data_dir, prefs.tz).load_open()
    except TaskStoreError as e:
        if log:
            log.error(e)
        return "tasks_unavailable"
    read = read_notes(prefs, notes, log)
    if read.status is not NotesStatus.ok:
        return f"notes_{read.status.value}"
    present = {line.key for line in lines_of(read.notes, prefs.notes_inbox.task_note_prefix)}
    back = [k for k in state.pending_removals if k in present]
    gone = [k for k in state.pending_removals if k not in present]
    open_by_id = {t.id: t for t in tasks}
    complete = [open_by_id[state.inbox[k].task_id] for k in gone if state.inbox[k].task_id in open_by_id]
    return AcceptPlan(state, complete, back, gone, gate.blocked)


def accept_removals(
    data_dir: Path, prefs: Preferences, plan: AcceptPlan, now: datetime, *, reminders: RemindersClient, log: RunLog | None = None
) -> ApplyResult | None:
    """Complete the tasks, forget their lines, release the ones that came back, delete the done tasks'
    future reminders if Reminders can be used (otherwise the next daily run does), and save state.json.
    Raises TaskStoreError / OSError if tasks.json can't be written (then nothing else changes).
    """
    store = TaskStore(data_dir, prefs.tz, now=lambda: now)
    done = store.apply_inbox([t.id for t in plan.complete], []) if plan.complete else []
    state = plan.state
    applied = None
    if plan.blocked_reminders is None:
        applied = apply_diff(Diff(delete=reminder_deletes(state, {t.id for t in done}, now)), reminders, state, log)
    for key in plan.gone:
        state.inbox.pop(key, None)
    state.pending_removals = []
    save_state(data_dir, state)
    if log:
        log.event("removals_accepted", completed=len(done), count=len(plan.back), deleted=applied.deleted if applied else 0)
    return applied

