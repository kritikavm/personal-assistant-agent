"""Fake Apple Notes: a fixture list of notes, read the way the real read-only script will (PRD §12.2).

A note's name is its first line, as in Notes. `reads` is a sequence: each call
to `read` returns the next one (the last repeats), so a test can change the
notes between two runs. The fake has no write methods at all (S-21).
"""

from dataclasses import dataclass

from assistant.integrations.notes import NoteKind, NotesRead, NotesStatus, NoteText

RECENTLY_DELETED = "Recently Deleted"


@dataclass(frozen=True)
class FakeNote:
    note_id: str
    text: str
    folder: str = "Notes"

    @property
    def name(self) -> str:
        return self.text.split("\n", 1)[0].strip()


@dataclass(frozen=True)
class FakeRead:
    status: NotesStatus = NotesStatus.ok
    notes: tuple[FakeNote, ...] = ()


class FakeNotes:
    def __init__(self, reads: list[FakeRead] | None = None):
        self.reads = reads or [FakeRead()]
        self.calls: list[tuple] = []  # ("read", note_name, task_prefix)

    @classmethod
    def from_fixture(cls, data: dict) -> "FakeNotes":
        """`{"reads": [{"status": "ok", "notes": [{"id", "text", "folder"?}]}]}`."""
        return cls([
            FakeRead(NotesStatus(r.get("status", "ok")), tuple(FakeNote(n["id"], n["text"], n.get("folder", "Notes")) for n in r.get("notes", [])))
            for r in data["reads"]
        ])  # fmt: skip

    def read(self, note_name: str, task_prefix: str) -> NotesRead:
        now = self.reads[min(len(self.calls), len(self.reads) - 1)]
        self.calls.append(("read", note_name, task_prefix))
        if now.status is not NotesStatus.ok:
            return NotesRead(now.status)
        live = [n for n in now.notes if n.folder != RECENTLY_DELETED]
        inbox = [n for n in live if n.name.casefold() == note_name.casefold()]
        if not inbox:
            return NotesRead(NotesStatus.missing)
        if len(inbox) > 1:
            return NotesRead(NotesStatus.not_unique)
        tasks = [n for n in live if n is not inbox[0] and n.name.casefold().startswith(task_prefix.casefold())]
        return NotesRead(
            NotesStatus.ok,
            (NoteText(inbox[0].note_id, NoteKind.inbox, inbox[0].text), *(NoteText(n.note_id, NoteKind.task, n.text) for n in tasks)),
        )
