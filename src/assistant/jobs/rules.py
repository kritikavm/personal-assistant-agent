"""Job tracker rules (PRD FR-50–FR-57, Q7, Q8, Q10, Q11, Q13, Q14; S-29). Plain code, no Claude.

Claude proposes one result per email (`JobResult`); `check_results` validates them (S-29); the code rules
after Claude (FR-50a) run; then `Tracker` applies each result to the rows read from the sheet and
collects the only writes the agent may make: its own columns, and My action only cleared to blank (FR-57b).
"""

import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from pydantic import StringConstraints, TypeAdapter, ValidationError

from assistant.inbox import wording_problem
from assistant.integrations.sheets import (
    COMMENT,
    COMPANY,
    DATE_APPLIED,
    DATE_RECEIVED,
    EMAIL_STATUS,
    EMAIL_SUBJECT,
    HEADERS,
    JOB_ID,
    OPTIONAL_HEADERS,
    JOB_TITLE,
    MY_ACTION,
    ROW_ID,
    SENDER,
    STATUS,
    SUBJECT,
    CellWrite,
    RowAppend,
    SheetRead,
    Tab,
)
from assistant.jobs.query import is_alert_sender, is_platform_sender
from assistant.jobs.store import ROW_ID_RE, JobRow, JobsState, RowOrigin
from assistant.integrations.gmail import MessageHeaders
from assistant.schemas import JobsPrefs, _Strict

APPLIED, ACTION_NEEDED, REJECTED, CLOSED = "Applied", "Action needed", "Rejected", "Closed"
FINAL = (REJECTED, CLOSED)  # Q8
OPEN = (APPLIED, ACTION_NEEDED)
TO_DO, IN_PROGRESS, DONE, IGNORE = "To do", "In progress", "Done", "Ignore"  # To do: only a leftover the agent wrote before FR-57b
REPLIED, IGNORED = "Replied", "Ignored"  # Email status (Direct emails, FR-57b); Action needed is shared with Applications
REMINDING = (IN_PROGRESS,)  # FR-69: only In progress gets the 16:00 reminder
NOT_STATED = "not stated"
NO_MATCH = "no matching application"  # Q7
PREVIOUSLY_FINAL = "check: company previously rejected"  # Q8, company only (2026-11-25)
NOT_UNDERSTOOD = "check: not understood"  # a review row for an email Claude's result didn't cover (2026-11-30)
INTERVIEW = "interview scheduled"  # Q6
SUSPICIOUS = "suspicious"
CELL_MAX = 200
COMMENT_MAX = 60
DEADLINE_MAX = timedelta(days=90)
FORMULA_START = ("=", "+", "-", "@")  # Q13
UNUSED_FOR_DIRECT = ("company", "job_title", "job_id")  # direct and not_relevant rows never use these (2026-11-25)


class JobKind(StrEnum):
    application = "application"
    rejection = "rejection"
    closed = "closed"
    action_request = "action_request"
    interview = "interview"  # Q6: a fixed-time interview invite or confirmation: comment only, no reminder (added step 3)
    direct = "direct"
    not_relevant = "not_relevant"


_OneLine = r"^[^\n\r]*$"
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=_OneLine)]


_TITLE = TypeAdapter(Short | None)


class JobResult(_Strict):
    """Claude's reading of one email (ARCHITECTURE §14.2). Sender name, subject and dates come from headers.
    A rejection's reason goes in `comment` (FR-55)."""

    email_id: Annotated[str, StringConstraints(pattern=r"^e-\d{3}$")]
    kind: JobKind
    company: Short | None = None
    job_title: Short | None = None
    job_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40, pattern=_OneLine)] | None = None
    comment: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=COMMENT_MAX, pattern=_OneLine)] | None = None
    deadline: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    suspicious: bool | None = None
    asks_new: bool | None = None
    row_ref: Annotated[str, StringConstraints(pattern=r"^r-\d{6}$")] | None = None


@dataclass(frozen=True)
class Email:
    """One cleaned email in a batch. `email_id` (e-001, ...) is what Claude sees; the Gmail IDs never are."""

    email_id: str
    gmail_id: str
    thread_id: str
    headers: MessageHeaders
    text: str

    @property
    def source(self) -> str:
        """What company, title, job ID and a rejection reason must come from (S-24 wording check)."""
        return f"{self.headers.subject}\n{self.headers.from_name}\n{self.text}"


