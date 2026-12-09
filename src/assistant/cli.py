"""Command-line entry point."""

import asyncio
import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import typer

from assistant import __version__, config, schedule
from assistant.agent import runner
from assistant.agent.tools import UNAVAILABLE, QueuedChange, Snapshot, calendar_window
from assistant.flows.ask import Source, apply_change, ask, when_text
from assistant.flows.capture import capture
from assistant.flows.daily_run import NOTIFY_TITLE, RunResult, daily_run, failure_text, notes_problem
from assistant.flows.urgent_check import AcceptPlan, accept_removals, plan_accept
from assistant.guard import (
    BillingCredentialError,
    CalendarAccess,
    RunLockedError,
    READONLY_SCOPE,
    ScopeError,
    TokenInfoSource,
    allowed_scopes,
    check_billing,
    check_google_scopes,
    jobs_configured,
    login_scopes,
    scopes_from_tokeninfo,
    short_scope,
    run_lock,
    startup_checks,
    startup_guard,
)
from assistant.integrations import google_auth
from assistant.integrations.google_calendar import CalendarClient, GoogleCalendarClient, GoogleEventsPages
from assistant.inbox import is_task_note, is_urgent, lines_of
from assistant.integrations.notes import MacNotesClient, NoteKind, NotesClient, NotesStatus
from assistant.integrations.notify import MacNotifier, Notifier
from assistant.integrations.reminders import (
    AGENT_LIST,
    AppleRemindersClient,
    ReminderAccess,
    RemindersBlockedError,
    RemindersClient,
    RemindersScriptError,
)
from assistant.logging_setup import BRIEFS_DIR, RunLog
from assistant.state import STATE_FILE, RestorePlan, State, check_state, load_state, parse_marker, plan_restore, write_restored
from assistant.schemas import CalendarResult, Preferences, Priority, Task, TaskStatus
from assistant.tasks_store import TaskStore, TaskStoreError, parse_deadline

app = typer.Typer(
    help="Local personal assistant: morning brief, reminders, task capture and Q&A.",
    no_args_is_help=True,
)
tasks_app = typer.Typer(help="List, complete, edit and delete tasks (no AI).", no_args_is_help=True)
app.add_typer(tasks_app, name="tasks")
state_app = typer.Typer(help="Repair state.json (no AI).", no_args_is_help=True)
app.add_typer(state_app, name="state")
run_app = typer.Typer(help="The daily run: morning brief and reminders.", no_args_is_help=True)
app.add_typer(run_app, name="run")
auth_app = typer.Typer(help="Connect accounts (Google, read-only).", no_args_is_help=True)
app.add_typer(auth_app, name="auth")
schedule_app = typer.Typer(help="The launchd jobs: the morning brief at morning_brief.time, and the reminder-time checks (M19).", no_args_is_help=True)
app.add_typer(schedule_app, name="schedule")
check_app = typer.Typer(help="Re-checks that use no AI.", no_args_is_help=True)
app.add_typer(check_app, name="check")
inbox_app = typer.Typer(help="The Apple Notes inbox (read-only; no AI).", no_args_is_help=True)
app.add_typer(inbox_app, name="inbox")
jobs_app = typer.Typer(help="The Gmail job tracker (M18; Gmail read-only).", no_args_is_help=True)
app.add_typer(jobs_app, name="jobs")


@app.callback()
def main() -> None:
    """Personal assistant agent."""


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


def google_tokens() -> TokenInfoSource:
    """Where the Google token's scopes come from: the token in the Keychain. Tests replace this."""
    return google_auth.KeychainTokenInfo()


@app.command()
def doctor() -> None:
    """Check setup: billing, data folder location and permissions, preferences, calendar, Reminders, state.

    Refuses at once if a billing variable is set. Exits with 1 if anything is
    broken. Warnings don't change the exit code.
    """
    try:
        check_billing(os.environ)
    except BillingCredentialError as e:
        raise _fail([str(e)]) from None
    typer.echo("OK    billing: no API key or other billing variable set")
    data_dir = config.default_data_dir()
    errors = 0

    login = runner.login_status()
    if login.ok:
        typer.echo(f"OK    Claude: {login.summary}")
    else:
        errors += 1
        typer.echo(f"FAIL  Claude: {login.summary}")

    created = config.ensure_data_dir(data_dir)
    for path in created:
        typer.echo(f"  created  {path} (700)")

    synced = config.icloud_synced_folder(data_dir)
    if synced:
        typer.echo(f"WARN  location: {data_dir} is inside {synced}, which iCloud syncs; move the project out (e.g. to ~/Developer)")
    else:
        typer.echo("OK    location: data folder is not in an iCloud-synced folder")

    issues = config.permission_issues(data_dir)
    if issues:
        for issue in issues:
            typer.echo(f"WARN  permissions: {issue}")
    else:
        typer.echo("OK    data folder: permissions are 700/600")

    prefs = None
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        errors += 1
        for problem in e.problems:
            typer.echo(f"FAIL  preferences: {problem}")
    else:
        typer.echo(f"OK    preferences: valid (time zone {prefs.timezone}, brief at {prefs.morning_brief.time:%H:%M})")
        if prefs.retired_keys():
            typer.echo(f"WARN  preferences: {', '.join(prefs.retired_keys())} no longer used (replaced by the daily plan or, since M19, by the reminder-time checks); delete these lines")

    access = None
    try:
        access = check_google_scopes(google_tokens(), allowed_scopes(prefs))
    except ScopeError as e:
        errors += 1
        typer.echo(f"FAIL  Google Calendar: {e}")
    else:
        calendar = access.calendar
        if calendar is CalendarAccess.connected:
            typer.echo(f"OK    Google Calendar: connected; granted scope(s): {_scope_names(access.scopes)} (nothing else)")
            typer.echo(_login_expiry_line(prefs.tz if prefs else None))
            if jobs_configured(prefs):
                typer.echo(_jobs_scopes_line(access.jobs_missing))
        elif calendar is CalendarAccess.not_connected:
            typer.echo("WARN  Google Calendar: not connected (runs continue with tasks only); run `assistant auth google`")
        elif calendar is CalendarAccess.expired:
            typer.echo("WARN  Google Calendar: the login expired or was revoked (runs continue with tasks only); run `assistant auth google`")
        else:
            typer.echo("WARN  Google Calendar: token scopes couldn't be checked; the calendar won't be used")

    for line in _reminders_lines(data_dir):
        typer.echo(line)
    for line in _notes_lines(data_dir, prefs):
        typer.echo(line)
    typer.echo(_schedule_line(prefs))
    typer.echo(_checks_line(prefs))
    if prefs is not None:
        typer.echo(_jobs_line(prefs))
        if jobs_configured(prefs):
            for line in (_gmail_line(data_dir, prefs, access), _sheet_line(data_dir, prefs, access)):
                errors += line.startswith("FAIL")
                typer.echo(line)

    raise typer.Exit(code=1 if errors else 0)


def _scope_names(scopes) -> str:
    """Granted scopes by short name, calendar first."""
    return ", ".join(short_scope(x) for x in sorted(scopes, key=lambda x: (x != READONLY_SCOPE, x)))


def _jobs_scopes_line(missing: list[str]) -> str:
    """M18 step 5 (S-31): with a `jobs:` block, Gmail and Drive must both be granted for the jobs step."""
    if not missing:
        return "OK    Google jobs access: gmail.readonly and drive.file granted (used only when jobs are on)"
    return (f"WARN  Google jobs access: {', '.join(short_scope(x) for x in missing)} not granted, so the jobs step and backfill won't run; "
            "run `assistant auth google` and tick every box")  # fmt: skip


def _jobs_line(prefs) -> str:
    """M18 (step 2): the jobs block, as counts only. The sender lists themselves are never printed."""
    j = prefs.jobs
    lists = (
        f"{len(j.exclude.sender_domains)} excluded sender domain(s), {len(j.exclude.subject_phrases)} excluded subject phrase(s), "
        f"{len(j.alert_senders)} job-alert sender(s), {len(j.platform_domains)} platform domain(s)"
    )
    if not j.enabled:
        return f"OK    Job tracker: off (jobs.enabled: false); {lists}"
    if not j.exclude.sender_domains:
        return f"WARN  Job tracker: on, but no excluded sender domains are listed; {lists}"
    return f"OK    Job tracker: on; {lists}"


def _last_read_text(value, tz) -> str:
    return value.astimezone(tz).strftime("%a %d %b %H:%M") if value else "never"


def _gmail_line(data_dir: Path, prefs, access) -> str:
    """M18 step 7: one `messages.list` with the real job search limited to after now, asking only for the size
    estimate, so it proves access without returning any message ID. Plus the last successful read (counts only)."""
    from assistant.integrations.gmail import GmailError
    from assistant.jobs.query import build_query
    from assistant.jobs.store import JobsStateError, load_jobs

    bad = "FAIL" if prefs.jobs.enabled else "WARN"
    if access is None:
        return f"{bad}  Gmail: not checked (see the Google Calendar line)"
    if access.calendar is not CalendarAccess.connected or access.jobs_missing:
        return f"{bad}  Gmail: not checked; the Google login lacks Gmail and Drive access (run `assistant auth google`)"
    try:
        last = load_jobs(data_dir).last_read
    except JobsStateError:
        last = None
    try:
        gmail_client().reachable(build_query(prefs.jobs, datetime.now(UTC)))
    except GmailError as e:
        return f"{bad}  Gmail: couldn't be reached ({e})"
    return f"OK    Gmail: reachable (read-only); last successful read: {_last_read_text(last, prefs.tz)}"


