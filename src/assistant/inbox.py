"""Notes inbox: lines, line keys, removals, and the urgent / "by <time>" rules.

PRD §12.2 (FR-30–FR-35), §12.7 Q1–Q3 and Q5; ARCHITECTURE §13.3–§13.4. Plain
code only. Note text is untrusted (S-17, S-24): it is parsed here, never
followed, and none of it is logged or stored in `state.json` (keys are hashes).
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from assistant.integrations.notes import NoteKind, NoteText

# --- Lines and keys (FR-30, FR-31) -------------------------------------------------------

# Leading list marks: bullets and dashes, checkbox marks, "1." / "2)" numbering.
_LIST_MARK = re.compile(r"^(?:[-*•–—·]+\s*|\[[ xX]?\]\s*|[☐☑✓✔]\s*|\d{1,3}[.)]\s+)")
_SEPARATORS = " :-–—"


@dataclass(frozen=True)
class Line:
    """One non-empty line that may be a task or a heading.

    `text` is the line with list marks removed and spaces collapsed, case kept.
    `block` counts blank lines above it in its note, so a heading's block ends at
    a blank line. `heading_hint` is true for a line ending in ":" (a hint for
    Claude, who decides what is a heading).
    """

    key: str
    note_id: str
    note_kind: NoteKind
    index: int  # line number in the note, from 0
    block: int
    text: str
    heading_hint: bool


def display_text(raw: str) -> str:
    text = " ".join(raw.split())
    while (stripped := _LIST_MARK.sub("", text, count=1)) != text:
        text = stripped
    return text


def normalize(raw: str) -> str:
    """What a line key is built from: no list marks, spaces collapsed, case folded."""
    return display_text(raw).casefold()


def line_key(note_id: str, normalized: str, occurrence: int) -> str:
    """sha256(note_id, normalized text, occurrence), hex. No note text is stored."""
    return hashlib.sha256(f"{note_id}\n{normalized}\n{occurrence}".encode()).hexdigest()


def is_task_note(first_line: str, prefix: str) -> bool:
    """The word `prefix` followed by a space, colon or dash, or alone (Q1): not "Tasks", not "Taskforce"."""
    return re.match(rf"{re.escape(prefix)}(?=$|[\s:\-–—])", first_line.strip(), re.IGNORECASE) is not None


def _after_prefix(first_line: str, prefix: str) -> str:
    return first_line.strip()[len(prefix) :].lstrip(_SEPARATORS)


def lines_of(notes: list[NoteText] | tuple[NoteText, ...], task_prefix: str) -> list[Line]:
    """Every candidate line, in note order. Leaves out the inbox note's title line,
    the "Task" word of a Task note, blank lines, and notes that fail the Q1 word rule.
    """
    out: list[Line] = []
    for note in notes:
        raw_lines = note.text.splitlines()
        if not raw_lines:
            continue
        if note.kind is NoteKind.task:
            if not is_task_note(raw_lines[0], task_prefix):
                continue
            raw_lines = [_after_prefix(raw_lines[0], task_prefix), *raw_lines[1:]]
            first = 0
        else:
            first = 1  # the inbox note's first line is its name, not a task (FR-27)
        seen: dict[str, int] = {}
        block = 0
        for index in range(first, len(raw_lines)):
            text = display_text(raw_lines[index])
            if not text:
                block += 1
                continue
            norm = text.casefold()
            occurrence = seen.get(norm, 0)
            seen[norm] = occurrence + 1
            out.append(
                Line(
                    key=line_key(note.note_id, norm, occurrence),
                    note_id=note.note_id,
                    note_kind=note.kind,
                    index=index,
                    block=block,
                    text=text,
                    heading_hint=text.endswith(":"),
                )
            )
    return out


def clean_heading(text: str) -> str:
    """"on watch:" → "On watch": colons and spaces trimmed, first letter capitalised."""
    text = text.strip().rstrip(":").strip()
    return text[:1].upper() + text[1:]


def headings_for(lines: list[Line], heading_keys: set[str]) -> dict[str, str | None]:
    """Each non-heading line's block heading, from the lines classed as headings.

    A heading applies to the lines below it until the next heading, a blank line,
    or the end of its note.
    """
    out: dict[str, str | None] = {}
    current: str | None = None
    where: tuple[str, int] | None = None
    for line in lines:
        if (line.note_id, line.block) != where:
            current, where = None, (line.note_id, line.block)
        if line.key in heading_keys:
            current = clean_heading(line.text)
            continue
        out[line.key] = current
    return out


# --- Urgent and timed (FR-33) -------------------------------------------------------------

# "urgent" as a whole word; not "urgently", "non-urgent" or "not urgent".
_URGENT = re.compile(r"(?<![\w-])(?<!not )urgent(?![\w-])", re.IGNORECASE)

# "by 7 pm", "by 7pm", "by 7:30 pm", "by 7.30pm", "by 19:00" (not "by 7" or "by 7:30").
_BY_TIME = re.compile(r"(?<!\w)by\s+(\d{1,2})(?:[:.](\d{2}))?\s*([ap])?(\.?m\.?)?(?!\w)", re.IGNORECASE)

# Date words mean the time isn't for the day of import, so no deadline is set (Q5).
_WEEKDAYS = "monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun"
_MONTHS = "january|february|march|april|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
_DATE_WORDS = re.compile(
    rf"(?<!\w)(?:tomorrow|tmrw|tmr|next|week|weekend|month|{_WEEKDAYS}|{_MONTHS})(?!\w)|\d{{1,4}}[/-]\d{{1,2}}",
    re.IGNORECASE,
)


def is_urgent(text: str) -> bool:
    return _URGENT.search(text) is not None


def by_time(text: str) -> time | None:
    """The clock time in "by <time>", or None. Without am/pm, only a 24-hour HH:MM from 13:00 counts."""
    match = _BY_TIME.search(text)
    if match is None:
        return None
    hour, minute = int(match[1]), int(match[2] or 0)
    half, m = match[3], match[4]
    if half and not m:  # "by 7 a" or "by 7p" alone isn't a time
        return None
    if half:
        if not 1 <= hour <= 12 or minute > 59:
            return None
        hour = hour % 12 + (12 if half.lower() == "p" else 0)
    elif match[2] is None or not 13 <= hour <= 23 or minute > 59:  # "by 7:30" could be morning or evening
        return None
    return time(hour, minute)


# --- M19 (PRD FR-65, §14.9 P1-P2): dates after "by" -------------------------------------------------
# Not used by the import yet: wired in at the M19 switch-over (step 5) together with the reminder-time checks.

_MONTH_NUMBERS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9, "october": 10, "oct": 10,
    "november": 11, "nov": 11, "december": 12, "dec": 12,
}  # fmt: skip
_MONTH = "(?P<{n}>" + "|".join(sorted(_MONTH_NUMBERS, key=len, reverse=True)) + ")"
_DAY = r"(?P<{n}>\d{{1,2}})(?:st|nd|rd|th)?"
_YEAR = r"(?:,?\s+(?P<{n}>\d{{4}}))?"
_DATE = (rf"(?:{_DAY.format(n='d1')}\s+(?:of\s+)?{_MONTH.format(n='m1')}{_YEAR.format(n='y1')}"
         rf"|{_MONTH.format(n='m2')}\s+{_DAY.format(n='d2')}{_YEAR.format(n='y2')})")  # fmt: skip
_TIME = r"(?P<h>\d{1,2})(?:[:.](?P<mi>\d{2}))?\s*(?P<half>[ap])?(?P<m>\.?m\.?)?"
# by <date>[,] [at] [<time>]   |   by <time> on <date>   |   by <time>
_BY_DATE = re.compile(rf"(?<!\w)by\s+{_DATE}(?!\w)(?:\s*,?\s*(?:at\s+)?{_TIME}(?!\w))?", re.IGNORECASE)
_BY_TIME_ON = re.compile(rf"(?<!\w)by\s+{_TIME}(?!\w)\s+on\s+{_DATE}(?!\w)", re.IGNORECASE)
YEAR_BACK = timedelta(days=30)  # P2: a date with no year up to 30 days before the line's first import is this year's


def _clock(h: str | None, mi: str | None, half: str | None, m: str | None) -> time | None:
    """FR-33's time rule: with am/pm 1-12; without, only a 24-hour HH:MM from 13:00."""
    if h is None:
        return None
    hour, minute = int(h), int(mi or 0)
    if half and not m:
        return None
    if half:
        if not 1 <= hour <= 12 or minute > 59:
            return None
        return time(hour % 12 + (12 if half.lower() == "p" else 0), minute)
    if mi is None or not 13 <= hour <= 23 or minute > 59:
        return None
    return time(hour, minute)