@dataclass(frozen=True)
class Checked:
    result: JobResult
    deadline: date | datetime | None = None


# --- S-29: checking Claude's results -------------------------------------------------------------------------


def _deadline(value: str, email: Email, tz: ZoneInfo) -> tuple[date | datetime | None, str | None]:
    try:
        parsed: date | datetime = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except ValueError:
        return None, "must be an ISO date (YYYY-MM-DD) or date-time"
    if isinstance(parsed, datetime) and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    day = parsed.astimezone(tz).date() if isinstance(parsed, datetime) else parsed
    received = email.headers.date.astimezone(tz).date()
    if day < received:
        return None, "is before the email's date"
    if day > received + DEADLINE_MAX:
        return None, "is more than 90 days after the email's date"
    return parsed, None


def check_results(raw: Any, emails: dict[str, Email], row_refs: set[str], tz: ZoneInfo) -> tuple[dict[str, Checked], list[tuple[str, str]]]:
    """Validate `submit_job_updates` input. Returns (valid results by email_id, [(field path, message)]).

    Messages name fields, never values (email text is untrusted). An invalid result is left out; the
    caller retries once and counts the rest "not understood".
    """
    problems: list[tuple[str, str]] = []
    if not isinstance(raw, dict) or not isinstance(raw.get("results"), list) or set(raw) - {"results"}:
        return {}, [("results", "must be a list of results")]
    valid: dict[str, Checked] = {}
    seen: set[str] = set()
    for i, item in enumerate(raw["results"]):
        path = f"results[{i}]"
        if isinstance(item, dict) and item.get("kind") in (JobKind.direct.value, JobKind.not_relevant.value):
            item = {k: v for k, v in item.items() if k not in UNUSED_FOR_DIRECT}  # not used for these kinds: dropped, not checked
        if isinstance(item, dict) and item.get("kind") == JobKind.application.value and "job_title" in item and not _valid_title(item["job_title"]):
            item = {k: v for k, v in item.items() if k != "job_title"}  # FR-54a: an application keeps its row, title blank
        try:
            r = JobResult.model_validate(item)
        except ValidationError as e:
            for err in e.errors():
                problems.append((".".join([path, *(str(p) for p in err["loc"])]), err["msg"].removeprefix("Value error, ")))
            continue
        found = _result_problems(r, emails, row_refs, seen, tz)
        seen.add(r.email_id)
        if isinstance(found, list):
            problems += [(f"{path}.{f}", m) for f, m in found]
        else:
            valid[r.email_id] = found
    return valid, problems


def _valid_title(value: Any) -> bool:
    try:
        _TITLE.validate_python(value)
    except ValidationError:
        return False
    return True


def _result_problems(r: JobResult, emails: dict[str, Email], row_refs: set[str], seen: set[str], tz: ZoneInfo) -> list[tuple[str, str]] | Checked:
    if r.email_id not in emails:
        return [("email_id", "isn't in this batch")]
    if r.email_id in seen:
        return [("email_id", "has more than one result")]
    email, out = emails[r.email_id], []
    if r.kind is JobKind.application and r.job_title and wording_problem(r.job_title, email.source):
        r = r.model_copy(update={"job_title": None})  # FR-54a (2026-12-16): title blank, the row is still added
    if r.kind in (JobKind.application, JobKind.rejection, JobKind.closed, JobKind.action_request, JobKind.interview) and not r.company:
        out.append(("company", "is required for this kind"))
    for name in ("company", "job_title"):
        value = getattr(r, name)
        if value and (problem := wording_problem(value, email.source)):
            out.append((name, problem.replace("the line", "the email").replace(" or its heading", "")))
    if r.job_id and r.job_id.casefold() not in email.source.casefold():
        out.append(("job_id", "isn't in the email"))
    if r.kind is JobKind.rejection and r.comment and r.comment.casefold() != NOT_STATED and wording_problem(r.comment, email.source):
        out.append(("comment", 'must be "not stated" or words from the email'))
    if r.kind is not JobKind.direct and (r.suspicious is not None or r.asks_new is not None):
        out.append(("suspicious" if r.suspicious is not None else "asks_new", "is only for direct emails"))
    if r.row_ref is not None and r.row_ref not in row_refs:
        out.append(("row_ref", "isn't a row from get_job_rows"))
    deadline = None
    if r.deadline:
        deadline, problem = _deadline(r.deadline, email, tz)
        if problem:
            out.append(("deadline", problem))
    return out or Checked(r, deadline)