def _sheet_line(data_dir: Path, prefs, access) -> str:
    """M18 step 6: the job sheet's state, from Drive `trashed` and the header rows only (never row contents)."""
    from assistant.integrations.sheets import HEADERS, OPTIONAL_HEADERS, SheetsError, SheetStatus, Tab
    from assistant.jobs.store import JobsStateError, load_jobs

    bad = "FAIL" if prefs.jobs.enabled else "WARN"  # a problem only matters once jobs are on
    try:
        jobs = load_jobs(data_dir)
    except JobsStateError:
        return f"{bad}  Job sheet: data/jobs.json is invalid"
    if jobs.spreadsheet_id is None:
        return f"{'WARN' if prefs.jobs.enabled else 'OK  '}  Job sheet: not set up yet; run `assistant jobs setup`"
    if access is None:
        return f"{bad}  Job sheet: not checked (see the Google Calendar line)"
    if access.calendar is not CalendarAccess.connected or access.jobs_missing:
        return f"{bad}  Job sheet: not checked; the Google login lacks Gmail and Drive access (run `assistant auth google`)"
    client = sheets_client(data_dir)
    try:
        status = client.status(jobs.spreadsheet_id)
        if status is not SheetStatus.ok:
            fix = {SheetStatus.trashed: "it's in the Drive trash; restore it, or run `assistant jobs setup --new`",
                   SheetStatus.not_found: "it wasn't found; run `assistant jobs setup --new` if it was deleted",
                   SheetStatus.no_access: "it can't be opened (run `assistant auth google`)"}[status]  # fmt: skip
            return f"{bad}  Job sheet: {fix}"
        header = client.headers(jobs.spreadsheet_id)
    except SheetsError as e:
        return f"{bad}  Job sheet: couldn't be checked ({e})"
    missing = [f"{tab.value}: {h}" for tab in Tab for h in HEADERS[tab] if h not in header.get(tab, [])]
    if missing:
        return f"{bad}  Job sheet: column(s) renamed or deleted: {', '.join(missing)}; rename them back"
    lacking = [h for tab in Tab for h in OPTIONAL_HEADERS[tab] if h not in header.get(tab, [])]
    if lacking:
        return f"WARN  Job sheet: found, not in the trash; missing the {' and '.join(lacking)} column(s): run `assistant jobs setup --upgrade`"
    return "OK    Job sheet: found, not in the trash, both tabs and all columns present"


_ACCESS_FIX = {
    ReminderAccess.access_denied: "no permission to use Reminders; allow it in System Settings → Privacy & Security → Automation",
    ReminderAccess.list_missing: f'no list named "{AGENT_LIST}"; create it in Reminders (iCloud or On My Mac)',
    ReminderAccess.account_not_allowed: f'"{AGENT_LIST}" is in an account other than iCloud or On My Mac (S-14); recreate it in one of those',
    ReminderAccess.list_not_unique: f'more than one list is named "{AGENT_LIST}"; delete the extra ones so only one remains',
}


def schedule_home() -> Path | None:
    """Home folder for ~/Library/LaunchAgents (None = the real one). Tests replace this."""
    return None


def _schedule_line(prefs) -> str:
    """The installed launchd job vs morning_brief.time (FR-12). Reads only; changes nothing."""
    try:
        current = schedule.installed(schedule_home())
    except Exception as e:  # noqa: BLE001 - an unreadable plist is reported, never repaired here
        return f"WARN  Schedule: the installed plist can't be read ({e.__class__.__name__}); run `assistant schedule install`"
    if current is None:
        return "WARN  Schedule: not installed, so the morning brief won't run on its own; run `assistant schedule install`"
    if prefs is not None:
        problems = schedule.mismatch(current, prefs.morning_brief.time)
        if problems:
            return f"WARN  Schedule: {'; '.join(problems)}; run `assistant schedule install`"
    try:
        is_loaded = schedule.loaded()
    except Exception as e:  # noqa: BLE001
        return f"WARN  Schedule: couldn't ask launchd about the job ({e.__class__.__name__})"
    if not is_loaded:
        return "WARN  Schedule: installed but not loaded in launchd; run `assistant schedule install`"
    return f"OK    Schedule: launchd runs `assistant run scheduled` daily at {current.hour:02d}:{current.minute:02d}"


def _checks_line(prefs) -> str:
    """M19: the installed checks job vs the schedule the open tasks need (FR-67). Reads only; changes nothing."""
    from assistant.flows.reminder_check import JOB_CHECK_AT, check_schedule
    from assistant.state import StateError, load_state

    try:
        current = schedule.installed_entries(schedule_home())
    except Exception as e:  # noqa: BLE001
        return f"WARN  Reminder checks: the installed plist can't be read ({e.__class__.__name__}); run `assistant schedule install`"
    if prefs is None:
        return "WARN  Reminder checks: preferences can't be read"
    data_dir = config.default_data_dir()
    try:
        tasks = TaskStore(data_dir, prefs.tz).load_open()
    except TaskStoreError:
        return "WARN  Reminder checks: tasks.json can't be read, so the schedule can't be compared"
    try:
        sent = load_state(data_dir).deadline_sent
    except StateError:
        sent = {}
    have = current or ()
    jobs_on = (JOB_CHECK_AT.hour, JOB_CHECK_AT.minute) in have
    wanted = schedule.schedule_entries(*_as_args(check_schedule(tasks, prefs, datetime.now(prefs.tz), jobs_on=jobs_on, sent=sent)))
    dated_have = tuple(e for e in have if len(e) == 4)
    if any(len(e) == 2 and e != (JOB_CHECK_AT.hour, JOB_CHECK_AT.minute) for e in have):
        return "WARN  Reminder checks: the old urgent-checks job (11:00/15:00) is still installed; run `assistant schedule install`"
    if tuple(e for e in wanted if len(e) == 4) != dated_have:
        return "WARN  Reminder checks: the installed check times differ from the open tasks' deadlines; run `assistant schedule install`"
    if not have:
        return "OK    Reminder checks: none pending, and no checks job is installed"
    try:
        is_loaded = schedule.loaded(label=schedule.CHECKS_LABEL)
    except Exception as e:  # noqa: BLE001
        return f"WARN  Reminder checks: couldn't ask launchd about the checks job ({e.__class__.__name__})"
    if not is_loaded:
        return "WARN  Reminder checks: installed but not loaded in launchd, so no check runs; run `assistant schedule install`"
    return f"OK    Reminder checks: {len(dated_have)} pending in the next 7 days" + (", plus the 16:00 job check" if jobs_on else "")


def _as_args(plan):
    return plan.times, plan.daily


def _notes_lines(data_dir: Path, prefs) -> list[str]:
    """The Notes inbox as a run would read it (FR-27, FR-28, FR-35). Counts only: no note text is printed."""
    if prefs is None:
        return ["WARN  Notes: not checked (preferences are invalid)"]
    cfg = prefs.notes_inbox
    if not cfg.enabled:
        return ["OK    Notes: inbox turned off in preferences (notes_inbox.enabled: false)"]
    try:
        read = _retry_timeout_once(lambda: notes_client().read(cfg.note_name, cfg.task_note_prefix), "Notes")
    except Exception as e:  # noqa: BLE001 - osascript trouble: report it, never guess
        return [f"WARN  Notes: couldn't check ({e.__class__.__name__}); runs import nothing from Notes until this works"]
    if read.status is not NotesStatus.ok:
        return [f"WARN  Notes: {notes_problem(read.status.value, prefs)}; runs import nothing from Notes until this is fixed"]
    lines = lines_of(read.notes, cfg.task_note_prefix)
    tasks = sum(1 for n in read.notes if n.kind is NoteKind.task and n.text.strip() and is_task_note(n.text.splitlines()[0], cfg.task_note_prefix))
    out = [f'OK    Notes: "{cfg.note_name}" found (one note), {tasks} Task note(s), {len(lines)} line(s); read-only']
    try:
        pending = len(load_state(data_dir).pending_removals)
    except Exception:  # noqa: BLE001 - state.json problems are reported on the Reminders line
        pending = 0
    if pending:
        out.append(f"WARN  Notes: {pending} removed line(s) held back by the mass-removal guard; nothing is marked done until you accept them")
    return out


def _retry_timeout_once(call, app: str = "Reminders"):
    """`doctor` only: a timeout is often macOS's permission popup still waiting for an answer, so try once more.

    Runs don't retry: a scheduled run has nobody to answer the popup (ARCHITECTURE §8).
    """
    try:
        return call()
    except subprocess.TimeoutExpired:
        typer.echo(f"      {app} didn't answer in time; if macOS is asking for permission, answer it. Trying once more...")
        return call()


