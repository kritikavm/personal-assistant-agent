"""Notes inbox: lines, line keys, removals, and the urgent / "by <time>" rules.

PRD §12.2 (FR-30–FR-35), §12.7 Q1–Q3 and Q5; ARCHITECTURE §13.3–§13.4. Plain
code only. Note text is untrusted (S-17, S-24): it is parsed here, never
followed, and none of it is logged or stored in `state.json` (keys are hashes).
"""

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, time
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