def _day(match: re.Match[str], first_seen: date) -> date | None:
    day, month, year = (match["d1"], match["m1"], match["y1"]) if match["d1"] else (match["d2"], match["m2"], match["y2"])
    number = _MONTH_NUMBERS[month.lower()]
    try:
        if year:
            return date(int(year), number, int(day))
        candidate = date(first_seen.year, number, int(day))
    except ValueError:
        return None  # "31 Nov", "29 Feb" in a year that hasn't one
    if candidate >= first_seen - YEAR_BACK:
        return candidate
    try:
        return candidate.replace(year=first_seen.year + 1)
    except ValueError:
        return None


def deadline_from_line(text: str, first_seen: date, tz: ZoneInfo) -> date | datetime | None:
    """FR-65 with FR-33: a date after "by" (P1 formats), with or without a time, or a time alone.
    Date and time → that moment; date only → the date; time only → that time on `first_seen` (P4), unless the
    line also has another date word ("by 7 pm Friday": no deadline, as §12.7 Q5). None when nothing fits."""
    found: list[tuple[int, date | datetime | None]] = []
    for match in _BY_TIME_ON.finditer(text):
        day, at = _day(match, first_seen), _clock(match["h"], match["mi"], match["half"], match["m"])
        found.append((match.start(), datetime.combine(day, at, tzinfo=tz) if day and at else None))
    for match in _BY_DATE.finditer(text):
        day = _day(match, first_seen)
        at = _clock(match["h"], match["mi"], match["half"], match["m"])
        if day is None:
            found.append((match.start(), None))
        elif match["h"] is not None and at is None:
            found.append((match.start(), day))  # "by 2 Dec 9" (not a time): the date alone
        else:
            found.append((match.start(), datetime.combine(day, at, tzinfo=tz) if at else day))
    if found:
        return min(found, key=lambda f: f[0])[1]  # the first "by" phrase in the line
    return timed_deadline(text, first_seen, tz)


