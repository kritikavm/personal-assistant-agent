"""Fake job tracker sheet (EVALS §11.1): both tabs in memory, values stored exactly as written (RAW)."""

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from assistant.integrations.sheets import HEADERS, VALUE_INPUT, CellWrite, RowAppend, SheetRead, SheetsError, SheetStatus, Tab

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
SHEET_ID = "fake-sheet-0123456789abcdef"


def load_sheet_states() -> dict[str, Any]:
    return json.loads((FIXTURES / "sheet_states" / "sheets.json").read_text())


class FakeSheets:
    def __init__(self, tabs: dict[Tab, list[list[str]]] | None = None, *, header: dict[Tab, list[str]] | None = None, status: SheetStatus = SheetStatus.ok):
        self.header = {t: list((header or {}).get(t, HEADERS[t])) for t in Tab}
        self.tabs = {t: [list(r) for r in (tabs or {}).get(t, [])] for t in Tab}
        self.state = status
        self.calls: list[tuple] = []
        self.value_inputs: list[str] = []
        self.fail_write = False
        self.fail_read = False
        self.after_write: Callable[["FakeSheets"], None] | None = None  # e.g. I sort the sheet mid-run

    @classmethod
    def from_rows(cls, applications: list[dict[str, str]] = (), direct: list[dict[str, str]] = (), **kw: Any) -> "FakeSheets":
        tabs = {
            Tab.applications: [[r.get(h, "") for h in HEADERS[Tab.applications]] for r in applications],
            Tab.direct: [[r.get(h, "") for h in HEADERS[Tab.direct]] for r in direct],
        }
        return cls(tabs, **kw)

    def status(self, spreadsheet_id: str) -> SheetStatus:
        self.calls.append(("status", spreadsheet_id))
        return self.state

    def read(self, spreadsheet_id: str) -> SheetRead:
        self.calls.append(("read", spreadsheet_id))
        if self.fail_read:
            raise SheetsError("read")
        return SheetRead(header={t: list(self.header[t]) for t in Tab}, rows=copy.deepcopy(self.tabs))

    def headers(self, spreadsheet_id: str) -> dict[Tab, list[str]]:
        self.calls.append(("headers", spreadsheet_id))
        if self.fail_read:
            raise SheetsError("read")
        return {t: list(self.header[t]) for t in Tab}

    def write(self, spreadsheet_id: str, cells: list[CellWrite], appends: list[RowAppend], value_input: str = VALUE_INPUT) -> None:
        self.calls.append(("write", spreadsheet_id, len(cells), len(appends)))
        self.value_inputs.append(value_input)
        if self.fail_write:
            raise SheetsError("write")
        for c in cells:  # like the real client: a column the sheet doesn't have stops the write
            assert isinstance(c.value, str)
            if c.column not in self.header[c.tab]:
                raise SheetsError("column_missing")
            col = self.header[c.tab].index(c.column)
            row = self.tabs[c.tab][c.row - 2]
            row.extend([""] * (col + 1 - len(row)))
            row[col] = c.value
        for a in appends:
            assert all(isinstance(v, str) for v in a.values.values())
            if set(a.values) - set(self.header[a.tab]):
                raise SheetsError("column_missing")
            self.tabs[a.tab].append([a.values.get(h, "") for h in self.header[a.tab]])
        if self.after_write:
            self.after_write(self)

    def rows(self, tab: Tab) -> list[dict[str, str]]:
        return [{h: (r[i] if i < len(r) else "") for i, h in enumerate(self.header[tab])} for r in self.tabs[tab]]

    def writes(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "write"]