def sender_rules(c: Checked, email: Email, prefs: JobsPrefs) -> Checked:
    """FR-50a, after Claude: an alert sender is never an application; a platform sender is never direct
    (its applications, rejections, closures and requests still count, e.g. LinkedIn Easy Apply)."""
    kind = c.result.kind
    if (kind is JobKind.application and is_alert_sender(email.headers, prefs)) or (kind is JobKind.direct and is_platform_sender(email.headers, prefs)):
        return replace(c, result=c.result.model_copy(update={"kind": JobKind.not_relevant}))
    return c


# --- Cells (Q13) ----------------------------------------------------------------------------------------------


def cell_text(value: str | None, cap: int = CELL_MAX) -> str:
    """One line, at most `cap` characters, and a `'` before a value that could be read as a formula."""
    text = " ".join(unicodedata.normalize("NFC", value or "").split())[:cap]
    return "'" + text if text.startswith(FORMULA_START) else text


_SUFFIXES = {"inc", "llc", "ltd", "limited", "corp", "corporation", "co", "plc", "gmbh", "pvt", "private", "company", "lp", "llp", "sa", "ag", "bv"}
_PUNCT = re.compile(r"[^\w\s]")


def _norm(text: str | None) -> str:
    folded = unicodedata.normalize("NFKC", (text or "").removeprefix("'")).casefold()
    return " ".join(_PUNCT.sub(" ", folded).split())


def norm_company(text: str | None) -> str:
    """FR-54: case, punctuation, spacing and "Inc", "LLC", "Ltd" and similar removed."""
    return " ".join(w for w in _norm(text).split() if w not in _SUFFIXES)


def norm_title(text: str | None) -> str:
    return _norm(text)


def norm_job_id(text: str | None) -> str:
    return re.sub(r"[\s\-_#]", "", _norm(text))


# --- Rows as read from the sheet ------------------------------------------------------------------------------


class SheetLayoutError(Exception):
    """A column I renamed or deleted (FR-62). Nothing is written; `doctor` and the brief name the column."""

    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("missing columns: " + ", ".join(missing))


@dataclass
class Row:
    tab: Tab
    row_id: str
    sheet_row: int | None  # None for a row this run appends
    cells: dict[str, str]  # the tab's HEADERS, plus optional columns the sheet has (Email subject)
    original: dict[str, str] = field(default_factory=dict)  # as read (empty for a new row)

    def get(self, header: str) -> str:
        return self.cells.get(header, "")


@dataclass
class Rows:
    rows: list[Row] = field(default_factory=list)
    assigned: int = 0  # hand-added rows that got a row ID this run
    dropped: int = 0  # rows in jobs.json no longer in the sheet (I deleted them)
    optional: dict[Tab, tuple[str, ...]] = field(default_factory=dict)  # optional columns the sheet has (M19: Email subject)

    def columns(self, tab: Tab) -> tuple[str, ...]:
        return HEADERS[tab] + self.optional.get(tab, ())

    def tab(self, tab: Tab) -> list[Row]:
        return [r for r in self.rows if r.tab is tab]

    def by_id(self, row_id: str) -> Row | None:
        return next((r for r in self.rows if r.row_id == row_id), None)