def _reminders_lines(data_dir: Path) -> list[str]:
    """Reminders preflight and state.json, as a run would see them (FR-23, FR-23a, S-14). Writes nothing."""
    client = reminders_client()
    try:
        access = _retry_timeout_once(client.check_access)
        items = _retry_timeout_once(client.list_items) if access is ReminderAccess.ok else None
    except Exception as e:  # noqa: BLE001 - osascript trouble: report it, never guess
        return [f"WARN  Reminders: couldn't check ({e.__class__.__name__}); runs skip reminder writes until this works"]
    if access is not ReminderAccess.ok:
        return [f"WARN  Reminders: writes are blocked: {_ACCESS_FIX[access]}"]
    lines = [f'OK    Reminders: "{AGENT_LIST}" found in an allowed account (iCloud or On My Mac; S-14) ({len(items)} item(s))']
    check = check_state(data_dir, items, keep_copy=False)
    if check.state is None:
        lines.append(f"WARN  state.json: {check.problem.value}; reminder writes are blocked until you run `assistant state rebuild`")
        return lines
    tracked = {r.reminder_id for r in check.state.reminders.values()}
    untracked = sum(1 for i in items if i.reminder_id not in tracked and parse_marker(i.notes or "") is not None)
    if untracked:
        lines.append(f'WARN  Reminders: {untracked} old item(s) with a [pa:] marker that the agent no longer tracks; it never touches them, so delete them in Reminders if you don\'t need them (FR-44)')
    return lines


def _login_expiry_line(tz) -> str:
    """The 7-day Testing-mode login (D4): when it ends, with a warning in its last EXPIRY_WARN."""
    expires = google_auth.login_expires_at(google_auth.load_token_info())
    if expires is None:
        return "WARN  Google login: sign-in time unknown, so the 7-day expiry can't be shown; run `assistant auth google` to reset it"
    left = expires - datetime.now(expires.tzinfo)
    when = f"{expires.astimezone(tz):%a %d %b %H:%M}"
    if left <= google_auth.EXPIRY_WARN:
        hours = max(0, int(left.total_seconds() // 3600))
        return f"WARN  Google login: ends {when} (in {hours} h; the app is in Testing, so logins last 7 days); run `assistant auth google` before then"
    return f"OK    Google login: ends {when} (the app is in Testing, so logins last 7 days)"


# --- tasks (FR-11, FR-11a) ---------------------------------------------------------


def _fail(problems: list[str]) -> typer.Exit:
    for problem in problems:
        typer.echo(f"Error: {problem}", err=True)
    return typer.Exit(code=1)


def _open_store() -> tuple[TaskStore, Preferences]:
    data_dir = config.default_data_dir()
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    return TaskStore(data_dir, prefs.tz), prefs


@contextmanager
def _task_session(flow: str, lock: bool = True) -> Iterator[tuple[TaskStore, Preferences, RunLog]]:
    """Open the store, log the command (FR-26) and, for writes, hold the run lock."""
    store, prefs = _open_store()
    with RunLog(store.data_dir, flow, prefs.tz) as log:
        try:
            if lock:
                with run_lock(store.data_dir):
                    yield store, prefs, log
            else:
                yield store, prefs, log
        except TaskStoreError as e:
            log.error(e)
            raise _fail(e.problems) from None
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e)]) from None


def _deadline_text(deadline: date | datetime | None, tz) -> str:
    if deadline is None:
        return "-"
    if isinstance(deadline, datetime):
        return deadline.astimezone(tz).strftime("%Y-%m-%d %H:%M")
    return deadline.isoformat()


_PRIORITY_ORDER = {Priority.high: 0, Priority.medium: 1, Priority.low: 2}


def _sort_key(task: Task, tz) -> tuple:
    d = task.deadline
    if d is None:
        when = datetime.max.replace(tzinfo=tz)
    elif isinstance(d, datetime):
        when = d
    else:
        when = datetime.combine(d, datetime.max.time(), tzinfo=tz)  # date-only = end of that day
    return (when, _PRIORITY_ORDER[task.priority], task.created_at)


def _describe(task: Task, tz) -> str:
    return f"{task.id}  [{task.priority}] {task.title} ({task.category}, due {_deadline_text(task.deadline, tz)})"


@tasks_app.command("list")
def tasks_list() -> None:
    """List open tasks, soonest deadline first."""
    with _task_session("tasks.list", lock=False) as (store, prefs, log):
        tasks = store.load_open()
        log.event("tasks_listed", count=len(tasks))
    if not tasks:
        typer.echo("No open tasks.")
        return
    rows = [
        (t.id, t.priority.value, t.status.value, _deadline_text(t.deadline, prefs.tz), t.category, t.title)
        for t in sorted(tasks, key=lambda t: _sort_key(t, prefs.tz))
    ]
    header = ("ID", "PRIORITY", "STATUS", "DEADLINE", "CATEGORY", "TITLE")
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header) - 1)]
    for row in [header, *rows]:
        typer.echo("  ".join(cell.ljust(w) for cell, w in zip(row, widths)) + "  " + row[-1])


@tasks_app.command("done")
def tasks_done(task_id: str = typer.Argument(..., help="Task ID, e.g. t-0001")) -> None:
    """Mark a task done and move it to completed_tasks.json."""
    with _task_session("tasks.done") as (store, prefs, log):
        task = store.complete(task_id)
        log.event("task_completed", task_id=task.id)
        _refresh_after_task_change(store.data_dir, prefs, log)
    typer.echo(f"Done: {_describe(task, prefs.tz)}")
    typer.echo(f"Moved to {store.completed_path.name} under {task.completed_at.astimezone(prefs.tz).date()}.")


@tasks_app.command("edit")
def tasks_edit(
    task_id: str = typer.Argument(..., help="Task ID, e.g. t-0001"),
    title: str | None = typer.Option(None, help="New title."),
    description: str | None = typer.Option(None, help='New description ("" clears it).'),
    category: str | None = typer.Option(None, help="One of the categories in preferences."),
    priority: Priority | None = typer.Option(None, help="high, medium or low."),
    deadline: str | None = typer.Option(None, help='"2026-10-30", "2026-10-30 17:00" (local time), or "none" to clear.'),
    status: TaskStatus | None = typer.Option(None, help="todo or in_progress (use `tasks done` to complete)."),
    minutes: int | None = typer.Option(None, help="Estimated minutes (0 clears it)."),
    urgent: bool | None = typer.Option(None, "--urgent/--not-urgent", help="Mark or unmark the task as urgent (shown first in the morning plan)."),
) -> None:
    """Change fields of an open task. The change is validated before anything is written."""
    changes: dict = {}
    with _task_session("tasks.edit") as (store, prefs, log):
        if title is not None:
            changes["title"] = title
        if description is not None:
            changes["description"] = description or None
        if category is not None:
            changes["category"] = category
        if priority is not None:
            changes["priority"] = priority.value
        if deadline is not None:
            changes["deadline"] = None if deadline.strip().lower() == "none" else parse_deadline(deadline, prefs.tz)
        if status is not None:
            changes["status"] = status.value
        if minutes is not None:
            changes["estimated_minutes"] = minutes or None
        if urgent is not None:
            changes["urgent"] = urgent
        task = store.edit(task_id, changes, categories=prefs.categories)
        log.event("task_updated", task_id=task.id, fields=sorted(changes))
        _refresh_after_task_change(store.data_dir, prefs, log)
    typer.echo(f"Updated: {_describe(task, prefs.tz)}")


@tasks_app.command("delete")
def tasks_delete(
    task_id: str = typer.Argument(..., help="Task ID, e.g. t-0001"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
) -> None:
    """Delete an open task (a backup of tasks.json is kept)."""
    # Ask before taking the lock, so a waiting prompt doesn't block a scheduled run.
    if not yes:
        store, prefs = _open_store()
        try:
            match = next((t for t in store.load_open() if t.id == task_id), None)
        except TaskStoreError as e:
            raise _fail(e.problems) from None
        if match and not typer.confirm(f"Delete {_describe(match, prefs.tz)}?", default=False):
            typer.echo("Not deleted.")
            return
    with _task_session("tasks.delete") as (store, prefs, log):
        task = store.delete(task_id)
        log.event("task_deleted", task_id=task.id)
        _refresh_after_task_change(store.data_dir, prefs, log)
    typer.echo(f"Deleted: {_describe(task, prefs.tz)}")


# --- state rebuild (FR-45, ARCHITECTURE §13.3) ------------------------------------------------


def reminders_client() -> RemindersClient:
    """The Reminders client. Tests replace this with the fake."""
    return AppleRemindersClient()


def notes_client() -> NotesClient:
    """The read-only Notes client (runs, `check urgent`, `inbox accept-removals`, `doctor`). Tests replace it."""
    return MacNotesClient()


@state_app.command("rebuild")
def state_rebuild(
    fresh: bool = typer.Option(False, "--fresh", help="No usable backup: start an empty state.json. Existing reminders are then never touched."),
) -> None:
    """Restore state.json from its newest valid backup, after you confirm (FR-45)."""
    _, prefs = _open_store()
    data_dir = config.default_data_dir()
    with RunLog(data_dir, "state.rebuild", prefs.tz) as log:
        try:
            with run_lock(data_dir):
                restored = None
                if fresh:
                    typer.echo("Notes inbox lines will look new again, so the next run imports them again.")
                    if not typer.confirm("Start empty state? Existing items will never be touched.", default=False):
                        log.event("rebuild_cancelled", count=0)
                        typer.echo("Not changed.")
                        return
                    saved = write_restored(data_dir, State())
                    log.event("state_fresh")
                else:
                    client = reminders_client()
                    access = client.check_access()
                    if access is not ReminderAccess.ok:
                        log.event("rebuild_blocked", status=access.value)
                        raise _fail([f'can\'t read "{AGENT_LIST}": {access.value}'])
                    restored = plan_restore(data_dir, {i.reminder_id for i in client.list_items()})
                    if restored is None:
                        log.event("rebuild_no_backup")
                        raise _fail([f"no valid backup of {STATE_FILE} in backups/. Run `assistant state rebuild --fresh` to start empty."])
                    _show_restore(restored)
                    if not typer.confirm("Restore?", default=False):
                        log.event("rebuild_cancelled", count=len(restored.state.reminders))
                        typer.echo("Not restored.")
                        return
                    saved = write_restored(data_dir, restored.state)
                    log.event("state_restored", count=len(restored.state.reminders), dropped=restored.dropped, skipped_invalid=restored.skipped_invalid)
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e)]) from None
        except (RemindersBlockedError, RemindersScriptError, OSError, subprocess.TimeoutExpired) as e:
            log.error(e)
            raise _fail([f'couldn\'t read "{AGENT_LIST}" ({e.__class__.__name__}). Nothing was changed.']) from None
    if saved:
        typer.echo(f"Previous {STATE_FILE} saved as backups/{saved.name}.")
    if restored is None:
        typer.echo(f"Started an empty {STATE_FILE}.")
    else:
        typer.echo(f"Restored {STATE_FILE} from backups/{restored.source.name} with {len(restored.state.reminders)} reminder(s).")


