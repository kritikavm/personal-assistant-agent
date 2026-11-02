"""Apple Notes, read-only (PRD §12.2, S-21; ARCHITECTURE §13.1).

The client returns the plain text of the inbox note and of "Task" notes, and
nothing else. There is no Notes write code anywhere. This module holds the
types and the interface; the fixed read-only AppleScript is added in M17 step 5.
"""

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
