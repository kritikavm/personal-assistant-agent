"""The job tracker Google Sheet (M18, PRD FR-51–FR-56, S-26).

Step 2 (2026-11-25): the interface and the sheet layout. Step 6 (2026-11-30): the real client,
`GoogleSheetsClient` (ARCHITECTURE §14.12), with `drive.file` only. Its only API calls:
- `spreadsheets.create` and, right after it on the new sheet only, `spreadsheets.batchUpdate` (dropdowns,
  the green rule): both inside `create()`, used only by `assistant jobs setup`;
- `spreadsheets.get` with a fields mask (tab IDs, titles and row counts), `values.batchGet` and
  `values.batchUpdate`, on the stored sheet ID. New rows are written into the empty rows below the last
  used row, never inserted (fixed 2026-11-30: an inserted row under the header copied its bold and fell
  outside the green rule and the dropdowns, which Google moved down);
- Drive `files.get(fields="trashed")` on the stored sheet ID.
Every value write uses VALUE_INPUT (RAW). Nothing is logged here; cell text never leaves this module but
to the caller.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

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
# M19 step 2 (PRD FR-70): written when present, never required, so a sheet made before it keeps working.
EMAIL_SUBJECT = "Email subject"
EMAIL_STATUS = "Email status"  # PRD FR-57b (2026-12-09): Direct emails, Action needed / Replied / Ignored
OPTIONAL_HEADERS = {Tab.applications: (EMAIL_SUBJECT,), Tab.direct: (EMAIL_STATUS,)}
CREATE_HEADERS = {t: HEADERS[t] + OPTIONAL_HEADERS[t] for t in Tab}  # a new sheet gets every column, the optional ones last

STATUSES = ("Applied", "Action needed", "Rejected", "Closed")  # dropdown (FR-53)
EMAIL_STATUSES = ("Action needed", "Replied", "Ignored")  # dropdown (FR-57b)
MY_ACTIONS = {Tab.applications: ("In progress", "Done"), Tab.direct: ("In progress", "Done", "Ignore")}  # dropdowns (FR-57b: no To do)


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
    """A new row, as {header: value}; headers not given stay empty (My action always: FR-57b)."""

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
        """One `values.batchUpdate` with VALUE_INPUT: a range per changed cell, and each new row in the
        empty rows below the last used row (never inserted)."""
        ...

    def headers(self, spreadsheet_id: str) -> dict[Tab, list[str]]:
        """The header row of each tab only (for `doctor`); a missing tab has no entry."""
        ...


class SheetFull(SheetsError):
    """A tab has no empty rows left for the new rows. Nothing was written; I add rows at the bottom."""


class SheetCreateIncomplete(SheetsError):
    """The spreadsheet was created but its dropdowns or green rule couldn't be added. Not saved."""

    def __init__(self, spreadsheet_id: str):
        self.spreadsheet_id = spreadsheet_id
        super().__init__("formatting failed")


@dataclass(frozen=True)
class CreatedSheet:
    spreadsheet_id: str
    tabs: dict[Tab, int]  # Sheets sheetId of each tab (kept in jobs.json, so a renamed tab still works)


SHEET_TITLE = "Job tracker"  # FR-51
GREEN = {"red": 0.85, "green": 0.94, "blue": 0.83}  # Q12: Action needed rows
DROPDOWNS = {
    (Tab.applications, STATUS): STATUSES, (Tab.applications, MY_ACTION): MY_ACTIONS[Tab.applications],
    (Tab.direct, MY_ACTION): MY_ACTIONS[Tab.direct], (Tab.direct, EMAIL_STATUS): EMAIL_STATUSES,
}
GREEN_ON = {Tab.applications: STATUS, Tab.direct: EMAIL_STATUS}  # the column whose "Action needed" colours the row (Q12, FR-57b)