def _show_restore(restored: RestorePlan) -> None:
    typer.echo(f"Newest valid backup: backups/{restored.source.name}")
    if restored.skipped_invalid:
        typer.echo(f"Skipped {restored.skipped_invalid} newer backup(s) that aren't valid.")
    typer.echo(f"Tracked reminders still in \"{AGENT_LIST}\": {len(restored.state.reminders)}")
    for source_type, n in restored.counts.items():
        typer.echo(f"  {source_type:<9}{n}")
    if restored.dropped:
        typer.echo(f"Left out {restored.dropped} tracked reminder(s) no longer in the list.")
    typer.echo(f"Notes inbox lines known: {len(restored.state.inbox)}")
    typer.echo("Reminders created after this backup aren't tracked, so the assistant never touches them.")


# --- smoke: one real session on the subscription (M7) -----------------------------------------

SMOKE_REPLY = "PA-SMOKE-OK"


def claude_projects_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def saved_transcripts(session_id: str) -> list[Path]:
    folder = claude_projects_dir()
    return sorted(folder.rglob(f"*{session_id}*")) if session_id and folder.is_dir() else []


@app.command()
def smoke() -> None:
    """Run one tiny Claude session with no tools to check the subscription setup (manual only; uses a little usage)."""
    data_dir = config.default_data_dir()
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    with RunLog(data_dir, "agent.smoke", prefs.tz) as log:
        try:
            with startup_guard(data_dir) as start:
                options = runner.build_options(
                    system_prompt=f"You are a connectivity check. Reply with exactly {SMOKE_REPLY} and nothing else.",
                    max_turns=1,
                    cwd=data_dir,
                )
                result = asyncio.run(runner.run_session("Connectivity check.", options))
        except (BillingCredentialError, ScopeError, RunLockedError) as e:
            log.error(e)
            raise _fail([str(e)]) from None
        except config.PreferencesError as e:
            log.error(e)
            raise _fail([f"preferences: {p}" for p in e.problems]) from None
        except runner.AgentFailure as e:
            log.event("session_failed", status=e.kind.value, **runner.failure_fields(e))
            raise _fail([f"Claude session failed: {e}"]) from None
        transcripts = saved_transcripts(result.session_id)
        log.event("session_ok", duration_ms=result.duration_ms, count=result.num_turns, ok=result.text == SMOKE_REPLY)
    init = result.init
    typer.echo(f"Reply:            {result.text!r} ({'as expected' if result.text == SMOKE_REPLY else 'UNEXPECTED'})")
    typer.echo(f"Auth:             apiKeySource={init.get('apiKeySource')!r} (subscription login = 'none')")
    typer.echo(f"Model:            {init.get('model')}")
    typer.echo(f"Built-in tools:   {init.get('tools') or 'none'}")
    typer.echo(f"MCP servers:      {[s.get('name') for s in init.get('mcp_servers') or []] or 'none'}")
    typer.echo(f"Plugins/skills:   {init.get('plugins') or 'none'} / {init.get('skills') or 'none'}")
    typer.echo(f"Agents:           {init.get('agents') or 'none'}")
    typer.echo(f"Rate limits seen: {result.rate_limits or 'none'}")
    typer.echo(f"Saved transcript: {'YES: ' + ', '.join(map(str, transcripts)) if transcripts else 'none found under ' + str(claude_projects_dir())}")
    if result.text != SMOKE_REPLY or transcripts:
        raise typer.Exit(code=1)


# --- add (FR-7–FR-10, ARCHITECTURE §6.2) ------------------------------------------------------------


def _show_proposal(p, tz, urgent: bool = False) -> None:
    deadline = p.deadline_value(tz)
    if deadline is None:
        when = "-"
    elif isinstance(deadline, datetime):
        when = deadline.strftime("%Y-%m-%d %H:%M (%A)")
    else:
        when = deadline.strftime("%Y-%m-%d (%A)")
    typer.echo(f"Task:      {p.title}")
    if p.description:
        typer.echo(f"Details:   {p.description}")
    typer.echo(f"Category:  {p.category}")
    typer.echo(f"Priority:  {'high' if urgent else p.priority.value}")
    if urgent:
        typer.echo('Urgent:    yes (your text says "urgent"; it leads the morning plan)')
    typer.echo(f"Deadline:  {when}")
    typer.echo(f"Estimate:  {f'{p.estimated_minutes} min' if p.estimated_minutes else '-'}")
    if p.assumptions:
        typer.echo("Assumptions:")
        for line in p.assumptions:
            typer.echo(f"  - {line}")


@app.command()
def add(
    text: str = typer.Argument(..., help='The task in plain language, e.g. "buy milk tomorrow".'),
    yes: bool = typer.Option(False, "--yes", "-y", help="Save without asking (the parsed task is still printed)."),
) -> None:
    """Capture a task from plain language. Shows the parsed task and asks before saving."""
    data_dir = config.default_data_dir()
    try:
        start = startup_checks(data_dir)
    except (BillingCredentialError, ScopeError) as e:
        raise _fail([str(e)]) from None
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    prefs = start.prefs
    store = TaskStore(data_dir, prefs.tz)
    try:
        open_tasks, completed = store.load_open(), store.load_completed()
    except TaskStoreError as e:
        raise _fail(e.problems) from None
    snap = Snapshot(prefs, store.now(), UNAVAILABLE, open_tasks, completed)

    def ask(question: str) -> str:
        typer.echo(f"Question:  {question}")
        return typer.prompt("Answer (Enter to save without a deadline)", default="", show_default=False)

    with RunLog(data_dir, "add", prefs.tz) as log:
        try:
            outcome = asyncio.run(capture(text, snap, cwd=data_dir, answer=None if yes else ask, log=log))
        except runner.AgentFailure as e:
            log.event("capture_failed", status=e.kind.value, **runner.failure_fields(e))
            raise _fail([f"couldn't capture the task: {e.kind.value}. Nothing was saved."]) from None
        log.event("task_proposed", count=len(outcome.turns), attempt=len(outcome.error_paths) + 1)
        urgent = is_urgent(text)  # PRD §12.7 Q13: code decides from your own words, never Claude
        typer.echo("")
        _show_proposal(outcome.proposal, prefs.tz, urgent)
        if outcome.deadline_dropped:
            typer.echo(f"Note:      saved without a deadline (unanswered question: {outcome.question})")
        if not yes and not typer.confirm("Save?", default=True):
            log.event("task_not_saved")
            typer.echo("Not saved.")
            return
        try:
            with run_lock(data_dir):
                fields = outcome.proposal.task_fields(prefs.tz)
                if urgent:
                    fields |= {"urgent": True, "priority": Priority.high.value}
                task = store.add(fields)
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e), "Not saved."]) from None
        except TaskStoreError as e:
            log.error(e)
            raise _fail(e.problems) from None
        log.event("task_created", task_id=task.id)
        _refresh_after_task_change(data_dir, prefs, log)
    typer.echo(f"Saved as {task.id}.")


# --- ask (FR-19–FR-21, ARCHITECTURE §6.3) -------------------------------------------------------------


def _source_line(src: Source, tz) -> str:
    item = src.item
    if src.type == "event":
        if item.all_day:
            when = f"{item.start.isoformat()} all day"
        else:
            when = f"{item.start.astimezone(tz):%Y-%m-%d %H:%M}–{item.end.astimezone(tz):%H:%M}"
        return f"event  {when}  {' '.join(item.title.split())}"
    due = f", due {when_text(item.deadline, tz)}" if item.deadline else ""
    done = ", done" if item.status is TaskStatus.done else ""
    return f"task   {item.id}  {' '.join(item.title.split())} ({item.priority.value}{due}{done})"


_FIELD_NAMES = {"estimated_minutes": "estimate (min)"}


def _change_text(change: QueuedChange, open_tasks: list[Task], tz) -> str:
    def show(value) -> str:
        if value is None:
            return "(none)"
        return when_text(value, tz) if isinstance(value, (date, datetime)) else str(value)

    if change.action == "create":
        f = change.fields
        extra = ", ".join(f"{_FIELD_NAMES.get(k, k)} {show(v)}" for k, v in f.items() if k not in ("title",) and v is not None)
        return f"Add task: {' '.join(f['title'].split())} ({extra})"
    task = next((t for t in open_tasks if t.id == change.task_id), None)
    name = f"{change.task_id} {' '.join(task.title.split())}" if task else change.task_id
    if change.action == "complete":
        return f"Mark done: {name}"
    if change.action == "delete":
        return f"Delete: {name}"
    parts = []
    for k, v in change.fields.items():
        old = getattr(task, k, None) if task else None
        old = old.value if hasattr(old, "value") else old
        parts.append(f"{_FIELD_NAMES.get(k, k)} {show(old)} → {show(v)}")
    return f"Change {name}: " + "; ".join(parts)


