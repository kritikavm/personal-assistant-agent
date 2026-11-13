"""Apple Notes, read-only (PRD §12.2, S-21; ARCHITECTURE §13.1).

The client returns the plain text of the inbox note and of "Task" notes, and
nothing else. There is no Notes write code anywhere: all Notes access is the one
fixed script READ_SCRIPT below, and a codebase test (safety test 11) fails if
Notes is addressed anywhere else or if that script could change a note.
"""

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

DEFAULT_NOTE_NAME = "Agent Inbox"
DEFAULT_TASK_PREFIX = "Task"


class NotesStatus(StrEnum):
    ok = "ok"
    access_denied = "access_denied"  # Automation → Notes not allowed
    missing = "missing"  # no note with the inbox name (outside Recently Deleted)
    not_unique = "not_unique"  # two or more notes with the inbox name
    error = "error"  # the read failed (timeout, locked note, script error)


class NoteKind(StrEnum):
    inbox = "inbox"
    task = "task"


@dataclass(frozen=True)
class NoteText:
    """One note as read. `text` is its plain text; Notes uses the first line as the name."""

    note_id: str
    kind: NoteKind
    text: str


@dataclass(frozen=True)
class NotesRead:
    """`notes` is empty unless `status` is ok."""

    status: NotesStatus
    notes: tuple[NoteText, ...] = ()


@runtime_checkable
class NotesClient(Protocol):
    def read(self, note_name: str, task_prefix: str) -> NotesRead:
        """The inbox note named `note_name` and every note whose name begins with `task_prefix`.

        Notes in Recently Deleted are left out. The prefix is matched as Notes
        does (case-insensitive "begins with"); the word rule (PRD §12.7 Q1) is
        applied afterwards by `inbox.lines_of`.
        """
        ...


# --- The fixed read-only AppleScript (S-18, S-21) ---------------------------------------------------------
# The note name and the Task prefix arrive as `on run argv` arguments and are matched with `whose`
# inside Notes, so other notes' text never reaches this process. The script:
#   - counts inbox matches first and stops (9001 missing, 9002 not unique) before reading any text;
#   - skips notes in Recently Deleted (by folder name; an English-language Mac is assumed);
#   - stops on a locked note (9003), whose text Notes doesn't return;
#   - returns a Task note's text only if its name passes the Q1 word rule ("Task" then a space, colon or
#     dash, or alone), so "Taskforce notes" stays in Notes; `inbox.lines_of` applies the same rule again;
#   - replaces the two separator characters in note text with a space.
# Only `id`, `name`, `plaintext`, `password protected` and the folder name are read. Every `set` assigns a
# local variable (or AppleScript's text item delimiters); nothing sets a property of a note.
# The `whose` results are stored in a local list before the loop: looping over the expression itself gives
# references Notes can't resolve for `container of` (-1728, found in the live check 2026-11-12), and
# `name of (container of n)` in one request fails too, so the folder is fetched first, then its name.
# On the test Mac, scripting showed no Recently Deleted folder at all; the check stays as a backstop.

READ_SCRIPT = """
on cleanText(t)
    set FS to character id 31
    set RS to character id 30
    set AppleScript's text item delimiters to FS
    set parts to text items of t
    set AppleScript's text item delimiters to " "
    set t to parts as text
    set AppleScript's text item delimiters to RS
    set parts to text items of t
    set AppleScript's text item delimiters to " "
    set t to parts as text
    set AppleScript's text item delimiters to ""
    return t
end cleanText

on isTaskName(nm, prefix)
    set n to length of prefix
    if (length of nm) = n then return true
    set c to character (n + 1) of nm
    return {" ", ":", "-", tab, character id 8211, character id 8212} contains c
end isTaskName

on run argv
    set noteName to item 1 of argv
    set prefix to item 2 of argv
    set FS to character id 31
    set RS to character id 30
    set res to ""
    set inboxIds to {}
    tell application "Notes"
        set found to every note whose name is noteName
        set inboxNotes to {}
        repeat with n in found
            set n to contents of n
            set f to container of n
            if name of f is not "Recently Deleted" then set inboxNotes to inboxNotes & {n}
        end repeat
        if (count of inboxNotes) = 0 then error "missing" number 9001
        if (count of inboxNotes) > 1 then error "not_unique" number 9002
        set n to item 1 of inboxNotes
        if password protected of n then error "locked" number 9003
        set nid to id of n
        set inboxIds to {nid}
        set res to "inbox" & FS & nid & FS & my cleanText(plaintext of n)
        set found to every note whose name begins with prefix
        repeat with n in found
            set n to contents of n
            set nid to id of n
            if inboxIds does not contain nid then
                set f to container of n
                if name of f is not "Recently Deleted" then
                    if my isTaskName(name of n, prefix) then
                        if password protected of n then error "locked" number 9003
                        set res to res & RS & "task" & FS & nid & FS & my cleanText(plaintext of n)
                    end if
                end if
            end if
        end repeat
    end tell
    return res
end run
"""

_STATUS_CODES = {"(9001)": NotesStatus.missing, "(9002)": NotesStatus.not_unique, "(9003)": NotesStatus.error}
_NOT_AUTHORIZED = "(-1743)"  # macOS refused Apple events to Notes (Automation permission)
_FS, _RS = "\x1f", "\x1e"
TIMEOUT = 60  # seconds; the first call can wait on macOS's permission prompt

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


def run_osascript(args: Sequence[str]) -> subprocess.CompletedProcess:
    # UTF-8 explicitly: under launchd the locale may not say so, and note text has emoji and accents.
    return subprocess.run(list(args), capture_output=True, text=True, encoding="utf-8", timeout=TIMEOUT, check=False)


def parse_read(output: str) -> tuple[NoteText, ...] | None:
    """READ_SCRIPT output → notes, inbox first. None if anything is malformed (never guess)."""
    notes = []
    for record in output.split(_RS):
        fields = record.split(_FS)
        if len(fields) != 3 or fields[0] not in ("inbox", "task") or not fields[1]:
            return None
        notes.append(NoteText(fields[1], NoteKind(fields[0]), fields[2]))
    if not notes or notes[0].kind is not NoteKind.inbox or sum(n.kind is NoteKind.inbox for n in notes) != 1:
        return None
    if len({n.note_id for n in notes}) != len(notes):
        return None
    return tuple(notes)


class MacNotesClient:
    """Real client: READ_SCRIPT run with `osascript` and an argument list (no shell). It has no other method.

    A timeout raises `subprocess.TimeoutExpired` (the run treats it as `error`; `doctor` retries once).
    """

    def __init__(self, run: Runner | None = None):
        self._run = run or (lambda args: run_osascript(args))  # looked up at call time, so tests can replace it

    def read(self, note_name: str, task_prefix: str) -> NotesRead:
        out = self._run(["/usr/bin/osascript", "-e", READ_SCRIPT, note_name, task_prefix])
        if out.returncode != 0:
            err = out.stderr or ""
            if _NOT_AUTHORIZED in err:
                return NotesRead(NotesStatus.access_denied)
            for code, status in _STATUS_CODES.items():
                if code in err:
                    return NotesRead(status)
            return NotesRead(NotesStatus.error)
        notes = parse_read(out.stdout.removesuffix("\n"))
        return NotesRead(NotesStatus.ok, notes) if notes is not None else NotesRead(NotesStatus.error)
