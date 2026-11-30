"""`jobs backfill` (PRD FR-60, ARCHITECTURE §14.5, M18 step 4). Plain code around `run_jobs`.

Build choices (approved 2026-11-29):
- A. Runs while `jobs.enabled: false`, so the sheet can be filled and checked before the daily step is on.
- B. Writes the sheet and `jobs.json` only, never Reminders: the next daily run plans the job reminders
  from the sheet (To do only on requests from the last `backfill.reminder_days` days, FR-60).
- C. "N months" is calendar months back from today, from local midnight.
- Chunks of `MAX_SESSIONS` sessions: each chunk is written to the sheet and `jobs.json` before the next,
  so a crash, Ctrl-C or usage limit keeps what's done; running again skips it (`processed`).
- Finishing sets `backfilled_at` (and `last_read`, never moved back); a second backfill is refused.

The dry run reads Gmail IDs and headers only, never text, and writes nothing.
"""

import calendar
import math
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from assistant.integrations.gmail import GmailClient, MessageHeaders
from assistant.integrations.sheets import SheetsClient
from assistant.jobs.flow import BATCH, Classifier, JobsOutcome, JobsReason, run_jobs
from assistant.jobs.query import build_query, header_check, query_with_words
from assistant.jobs.rules import Counts
from assistant.jobs.store import RowOrigin, load_jobs, save_jobs
from assistant.logging_setup import RunLog
from assistant.schemas import Preferences

DRY_RUN_MONTHS = (2, 1)  # FR-60, Q11: the dry run always shows both


def backfill_start(now: datetime, months: int, tz: ZoneInfo) -> datetime:
    """Local midnight on the same day `months` calendar months back (the day clamped to that month's length)."""
    local = now.astimezone(tz).date()
    y, m = divmod(local.year * 12 + local.month - 1 - months, 12)
    day = min(local.day, calendar.monthrange(y, m + 1)[1])
    return datetime.combine(local.replace(year=y, month=m + 1, day=day), time(0), tzinfo=tz)


@dataclass(frozen=True)
class WindowCount:
    months: int
    matching: int  # not processed before and passing the header check: read in full by the real run
    excluded: int  # dropped by the header check (never read)
    with_words: int  # of `matching`, how many a job-word filter would leave (information only, Q4)

    @property
    def sessions(self) -> int:
        return math.ceil(self.matching / BATCH)


def count_window(gmail: GmailClient, prefs: Preferences, now: datetime, months: int, processed: set[str],
                 cache: dict[str, MessageHeaders] | None = None) -> WindowCount:  # fmt: skip
    """IDs and headers only (`messages.list` and metadata `get`); never a message's text."""
    jp = prefs.jobs
    start = backfill_start(now, months, prefs.tz)
    cache = {} if cache is None else cache
    ids = list(dict.fromkeys(r.message_id for r in gmail.search(build_query(jp, start)) if r.message_id not in processed))
    for gid in ids:
        if gid not in cache:
            cache[gid] = gmail.headers(gid)
    keep = {gid for gid in ids if header_check(cache[gid], jp) is None}
    words = {r.message_id for r in gmail.search(query_with_words(jp, start))} & keep
    return WindowCount(months, len(keep), len(ids) - len(keep), len(words))


def dry_run(data_dir: Path, prefs: Preferences, now: datetime, gmail: GmailClient) -> list[WindowCount]:
    """FR-60 `--dry-run`: counts for 2 and 1 months. Reads `jobs.json` (what's done) and writes nothing."""
    processed = set(load_jobs(data_dir).processed)
    cache: dict[str, MessageHeaders] = {}
    return [count_window(gmail, prefs, now, n, processed, cache) for n in DRY_RUN_MONTHS]


class BackfillRefused(Exception):
    pass


@dataclass
class BackfillResult:
    months: int
    chunks: int = 0
    sessions: int = 0
    emails: int = 0  # read and saved (in sessions that finished)
    unsaved: int = 0  # fetched but not saved (a session failed); read again next time
    excluded: int = 0
    left: int = 0
    counts: Counts = field(default_factory=Counts)
    reason: JobsReason | None = None  # why it stopped early (None when done)
    failure: str | None = None  # the session failure kind, when a session failed
    done: bool = False


def _add(total: Counts, more: Counts) -> None:
    for f in fields(Counts):
        setattr(total, f.name, getattr(total, f.name) + getattr(more, f.name))


async def run_backfill(
    data_dir: Path,
    prefs: Preferences,
    now: datetime,
    *,
    gmail: GmailClient,
    sheets: SheetsClient,
    classify: Classifier,
    months: int,
    log: RunLog | None = None,
    cache: dict[str, MessageHeaders] | None = None,
    progress: Callable[[BackfillResult], None] | None = None,
) -> BackfillResult:
    """The real backfill, chunk by chunk. The caller has asked first and holds the run lock."""
    if load_jobs(data_dir).backfilled_at is not None:
        raise BackfillRefused("the backfill has already been done")
    start = backfill_start(now, months, prefs.tz)
    cache = {} if cache is None else cache
    result = BackfillResult(months)
    while True:
        out: JobsOutcome = await run_jobs(data_dir, prefs, now, gmail=gmail, sheets=sheets, classify=classify, log=log, after=start,
                                          origin=RowOrigin.backfill, header_cache=cache)  # fmt: skip
        result.chunks += 1
        result.sessions += out.sessions
        result.emails += out.emails
        result.unsaved += out.fetched_text - out.emails
        result.failure = out.failure or result.failure
        result.excluded += out.excluded
        result.left = out.left
        _add(result.counts, out.counts)
        if out.reason is JobsReason.more_waiting and out.sessions:
            if progress:
                progress(result)
            continue
        result.done = out.window_moved and not out.left  # also with sheet_rows_moved: written, but say so
        result.reason = out.reason
        break
    if result.done:
        jobs = load_jobs(data_dir)
        jobs.backfilled_at = now
        save_jobs(data_dir, jobs)
    if log:
        c = result.counts
        log.event("jobs_backfill", status="done" if result.done else (result.reason.value if result.reason else "stopped"), months=months,
                  chunks=result.chunks, sessions=result.sessions, emails=result.emails, unsaved=result.unsaved, excluded=result.excluded, left=result.left,
                  **({"error_code": result.failure} if result.failure else {}),
                  rows_new=c.applications + c.direct + c.checks + c.reviews, rows_updated=c.rejections + c.closures + c.actions + c.direct_updates,
                  not_understood=c.not_understood)  # fmt: skip
    return result