@app.command("ask")
def ask_command(question: str = typer.Argument(..., help='Your question, e.g. "What is overdue?"')) -> None:
    """Ask about your day, tasks or free time. Any task change it proposes is applied only after you say y."""
    data_dir = config.default_data_dir()
    try:
        start = startup_checks(data_dir, tokens=google_tokens())
    except (BillingCredentialError, ScopeError) as e:
        raise _fail([str(e)]) from None
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    prefs = start.prefs
    now = datetime.now(prefs.tz)
    store = TaskStore(data_dir, prefs.tz, now=lambda: datetime.now(prefs.tz))
    with RunLog(data_dir, "ask", prefs.tz) as log:
        tasks_error = None
        open_tasks, completed = [], {}
        try:
            open_tasks, completed = store.load_open(), store.load_completed()
        except TaskStoreError as e:
            tasks_error = "tasks_unavailable"
            log.error(e)
        if start.calendar_available:
            cal = calendar_window(calendar_client(prefs, now.date()), now.date())
        else:
            cal = CalendarResult(available=False, error=start.calendar.value)
        log.event("calendar_loaded", ok=cal.available, count=len(cal.events), skipped=len(cal.skipped_calendars), **({"error_code": cal.error} if cal.error else {}))
        snap = Snapshot(prefs, now, cal, open_tasks, completed, tasks_error)
        try:
            outcome = asyncio.run(ask(question, snap, cwd=data_dir, log=log))
        except runner.AgentFailure as e:
            log.status = "failed"
            log.event("answer_failed", status=e.kind.value, **runner.failure_fields(e))
            raise _fail([f"couldn't answer: {e.kind.value}. Nothing was changed."]) from None
        log.event("answer_given", count=len(outcome.sources), attempt=len(outcome.error_paths) + 1)

        typer.echo(outcome.answer.answer)
        if outcome.sources:
            typer.echo("")
            typer.echo("Sources:")
            for src in outcome.sources:
                typer.echo(f"  {_source_line(src, prefs.tz)}")
        if outcome.data_gaps:
            typer.echo("")
            typer.echo("Data gaps:")
            for gap in outcome.data_gaps:
                typer.echo(f"  - {' '.join(gap.split())}")

        for change in outcome.changes:
            log.event("change_proposed", action=change.action, **({"task_id": change.task_id} if change.task_id else {}))
            typer.echo("")
            typer.echo(f"Proposed: {_change_text(change, open_tasks, prefs.tz)}")
            if not typer.confirm("Apply?", default=False):
                log.event("change_declined", action=change.action)
                typer.echo("Not applied.")
                continue
            try:
                with run_lock(data_dir):  # only for the write, like `add`
                    task = apply_change(store, change, prefs.categories)
            except RunLockedError as e:
                log.error(e)
                typer.echo(f"Not applied: {e}", err=True)
                continue
            except TaskStoreError as e:
                log.error(e)
                typer.echo("Not applied: " + "; ".join(e.problems), err=True)
                continue
            log.event("change_applied", action=change.action, task_id=task.id)
            _refresh_after_task_change(data_dir, prefs, log)
            typer.echo(f"Applied: {_describe(task, prefs.tz)}")


# --- run (FR-12–FR-18, ARCHITECTURE §6.1) -------------------------------------------------------------


def notifier() -> Notifier:
    """The notifier. Tests replace this with the fake."""
    return MacNotifier()


def calendar_client(prefs: Preferences, today: date) -> CalendarClient:
    """The calendar client, used only when the token's scopes were confirmed. Tests replace it."""
    return GoogleCalendarClient(prefs.calendars, prefs.tz, today, GoogleEventsPages(google_auth.load_credentials))


# --- auth google (ARCHITECTURE §11 step 2, S-2, S-10) -------------------------------------------------


def google_login(client_file: Path, scopes: list[str]):
    """The browser login. Tests replace this."""
    return google_auth.run_login(client_file, scopes)


@auth_app.command("google")
def auth_google(
    calendar_only: bool = typer.Option(False, "--calendar-only", help="Ask for read-only calendar access only, even with a jobs: block (the jobs step then won't run)."),
) -> None:
    """Sign in to Google (read-only) and keep the token in the Keychain.

    Asks for calendar.events.readonly, plus gmail.readonly and drive.file when preferences have a `jobs:`
    block (M18 step 5). Saves the token only if Google granted the calendar scope and nothing outside the request.
    """
    data_dir = config.default_data_dir()
    client_file = data_dir / google_auth.CLIENT_FILE
    if not client_file.is_file():
        raise _fail([f"no OAuth client file at {client_file}. Download the desktop client JSON from Google Cloud, save it there, then `chmod 600` it."])
    if client_file.stat().st_mode & 0o077:
        raise _fail([f"{client_file} can be read by other users; run `chmod 600 {client_file}` first."])
    prefs = None
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError:
        pass  # the login doesn't need preferences; it then asks for the calendar only and the log uses UTC
    if prefs is None and not calendar_only:
        typer.echo("WARN  preferences couldn't be read, so this login asks for calendar access only.")
    tz = prefs.tz if prefs else ZoneInfo("UTC")
    wanted = login_scopes(prefs, calendar_only)
    with RunLog(data_dir, "auth.google", tz) as log:
        try:
            creds = google_login(client_file, wanted)
            scopes = scopes_from_tokeninfo(google_auth.fetch_tokeninfo(creds.token))
        except Exception as e:  # noqa: BLE001 - the browser flow or Google failed; nothing is stored
            log.error(e)
            raise _fail([f"Google sign-in failed ({e.__class__.__name__}). Nothing was saved."]) from None
        if not scopes or not scopes <= set(wanted) or READONLY_SCOPE not in scopes:
            log.event("google_scope_refused", count=len(scopes or ()))
            granted = ", ".join(sorted(scopes or ())) or "(none readable)"
            raise _fail(
                [
                    f"Google granted {granted}; this login needs {short_scope(READONLY_SCOPE)} and nothing beyond {_scope_names(wanted)}. The token was NOT saved.",
                    "If calendar access was unticked, sign in again and tick it. If an extra scope was granted, remove the app at myaccount.google.com → "
                    "Security → Third-party apps with account access, fix the OAuth client's scopes, and sign in again.",
                ]
            )
        if not creds.refresh_token:
            log.event("google_no_refresh_token")
            raise _fail(["Google returned no refresh token, so the daily run couldn't stay signed in. Remove the app's access in your Google Account and sign in again."])
        signed_in = datetime.now(UTC)
        # `scopes` = what Google granted, so a refresh asks for exactly these (an unticked box isn't re-asked for)
        info = {**json.loads(creds.to_json()), "scopes": sorted(scopes), google_auth.SIGNED_IN_AT: signed_in.isoformat()}
        google_auth.save_token_info(info)
        log.event("google_connected", count=len(scopes))
    typer.echo(f"Connected. Granted scope(s): {_scope_names(scopes)} (nothing else).")
    missing = sorted(set(wanted) - scopes)
    if missing:
        typer.echo(f"WARN  {', '.join(short_scope(x) for x in missing)} not granted: the calendar works, the jobs step won't. "
                   "Run `assistant auth google` again and tick every box.")  # fmt: skip
    elif calendar_only and jobs_configured(prefs):
        typer.echo("Note  calendar access only (--calendar-only): the jobs step and backfill won't run until you sign in without it.")
    typer.echo(f'Token saved in the macOS Keychain (service "{google_auth.KEYCHAIN_SERVICE}").')
    expires = signed_in + timedelta(days=google_auth.LOGIN_DAYS)
    typer.echo(f"The app is in Testing, so this login ends {expires.astimezone(tz):%a %d %b %H:%M}; `assistant doctor` warns 2 days before.")


_GUARD_FAILURES = {
    BillingCredentialError: "billing_credential_set",
    ScopeError: "google_token_scope",
    RunLockedError: "another_run_in_progress",
}


def _show_diff(result: RunResult, tz) -> None:
    diff = result.diff
    if diff is None:
        return
    typer.echo("Reminder changes (dry run, nothing written):")
    rows = [("+", p.fire_at, p.title, p.kind.value) for p in diff.create]
    rows += [("~", p.fire_at, p.title, p.kind.value) for _, p in diff.update]
    for sign, when, title, kind in sorted(rows, key=lambda r: r[1]):
        typer.echo(f"  {sign} {when.astimezone(tz):%Y-%m-%d %H:%M}  {title}  [{kind}]")
    typer.echo(f"  - {len(diff.delete)} removed, {len(diff.kept)} kept (data missing), {len(diff.forget)} past dropped from state")


def _daily_jobs(start, data_dir: Path):
    """The jobs clients for the daily run: only when jobs are on and both jobs scopes were confirmed (step 7).
    Otherwise None; the jobs step then reports off, not connected or scopes missing, and Gmail isn't touched."""
    from assistant.flows.daily_run import JobsClients

    if not start.prefs.jobs.enabled or not start.jobs_scopes:
        return None
    gmail, sheets = jobs_clients(start.prefs, data_dir)
    return JobsClients(gmail, sheets)


