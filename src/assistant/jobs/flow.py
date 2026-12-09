"""The jobs step around the Claude session (ARCHITECTURE §14.4 steps 1–7). Plain code.

Step 2 (2026-11-25): `classify` is a parameter. Step 3 passes the real `jobs` session (tools, one
retry, the S-29 checks in its handler); tests pass scripted results. Writes, in order: the sheet
(once), then `jobs.json`. Reminders are only planned here; the daily run writes them.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from assistant.integrations.gmail import GmailClient, GmailError, MessageHeaders
from assistant.integrations.sheets import (
    COMMENT,
    COMPANY,
    JOB_ID,
    JOB_TITLE,
    ROW_ID,
    SENDER,
    STATUS,
    SUBJECT,
    SheetFull,
    SheetsClient,
    SheetsError,
    SheetStatus,
    Tab,
)
from assistant.jobs.clean import clean_text
from assistant.jobs.query import build_query, header_check, window_start
from assistant.jobs.rules import Checked, Counts, Email, Row, Rows, SheetLayoutError, Tracker, parse_sheet, sender_rules, unknown_actions
from assistant.jobs.store import JobsState, JobsStateError, RowOrigin, load_jobs, save_jobs
from assistant.logging_setup import RunLog
from assistant.planner import PlannedReminder
from assistant.schemas import Preferences

BATCH = 20  # emails per session (Q5)
MAX_SESSIONS = 5  # per daily run (Q5); the backfill has no overall cap, it runs in chunks of this size (step 4)
# Fixes after the backfill stopped twice on one batch (2026-11-30):
BATCH_CHARS = 40_000  # email text per session at most, well under the CLI's cap on one tool reply; a long email starts the next batch
MAX_RETRY_SESSIONS = 6  # failed retries per batch when it's split and retried (enough to isolate one bad email in 20); then review rows
RETRYABLE = frozenset({"no_proposal", "malformed_output", "step_limit"})  # never usage, login, overage, unsafe or API errors (S-8)


def size_batches(texts: list[tuple[MessageHeaders, str]], count: int = BATCH, chars: int = BATCH_CHARS) -> list[list[tuple[MessageHeaders, str]]]:
    """Consecutive batches, oldest first, each at most `count` emails and `chars` characters of text (an email
    longer than `chars` on its own still gets a batch of one)."""
    out: list[list[tuple[MessageHeaders, str]]] = []
    size = 0
    for item in texts:
        if not out or len(out[-1]) >= count or (out[-1] and size + len(item[1]) > chars):
            out.append([])
            size = 0
        out[-1].append(item)
        size += len(item[1])
    return out


class JobsSessionError(Exception):
    """The jobs session failed (usage, error, step limit). Batches done so far are still applied."""


Classifier = Callable[[list[Email], dict[str, Any]], Awaitable[dict[str, Checked]]]


class JobsReason(StrEnum):
    disabled = "jobs_disabled"
    not_set_up = "jobs_not_set_up"
    state_invalid = "jobs_state_invalid"
    sheet_trashed = SheetStatus.trashed.value
    sheet_missing = SheetStatus.not_found.value
    sheet_no_access = SheetStatus.no_access.value
    sheet_error = "sheet_error"
    sheet_layout = "sheet_layout"
    sheet_write_failed = "sheet_write_failed"
    sheet_full = "sheet_full"  # a tab has no empty rows left for the new rows (step 6 fix)
    sheet_rows_moved = "sheet_rows_moved"
    gmail_error = "gmail_error"
    dry_run = "jobs_dry_run"  # not read in a dry run (decided 2026-11-25): no Gmail, no session, no sheet
    not_connected = "jobs_not_connected"  # on, but no Gmail or sheet client yet (before M18 steps 6-7)
    scopes_missing = "jobs_scopes_missing"  # on, but the Google login lacks gmail.readonly or drive.file (step 5)
    session_failed = "jobs_session_failed"
    more_waiting = "jobs_more_waiting"  # not a failure: the rest is read next run


@dataclass
class JobsOutcome:
    status: str  # ok | partial | skipped
    reason: JobsReason | None = None
    counts: Counts = field(default_factory=Counts)
    rows: Rows | None = None
    jobs: JobsState | None = None
    reminders: list[PlannedReminder] = field(default_factory=list)
    unknown: list[Row] = field(default_factory=list)
    missing_columns: list[str] = field(default_factory=list)
    fetched: int = 0  # search hits not processed before
    excluded: int = 0  # dropped by the header check (never fetched in full)
    emails: int = 0  # read and saved: applied from a finished session, or a review row (fix 2026-11-30; was "fetched in full")
    fetched_text: int = 0  # text fetched in full this time; minus `emails` = fetched but not saved (read again next time)
    failure: str | None = None  # why the jobs session failed (FailureKind value), when it did
    sessions: int = 0
    more: bool = False
    left: int = 0  # kept (not excluded) emails not handled this time: waiting, or not reached after a failure
    retries: int = 0  # extra sessions run on halves of a failed batch (fix 3, 2026-11-30)
    window_moved: bool = False
    events: list[tuple[str, str]] = field(default_factory=list)  # (what happened, row_id), for the brief

    @property
    def failed(self) -> bool:
        """FR-62: the run ends partial. Mail left for the next run isn't a failure."""
        return self.status == "partial" and self.reason not in (None, JobsReason.more_waiting)


