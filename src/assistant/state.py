"""`state.json`: reminders the agent created, the last runs, and the Notes inbox lines (ARCHITECTURE §5, §13.3).

The file is untrusted on load (S-17): anything that doesn't match the schema
exactly is rejected, never guessed at. A missing file is a fresh start.
Version 1 files (before M17) load as version 2 with an empty inbox; every save
writes version 2 and first keeps a copy of the old file in `backups/` (FR-45).
"""

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError, model_validator

from assistant.config import FILE_MODE
from assistant.schemas import NonEmptyStr, _Strict
from assistant.tasks_store import BACKUPS_DIR, atomic_write_json, backup, backups_of

STATE_FILE = "state.json"
SCHEMA_VERSION = 2
READABLE_VERSIONS = (1, 2)
TITLE_MAX = 200


class SourceType(StrEnum):
    meeting = "meeting"
    task = "task"
    birthday = "birthday"
    brief = "brief"
    # M17 (ARCHITECTURE §13.3)
    plan = "plan"
    timed = "timed"
    urgent = "urgent"
    # M18 (ARCHITECTURE §14.3)
    job = "job"
    # M19 (ARCHITECTURE §15.2): a deadline's one reminder, sent by its reminder-time check
    deadline = "deadline"


class ItemType(StrEnum):
    """What a reminder is about (M17, ARCHITECTURE §13.3). Recorded so code never infers it from an ID."""

    meeting = "meeting"
    task = "task"
    birthday = "birthday"
    plan = "plan"
    job = "job"  # M18: a job tracker row that needs my action


# M17 source types, and the item types each may record. Phase 1 records leave `item_type` out.
_ITEM_TYPES = {
    SourceType.plan: {ItemType.plan},
    SourceType.timed: {ItemType.meeting, ItemType.task},
    SourceType.urgent: {ItemType.task},
    SourceType.birthday: {ItemType.birthday},
    SourceType.job: {ItemType.job},
    SourceType.deadline: {ItemType.task},
}
JOB_SOURCE_ID = re.compile(r"r-\d{6}:\d{4}-\d{2}-\d{2}:[12c]")  # <row_id>:<date>:<slot>; slot c = the M19 16:00 job check


class ReminderKind(StrEnum):
    default = "default"
    extra = "extra"


class RunStatus(StrEnum):
    ok = "ok"
    partial = "partial"  # finished, but with a data gap (e.g. calendar or Reminders unavailable)
    failed = "failed"


def reminder_key(source_type: SourceType | str, source_id: str, fire_at: datetime) -> str:
    """Reminder key = source_type:source_id:fire_at (FR-15). The plan reminder is `plan:<date>`: one a day,
    so a rerun that moves its time updates it in place (FR-43). A job reminder (M18) is
    `job:<row_id>:<date>:<slot>` for the same reason: a changed deadline moves it in place.
    """
    if SourceType(source_type) in (SourceType.plan, SourceType.job):
        return f"{SourceType(source_type).value}:{source_id}"
    return f"{SourceType(source_type).value}:{source_id}:{fire_at.isoformat()}"


class ReminderRecord(_Strict):
    reminder_id: NonEmptyStr
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=TITLE_MAX)]
    fire_at: AwareDatetime
    source_type: SourceType
    source_id: NonEmptyStr
    kind: ReminderKind
    content_hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]  # sha256 hex
    item_type: ItemType | None = Field(default=None, exclude_if=lambda v: v is None)  # M17; required for plan, timed, urgent

    @property
    def key(self) -> str:
        return reminder_key(self.source_type, self.source_id, self.fire_at)

    @model_validator(mode="after")
    def _plan_source_is_a_date(self) -> "ReminderRecord":
        if self.source_type is SourceType.plan and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.source_id):
            raise ValueError("a plan reminder's source_id must be its date (YYYY-MM-DD)")
        if self.source_type is SourceType.job and not JOB_SOURCE_ID.fullmatch(self.source_id):
            raise ValueError("a job reminder's source_id must be <row_id>:<date>:<slot>")
        allowed = _ITEM_TYPES.get(self.source_type, set())
        if self.item_type is None and self.source_type in (SourceType.plan, SourceType.timed, SourceType.urgent, SourceType.job, SourceType.deadline):
            raise ValueError(f"item_type is required for a {self.source_type.value} reminder")
        if self.item_type is not None and self.item_type not in allowed:
            raise ValueError(f"item_type doesn't fit a {self.source_type.value} reminder")
        return self


class LastRun(_Strict):
    date: date
    status: RunStatus


LineKey = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]  # sha256 hex, never note text


class InboxLineKind(StrEnum):
    task = "task"
    heading = "heading"
    not_task = "not_task"


class InboxLine(_Strict):
    """A Notes line already imported (FR-31). Its key is a hash; no text is stored."""

    kind: InboxLineKind
    task_id: NonEmptyStr | None = None
    note_id: NonEmptyStr
    first_seen: date

    @model_validator(mode="after")
    def _task_id_only_for_tasks(self) -> "InboxLine":
        if (self.kind is InboxLineKind.task) != (self.task_id is not None):
            raise ValueError("task_id is required for a task line and not allowed otherwise")
        return self