def _daily(trigger: str, dry_run: bool) -> None:
    data_dir = config.default_data_dir()
    scheduled = trigger == "scheduled"

    def notify_failure(reason: str) -> None:
        if not scheduled:  # a manual run shows the error in the terminal
            return
        try:
            notifier().notify(NOTIFY_TITLE, failure_text(reason))
        except Exception:  # noqa: BLE001 - nothing else to tell; the log has the failure
            pass

    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        notify_failure("invalid_preferences")
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    with RunLog(data_dir, f"run.{trigger}", prefs.tz, dry_run=dry_run) as log:
        try:
            with startup_guard(data_dir, tokens=google_tokens()) as start:
                now = datetime.now(start.prefs.tz)
                calendar = calendar_client(start.prefs, now.date()) if start.calendar_available else None
                result = asyncio.run(
                    daily_run(
                        data_dir,
                        start.prefs,
                        now,
                        trigger=trigger,
                        dry_run=dry_run,
                        calendar=calendar,
                        calendar_error=start.calendar.value,
                        reminders=reminders_client(),
                        notifier=notifier(),
                        log=log,
                        notes=notes_client(),
                        jobs=_daily_jobs(start, data_dir),
                        jobs_scopes=start.jobs_scopes,
                        refresh=None if dry_run else (lambda p, n, scopes: refresh_schedule(data_dir, p, n, jobs_schedule(p, scopes), log)),
                    )
                )
        except tuple(_GUARD_FAILURES) as e:
            log.error(e)
            notify_failure(_GUARD_FAILURES[type(e)])
            raise _fail([str(e)]) from None
        except config.PreferencesError as e:
            log.error(e)
            notify_failure("invalid_preferences")
            raise _fail([f"preferences: {p}" for p in e.problems]) from None
        except runner.AgentFailure as e:
            log.status = "failed"
            log.error(e.kind.value, **runner.failure_fields(e))
            notify_failure(e.kind.value)
            raise _fail([f"the Claude step failed: {e.kind.value}. No brief or reminders were written; see the log."]) from None
    if result.skipped:
        typer.echo("Today's scheduled run already finished.")
        return
    typer.echo(result.markdown)
    if dry_run:
        _show_diff(result, prefs.tz)
    elif result.brief_path:
        typer.echo(f"Saved {BRIEFS_DIR}/{result.brief_path.name}.")


@run_app.command("now")
def run_now(dry_run: bool = typer.Option(False, "--dry-run", help="Plan and print everything; write nothing but the log.")) -> None:
    """Run the morning brief and reminders now (uses one Claude session)."""
    _daily("manual", dry_run)


def jobs_schedule(prefs: Preferences, scopes: bool) -> bool | None:
    """The 16:00 job check entry for `refresh_schedule` (2026-12-09): jobs off → False (removed); both scopes confirmed
    → True; jobs on but the scopes not confirmed this time (login expired, network or Keychain trouble) → None, which
    keeps the installed entry as it is. A temporary Google failure never removes the job check."""
    if not prefs.jobs.enabled:
        return False
    return True if scopes else None


def refresh_schedule(data_dir: Path, prefs: Preferences, now: datetime, jobs_on: bool | None, log: RunLog | None = None) -> bool:
    """M19 (FR-67): set the checks job's launchd entries from the open tasks (one per pending deadline check, plus
    16:00 when jobs are on). `jobs_on` None keeps the installed daily entry as it is (task commands don't call
    Google). Writes the plist only when the times change. True if it changed."""
    from assistant.flows.reminder_check import JOB_CHECK_AT, check_schedule
    from assistant.state import StateError, load_state

    tasks = TaskStore(data_dir, prefs.tz).load_open()
    try:
        sent = load_state(data_dir).deadline_sent
    except StateError:
        sent = {}
    if jobs_on is None:
        try:
            installed = schedule.installed_entries(schedule_home()) or ()
        except Exception:  # noqa: BLE001
            installed = ()
        jobs_on = (JOB_CHECK_AT.hour, JOB_CHECK_AT.minute) in installed
    plan = check_schedule(tasks, prefs, now, jobs_on=jobs_on, sent=sent)
    changed = schedule.refresh_checks(plan.times, plan.daily, data_dir, schedule_home())
    if log and changed:
        log.event("schedule_installed", kind="checks", count=len(plan.times) + (1 if plan.daily else 0))
    return changed


def _refresh_after_task_change(data_dir: Path, prefs: Preferences, log: RunLog | None) -> None:
    """After a task write (FR-67): best effort; the next run or check catches up if it fails."""
    try:
        refresh_schedule(data_dir, prefs, datetime.now(prefs.tz), None, log)
    except Exception as e:  # noqa: BLE001
        if log:
            log.event("schedule_refresh_failed", error_code=e.__class__.__name__)


@schedule_app.command("install")
def schedule_install() -> None:
    """Write the launchd job for morning_brief.time and (re)load it. Re-run after changing the time."""
    data_dir = config.default_data_dir()
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    with RunLog(data_dir, "schedule.install", prefs.tz) as log:
        try:
            path = schedule.install(prefs.morning_brief.time, data_dir, schedule_home())
            log.event("schedule_installed", kind="daily")
            jobs_on = jobs_schedule(prefs, startup_checks(data_dir, tokens=google_tokens()).jobs_scopes) if prefs.jobs.enabled else False
            refresh_schedule(data_dir, prefs, datetime.now(prefs.tz), jobs_on, log)
            entries = schedule.installed_entries(schedule_home()) or ()
        except (schedule.ScheduleError, OSError, subprocess.TimeoutExpired, TaskStoreError) as e:
            log.error(e)
            raise _fail([str(e) if not isinstance(e, TaskStoreError) else "; ".join(e.problems)]) from None
        except (BillingCredentialError, ScopeError) as e:
            log.error(e)
            raise _fail([str(e)]) from None
    typer.echo(f"Installed {path}.")
    typer.echo(f"launchd will run `assistant run scheduled` every day at {prefs.morning_brief.time:%H:%M} (at the next wake if the Mac is asleep then).")
    dated = [e for e in entries if len(e) == 4]
    daily = [e for e in entries if len(e) == 2]
    if entries:
        typer.echo(f"Checks job: {len(dated)} reminder-time check(s) in the next 7 days" + (", plus the 16:00 job check" if daily else "")
                   + " (`assistant check scheduled`, no AI). Each run and task change updates it.")  # fmt: skip
    else:
        typer.echo("No reminder-time checks pending; no checks job is installed (each run and task change adds them).")


@schedule_app.command("uninstall")
def schedule_uninstall() -> None:
    """Stop both jobs: unload them from launchd and delete their plists (kill switch step 1, S-20).

    The kill switch never depends on preferences or the log: it acts first, then logs the outcome if it can.
    Each job is removed even if the other one fails.
    """
    outcomes: dict[str, tuple[bool, Exception | None]] = {}
    for kind, label in (("daily", schedule.LABEL), ("checks", schedule.CHECKS_LABEL)):
        try:
            outcomes[kind] = (schedule.uninstall(schedule_home(), label=label), None)
        except (OSError, subprocess.TimeoutExpired) as e:
            outcomes[kind] = (False, e)
    _log_uninstall(outcomes)
    failed = [kind for kind, (_, e) in outcomes.items() if e is not None]
    for kind, (removed, e) in outcomes.items():
        what = "morning brief" if kind == "daily" else "reminder checks"
        if e is None:
            typer.echo(f"Removed the {what} job; it won't run on its own." if removed else f"No {what} job was installed.")
    if failed:
        raise _fail([f"couldn't remove the {kind} job ({outcomes[kind][1].__class__.__name__})" for kind in failed]) from None


def _log_uninstall(outcomes: dict[str, tuple[bool, Exception | None]]) -> None:
    """Best effort: a log line for `schedule uninstall`, in the preferences' time zone (UTC if they're invalid)."""
    data_dir = config.default_data_dir()
    try:
        tz = config.load_preferences(data_dir / config.PREFERENCES_FILE).tz
    except config.PreferencesError:
        tz = ZoneInfo("UTC")
    try:
        with RunLog(data_dir, "schedule.uninstall", tz) as log:
            for kind, (removed, error) in outcomes.items():
                if error is not None:
                    log.error(error, kind=kind)
                else:
                    log.event("schedule_uninstalled" if removed else "schedule_not_installed", kind=kind)
    except OSError:
        pass  # the schedule is already handled; a log that can't be written doesn't change that


@run_app.command("scheduled")
def run_scheduled() -> None:
    """The run launchd starts at the brief time. Runs at most once a day."""
    _daily("scheduled", False)


# --- check urgent and inbox accept-removals (FR-41, PRD §12.7 Q2; no AI) -----------------------------