def rows_view(rows: Rows, jobs: JobsState | None = None, batch: list[Email] | None = None) -> dict[str, Any]:
    """`get_job_rows` (ARCHITECTURE §14.2): enough for Claude to say which row an email is about. With the
    batch, also `threads`: the Tab 2 row of each email's Gmail thread (`thread_row_ref` in get_job_emails)."""
    threads = {}
    for e in batch or []:
        rid = jobs.row_for_thread(e.thread_id) if jobs else None
        if rid and rows.by_id(rid) is not None:
            threads[e.email_id] = rid
    return {
        "threads": threads,
        "applications": [
            {"row_ref": r.row_id, "company": r.get(COMPANY), "job_title": r.get(JOB_TITLE), "job_id": r.get(JOB_ID), "status": r.get(STATUS)}
            for r in rows.tab(Tab.applications)
        ],
        "direct": [{"row_ref": r.row_id, "sender_name": r.get(SENDER), "subject": r.get(SUBJECT), "comment": r.get(COMMENT)} for r in rows.tab(Tab.direct)],
    }


def _readback_ok(sheets: SheetsClient, sid: str, rows: Rows) -> bool:
    """After the write: each existing row still holds its row ID at its row number, and every new row ID is there."""
    back = sheets.read(sid)
    for tab in Tab:
        header = back.header.get(tab, [])
        if ROW_ID not in header:
            return False
        i = header.index(ROW_ID)
        ids = [(r[i] if i < len(r) else "").strip() for r in back.rows.get(tab, [])]
        for row in rows.tab(tab):
            if row.sheet_row is not None:
                n = row.sheet_row - 2
                if n >= len(ids) or ids[n] != row.row_id:
                    return False
            elif row.row_id not in ids:
                return False
    return True


async def run_jobs(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    gmail: GmailClient,
    sheets: SheetsClient,
    classify: Classifier,
    log: RunLog | None = None,
    after: datetime | None = None,
    origin: RowOrigin = RowOrigin.run,
    header_cache: dict[str, MessageHeaders] | None = None,
) -> JobsOutcome:
    """One jobs step. `after` and `origin=backfill` are the backfill's window and rule (FR-60, step 4).
    Returns what the brief and the reminder planning need; logs counts only (S-30)."""
    out = await _run(data_dir, prefs, now, gmail=gmail, sheets=sheets, classify=classify, after=after, origin=origin, cache=header_cache)
    if log:
        c = out.counts
        log.event(
            "jobs", status=out.reason.value if out.reason else out.status, fetched=out.fetched, excluded=out.excluded, emails=out.emails,
            unsaved=out.fetched_text - out.emails, retries=out.retries, **({"error_code": out.failure} if out.failure else {}),
            sessions=out.sessions, rows_new=c.applications + c.direct + c.checks + c.reviews, rows_updated=c.rejections + c.closures + c.actions + c.direct_updates,
            not_understood=c.not_understood, reverted=c.reverted, final_ignored=c.final_ignored, suspicious=c.suspicious, unknown_actions=len(out.unknown),
            job_reminders=len(out.reminders), assigned=0 if out.rows is None else out.rows.assigned, more=out.more, window_moved=out.window_moved,
        )
    return out