class DeadlineSent(_Strict):
    """M19: a deadline whose reminder was sent (FR-64). A new deadline value for the task gets its own reminder."""

    deadline: date | AwareDatetime
    sent_on: date


class State(_Strict):
    schema_version: Literal[2] = SCHEMA_VERSION
    reminders: dict[str, ReminderRecord] = {}
    last_runs: dict[Literal["scheduled", "manual"], LastRun] = Field(default_factory=dict)
    inbox: dict[LineKey, InboxLine] = {}
    pending_removals: list[LineKey] = []  # held back by the mass-removal guard (PRD §12.7 Q2)
    urgent_checks: dict[date, list[time]] = {}  # re-check times already run, by day (FR-41)
    # M19 (ARCHITECTURE §15.2). Left out of the file while empty, so state.json doesn't change before the switch-over.
    deadline_sent: dict[str, "DeadlineSent"] = Field(default_factory=dict, exclude_if=lambda v: not v)  # by task ID: one per deadline, ever
    job_checks: dict[date, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)  # 16:00 job checks run, by day: row IDs reminded
    deadlines_reread: date | None = Field(default=None, exclude_if=lambda v: v is None)  # FR-71/P7: open Notes tasks' lines re-read once, on this day

    @model_validator(mode="after")
    def _keys_match_records(self) -> "State":
        bad = [k for k, r in self.reminders.items() if k != r.key]
        if bad:
            raise ValueError(f"reminders: {len(bad)} key(s) don't match their record's source_type:source_id:fire_at")
        ids = [r.reminder_id for r in self.reminders.values()]
        if len(set(ids)) != len(ids):
            raise ValueError("reminders: the same reminder_id appears under more than one key")
        if any(k not in self.inbox for k in self.pending_removals) or len(set(self.pending_removals)) != len(self.pending_removals):
            raise ValueError("pending_removals: every key must be a known inbox line, once")
        task_ids = [e.task_id for e in self.inbox.values() if e.task_id is not None]
        if len(set(task_ids)) != len(task_ids):
            raise ValueError("inbox: the same task_id appears under more than one line")
        return self


class StateError(Exception):
    """state.json is invalid. Messages name field paths, never values (S-13)."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def _field_paths(err: ValidationError) -> list[str]:
    """"field.path: message" with no input values. Dict keys come from the file, so they're masked."""
    lines = []
    for e in err.errors():
        loc = list(e["loc"])
        if len(loc) > 1 and loc[0] in ("reminders", "last_runs", "inbox", "urgent_checks"):
            loc[1] = "*"
        field = ".".join(str(part) for part in loc) or "state"
        lines.append(f"{field}: {e['msg'].removeprefix('Value error, ')}")
    return lines


def load_state(data_dir: Path) -> State:
    path = data_dir / STATE_FILE
    if not path.exists():
        return State()
    return read_state_file(path)