@check_app.command("scheduled")
def check_scheduled_command() -> None:
    """The reminder-time checks (M19, FR-67, FR-69; no AI, no calendar). launchd runs it at each pending check time:
    deadline reminders only for tasks still open, and the 16:00 job check when jobs are on. It never reloads its own job."""
    from assistant.flows.reminder_check import check_deadlines, check_jobs, job_check_due

    data_dir = config.default_data_dir()
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    with RunLog(data_dir, "check.scheduled", prefs.tz) as log:
        try:
            with startup_guard(data_dir, tokens=google_tokens() if prefs.jobs.enabled else None) as start:
                now = datetime.now(start.prefs.tz)
                clock = lambda: datetime.now(start.prefs.tz)  # noqa: E731
                result = check_deadlines(data_dir, start.prefs, now, reminders=reminders_client(), notes=notes_client(), log=log, clock=clock)
                jobs = None
                if start.prefs.jobs.enabled and not start.jobs_scopes and job_check_due(now, start.prefs):
                    log.event("job_check", status="scopes_missing")  # skipped today; counts only (2026-12-09)
                if start.prefs.jobs.enabled and start.jobs_scopes and job_check_due(now, start.prefs):
                    jobs = check_jobs(data_dir, start.prefs, now, sheets=sheets_client(data_dir), reminders=reminders_client(), log=log, clock=clock)
                # No schedule refresh here (2026-12-04): reloading the checks job from inside it stops this process
                # before the reload, leaving the job unloaded. Its own past entry needs no reload (a dated entry next
                # fires a year later); the next daily run, task command or `schedule install` sets the schedule.
        except RunLockedError as e:
            log.event("reminder_check", status="locked")
            typer.echo(f"Skipped: {e}")
            return
        except tuple(_GUARD_FAILURES) as e:
            log.error(e)
            raise _fail([str(e)]) from None
        except config.PreferencesError as e:
            log.error(e)
            raise _fail([f"preferences: {p}" for p in e.problems]) from None
        if jobs is not None and jobs.status not in ("ok", "skipped"):
            log.status = "partial"
    typer.echo(f"Reminder check: {len(result.sent)} sent, {result.skipped_done} done before their time, {len(result.completed)} task(s) done (line removed)"
               + (f"; job check: {len(jobs.sent)} sent" if jobs is not None else "") + ".")  # fmt: skip
    if result.status in ("blocked", "failed"):
        raise _fail([f"the check didn't run: {result.reason}. Nothing was sent or completed; the next check or run tries again."])


@check_app.command("urgent")
def check_urgent_command() -> None:
    """Retired by M19 (2026-12-01): the 11:00/15:00 urgent re-checks are gone; `check scheduled` replaces them.
    Does nothing, so a leftover launchd job can't remind anything; `assistant schedule install` removes it."""
    typer.echo("`check urgent` was retired on 2026-12-01: deadlines are checked at their own time by `check scheduled`. "
               "Run `assistant schedule install` to replace the old checks job.")  # fmt: skip


@inbox_app.command("accept-removals")
def inbox_accept_removals(yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation.")) -> None:
    """Complete the tasks whose lines the mass-removal guard held back (PRD §12.7 Q2).

    Reads the notes again first: lines that came back stay open; only lines still gone are completed.
    """
    data_dir = config.default_data_dir()
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    with RunLog(data_dir, "inbox.accept_removals", prefs.tz) as log:
        try:
            with run_lock(data_dir):
                plan = plan_accept(data_dir, prefs, reminders=reminders_client(), notes=notes_client(), log=log)
                if not isinstance(plan, AcceptPlan):
                    log.event("removals_not_accepted", status=plan)
                    if plan == "nothing_held":
                        typer.echo("No removals are held back.")
                        return
                    raise _fail([f"can't accept removals now: {plan}. Nothing was changed."])
                if plan.back:
                    typer.echo(f"{len(plan.back)} held line(s) are back in Notes; their tasks stay open.")
                for t in plan.complete:
                    typer.echo(f"  {_describe(t, prefs.tz)}")
                if plan.complete and not yes and not typer.confirm(f"Complete {len(plan.complete)} task(s)?", default=False):
                    log.event("removals_not_accepted", status="declined")
                    typer.echo("Nothing changed.")
                    return
                applied = accept_removals(data_dir, prefs, plan, datetime.now(prefs.tz), reminders=reminders_client(), log=log)
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e)]) from None
        except (TaskStoreError, OSError) as e:
            log.error(e)
            raise _fail([f"tasks.json couldn't be written ({e.__class__.__name__}); nothing was changed"]) from None
    typer.echo(f"Done: {len(plan.complete)} task(s) completed.")
    if plan.blocked_reminders:
        typer.echo(f"Reminders can't be used now ({plan.blocked_reminders}); the next daily run removes their reminders.")
    elif applied and applied.error:
        raise _fail([f"a Reminders delete failed ({applied.error}); the next daily run tries again"])


# --- jobs status (ARCHITECTURE §14.1, M18 step 7): counts only, local, no Google call ----------------------


@jobs_app.command("status")
def jobs_status() -> None:
    """Counts only, from preferences and data/jobs.json: no Google call, no email or sheet text."""
    from collections import Counter

    from assistant.jobs.store import KEEP_PROCESSED, JobsStateError, load_jobs

    data_dir = config.default_data_dir()
    try:
        prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    try:
        jobs = load_jobs(data_dir)
    except JobsStateError as e:
        raise _fail([f"jobs.json: {p}" for p in e.problems]) from None
    j = prefs.jobs
    typer.echo(f"Jobs:           {'on' if j.enabled else 'off'}{'' if jobs_configured(prefs) else ' (no jobs: block in preferences)'}")
    typer.echo(f"Sheet:          {'set up' if jobs.spreadsheet_id else 'not set up (run `assistant jobs setup`)'}")
    typer.echo(f"Last read:      {_last_read_text(jobs.last_read, prefs.tz)}")
    typer.echo(f"Backfill:       {('done ' + _last_read_text(jobs.backfilled_at, prefs.tz)) if jobs.backfilled_at else 'not done'}")
    typer.echo(f"Emails handled: {len(jobs.processed)} remembered (each kept {KEEP_PROCESSED.days} days)")
    tabs = Counter(r.tab.value for r in jobs.rows.values())
    origins = Counter(r.origin.value for r in jobs.rows.values())
    typer.echo(f"Rows:           {tabs.get('applications', 0)} applications, {tabs.get('direct', 0)} direct emails "
               f"({', '.join(f'{n} {o}' for o, n in sorted(origins.items())) or 'none yet'})")  # fmt: skip
    typer.echo(f"Exclusions:     {len(j.exclude.sender_domains)} sender domain(s), {len(j.exclude.subject_phrases)} subject phrase(s)")


# --- jobs setup (PRD FR-51, FR-62, ARCHITECTURE §14.12, M18 step 6) ----------------------------------------


def sheets_client(data_dir: Path):
    """The real job sheet client, with the tab IDs from jobs.json. Tests replace this."""
    from assistant.integrations.sheets import GoogleSheetsClient
    from assistant.jobs.store import JobsStateError, load_jobs

    try:
        tabs = load_jobs(data_dir).tabs
    except JobsStateError:
        tabs = {}
    return GoogleSheetsClient(google_auth.load_credentials, tabs)


SHEET_URL = "https://docs.google.com/spreadsheets/d/{}/edit"


@jobs_app.command("setup")
def jobs_setup(
    new: bool = typer.Option(False, "--new", help="Create a new sheet even though one is set up (asks first; the old one is left as it is)."),
    upgrade: bool = typer.Option(False, "--upgrade", help="Add the columns your sheet lacks (Email subject, Email status) and the new dropdowns (asks first)."),
) -> None:
    """Create the job tracker sheet in your Drive (FR-51), or add new columns to it (--upgrade, M19). Never deletes,
    trashes or changes another file."""
    from assistant.integrations.sheets import SheetCreateIncomplete, SheetsError
    from assistant.jobs.store import JobsStateError, load_jobs, save_jobs

    data_dir = config.default_data_dir()
    try:
        start = startup_checks(data_dir, tokens=google_tokens())
    except (BillingCredentialError, ScopeError) as e:
        raise _fail([str(e)]) from None
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    prefs = start.prefs
    if not start.jobs_scopes:
        raise _fail(["The Google login doesn't include Gmail and Drive access (gmail.readonly, drive.file); run `assistant auth google` "
                     "and tick every box. Nothing was created."])  # fmt: skip
    if new and upgrade:
        raise _fail(["Use --new or --upgrade, not both. Nothing was changed."])
    if not interactive():
        raise _fail(["`jobs setup` runs in a terminal only. Nothing was created."])
    try:
        jobs = load_jobs(data_dir)
    except JobsStateError as e:
        raise _fail([f"jobs.json: {p}" for p in e.problems]) from None
    if upgrade:
        _jobs_upgrade(data_dir, prefs, jobs)
        return
    if jobs.spreadsheet_id is not None:
        if not new:
            raise _fail([f"A job sheet is already set up: {SHEET_URL.format(jobs.spreadsheet_id)}",
                         "Run `assistant jobs setup --new` to create another (the old one is left as it is). Nothing was created."])  # fmt: skip
        if not typer.confirm("Create a new sheet? The old one is left as it is.", default=False):
            typer.echo("Nothing was created.")
            return
    with RunLog(data_dir, "jobs.setup", prefs.tz) as log:
        try:
            with run_lock(data_dir):
                try:
                    made = sheets_client(data_dir).create(prefs.timezone)
                except SheetCreateIncomplete as e:
                    log.event("jobs_setup", status="incomplete")
                    raise _fail([f"The sheet was created but its dropdowns or green rule couldn't be added: {SHEET_URL.format(e.spreadsheet_id)}",
                                 "Delete it in Drive and run `assistant jobs setup` again. Nothing was saved in jobs.json."]) from None  # fmt: skip
                except SheetsError as e:
                    log.error(e)
                    raise _fail([f"The sheet couldn't be created ({e}). Nothing was saved."]) from None
                jobs = load_jobs(data_dir)
                jobs.spreadsheet_id, jobs.tabs = made.spreadsheet_id, made.tabs
                save_jobs(data_dir, type(jobs).model_validate(jobs.model_dump()))
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e), "Nothing was created."]) from None
        log.event("jobs_setup", status="new" if new else "created")
    typer.echo(f"Created the job tracker sheet: {SHEET_URL.format(made.spreadsheet_id)}")
    typer.echo("Saved its ID in data/jobs.json. Jobs stay off until you turn them on (M18 step 7).")