def timed_deadline(text: str, first_seen: date, tz: ZoneInfo) -> datetime | None:
    """FR-33: "by <time>" on the day the line was first imported; None if the line also has a date word."""
    at = by_time(text)
    if at is None or _DATE_WORDS.search(text):
        return None
    return datetime.combine(first_seen, at, tzinfo=tz)


# --- Removed lines and the mass-removal guard (FR-30, Q2) ----------------------------------------

GUARD_MIN_LINES = 3


@dataclass(frozen=True)
class KnownLine:
    """What `state.json` holds for a known line key (no text)."""

    kind: str  # "task", "heading" or "not_task"
    task_id: str | None


@dataclass
class Removals:
    complete: list[str]  # task IDs to complete now
    pending: list[str]  # line keys held back by the guard
    forget: list[str]  # line keys to drop from state (their tasks completed, or nothing to complete)


def guard_trips(removed_open: int, open_notes_tasks: int) -> bool:
    """At least 3 lines, and more than half of the open Notes tasks, vanished in one read (Q2)."""
    return removed_open >= GUARD_MIN_LINES and removed_open * 2 > open_notes_tasks


def decide_removals(present_keys: set[str], known: dict[str, KnownLine], open_task_ids: set[str]) -> Removals:
    """Known lines missing from this read: complete their open tasks, unless the guard trips.

    Call only after a successful read (FR-35: an unavailable note completes nothing).
    A removed line whose task is already done (e.g. via `tasks done`), or that was
    a heading or not a task, is just forgotten.
    """
    removed = [k for k in known if k not in present_keys]
    open_notes_tasks = sum(1 for e in known.values() if e.kind == "task" and e.task_id in open_task_ids)
    removed_open = [k for k in removed if known[k].kind == "task" and known[k].task_id in open_task_ids]
    others = [k for k in removed if k not in removed_open]
    if guard_trips(len(removed_open), open_notes_tasks):
        return Removals(complete=[], pending=removed_open, forget=others)
    return Removals(complete=[known[k].task_id for k in removed_open], pending=[], forget=removed)


# --- The inbox as Claude sees it (get_inbox, ARCHITECTURE §13.2) --------------------------------------------


@dataclass
class InboxView:
    """This run's lines, each with a session ID (`l-001`, …). The line key is never shown to Claude.

    `available` is false when the notes couldn't be read or the import can't run this time; `error` says why.
    `known` holds the kind recorded in state.json for lines already imported.
    """

    available: bool
    error: str | None = None
    lines: list[Line] = field(default_factory=list)
    known: dict[str, str] = field(default_factory=dict)  # line key → "task", "heading" or "not_task"
    ids: dict[str, Line] = field(default_factory=dict)  # line_id → line

    def __post_init__(self) -> None:
        if not self.ids:
            self.ids = {f"l-{i:03d}": line for i, line in enumerate(self.lines, 1)}

    def is_new(self, line: Line) -> bool:
        return line.key not in self.known

    def new_ids(self) -> list[str]:
        return [i for i, line in self.ids.items() if self.is_new(line)]

    def as_json(self) -> dict[str, Any]:
        """`get_inbox`: every line, new or already imported (known lines are context for headings)."""
        if not self.available:
            return {"available": False, "error": self.error or "unavailable", "lines": []}
        blocks: dict[tuple[str, int], int] = {}
        out = []
        for line_id, line in self.ids.items():
            block = blocks.setdefault((line.note_id, line.block), len(blocks) + 1)
            item = {"line_id": line_id, "note": line.note_kind.value, "block": block, "text": line.text,
                    "style": "heading_hint" if line.heading_hint else "plain", "new": self.is_new(line)}  # fmt: skip
            if not self.is_new(line):
                item["kind"] = self.known[line.key]
            out.append(item)
        return {"available": True, "lines": out}