def parse_sheet(read: SheetRead, jobs: JobsState) -> Rows:
    """Rows by header name; hand-added rows (and copies of a row ID) get a new ID with origin `hand`;
    jobs.json rows missing from the sheet are dropped. Changes `jobs` in memory only."""
    missing = [f"{tab.value}: {h}" for tab in Tab for h in HEADERS[tab] if h not in read.header.get(tab, [])]
    if missing:
        raise SheetLayoutError(missing)
    out, seen = Rows(), set()
    out.optional = {tab: tuple(h for h in OPTIONAL_HEADERS[tab] if h in read.header.get(tab, [])) for tab in Tab}
    for tab in Tab:
        index = {h: read.header[tab].index(h) for h in out.columns(tab)}
        for n, values in enumerate(read.rows.get(tab, []), start=2):
            cells = {h: (values[i] if i < len(values) else "") for h, i in index.items()}
            if not any(v.strip() for v in cells.values()):
                continue  # an empty row
            rid = cells[ROW_ID].strip()
            if not ROW_ID_RE.fullmatch(rid) or rid in seen or (rid in jobs.rows and jobs.rows[rid].tab is not tab):
                rid = jobs.next_row_id(seen)
                jobs.rows[rid] = JobRow(tab=tab, origin=RowOrigin.hand)
                out.assigned += 1
            elif rid not in jobs.rows:
                jobs.rows[rid] = JobRow(tab=tab, origin=RowOrigin.hand)  # an ID jobs.json doesn't know (e.g. restored)
            seen.add(rid)
            original = dict(cells)
            cells[ROW_ID] = rid
            out.rows.append(Row(tab, rid, n, cells, original))
    for rid in [r for r in jobs.rows if r not in seen]:
        del jobs.rows[rid]
        out.dropped += 1
    return out


# --- Applying results -----------------------------------------------------------------------------------------


@dataclass
class Counts:
    applications: int = 0
    duplicates: int = 0  # an application already in the sheet (also the crash-between-writes case)
    rejections: int = 0
    closures: int = 0
    actions: int = 0
    direct: int = 0
    direct_updates: int = 0
    suspicious: int = 0
    final_ignored: int = 0  # Q8: emails about a Rejected or Closed row, counted, not applied
    interviews: int = 0  # Q6: comment set on the matching row
    unmatched: int = 0  # an interview email with no matching row: counted, nothing added
    checks: int = 0  # Q8, company only: a new row to check, the company has only Rejected or Closed rows
    not_relevant: int = 0
    not_understood: int = 0
    untitled: int = 0  # FR-54a: an application row added with Job title blank (missing or not in the email's wording)
    reviews: int = 0  # review rows added for not-understood emails (Tab 2, Action needed, My action blank; 2026-11-30, FR-57b)
    reverted: int = 0  # FR-57a/b: Done → Applied or Replied, Ignore → Ignored, My action blank (2026-12-09)
    migrated: int = 0  # FR-57b: a Direct row's empty Email status set to Action needed (first run after the upgrade)