def read_state_file(path: Path) -> State:
    """Parse one state file (state.json or a backup of it). Raises StateError."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise StateError([f"{STATE_FILE}: not valid JSON ({e.__class__.__name__})"]) from None
    if isinstance(raw, dict):
        if raw.get("schema_version") not in READABLE_VERSIONS:
            raise StateError([f"{STATE_FILE}: schema_version must be 1 or 2"])
        if raw["schema_version"] == 1:
            if any(k in raw for k in ("inbox", "pending_removals", "urgent_checks")):
                raise StateError([f"{STATE_FILE}: version 1 has no inbox fields"])
            raw = {**raw, "schema_version": SCHEMA_VERSION}
    try:
        return State.model_validate(raw)
    except ValidationError as e:
        raise StateError([f"{STATE_FILE}: {p}" for p in _field_paths(e)]) from None


def save_state(data_dir: Path, state: State) -> Path | None:
    """Validate again, back up the current file (FR-45), then write atomically with mode 600.

    Returns the backup's path, or None when there was no file yet.
    """
    checked = State.model_validate(state.model_dump())
    saved = backup(data_dir / STATE_FILE)
    atomic_write_json(data_dir / STATE_FILE, checked.model_dump(mode="json"))
    return saved


# --- [pa:] marker (ARCHITECTURE §5) ---------------------------------------------------

_MARKER_RE = re.compile(
    r"\[pa:(default|extra):((meeting|task|birthday|brief):([^\s\[\]]+?):"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}))\]"
)


def marker(kind: ReminderKind | str, key: str) -> str:
    """`[pa:<kind>:<key>]`, written into the notes of every reminder we create."""
    return f"[pa:{ReminderKind(kind).value}:{key}]"


@dataclass(frozen=True)
class Marker:
    kind: ReminderKind
    source_type: SourceType
    source_id: str
    fire_at: datetime

    @property
    def key(self) -> str:
        return reminder_key(self.source_type, self.source_id, self.fire_at)


def parse_marker(notes: str) -> Marker | None:
    """The one well-formed marker in `notes`, or None (no marker, several, or malformed)."""
    found = _MARKER_RE.findall(notes or "")
    if len(found) != 1 or (notes or "").count("[pa:") != 1:
        return None
    kind, key, source_type, source_id, fire_at = found[0]
    try:
        parsed = Marker(ReminderKind(kind), SourceType(source_type), source_id, datetime.fromisoformat(fire_at))
    except ValueError:
        return None
    return parsed if parsed.key == key else None


def content_hash(
    kind: ReminderKind | str, key: str, title: str, *, fire_at: datetime | None = None, notes: str | None = None, due: datetime | date | None = None
) -> str:
    """What the reconciler compares to decide on an update.

    Phase 1 reminders (notes = the `[pa:]` marker, `notes` None): kind, key and title; the key covers fire_at.
    M17 reminders (clean notes, ARCHITECTURE §13.3): also the time and the notes, since a plan key has no time.
    M18: a separate due date is added only when there is one, so earlier hashes don't change.
    """
    if notes is None:
        return hashlib.sha256(f"{ReminderKind(kind).value}\n{key}\n{title}".encode()).hexdigest()
    when = fire_at.isoformat() if fire_at else ""
    text = f"{ReminderKind(kind).value}\n{key}\n{when}\n{title}\n{notes}"
    if due is not None:
        text += f"\ndue:{due.isoformat()}"
    return hashlib.sha256(text.encode()).hexdigest()


def clean_title(title: str) -> str:
    """One line, at most TITLE_MAX characters, never empty."""
    text = " ".join((title or "").split())
    return (text[: TITLE_MAX - 1] + "…" if len(text) > TITLE_MAX else text) or "(no title)"


# --- Run preflight: invalid or missing state.json (FR-23a) -----------------------------------


class StateProblem(StrEnum):
    invalid = "state_invalid"
    missing = "state_missing"  # no file, but the list already holds reminders (FR-45)
    missing_unverified = "state_missing_unverified"  # no file and the list couldn't be read


@dataclass
class StateCheck:
    """`state` is None when Reminders writes must be skipped and state.json must not be written."""

    state: State | None
    problem: StateProblem | None = None
    details: list[str] = field(default_factory=list)
    backup: Path | None = None


def _keep_invalid_copy(path: Path) -> Path | None:
    """Copy a bad state.json to backups/state-invalid-<time>.json, once per distinct file."""
    data = path.read_bytes()
    folder = path.parent / BACKUPS_DIR
    folder.mkdir(mode=0o700, exist_ok=True)
    digest = hashlib.sha256(data).digest()
    for old in folder.glob("state-invalid-*.json"):
        if hashlib.sha256(old.read_bytes()).digest() == digest:
            return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = folder / f"state-invalid-{stamp}.json"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return target


def check_state(data_dir: Path, items: list | None, keep_copy: bool = True) -> StateCheck:
    """Load state.json for a run. Never repairs or rebuilds anything (FR-23a).

    `items` is what "Agent Reminders" holds now, or None if it couldn't be read.
    A missing file is a fresh start only when the list is empty (FR-45: without
    markers, any item may be one the agent created).
    `keep_copy=False` (dry run) skips the backup copy of an invalid file.
    """
    path = data_dir / STATE_FILE
    if not path.exists():
        if items is None:
            return StateCheck(None, StateProblem.missing_unverified)
        if items:
            return StateCheck(None, StateProblem.missing)
        return StateCheck(State())
    try:
        return StateCheck(load_state(data_dir))
    except StateError as e:
        return StateCheck(None, StateProblem.invalid, e.problems, _keep_invalid_copy(path) if keep_copy else None)


# --- state rebuild: restore from a backup (FR-45, ARCHITECTURE §13.3) ------------------------------


@dataclass
class RestorePlan:
    source: Path  # the backup restored from
    state: State
    counts: dict[str, int]  # tracked reminders kept, by source_type
    dropped: int  # tracked reminders no longer in the list: left out
    skipped_invalid: int  # newer backups that failed to load


def newest_valid_backup(data_dir: Path) -> tuple[Path, State, int] | None:
    """The newest backup of state.json that loads, with the number of newer invalid ones; None if none loads."""
    skipped = 0
    for path in reversed(backups_of(data_dir / STATE_FILE)):
        try:
            return path, read_state_file(path), skipped
        except (StateError, OSError):
            skipped += 1
    return None


def plan_restore(data_dir: Path, item_ids: set[str]) -> RestorePlan | None:
    """The newest valid backup, keeping only reminders whose IDs are still in the list. Writes nothing."""
    found = newest_valid_backup(data_dir)
    if found is None:
        return None
    path, state, skipped = found
    kept = {k: r for k, r in state.reminders.items() if r.reminder_id in item_ids}
    restored = state.model_copy(update={"reminders": kept})
    counts = Counter(r.source_type.value for r in kept.values())
    return RestorePlan(path, State.model_validate(restored.model_dump()), dict(sorted(counts.items())), len(state.reminders) - len(kept), skipped)


def write_restored(data_dir: Path, state: State) -> Path | None:
    """Back up the current state.json (if any), then write the restored (or fresh) one."""
    return save_state(data_dir, state)