# --- Line-result checks (S-24) -------------------------------------------------------------------------------

_TOKEN = re.compile(r"[^\W\d_]+|\d+")  # letters or digits, so "7pm" is "7" and "pm"


def _distance(a: str, b: str, limit: int) -> int:
    """Levenshtein distance, stopping early once it's over `limit`."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        best = row[0]
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
            best = min(best, row[j])
        if best > limit:
            return limit + 1
    return row[-1]


def _typo_of(word: str, line_words: set[str]) -> bool:
    """A typo fix: one edit for words up to 7 letters, two for longer ones; words of 1–2 letters must match."""
    if len(word) <= 2:
        return False
    limit = 1 if len(word) <= 7 else 2
    return any(_distance(word, w, limit) <= limit for w in line_words if len(w) > 2)


def wording_problem(title: str, line_text: str, heading: str | None = None) -> str | None:
    """S-24: the title keeps the line's words. Every word is in the line, in its block heading, or a typo fix
    of one; two title words may split one such word ("setup" → "set up"). Every number is in the line itself."""
    line_words = {w.casefold() for w in _TOKEN.findall(line_text)}
    allowed = line_words | {w.casefold() for w in _TOKEN.findall(heading or "") if not w.isdigit()}
    words = [w.casefold() for w in _TOKEN.findall(title)]
    split = {i for i in range(len(words) - 1) if not words[i].isdigit() and words[i] + words[i + 1] in allowed}
    split |= {i + 1 for i in split}
    for i, word in enumerate(words):
        if word in allowed or i in split:
            continue
        if word.isdigit():
            return "has a number or time that isn't in the line"
        if not _typo_of(word, allowed):
            return "has a word that isn't in the line or its heading (only light cleanup and typo fixes are allowed)"
    return None


OTHER_CATEGORY = "other"


def category_for(category: str, heading: str | None, categories: list[str]) -> str | None:
    """The category as stored: a preferences category (any case, preferences spelling), `other`,
    or the line's own cleaned block heading (Q6). None if it's none of these."""
    folded = category.casefold()
    for c in categories:
        if c.casefold() == folded:
            return c
    if folded == OTHER_CATEGORY:
        return OTHER_CATEGORY
    if heading and clean_heading(heading).casefold() == folded:
        return clean_heading(heading)
    return None


# --- Import (FR-32–FR-34) ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LineResult:
    """What happens to one new line: Claude's valid result, or code's fallback (the line as written)."""

    line: Line
    kind: str  # "task", "heading" or "not_task"
    title: str | None = None
    category: str | None = None
    fallback: bool = False
    heading: str | None = None  # the line's block heading, for the eval's wording check


def resolve(view: InboxView, results: dict[str, Any], categories: list[str]) -> list[LineResult]:
    """One result per new line, in note order. `results` maps line_id → a checked InboxLineResult.

    A new line with no result gets the fallback: a task titled as written, in its block's
    heading group if it has one, else `other` (FR-32).
    """
    heading_keys = {k for k, kind in view.known.items() if kind == "heading"}
    heading_keys |= {view.ids[i].key for i, r in results.items() if r.kind == "heading"}
    headings = headings_for(view.lines, heading_keys)
    out = []
    for line_id in view.new_ids():
        line, r = view.ids[line_id], results.get(line_id)
        if r is None:
            heading = headings.get(line.key)
            out.append(LineResult(line, "task", line.text, clean_heading(heading) if heading else OTHER_CATEGORY, fallback=True))
        elif r.kind == "task":
            heading = headings.get(line.key)
            out.append(LineResult(line, "task", r.title, category_for(r.category, heading, categories), heading=heading))
        else:
            out.append(LineResult(line, r.kind))
    return out


def task_fields(result: LineResult, today: date, tz: ZoneInfo, default_priority: str) -> dict[str, Any]:
    """The task code writes for an imported line. Urgency, priority and deadline come from the raw line (FR-33, FR-65 since M19)."""
    urgent = is_urgent(result.line.text)
    return {
        "title": result.title,
        "category": result.category,
        "priority": "high" if urgent else default_priority,
        "deadline": deadline_from_line(result.line.text, today, tz),
        "source": "notes",
        "urgent": urgent,
    }