def _dropdown(sheet_id: int, col: int, choices: tuple[str, ...]) -> dict[str, Any]:
    """Warn on other values, don't reject them (decided 2026-11-30)."""
    return {"setDataValidation": {
        "range": {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": col, "endColumnIndex": col + 1},
        "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in choices]}, "strict": False, "showCustomUi": True},
    }}  # fmt: skip


def _green(sheet_id: int, on_col: int, start: int, end: int) -> dict[str, Any]:
    return {"addConditionalFormatRule": {"index": 0, "rule": {
        "ranges": [{"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": start, "endColumnIndex": end}],
        "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": f'=${column_letter(on_col)}2="Action needed"'}]},
                        "format": {"backgroundColor": GREEN}},
    }}}  # fmt: skip


def column_letter(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


def _quote(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def _default_build(api: str, version: str, credentials: Any) -> Any:
    from googleapiclient.discovery import build

    return build(api, version, credentials=credentials, cache_discovery=False)


class GoogleSheetsClient:
    """The real job tracker client (S-26). `tabs` are the sheetIds from jobs.json; tabs are found by ID,
    so renaming one keeps working, and a deleted tab reads as missing (the layout check names its columns)."""

    RETRIES = 2

    def __init__(self, credentials: Callable[[], Any], tabs: dict[Tab, int], build: Callable[[str, str, Any], Any] | None = None):
        self.credentials, self.tabs, self.build = credentials, dict(tabs), build
        self._sheets = self._drive = None

    # --- services (built on first use, so a Keychain or network problem becomes a SheetsError) ---

    def _creds(self) -> Any:
        creds = self.credentials()
        if creds is None:  # no Keychain login: never let Google's library look for another one
            raise SheetsError("not_connected")
        return creds

    def _api(self, name: str) -> Any:
        if name == "drive":
            if self._drive is None:
                self._drive = (self.build or _default_build)("drive", "v3", self._creds())
            return self._drive
        if self._sheets is None:
            self._sheets = (self.build or _default_build)("sheets", "v4", self._creds())
        return self._sheets

    def _run(self, make: Callable[[], Any]) -> Any:
        try:
            return make().execute(num_retries=self.RETRIES)
        except SheetsError:
            raise
        except Exception as e:  # noqa: BLE001 - HttpError, transport, login: the caller sees one error type
            raise SheetsError(e.__class__.__name__) from None

    # --- the calls ---

    def status(self, spreadsheet_id: str) -> SheetStatus:
        from googleapiclient.errors import HttpError

        try:
            meta = self._api("drive").files().get(fileId=spreadsheet_id, fields="trashed").execute(num_retries=self.RETRIES)
        except HttpError as e:
            if e.resp.status == 404:
                return SheetStatus.not_found
            if e.resp.status == 403:
                return SheetStatus.no_access
            raise SheetsError(f"HttpError{e.resp.status}") from None
        except SheetsError:
            raise
        except Exception as e:  # noqa: BLE001
            raise SheetsError(e.__class__.__name__) from None
        return SheetStatus.trashed if meta.get("trashed") else SheetStatus.ok

    def _meta(self, spreadsheet_id: str) -> dict[Tab, tuple[str, int, int]]:
        """Each saved tab's current title, row count and column count (the grid size, used or not)."""
        meta = self._run(lambda: self._api("sheets").spreadsheets().get(
            spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title,gridProperties(rowCount,columnCount))"))  # fmt: skip
        by_id = {}
        for p in (s["properties"] for s in meta.get("sheets", [])):
            grid = p.get("gridProperties", {})
            by_id[p["sheetId"]] = (p["title"], int(grid.get("rowCount", 0)), int(grid.get("columnCount", 0)))
        return {tab: by_id[sid] for tab, sid in self.tabs.items() if sid in by_id}

    def _titles(self, spreadsheet_id: str) -> dict[Tab, str]:
        return {t: m[0] for t, m in self._meta(spreadsheet_id).items()}

    def _get(self, spreadsheet_id: str, titles: dict[Tab, str], suffix: str = "") -> dict[Tab, list[list[str]]]:
        order = [t for t in Tab if t in titles]
        if not order:
            return {}
        ranges = [_quote(titles[t]) + suffix for t in order]
        got = self._run(lambda: self._api("sheets").spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id, ranges=ranges, valueRenderOption="FORMATTED_VALUE", majorDimension="ROWS"))  # fmt: skip
        out = {}
        for tab, vr in zip(order, got.get("valueRanges", []), strict=False):
            out[tab] = [[str(v) for v in row] for row in vr.get("values", [])]
        return out

    def read(self, spreadsheet_id: str) -> SheetRead:
        tables = self._get(spreadsheet_id, self._titles(spreadsheet_id))
        return SheetRead(header={t: (v[0] if v else []) for t, v in tables.items()}, rows={t: v[1:] for t, v in tables.items()})

    def headers(self, spreadsheet_id: str) -> dict[Tab, list[str]]:
        return {t: (v[0] if v else []) for t, v in self._get(spreadsheet_id, self._titles(spreadsheet_id), "!1:1").items()}

    def write(self, spreadsheet_id: str, cells: list[CellWrite], appends: list[RowAppend]) -> None:
        """Both tabs are read again first: the headers, so a column moved during the run is still written in
        the right place, and the last used row (in any column, mine included), so new rows go into the empty
        rows below it. Those rows already carry normal text, the dropdowns and the green rule; nothing is
        inserted, so no row moves. One `values.batchUpdate`, RAW."""
        if not cells and not appends:
            return
        meta = self._meta(spreadsheet_id)
        titles = {t: m[0] for t, m in meta.items()}
        tables = self._get(spreadsheet_id, titles)
        header = {t: (v[0] if v else []) for t, v in tables.items()}

        def col(tab: Tab, name: str) -> int:
            if tab not in header or name not in header[tab]:
                raise SheetsError("column_missing")
            return header[tab].index(name)

        data = [{"range": f"{_quote(titles[c.tab])}!{column_letter(col(c.tab, c.column))}{c.row}", "values": [[c.value]]} for c in cells]
        next_row = {t: len(v) + 1 for t, v in tables.items()}  # batchGet leaves out empty rows at the end
        for a in appends:
            for name in a.values:
                col(a.tab, name)
            n, width = next_row[a.tab], len(header[a.tab])
            if n > meta[a.tab][1]:
                raise SheetFull(a.tab.value)
            data.append({"range": f"{_quote(titles[a.tab])}!A{n}:{column_letter(width - 1)}{n}", "values": [[a.values.get(h, "") for h in header[a.tab]]]})
            next_row[a.tab] = n + 1
        if any(not isinstance(v, str) for d in data for row in d["values"] for v in row):
            raise SheetsError("not_text")
        self._run(lambda: self._api("sheets").spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id, body={"valueInputOption": VALUE_INPUT, "data": data}))  # fmt: skip

    def create(self, timezone: str, title: str = SHEET_TITLE) -> CreatedSheet:
        """`assistant jobs setup` only (FR-51): two tabs, bold frozen header, hidden Row ID, then the
        dropdowns (other values warned about, not rejected; decided 2026-11-30) and the green rule (Q12)."""
        sheets = []
        for i, tab in enumerate(Tab):
            heads = CREATE_HEADERS[tab]
            sheets.append({
                "properties": {"sheetId": i, "title": TAB_TITLES[tab], "index": i, "gridProperties": {"frozenRowCount": 1}},
                "data": [{"startRow": 0, "startColumn": 0,
                          "rowData": [{"values": [{"userEnteredValue": {"stringValue": h}, "userEnteredFormat": {"textFormat": {"bold": True}}} for h in heads]}],
                          "columnMetadata": [{"hiddenByUser": h == ROW_ID} for h in heads]}],
            })  # fmt: skip
        body = {"properties": {"title": title, "timeZone": timezone}, "sheets": sheets}
        made = self._run(lambda: self._api("sheets").spreadsheets().create(body=body, fields="spreadsheetId,sheets.properties(sheetId,title)"))
        sid = made["spreadsheetId"]
        by_title = {s["properties"]["title"]: s["properties"]["sheetId"] for s in made.get("sheets", [])}
        tabs = {tab: by_title[TAB_TITLES[tab]] for tab in Tab if TAB_TITLES[tab] in by_title}
        if len(tabs) != len(Tab):
            raise SheetCreateIncomplete(sid)
        requests = [_dropdown(tabs[tab], CREATE_HEADERS[tab].index(name), choices) for (tab, name), choices in DROPDOWNS.items()]
        requests += [_green(tabs[tab], CREATE_HEADERS[tab].index(on), 0, len(CREATE_HEADERS[tab])) for tab, on in GREEN_ON.items()]
        try:
            self._run(lambda: self._api("sheets").spreadsheets().batchUpdate(spreadsheetId=sid, body={"requests": requests}))
        except SheetsError:
            raise SheetCreateIncomplete(sid) from None
        self.tabs = tabs
        return CreatedSheet(sid, tabs)

    def missing_columns(self, spreadsheet_id: str) -> list[str]:
        """The optional columns the stored sheet lacks (for `jobs setup --upgrade` and its question)."""
        header = self.headers(spreadsheet_id)
        return [h for tab in Tab for h in OPTIONAL_HEADERS[tab] if h not in header.get(tab, [])]

    def upgrade(self, spreadsheet_id: str) -> list[str]:
        """`assistant jobs setup --upgrade` only: add the optional columns the stored sheet lacks. Returns the
        headers added ([] if none). Email subject (M19 step 2, FR-70): Applications, bold, inside the green rule.
        Email status (FR-57b, 2026-12-09): Direct emails, bold, its dropdown, a green rule on the Direct tab keyed
        on it, and the new My action dropdowns on both tabs. Each header goes in the first empty column of row 1
        (`values.batchUpdate`, RAW); then one `spreadsheets.batchUpdate` per column. Columns are found by header."""
        meta = self._meta(spreadsheet_id)
        if any(tab not in meta for tab in Tab):
            raise SheetsError("tab_missing")
        tables = self._get(spreadsheet_id, {t: m[0] for t, m in meta.items()}, "!1:1")
        header = {t: (tables.get(t) or [[]])[0] for t in Tab}
        added = []
        for tab, name in ((Tab.applications, EMAIL_SUBJECT), (Tab.direct, EMAIL_STATUS)):
            if name in header[tab]:
                continue
            needed = (STATUS,) if tab is Tab.applications else (MY_ACTION,)
            if any(h not in header[tab] for h in needed) or (tab is Tab.direct and MY_ACTION not in header[Tab.applications]):
                raise SheetsError("column_missing")
            title, _, columns = meta[tab]
            col = len(header[tab])  # batchGet leaves out empty cells at the end of the row
            if col >= columns:
                raise SheetsError("no_empty_column")
            self._run(lambda: self._api("sheets").spreadsheets().values().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"valueInputOption": VALUE_INPUT, "data": [{"range": f"{_quote(title)}!{column_letter(col)}1", "values": [[name]]}]}))  # fmt: skip
            header[tab] = [*header[tab], name]
            sid = self.tabs[tab]
            requests: list[dict[str, Any]] = [{"repeatCell": {
                "range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": col, "endColumnIndex": col + 1},
                "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}}, "fields": "userEnteredFormat.textFormat.bold"}}]  # fmt: skip
            if tab is Tab.applications:
                requests.append(_green(sid, header[tab].index(STATUS), col, col + 1))  # the existing rule covers the other columns
            else:
                requests.append(_dropdown(sid, col, EMAIL_STATUSES))
                requests.append(_green(sid, col, 0, col + 1))
                for t in Tab:
                    requests.append(_dropdown(self.tabs[t], header[t].index(MY_ACTION), MY_ACTIONS[t]))
            try:
                self._run(lambda: self._api("sheets").spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}))
            except SheetsError:
                raise SheetsError(f"formatting_failed:{name}") from None
            added.append(name)
        return added
