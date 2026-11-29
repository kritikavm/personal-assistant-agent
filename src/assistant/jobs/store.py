"""`data/jobs.json` (ARCHITECTURE §14.3): the sheet's ID, the reading window, processed Gmail IDs and
where each row came from. No email text, subject, name or address (S-30).

Untrusted on load like `state.json` (S-17): anything off-schema is rejected with field paths, never
values. Each save validates again, backs up the old file and writes atomically with mode 600.
"""

import json
import re
from datetime import date, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, StringConstraints, ValidationError, model_validator

from assistant.integrations.sheets import Tab
from assistant.schemas import _Strict
from assistant.tasks_store import atomic_write_json, backup

JOBS_FILE = "jobs.json"
KEEP_PROCESSED = timedelta(days=120)  # longer than the backfill (ARCHITECTURE §14.3)

GmailId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{6,32}$")]
RowId = Annotated[str, StringConstraints(pattern=r"^r-\d{6}$")]
ROW_ID_RE = re.compile(r"r-\d{6}")


class RowOrigin(StrEnum):
    backfill = "backfill"  # blank My action never flagged (Q11)
    run = "run"
    hand = "hand"  # a row I added in the sheet


class JobRow(_Strict):
    tab: Tab
    origin: RowOrigin
    thread_id: GmailId | None = None  # Tab 2 only: one row per Gmail thread (Q14)
    action_since: date | None = None  # the open ask's date (Tab 1 Action needed, Tab 2 a non-suspicious ask)
    deadline: date | AwareDatetime | None = None

    @model_validator(mode="after")
    def _thread_only_on_direct(self) -> "JobRow":
        if self.thread_id is not None and self.tab is not Tab.direct:
            raise ValueError("thread_id is only for direct rows")
        return self


class JobsState(_Strict):
    schema_version: Literal[1] = 1
    spreadsheet_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{20,100}$")] | None = None
    tabs: dict[Tab, int] = {}  # Sheets sheetId of each tab
    last_read: AwareDatetime | None = None
    backfilled_at: AwareDatetime | None = None  # set when `jobs backfill` finishes; a second one is refused (step 4)
    processed: dict[GmailId, date] = {}
    rows: dict[RowId, JobRow] = {}

    @model_validator(mode="after")
    def _one_row_per_thread(self) -> "JobsState":
        threads = [r.thread_id for r in self.rows.values() if r.thread_id is not None]
        if len(set(threads)) != len(threads):
            raise ValueError("rows: the same thread_id appears on more than one row")
        return self

    def row_for_thread(self, thread_id: str) -> str | None:
        return next((rid for rid, r in self.rows.items() if r.thread_id == thread_id), None)

    def next_row_id(self, taken: set[str] = frozenset()) -> str:
        used = {int(r[2:]) for r in (*self.rows, *taken) if ROW_ID_RE.fullmatch(r)}
        return f"r-{(max(used) + 1 if used else 1):06d}"

    def prune(self, today: date) -> int:
        """Drop processed IDs older than KEEP_PROCESSED. Returns how many."""
        old = [k for k, d in self.processed.items() if d < today - KEEP_PROCESSED]
        for k in old:
            del self.processed[k]
        return len(old)


class JobsStateError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def _paths(err: ValidationError) -> list[str]:
    out = []
    for e in err.errors():
        loc = list(e["loc"])
        if len(loc) > 1 and loc[0] in ("processed", "rows", "tabs"):
            loc[1] = "*"  # keys come from the file
        out.append(f"{JOBS_FILE}: {'.'.join(str(p) for p in loc) or 'file'}: {e['msg'].removeprefix('Value error, ')}")
    return out


def load_jobs(data_dir: Path) -> JobsState:
    path = data_dir / JOBS_FILE
    if not path.exists():
        return JobsState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise JobsStateError([f"{JOBS_FILE}: not valid JSON ({e.__class__.__name__})"]) from None
    try:
        return JobsState.model_validate(raw)
    except ValidationError as e:
        raise JobsStateError(_paths(e)) from None


def save_jobs(data_dir: Path, state: JobsState) -> Path | None:
    checked = JobsState.model_validate(state.model_dump())
    saved = backup(data_dir / JOBS_FILE)
    atomic_write_json(data_dir / JOBS_FILE, checked.model_dump(mode="json"))
    return saved