class Tracker:
    """Applies checked results, in email date order, to the rows read this run (FR-53–FR-57)."""

    def __init__(self, rows: Rows, jobs: JobsState, tz: ZoneInfo, *, origin: RowOrigin = RowOrigin.run, today: date, reminder_days: int | None = None):
        self.rows, self.jobs, self.tz, self.origin, self.today = rows, jobs, tz, origin, today
        self.reminder_days = reminder_days  # backfill (FR-60); unused since FR-57b (My action is always blank)
        self.counts = Counts()
        self.events: list[tuple[str, str]] = []  # (what happened, row_id), for the brief (FR-61)
        self.cleared: set[str] = set()  # rows whose My action this run clears: the only My action write (FR-57b)
        self.has_status = EMAIL_STATUS in rows.optional.get(Tab.direct, ())  # the Direct tab has the Email status column

    def _clear(self, row: Row) -> None:
        if row.get(MY_ACTION).strip():
            row.cells[MY_ACTION] = ""
            self.cleared.add(row.row_id)

    def start(self) -> None:
        """FR-57a, FR-57b (2026-12-09), before any email is applied, so a new message in this run wins.
        Applications: Action needed + Done → Applied (white), My action blank; Comment and Email subject stay.
        Direct emails (with the Email status column): Done → Replied, Ignore → Ignored, My action blank; an empty
        Email status (the first run after the upgrade) → Action needed. Either tab: a leftover To do → blank.
        In progress, Rejected and Closed are untouched."""
        for row in self.rows.rows:
            action = row.get(MY_ACTION).strip().casefold()
            if row.tab is Tab.applications:
                if row.get(STATUS).strip() == ACTION_NEEDED and action == DONE.casefold():
                    row.cells[STATUS] = APPLIED
                    self._clear(row)
                    self._clear_ask(row)
                    self.counts.reverted += 1
            elif self.has_status and action in (DONE.casefold(), IGNORE.casefold()):
                row.cells[EMAIL_STATUS] = REPLIED if action == DONE.casefold() else IGNORED
                self._clear(row)
                self._clear_ask(row)
                self.counts.reverted += 1
            elif self.has_status and not row.get(EMAIL_STATUS).strip():
                row.cells[EMAIL_STATUS] = ACTION_NEEDED
                self.counts.migrated += 1
            if row.get(MY_ACTION).strip().casefold() == TO_DO.casefold():
                self._clear(row)

    # -- helpers

    def _day(self, email: Email) -> date:
        return email.headers.date.astimezone(self.tz).date()

    def _new_row(self, tab: Tab, cells: dict[str, str], **meta: Any) -> Row:
        rid = self.jobs.next_row_id({r.row_id for r in self.rows.rows})
        full = {h: "" for h in HEADERS[tab]} | ({EMAIL_STATUS: ""} if tab is Tab.direct and self.has_status else {}) | cells | {ROW_ID: rid}
        row = Row(tab, rid, None, full)
        self.rows.rows.append(row)
        self.jobs.rows[rid] = JobRow(tab=tab, origin=self.origin, **meta)
        return row

    def _subject(self, row: Row, email: Email) -> None:
        """FR-70: the latest email's subject for this job, from its header (never Claude), when the sheet has the column.
        Emails are applied oldest first, so the latest one wins."""
        if EMAIL_SUBJECT in self.rows.optional.get(Tab.applications, ()):
            row.cells[EMAIL_SUBJECT] = cell_text(email.headers.subject)

    def _ask(self, row: Row, email: Email, deadline: date | datetime | None) -> None:
        """A new message that needs me (FR-57b): the open ask is recorded, Done or Ignore cleared to blank (the new
        message wins), In progress kept (I'm still on it; the 16:00 check keeps reminding), and on Direct emails the
        Email status set to Action needed. The caller sets the Applications status."""
        meta = self.jobs.rows[row.row_id]
        self.jobs.rows[row.row_id] = meta.model_copy(update={"action_since": self._day(email), "deadline": deadline})
        if row.get(MY_ACTION).strip().casefold() in (DONE.casefold(), IGNORE.casefold()):
            self._clear(row)
        if row.tab is Tab.direct and self.has_status:
            row.cells[EMAIL_STATUS] = ACTION_NEEDED

    def _clear_ask(self, row: Row) -> None:
        meta = self.jobs.rows[row.row_id]
        self.jobs.rows[row.row_id] = meta.model_copy(update={"action_since": None, "deadline": None})

    def _matches(self, company: str, title: str | None, job_id: str | None, *, blank_title: bool = False) -> list[Row]:
        """FR-54. `blank_title` (FR-54a, applications only): a missing title matches a row whose title is blank."""
        c, t, j = norm_company(company), norm_title(title), norm_job_id(job_id)
        found = []
        for row in self.rows.tab(Tab.applications):
            if norm_company(row.get(COMPANY)) != c or not c or (not t and not blank_title) or norm_title(row.get(JOB_TITLE)) != t:
                continue
            row_j = norm_job_id(row.get(JOB_ID))
            if j and row_j and j != row_j:
                continue
            found.append(row)
        found.sort(key=lambda r: (r.get(STATUS) in FINAL, not (j and norm_job_id(r.get(JOB_ID)) == j)))
        return found

    def _only_final(self, r: JobResult) -> bool:
        """Q8, company only (2026-11-25): no exact match, no open row with the company, at least one final one."""
        if self._matches(r.company or "", r.job_title, r.job_id):
            return False
        c = norm_company(r.company)
        same = [row for row in self.rows.tab(Tab.applications) if c and norm_company(row.get(COMPANY)) == c]
        return bool(same) and all(row.get(STATUS) in FINAL for row in same)

    def _check_row(self, email: Email, c: Checked) -> None:
        """A request or interview naming only a company whose rows are all final: a new row to check, Action needed,
        listed in the brief. Missing a real request is worse than an extra row."""
        r = c.result
        row = self._new_row(Tab.applications, {
            JOB_ID: cell_text(r.job_id), JOB_TITLE: cell_text(r.job_title), COMPANY: cell_text(r.company),
            STATUS: ACTION_NEEDED, COMMENT: PREVIOUSLY_FINAL,
        })
        self._subject(row, email)
        self._ask(row, email, c.deadline)
        self.counts.checks += 1
        self.events.append(("check", row.row_id))

    def review(self, email: Email) -> None:
        """An email whose result was still invalid after the retry, or left out: never dropped silently
        (decided 2026-11-30). A Tab 2 row from the headers only (Claude's rejected output is never used),
        Email status Action needed and My action blank (FR-57b; also in the backfill: its purpose is review);
        not linked to the thread, so it never touches another row."""
        h = email.headers
        row = self._new_row(Tab.direct, {
            SENDER: cell_text(h.from_name or h.from_domain), SUBJECT: cell_text(h.subject), DATE_RECEIVED: self._day(email).isoformat(),
            COMMENT: NOT_UNDERSTOOD,
        })  # fmt: skip
        self._ask(row, email, None)  # FR-57b: Action needed, My action blank, an open ask (listed, like any new message)
        self.counts.not_understood += 1
        self.counts.reviews += 1
        self.events.append(("review", row.row_id))

    def _target(self, r: JobResult) -> Row | None:
        """FR-54, then Q7 (company only: exactly one open row), then Claude's row_ref if it's the same company."""
        exact = self._matches(r.company or "", r.job_title, r.job_id)
        if exact:
            return exact[0]
        c = norm_company(r.company)
        same = [row for row in self.rows.tab(Tab.applications) if c and norm_company(row.get(COMPANY)) == c]
        open_rows = [row for row in same if row.get(STATUS) not in FINAL]
        if len(open_rows) == 1:
            return open_rows[0]
        if r.row_ref:
            ref = self.rows.by_id(r.row_ref)
            if ref is not None and ref.tab is Tab.applications and norm_company(ref.get(COMPANY)) == c:
                return ref
        return None

    # -- the kinds

    def apply(self, email: Email, checked: Checked) -> None:
        r = checked.result
        if r.kind is JobKind.not_relevant:
            self.counts.not_relevant += 1
        elif r.kind is JobKind.application:
            self._application(email, r)
        elif r.kind is JobKind.direct:
            self._direct(email, checked)
        elif r.kind is JobKind.interview:
            self._interview(email, checked)
        elif r.kind is JobKind.action_request and self._only_final(r):
            self._check_row(email, checked)
        else:
            self._update(email, checked)

    def _application(self, email: Email, r: JobResult) -> None:
        if self._matches(r.company or "", r.job_title, r.job_id, blank_title=True):
            self.counts.duplicates += 1  # merged (FR-54, FR-54a), or already written before a crash
            return
        row = self._new_row(Tab.applications, {
            JOB_ID: cell_text(r.job_id), DATE_APPLIED: self._day(email).isoformat(), JOB_TITLE: cell_text(r.job_title),
            COMPANY: cell_text(r.company), STATUS: APPLIED, COMMENT: cell_text(r.comment, COMMENT_MAX),
        })
        self._subject(row, email)
        self.counts.applications += 1
        self.counts.untitled += not r.job_title
        self.events.append(("application", self.rows.rows[-1].row_id))

    def _interview(self, email: Email, c: Checked) -> None:
        """Q6: a fixed-time invite or confirmation sets the comment only (status, My action, reminders unchanged)."""
        r = c.result
        if self._only_final(r):
            self._check_row(email, c)
            return
        row = self._target(r)
        if row is None:
            self.counts.unmatched += 1
        elif row.get(STATUS) in FINAL:
            self.counts.final_ignored += 1
        else:
            row.cells[COMMENT] = INTERVIEW
            self._subject(row, email)
            self.counts.interviews += 1
            self.events.append(("interview", row.row_id))

    def _update(self, email: Email, c: Checked) -> None:
        r = c.result
        row = self._target(r)
        if (row is not None and row.get(STATUS) in FINAL) or self._only_final(r):
            self.counts.final_ignored += 1  # Q8 (a rejection or closure naming only the company: nothing to miss)
            return
        if row is None:  # Q7: a new row with date applied blank
            row = self._new_row(Tab.applications, {
                JOB_ID: cell_text(r.job_id), JOB_TITLE: cell_text(r.job_title), COMPANY: cell_text(r.company), COMMENT: NO_MATCH,
            })
            fresh = True
        else:
            fresh = False
        self._subject(row, email)
        if r.kind is JobKind.rejection:
            row.cells[STATUS] = REJECTED
            row.cells[COMMENT] = NO_MATCH if fresh else cell_text(r.comment or NOT_STATED, COMMENT_MAX)
            self._clear_ask(row)
            self.counts.rejections += 1
            self.events.append(("rejection", row.row_id))
        elif r.kind is JobKind.closed:
            row.cells[STATUS] = CLOSED
            if r.comment and not fresh:
                row.cells[COMMENT] = cell_text(r.comment, COMMENT_MAX)
            self._clear_ask(row)
            self.counts.closures += 1
            self.events.append(("closed", row.row_id))
        else:  # action_request (FR-55; a second request replaces the comment and clears My action again, Q8, FR-57b)
            row.cells[STATUS] = ACTION_NEEDED
            if not fresh or r.comment:
                row.cells[COMMENT] = cell_text(r.comment or "action needed", COMMENT_MAX)
            self._ask(row, email, c.deadline)
            self.counts.actions += 1
            self.events.append(("action_request", row.row_id))

    def _direct(self, email: Email, c: Checked) -> None:
        """FR-56, Q14: one row per Gmail thread. FR-57b: every new message, including a suspicious one or a "thanks"
        reply (Claude's `asks_new` isn't used), sets Email status Action needed and clears My action."""
        r, h = c.result, email.headers
        rid = self.jobs.row_for_thread(email.thread_id)
        row = self.rows.by_id(rid) if rid else None
        if r.suspicious:
            self.counts.suspicious += 1
            comment = cell_text(f"{SUSPICIOUS}: {r.comment}" if r.comment else SUSPICIOUS, COMMENT_MAX)
        else:
            comment = cell_text(r.comment or "direct email", COMMENT_MAX)
        if row is None:
            row = self._new_row(Tab.direct, {
                SENDER: cell_text(h.from_name or h.from_domain), SUBJECT: cell_text(h.subject), DATE_RECEIVED: self._day(email).isoformat(), COMMENT: comment,
            }, thread_id=email.thread_id)
            self.counts.direct += 1
        else:
            row.cells[DATE_RECEIVED] = self._day(email).isoformat()
            if r.comment or r.suspicious:
                row.cells[COMMENT] = comment
            self.counts.direct_updates += 1
        self._ask(row, email, c.deadline)
        self.events.append(("suspicious" if r.suspicious else "direct", row.row_id))

    # -- the writes

    def changes(self) -> tuple[list[CellWrite], list[RowAppend]]:
        """Only changed cells of the agent's own columns. My action only ever cleared to blank, on a row this run cleared
        (FR-57b); never In progress, Done, Ignore or To do. New rows never carry My action."""
        cells: list[CellWrite] = []
        appends: list[RowAppend] = []
        for row in self.rows.rows:
            if row.sheet_row is None:
                values = {h: v for h, v in row.cells.items() if v and h != MY_ACTION}
                appends.append(RowAppend(row.tab, values))
                continue
            for h in self.rows.columns(row.tab):
                new, old = row.cells.get(h, ""), row.original.get(h, "")
                if new == old or (h == MY_ACTION and not (new == "" and row.row_id in self.cleared)):
                    continue
                cells.append(CellWrite(row.tab, row.sheet_row, h, new))
        return cells, appends


