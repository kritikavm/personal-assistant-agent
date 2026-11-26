"""The job tracker Google Sheet (M18, PRD FR-51–FR-56, S-26).

Step 2 (2026-11-25): the interface and the sheet layout. The real client (Sheets API with `drive.file`,
`spreadsheets.create`, `values.batchGet`, `values.batchUpdate` and `append`, Drive `files.get` with
`fields=trashed` only) is added in step 6. Every write uses VALUE_INPUT, and only on the stored sheet ID.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

VALUE_INPUT = "RAW"  # S-26: cells are never parsed as formulas (codebase test)


class Tab(StrEnum):
    applications = "applications"
    direct = "direct"


TAB_TITLES = {Tab.applications: "Applications", Tab.direct: "Direct emails"}

# Column headers (FR-53, FR-56). Columns are found by header, so I can reorder them; a missing one stops
# the jobs step (FR-62). Columns I add are never read or written.
JOB_ID, DATE_APPLIED, JOB_TITLE, COMPANY, STATUS, COMMENT, MY_ACTION, ROW_ID = (
    "Job ID", "Date applied", "Job title", "Company", "Application status", "Comment", "My action", "Row ID",
)
SENDER, SUBJECT, DATE_RECEIVED = "Sender name", "Subject", "Date received"
HEADERS = {
    Tab.applications: (JOB_ID, DATE_APPLIED, JOB_TITLE, COMPANY, STATUS, COMMENT, MY_ACTION, ROW_ID),
    Tab.direct: (SENDER, SUBJECT, DATE_RECEIVED, COMMENT, MY_ACTION, ROW_ID),
}

STATUSES = ("Applied", "Action needed", "Rejected", "Closed")  # dropdown (FR-53)
MY_ACTIONS = ("To do", "In progress", "Done")  # dropdown (FR-57)


class SheetStatus(StrEnum):
    ok = "ok"
    trashed = "sheet_trashed"
    not_found = "sheet_missing"
    no_access = "sheet_no_access"


@dataclass(frozen=True)
class CellWrite:
    """One cell: `row` is the sheet row number (1 = header), `column` the header it's under."""

    tab: Tab
    row: int
    column: str
    value: str


@dataclass(frozen=True)
class RowAppend:
    """A new row, as {header: value}; headers not given stay empty (My action included, unless To do)."""

    tab: Tab
    values: dict[str, str]


@dataclass
class SheetRead:
    """Both tabs as read: each a header row and the rows below it, as text (RAW values)."""

    header: dict[Tab, list[str]] = field(default_factory=dict)
    rows: dict[Tab, list[list[str]]] = field(default_factory=dict)


class SheetsError(Exception):
    """The sheet couldn't be read or written. The jobs step stops; the window doesn't move (FR-62)."""


@runtime_checkable
class SheetsClient(Protocol):
    def status(self, spreadsheet_id: str) -> SheetStatus:
        """Drive `files.get(fields="trashed")` on the stored ID only."""
        ...

    def read(self, spreadsheet_id: str) -> SheetRead:
        """`values.batchGet` of both tabs."""
        ...

    def write(self, spreadsheet_id: str, cells: list[CellWrite], appends: list[RowAppend]) -> None:
        """`values.batchUpdate` (one range per changed cell) and `append`, both with VALUE_INPUT."""
        ...