def _jobs_upgrade(data_dir: Path, prefs: Preferences, jobs) -> None:
    """Add the optional columns the stored sheet lacks, asked first: Email subject (M19 step 2, PRD FR-70) and
    Email status with the new My action dropdowns (FR-57b, 2026-12-09)."""
    from assistant.integrations.sheets import EMAIL_STATUS, SheetsError, SheetStatus

    if jobs.spreadsheet_id is None:
        raise _fail(["No job sheet is set up yet; run `assistant jobs setup` (a new sheet already has every column). Nothing was changed."])
    client = sheets_client(data_dir)
    try:
        status = client.status(jobs.spreadsheet_id)
        if status is not SheetStatus.ok:
            raise _fail([f"The sheet can't be used ({status.value}). Nothing was changed."])
        missing = client.missing_columns(jobs.spreadsheet_id)
    except SheetsError as e:
        raise _fail([f"The sheet couldn't be checked ({e}). Nothing was changed."]) from None
    if not missing:
        typer.echo("The sheet already has every column (Email subject, Email status). Nothing was changed.")
        return
    what = {"Email subject": "the Email subject column (Applications)",
            EMAIL_STATUS: "the Email status column (Direct emails: Action needed / Replied / Ignored, green while Action needed) and the new My action dropdowns (In progress / Done, plus Ignore on Direct emails)"}  # fmt: skip
    if not typer.confirm(f"Add {' and '.join(what[m] for m in missing)} to your job sheet?", default=False):
        typer.echo("Nothing was changed.")
        return
    with RunLog(data_dir, "jobs.setup", prefs.tz) as log:
        try:
            with run_lock(data_dir):
                added = client.upgrade(jobs.spreadsheet_id)
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e), "Nothing was changed."]) from None
        except SheetsError as e:
            code = str(e)
            log.event("jobs_setup", status="upgrade_failed", error_code=code.split(":")[0])
            if code.startswith("formatting_failed:"):
                raise _fail([f"The {code.split(':', 1)[1]} header was added, but its formatting (bold, dropdowns, green) couldn't be set; "
                             "the column works anyway. Run `assistant jobs setup --upgrade` again for any column still missing."]) from None  # fmt: skip
            raise _fail([f"The column couldn't be added ({code}). Nothing more was changed."]) from None
        log.event("jobs_setup", status="upgraded" if added else "already_upgraded", count=len(added))
    for name in added:
        typer.echo(f"Added {what[name]}.")
    if EMAIL_STATUS in added:
        typer.echo("On the next run, Direct email rows get a status: My action Done → Replied, Ignore → Ignored, anything else → Action needed.")
    if not added:
        typer.echo("The sheet already has every column. Nothing was changed.")


# --- jobs backfill (PRD FR-60, ARCHITECTURE §14.5, M18 step 4) --------------------------------------------


def interactive() -> bool:
    """A terminal that can answer a question (`jobs setup`, `jobs backfill`; tests patch this)."""
    import sys

    return sys.stdin.isatty()


def backfill_now(tz) -> datetime:
    return datetime.now(tz)  # tests patch this


def gmail_client():
    """The real read-only Gmail client (step 7). Tests replace this."""
    from assistant.integrations.gmail import GoogleGmailClient

    return GoogleGmailClient(google_auth.load_credentials)


def jobs_clients(prefs: Preferences, data_dir: Path):
    """(Gmail, Sheets) clients (M18 step 7). Callers check the jobs scopes first; tests patch this."""
    return gmail_client(), sheets_client(data_dir)


_COUNT_NAMES = (("applications", "applications"), ("rejections", "rejections"), ("closures", "closures"), ("actions", "action requests"),
                ("interviews", "interviews"), ("checks", "rows to check"), ("direct", "direct emails"), ("direct_updates", "direct updates"),
                ("suspicious", "suspicious"), ("duplicates", "duplicates"), ("final_ignored", "about a final row"), ("not_understood", "not understood (added as rows to review)"))  # fmt: skip


@jobs_app.command("backfill")
def jobs_backfill(
    months: int | None = typer.Option(None, "--months", min=1, max=2, help="1 or 2 calendar months back (default: jobs.backfill.months)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Counts only: reads Gmail IDs and headers, never email text, and writes nothing."),
) -> None:
    """Fill the job sheet from the last 1 or 2 months of Gmail, once (FR-60). Asks before reading."""
    from assistant.jobs.backfill import BackfillRefused, count_window, run_backfill
    from assistant.jobs.backfill import dry_run as backfill_dry_run
    from assistant.jobs.session import make_classifier
    from assistant.jobs.store import JobsStateError, load_jobs
    from assistant.integrations.gmail import GmailError

    data_dir = config.default_data_dir()
    try:
        start = startup_checks(data_dir, tokens=google_tokens())
    except (BillingCredentialError, ScopeError) as e:
        raise _fail([str(e)]) from None
    except config.PreferencesError as e:
        raise _fail([f"preferences: {p}" for p in e.problems]) from None
    prefs = start.prefs
    n = months or prefs.jobs.backfill.months
    if not start.jobs_scopes:
        raise _fail(["The Google login doesn't include Gmail and Drive access (gmail.readonly, drive.file); run `assistant auth google` "
                     "and tick every box. Nothing was read."])  # fmt: skip
    clients = jobs_clients(prefs, data_dir)
    if clients is None:
        raise _fail(["Gmail and the job sheet aren't connected yet (M18 steps 5-7). Nothing was read."])
    gmail, sheets = clients
    now = backfill_now(prefs.tz)
    try:
        jobs = load_jobs(data_dir)
    except JobsStateError as e:
        raise _fail([f"jobs.json: {p}" for p in e.problems]) from None
    with RunLog(data_dir, "jobs.backfill", prefs.tz, dry_run=dry_run) as log:
        if dry_run:
            try:
                counts = backfill_dry_run(data_dir, prefs, now, gmail)
            except GmailError as e:
                log.error(e)
                raise _fail([f"Gmail couldn't be read ({e.__class__.__name__}). Nothing was written."]) from None
            for c in counts:
                log.event("jobs_backfill", status="dry_run", months=c.months, emails=c.matching, excluded=c.excluded, sessions=c.sessions)
                typer.echo(f"{c.months} month(s): {c.matching} email(s) to read in {c.sessions} Claude session(s); {c.excluded} excluded by sender or subject; "
                           f"a job-word filter would leave {c.with_words} (information only).")  # fmt: skip
            if jobs.backfilled_at is not None:
                typer.echo("The backfill has already been done; a real run would be refused.")
            typer.echo("Dry run: no email text was read and nothing was written.")
            return
        if jobs.backfilled_at is not None:
            raise _fail(["The backfill has already been done. Nothing was read."])
        if not interactive():
            raise _fail(["The backfill asks before reading; run it in a terminal. Nothing was read."])
        cache: dict = {}
        try:
            c = count_window(gmail, prefs, now, n, set(jobs.processed), cache)
        except GmailError as e:
            log.error(e)
            raise _fail([f"Gmail couldn't be read ({e.__class__.__name__}). Nothing was written."]) from None
        typer.echo(f"{n} month(s): {c.excluded} email(s) excluded by sender or subject (never read).")
        if c.matching and not typer.confirm(f"Read {c.matching} emails in {c.sessions} Claude sessions?", default=False):
            log.event("jobs_backfill", status="declined", months=n)
            typer.echo("Nothing was read.")
            return
        classify = make_classifier(prefs, now, cwd=data_dir, log=log)

        def progress(r) -> None:
            typer.echo(f"  saved: {r.sessions} session(s), {r.emails} email(s); {r.left} left")

        try:
            with run_lock(data_dir):
                result = asyncio.run(run_backfill(data_dir, prefs, now, gmail=gmail, sheets=sheets, classify=classify, months=n, log=log, cache=cache, progress=progress))
        except RunLockedError as e:
            log.error(e)
            raise _fail([str(e), "Nothing was read."]) from None
        except BackfillRefused as e:
            raise _fail([f"{e}. Nothing was read."]) from None
        if not result.done:
            log.status = "partial"  # fix 2026-11-30: a backfill that stops early isn't `ok`
    counts = ", ".join(f"{label} {getattr(result.counts, name)}" for name, label in _COUNT_NAMES if getattr(result.counts, name))
    typer.echo(f"{result.emails} email(s) read and saved in {result.sessions} Claude session(s). " + (counts or "No rows changed."))
    if result.done:
        note = f" ({result.reason.value})" if result.reason else ""
        typer.echo(f"Backfill done{note}. Reminders: none written now; the next daily run adds them for requests from the last {prefs.jobs.backfill.reminder_days} days.")
        return
    reason = (result.reason.value if result.reason else "stopped") + (f" ({result.failure})" if result.failure else "")
    unsaved = f" {result.unsaved} email(s) were fetched but not saved; they're read again next time." if result.unsaved else ""
    raise _fail([f"Backfill stopped: {reason}. What was read is saved;{unsaved} {result.left} email(s) left. Run `assistant jobs backfill` again to continue."])