# --- What needs me (FR-57, FR-58, Q10, Q11) -------------------------------------------------------------------


def needs_action(row: Row, jobs: JobsState) -> bool:
    """Applications: status Action needed. Direct emails: Email status Action needed (FR-57b), or, before the
    upgrade adds that column, the open ask recorded in jobs.json."""
    if row.tab is Tab.applications:
        return row.get(STATUS) == ACTION_NEEDED
    if EMAIL_STATUS in row.cells:
        return row.get(EMAIL_STATUS).strip() == ACTION_NEEDED
    meta = jobs.rows.get(row.row_id)
    return meta is not None and meta.action_since is not None


def reminding_rows(rows: Rows, jobs: JobsState) -> list[Row]:
    """Rows the 16:00 job check reminds (FR-69): an open ask with My action In progress."""
    return [r for r in rows.rows if needs_action(r, jobs) and r.get(MY_ACTION).strip() in REMINDING]


def open_rows(rows: Rows, jobs: JobsState) -> list[Row]:
    """Rows that need me (FR-57b): an open ask with My action blank (normal) or In progress. For the brief
    (the plan's "Job actions" group is gone, FR-61a)."""
    return [r for r in rows.rows if needs_action(r, jobs) and r.get(MY_ACTION).strip() in ("", IN_PROGRESS)]