async def _run(data_dir, prefs, now, *, gmail, sheets, classify, after, origin, cache) -> JobsOutcome:  # noqa: C901 - the steps in order
    jp, tz = prefs.jobs, prefs.tz
    today = now.astimezone(tz).date()
    backfill = origin is RowOrigin.backfill
    if not jp.enabled and not backfill:  # the backfill runs while jobs are off (step 4, choice A)
        return JobsOutcome("skipped", JobsReason.disabled)
    try:
        jobs = load_jobs(data_dir)
    except JobsStateError:
        return JobsOutcome("partial", JobsReason.state_invalid)
    if jobs.spreadsheet_id is None:
        return JobsOutcome("partial", JobsReason.not_set_up)
    sid = jobs.spreadsheet_id

    # 1–2. Preflight and the sheet
    try:
        status = sheets.status(sid)
        if status is not SheetStatus.ok:
            return JobsOutcome("partial", JobsReason(status.value))
        rows = parse_sheet(sheets.read(sid), jobs)
    except SheetsError:
        return JobsOutcome("partial", JobsReason.sheet_error)
    except SheetLayoutError as e:
        return JobsOutcome("partial", JobsReason.sheet_layout, missing_columns=e.missing)
    out = JobsOutcome("ok", rows=rows, jobs=jobs)

    # 3–4. Search, headers (the excluded check), then text for what's left, oldest first
    start = after if after is not None else window_start(jobs.last_read, now)
    try:
        refs = list({r.message_id: r for r in gmail.search(build_query(jp, start)) if r.message_id not in jobs.processed}.values())
        cache = {} if cache is None else cache  # the backfill's chunks share it: headers are fetched once
        for r in refs:
            if r.message_id not in cache:
                cache[r.message_id] = gmail.headers(r.message_id)
        heads: list[MessageHeaders] = [cache[r.message_id] for r in refs]
    except GmailError:
        return JobsOutcome("partial", JobsReason.gmail_error, rows=rows, jobs=jobs)
    out.fetched = len(refs)
    excluded = [h for h in heads if header_check(h, jp) is not None]
    keep = sorted((h for h in heads if header_check(h, jp) is None), key=lambda h: (h.date, h.message_id))
    take = keep[: BATCH * MAX_SESSIONS]  # the backfill too: one chunk, written before the next (step 4)
    out.excluded, out.more = len(excluded), len(take) < len(keep)
    try:
        texts = [(h, clean_text(gmail.text(h.message_id), jp.max_chars)) for h in take]
    except GmailError:
        return JobsOutcome("partial", JobsReason.gmail_error, rows=rows, jobs=jobs, fetched=out.fetched, excluded=out.excluded)
    out.fetched_text = len(texts)

    # 5–6. Sessions in batches (by count and size), then the rules
    tracker = Tracker(rows, jobs, tz, origin=origin, today=today, reminder_days=jp.backfill.reminder_days if backfill else None)
    if not backfill:
        tracker.revert_done()  # FR-57a: before the emails, so a new action request in this run wins
    handled = {h.message_id for h in excluded}

    def finish(items: list[tuple[MessageHeaders, str]], results: dict[str, Checked] | None) -> None:
        for i, (h, text) in enumerate(items):
            email = Email(f"e-{i + 1:03d}", h.message_id, h.thread_id, h, text)
            checked = None if results is None else results.get(email.email_id)
            if checked is None:
                tracker.review(email)  # handled, not offered again; a review row in Tab 2 (2026-11-30)
            else:
                tracker.apply(email, sender_rules(checked, email, jp))
            handled.add(h.message_id)
        out.emails += len(items)  # saved: applied, or a review row

    batches = size_batches(texts, BATCH, BATCH_CHARS)  # read at call time (tests change them)
    for n, first in enumerate(batches):
        if n >= MAX_SESSIONS:  # Q5: the rest waits for the next run (or the backfill's next chunk)
            out.more = True
            break
        queue, extra, stop = [first], 0, False
        while queue:  # a failed batch is split in half and retried, down to single emails (fix 3, 2026-11-30)
            items = queue.pop(0)
            retry = items is not first
            if retry and extra >= MAX_RETRY_SESSIONS:
                finish(items, None)  # the retry budget is spent: review rows, so the step moves on
                continue
            batch = [Email(f"e-{i + 1:03d}", h.message_id, h.thread_id, h, text) for i, (h, text) in enumerate(items)]
            out.retries += retry
            try:
                results = await classify(batch, rows_view(rows, jobs, batch))
            except JobsSessionError as e:
                kind = str(e) or None
                extra += retry and kind in RETRYABLE  # only failed retries use the budget
                if kind in RETRYABLE and len(items) > 1:
                    half = (len(items) + 1) // 2
                    queue[:0] = [items[:half], items[half:]]
                    continue
                if kind in RETRYABLE:  # one email that still fails on its own
                    finish(items, None)
                    continue
                out.status, out.reason, out.failure = "partial", JobsReason.session_failed, kind  # usage, login, ...: stop, never retried
                stop = True
                break
            out.sessions += 1
            finish(items, results)
        if stop:
            break
    out.counts, out.events = tracker.counts, tracker.events
    out.left = len(keep) - len(handled & {h.message_id for h in keep})

    # 6. One sheet write, read back, then jobs.json
    cells, appends = tracker.changes()
    if cells or appends:
        try:
            sheets.write(sid, cells, appends)
        except SheetFull:
            return JobsOutcome("partial", JobsReason.sheet_full, counts=tracker.counts, fetched=out.fetched, excluded=out.excluded, emails=0, fetched_text=out.fetched_text, sessions=out.sessions)
        except SheetsError:
            return JobsOutcome("partial", JobsReason.sheet_write_failed, counts=tracker.counts, fetched=out.fetched, excluded=out.excluded, emails=0, fetched_text=out.fetched_text, sessions=out.sessions)
        try:
            moved = not _readback_ok(sheets, sid, rows)
        except SheetsError:
            moved = True
        if moved:
            out.status, out.reason = "partial", out.reason or JobsReason.sheet_rows_moved
    for gid in handled:
        jobs.processed[gid] = today
    jobs.prune(today)
    if out.reason is None or out.reason is JobsReason.sheet_rows_moved:
        if not out.more and handled >= {r.message_id for r in refs}:
            jobs.last_read = max(jobs.last_read, now) if jobs.last_read else now  # never moves back
            out.window_moved = True
    if out.more and out.reason is None:
        out.reason = JobsReason.more_waiting
    save_jobs(data_dir, jobs)

    # 7. Reminders to plan and rows to flag
    out.reminders = []  # M19 (FR-69): job reminders come from the 16:00 job check, not the jobs step
    out.unknown = unknown_actions(rows, jobs)
    return out
