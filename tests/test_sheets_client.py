"""M18 step 6: the real Sheets client against a recording fake of googleapiclient (no network),
`assistant jobs setup` and `doctor`'s Job sheet line (ARCHITECTURE §14.12, S-26)."""

import json
import os
import shutil
from pathlib import Path

import httplib2
import pytest
from googleapiclient.errors import HttpError
from typer.testing import CliRunner

from assistant import cli, config
from assistant.guard import DRIVE_FILE_SCOPE, GMAIL_SCOPE, READONLY_SCOPE
from assistant.integrations.sheets import (
    HEADERS,
    MY_ACTIONS,
    ROW_ID,
    STATUSES,
    TAB_TITLES,
    CREATE_HEADERS,
    EMAIL_STATUS,
    EMAIL_STATUSES,
    EMAIL_SUBJECT,
    CellWrite,
    GoogleSheetsClient,
    RowAppend,
    SheetCreateIncomplete,
    SheetFull,
    SheetsClient,
    SheetsError,
    SheetStatus,
    Tab,
    column_letter,
)
from assistant.jobs.store import load_jobs, save_jobs, JobsState
from tests.fakes.sheets import FakeSheets

ROOT = Path(__file__).resolve().parents[1]
SID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
TABS = {Tab.applications: 0, Tab.direct: 1}
APP, DIR = TAB_TITLES[Tab.applications], TAB_TITLES[Tab.direct]


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": status}), b"{}")


class Call:
    def __init__(self, api, log, name, kwargs):
        self.api, self.log, self.name, self.kwargs = api, log, name, kwargs

    def execute(self, num_retries=0):
        self.log.append((self.name, self.kwargs, num_retries))
        return self.api.answer(self.name, self.kwargs)


class Node:
    """service.spreadsheets().values().batchGet(...) etc.; any chain is recorded by its dotted name."""

    def __init__(self, api, log, path=""):
        self.api, self.log, self.path = api, log, path

    def __getattr__(self, name):
        def step(*args, **kwargs):
            assert not args, "the client passes keyword arguments only"
            path = f"{self.path}.{name}" if self.path else name
            if kwargs or name in ("execute",):
                return Call(self.api, self.log, path, kwargs)
            return Node(self.api, self.log, path)

        return step


class FakeGoogle:
    """Both services and a sheet in memory, modelling the Google behaviour that matters here:
    - each tab is a grid of `rows` rows; row 1 is the bold header, rows 2.. are the "data" rows set up by
      `create` (normal text, dropdowns, inside the green rule);
    - a values write lands only in existing rows ("exceeds grid limits" past the end);
    - `values.append` with INSERT_ROWS inserts new rows below the table, copying the row above's format
      (the header's bold on an empty tab) and outside the rule (the bug found live 2026-11-30)."""

    def __init__(self, tabs=None, titles=None, trashed=False, rows=1000):
        self.log: list[tuple] = []
        self.built: list[tuple] = []
        self.titles = titles or {0: APP, 1: DIR}
        self.values = {self.titles[i]: [list(HEADERS[t])] for t, i in TABS.items() if i in self.titles}
        for title, vals in (tabs or {}).items():
            self.values[title] = vals
        self.grid = {title: rows for title in self.values}
        self.format = {title: ["header"] + ["data"] * (rows - 1) for title in self.values}
        self.trashed = trashed
        self.columns = 26
        self.errors: dict[str, Exception] = {}

    def build(self, api, version, credentials):
        self.built.append((api, version))
        return Node(self, self.log, api)

    def _title(self, a1):
        title, _, rest = a1.partition("!")
        return title.strip("'").replace("''", "'"), rest

    def _put(self, title, row, col, value):
        if row > self.grid[title]:
            raise http_error(400)  # exceeds grid limits
        vals = self.values.setdefault(title, [])
        while len(vals) < row:
            vals.append([])
        r = vals[row - 1]
        r.extend([""] * (col + 1 - len(r)))
        r[col] = value
        while vals and not any(v != "" for v in vals[-1]):  # Google's batchGet leaves out empty rows at the end
            vals.pop()

    def answer(self, name, kw):
        if name in self.errors:
            raise self.errors[name]
        if name == "drive.files.get":
            return {"trashed": self.trashed}
        if name == "sheets.spreadsheets.get":
            return {"sheets": [{"properties": {"sheetId": i, "title": t, "gridProperties": {"rowCount": self.grid.get(t, 1000), "columnCount": self.columns}}} for i, t in self.titles.items()]}
        if name == "sheets.spreadsheets.values.batchGet":
            out = []
            for r in kw["ranges"]:
                title, suffix = self._title(r)
                vals = self.values.get(title, [])
                out.append({"values": [list(x) for x in (vals[:1] if suffix == "1:1" else vals)]})
            return {"valueRanges": out}
        if name == "sheets.spreadsheets.values.batchUpdate":
            for d in kw["body"]["data"]:
                title, a1 = self._title(d["range"])
                first = a1.split(":")[0]
                letters = "".join(ch for ch in first if ch.isalpha())
                row = int("".join(ch for ch in first if ch.isdigit()))
                col0 = sum((ord(ch) - 64) * 26**i for i, ch in enumerate(reversed(letters))) - 1
                for j, v in enumerate(d["values"][0]):
                    self._put(title, row, col0 + j, v)
            return {}
        if name == "sheets.spreadsheets.values.append":
            title, _ = self._title(kw["range"])
            at = len(self.values[title])  # below the table
            for k, row in enumerate(kw["body"]["values"]):
                self.format[title].insert(at + k, self.format[title][at + k - 1])  # copies the row above
                self.grid[title] += 1
                self.values[title].insert(at + k, list(row))
            return {}
        if name == "sheets.spreadsheets.create":
            return {"spreadsheetId": SID, "sheets": [{"properties": {"sheetId": s["properties"]["sheetId"], "title": s["properties"]["title"]}} for s in kw["body"]["sheets"]]}
        return {}

    def calls(self, name=None):
        return [c for c in self.log if name is None or c[0] == name]

    def row_format(self, title, row):
        return self.format[title][row - 1]


def client(g: FakeGoogle, tabs=TABS) -> GoogleSheetsClient:
    return GoogleSheetsClient(lambda: "creds", tabs, build=g.build)


# --- status: Drive `trashed` only ----------------------------------------------------------------------------


@pytest.mark.parametrize("trashed, expected", [(False, SheetStatus.ok), (True, SheetStatus.trashed)])
def test_status_reads_only_the_trashed_flag(trashed, expected):
    g = FakeGoogle(trashed=trashed)
    assert client(g).status(SID) is expected
    assert g.calls() == [("drive.files.get", {"fileId": SID, "fields": "trashed"}, 2)]


@pytest.mark.parametrize("code, expected", [(404, SheetStatus.not_found), (403, SheetStatus.no_access)])
def test_status_maps_404_and_403(code, expected):
    g = FakeGoogle()
    g.errors["drive.files.get"] = http_error(code)
    assert client(g).status(SID) is expected


@pytest.mark.parametrize("error", [http_error(500), http_error(429), OSError("offline")])
def test_status_other_errors_are_sheets_errors(error):
    g = FakeGoogle()
    g.errors["drive.files.get"] = error
    with pytest.raises(SheetsError):
        client(g).status(SID)


def test_a_login_problem_is_a_sheets_error():
    def no_login():
        raise RuntimeError("keychain")

    with pytest.raises(SheetsError):
        GoogleSheetsClient(no_login, TABS, build=FakeGoogle().build).read(SID)


# --- read and headers --------------------------------------------------------------------------------------


def test_read_finds_tabs_by_id_and_returns_text():
    g = FakeGoogle(titles={0: "My apps (renamed)", 1: DIR}, tabs={"My apps (renamed)": [list(HEADERS[Tab.applications]), ["", "2026-11-30", "Analyst", "Acme"]]})
    r = client(g).read(SID)
    assert r.header[Tab.applications] == list(HEADERS[Tab.applications]) and r.rows[Tab.applications] == [["", "2026-11-30", "Analyst", "Acme"]]
    assert r.header[Tab.direct] == list(HEADERS[Tab.direct]) and r.rows[Tab.direct] == []
    get = g.calls("sheets.spreadsheets.get")[0][1]
    assert get == {"spreadsheetId": SID, "fields": "sheets.properties(sheetId,title,gridProperties(rowCount,columnCount))"}
    bg = g.calls("sheets.spreadsheets.values.batchGet")[0][1]
    assert bg["ranges"] == ["'My apps (renamed)'", f"'{DIR}'"] and bg["valueRenderOption"] == "FORMATTED_VALUE" and bg["spreadsheetId"] == SID


def test_a_deleted_tab_reads_as_missing_so_the_layout_check_names_it():
    from assistant.jobs.rules import SheetLayoutError, parse_sheet

    g = FakeGoogle(titles={1: DIR})
    r = client(g).read(SID)
    assert Tab.applications not in r.header
    with pytest.raises(SheetLayoutError) as e:
        parse_sheet(r, JobsState())
    assert "applications: Row ID" in e.value.missing


def test_quotes_in_a_tab_title_are_escaped():
    g = FakeGoogle(titles={0: "Kritika's apps", 1: DIR}, tabs={"Kritika's apps": [list(HEADERS[Tab.applications])]})
    client(g).read(SID)
    assert g.calls("sheets.spreadsheets.values.batchGet")[0][1]["ranges"][0] == "'Kritika''s apps'"


def test_headers_reads_row_1_only():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications]), ["secret row"]]})
    h = client(g).headers(SID)
    assert h == {t: list(HEADERS[t]) for t in Tab}
    assert all(r.endswith("!1:1") for r in g.calls("sheets.spreadsheets.values.batchGet")[0][1]["ranges"])


# --- write ---------------------------------------------------------------------------------------------------


def test_write_puts_cells_under_their_header_with_raw():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications])] + [["x"]] * 4, DIR: [list(HEADERS[Tab.direct]), ["y"]]})
    client(g).write(SID, [CellWrite(Tab.applications, 5, "Application status", "Rejected"), CellWrite(Tab.direct, 2, "Comment", "'=1+1")], [])
    up = g.calls("sheets.spreadsheets.values.batchUpdate")
    assert len(up) == 1
    body = up[0][1]["body"]
    assert body["valueInputOption"] == "RAW"
    assert body["data"] == [{"range": f"'{APP}'!E5", "values": [["Rejected"]]}, {"range": f"'{DIR}'!D2", "values": [["'=1+1"]]}]
    assert g.calls("sheets.spreadsheets.values.append") == []


def test_write_follows_a_column_i_moved():
    moved = ["Company", "Job ID", "Date applied", "Job title", "Notes (mine)", "Application status", "Comment", "My action", "Row ID"]
    g = FakeGoogle(tabs={APP: [moved, ["a"], ["b"]]})
    client(g).write(SID, [CellWrite(Tab.applications, 3, "Application status", "Closed")], [])
    assert g.calls("sheets.spreadsheets.values.batchUpdate")[0][1]["body"]["data"][0]["range"] == f"'{APP}'!F3"


NEW = {"Company": "Acme", "Job title": "Analyst", "Application status": "Action needed", ROW_ID: "r-000001"}


def test_a_new_row_on_an_empty_tab_goes_into_row_2_with_the_data_format():
    """The live bug (2026-11-30): an inserted row copied the header's bold and fell outside the green rule."""
    g = FakeGoogle()
    client(g).write(SID, [], [RowAppend(Tab.applications, NEW)])
    assert g.values[APP][1] == ["", "", "Analyst", "Acme", "Action needed", "", "", "r-000001"]
    assert g.row_format(APP, 2) == "data" and g.row_format(APP, 1) == "header" and g.grid[APP] == 1000  # nothing inserted
    (up,) = g.calls("sheets.spreadsheets.values.batchUpdate")
    assert up[1]["body"]["data"] == [{"range": f"'{APP}'!A2:H2", "values": [["", "", "Analyst", "Acme", "Action needed", "", "", "r-000001"]]}]
    assert up[1]["body"]["valueInputOption"] == "RAW" and g.calls("sheets.spreadsheets.values.append") == []


def test_new_rows_go_below_the_last_used_row_in_header_order():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications]), ["", "", "Old", "Co"]], DIR: [list(HEADERS[Tab.direct])]})
    client(g).write(SID, [], [RowAppend(Tab.applications, NEW), RowAppend(Tab.applications, {**NEW, ROW_ID: "r-000002"}),
                              RowAppend(Tab.direct, {"Sender name": "Priya", ROW_ID: "r-000003"})])  # fmt: skip
    data = g.calls("sheets.spreadsheets.values.batchUpdate")[0][1]["body"]["data"]
    assert [d["range"] for d in data] == [f"'{APP}'!A3:H3", f"'{APP}'!A4:H4", f"'{DIR}'!A2:F2"]
    assert data[2]["values"] == [["Priya", "", "", "", "", "r-000003"]]
    assert [g.row_format(APP, n) for n in (3, 4)] == ["data", "data"]


def test_a_cleared_row_stays_a_gap_and_nothing_moves():
    """A row I cleared (not deleted) is left empty; new rows go below the last used row, so no row shifts."""
    rows = [list(HEADERS[Tab.applications]), ["", "", "A", "Co", "", "", "", "r-000001"], [], ["", "", "C", "Co", "", "", "", "r-000003"]]
    g = FakeGoogle(tabs={APP: [list(r) for r in rows]})
    client(g).write(SID, [], [RowAppend(Tab.applications, {**NEW, ROW_ID: "r-000004"})])
    assert g.values[APP][:4] == rows and g.values[APP][4][-1] == "r-000004"


def test_my_own_column_counts_as_used():
    mine = list(HEADERS[Tab.applications]) + ["Notes (mine)"]
    g = FakeGoogle(tabs={APP: [mine, ["", "", "", "", "", "", "", "", "a note only I wrote"]]})
    client(g).write(SID, [], [RowAppend(Tab.applications, NEW)])
    assert g.calls("sheets.spreadsheets.values.batchUpdate")[0][1]["body"]["data"][0]["range"] == f"'{APP}'!A3:I3"
    assert g.values[APP][1][-1] == "a note only I wrote"


def test_a_full_tab_stops_the_write_before_anything_is_written():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications]), ["a"]]}, rows=2)
    with pytest.raises(SheetFull):
        client(g).write(SID, [CellWrite(Tab.applications, 2, "Comment", "x")], [RowAppend(Tab.applications, NEW)])
    assert g.calls("sheets.spreadsheets.values.batchUpdate") == []


def test_the_fake_shows_why_inserting_was_wrong():
    """Google's INSERT_ROWS under the header copies its format: the reason the client no longer appends."""
    g = FakeGoogle()
    g.answer("sheets.spreadsheets.values.append", {"range": f"'{APP}'", "body": {"values": [["x"]]}})
    assert g.row_format(APP, 2) == "header"


def test_cells_and_new_rows_go_in_one_call():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications]), ["a"]]})
    client(g).write(SID, [CellWrite(Tab.applications, 2, "Comment", "x")], [RowAppend(Tab.direct, {ROW_ID: "r-000009"})])
    assert len(g.calls("sheets.spreadsheets.values.batchUpdate")) == 1


def test_nothing_to_write_makes_no_call():
    g = FakeGoogle()
    client(g).write(SID, [], [])
    assert g.calls() == []


@pytest.mark.parametrize("change", [
    {"cells": [CellWrite(Tab.applications, 2, "Comment", "x")]},
    {"appends": [RowAppend(Tab.applications, {"Comment": "x"})]},
])  # fmt: skip
def test_a_missing_column_stops_the_write_before_anything_is_written(change):
    g = FakeGoogle(tabs={APP: [[h for h in HEADERS[Tab.applications] if h != "Comment"]]})
    with pytest.raises(SheetsError):
        client(g).write(SID, change.get("cells", []), change.get("appends", []))
    assert not [c for c in g.calls() if "batchUpdate" in c[0] or "append" in c[0]]


def test_a_write_error_is_a_sheets_error():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications]), ["a"]]})
    g.errors["sheets.spreadsheets.values.batchUpdate"] = http_error(500)
    with pytest.raises(SheetsError):
        client(g).write(SID, [CellWrite(Tab.applications, 2, "Comment", "x")], [])


def test_the_real_client_works_with_the_jobs_flow_shape():
    assert isinstance(client(FakeGoogle()), SheetsClient)


# --- create (jobs setup) -------------------------------------------------------------------------------------


def test_create_layout():
    g = FakeGoogle()
    made = client(g, tabs={}).create("America/Los_Angeles")
    assert made.spreadsheet_id == SID and made.tabs == TABS
    body = g.calls("sheets.spreadsheets.create")[0][1]["body"]
    assert body["properties"] == {"title": "Job tracker", "timeZone": "America/Los_Angeles"}
    for i, tab in enumerate(Tab):
        sheet = body["sheets"][i]
        assert sheet["properties"]["title"] == TAB_TITLES[tab] and sheet["properties"]["gridProperties"]["frozenRowCount"] == 1
        cells = sheet["data"][0]["rowData"][0]["values"]
        assert [c["userEnteredValue"]["stringValue"] for c in cells] == list(CREATE_HEADERS[tab])  # Email subject last on Applications
        assert all(c["userEnteredFormat"]["textFormat"]["bold"] for c in cells)
        hidden = [h for h, m in zip(CREATE_HEADERS[tab], sheet["data"][0]["columnMetadata"], strict=True) if m["hiddenByUser"]]
        assert hidden == [ROW_ID]


def test_create_adds_warning_dropdowns_and_the_green_rule_on_the_new_sheet_only():
    g = FakeGoogle()
    client(g, tabs={}).create("America/Los_Angeles")
    (bu,) = g.calls("sheets.spreadsheets.batchUpdate")
    assert bu[1]["spreadsheetId"] == SID
    reqs = bu[1]["body"]["requests"]
    drops = [r["setDataValidation"] for r in reqs if "setDataValidation" in r]
    got = {(d["range"]["sheetId"], d["range"]["startColumnIndex"]): [v["userEnteredValue"] for v in d["rule"]["condition"]["values"]] for d in drops}
    assert got == {(0, 4): list(STATUSES), (0, 6): ["In progress", "Done"], (1, 4): ["In progress", "Done", "Ignore"], (1, 6): list(EMAIL_STATUSES)}
    assert MY_ACTIONS == {Tab.applications: ("In progress", "Done"), Tab.direct: ("In progress", "Done", "Ignore")}  # no To do (FR-57b)
    assert all(d["rule"]["strict"] is False and d["rule"]["showCustomUi"] and d["range"]["startRowIndex"] == 1 for d in drops)  # warn, don't reject
    rule, direct = [r["addConditionalFormatRule"]["rule"] for r in reqs if "addConditionalFormatRule" in r]
    assert rule["booleanRule"]["condition"] == {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": '=$E2="Action needed"'}]}
    assert rule["ranges"] == [{"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 9}]  # incl. Email subject
    assert direct["booleanRule"]["condition"]["values"] == [{"userEnteredValue": '=$G2="Action needed"'}]  # Email status (FR-57b)
    assert direct["ranges"] == [{"sheetId": 1, "startRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 7}]
    assert set(r for req in reqs for r in req) == {"setDataValidation", "addConditionalFormatRule"}


def test_create_reports_a_half_made_sheet():
    g = FakeGoogle()
    g.errors["sheets.spreadsheets.batchUpdate"] = http_error(500)
    with pytest.raises(SheetCreateIncomplete) as e:
        client(g, tabs={}).create("UTC")
    assert e.value.spreadsheet_id == SID


def test_column_letters():
    assert [column_letter(i) for i in (0, 4, 25, 26, 51, 52, 701, 702)] == ["A", "E", "Z", "AA", "AZ", "BA", "ZZ", "AAA"]


# --- jobs setup and doctor (CLI) -----------------------------------------------------------------------------


class Tokens:
    def __init__(self, *scopes):
        self.scopes = scopes

    def tokeninfo(self):
        return {"scope": " ".join(self.scopes)}


ALL = (READONLY_SCOPE, GMAIL_SCOPE, DRIVE_FILE_SCOPE)


class FakeCreator(FakeSheets):
    def __init__(self, fail=None, **kw):
        super().__init__(**kw)
        self.created = 0
        self.fail = fail
        self.upgrades = 0

    def missing_columns(self, spreadsheet_id):
        self.calls.append(("headers", spreadsheet_id))
        return [h for t, h in ((Tab.applications, EMAIL_SUBJECT), (Tab.direct, EMAIL_STATUS)) if h not in self.header[t]]

    def upgrade(self, spreadsheet_id):
        self.calls.append(("upgrade", spreadsheet_id))
        if self.fail:
            raise self.fail
        added = self.missing_columns(spreadsheet_id)
        for t, h in ((Tab.applications, EMAIL_SUBJECT), (Tab.direct, EMAIL_STATUS)):
            if h in added:
                self.header[t].append(h)
        self.upgrades += bool(added)
        return added

    def create(self, timezone, title="Job tracker"):
        from assistant.integrations.sheets import CreatedSheet

        self.created += 1
        if self.fail:
            raise self.fail
        return CreatedSheet(SID + str(self.created), dict(TABS))


@pytest.fixture
def setup_world(tmp_path, monkeypatch):
    d = tmp_path / "data"
    config.ensure_data_dir(d)
    text = (ROOT / "examples" / "preferences.yaml").read_text() + "\n" + (ROOT / "evals/fixtures/mail_base/jobs.yaml").read_text()
    (d / "preferences.yaml").write_text(text.replace("jobs:\n  enabled: true", "jobs:\n  enabled: false"))  # jobs off, as now
    os.chmod(d / "preferences.yaml", 0o600)
    for key in [k for k in os.environ if k.startswith("ANTHROPIC") or k.startswith("CLAUDE_CODE_USE")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(config, "default_data_dir", lambda: d)
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(*ALL))
    monkeypatch.setattr(cli, "interactive", lambda: True)
    w = type("W", (), {})()
    w.data, w.sheets = d, FakeCreator()
    monkeypatch.setattr(cli, "sheets_client", lambda data_dir: w.sheets)
    return w


def setup(*args, input=None):
    return CliRunner().invoke(cli.app, ["jobs", "setup", *args], input=input)


def test_setup_creates_the_sheet_and_saves_its_id_and_tabs(setup_world):
    out = setup()
    assert out.exit_code == 0, out.output
    jobs = load_jobs(setup_world.data)
    assert jobs.spreadsheet_id == SID + "1" and jobs.tabs == TABS
    assert f"https://docs.google.com/spreadsheets/d/{SID}1/edit" in out.output and "Jobs stay off" in out.output
    log = "\n".join(p.read_text() for p in (setup_world.data / "logs").iterdir())
    assert '"event": "jobs_setup"' in log and SID not in log  # no sheet ID in the logs (S-30)


def test_setup_twice_refuses_without_new(setup_world):
    setup()
    out = setup()
    assert out.exit_code == 1 and "already set up" in out.output and "Nothing was created" in out.output
    assert setup_world.sheets.created == 1


def test_setup_new_asks_and_no_keeps_the_old_one(setup_world):
    setup()
    out = setup("--new", input="n\n")
    assert "Create a new sheet? The old one is left as it is. [y/N]" in out.output and "Nothing was created." in out.output
    assert setup_world.sheets.created == 1 and load_jobs(setup_world.data).spreadsheet_id == SID + "1"


def test_setup_new_yes_switches_to_the_new_sheet_and_never_touches_the_old(setup_world):
    setup()
    out = setup("--new", input="y\n")
    assert out.exit_code == 0, out.output
    assert load_jobs(setup_world.data).spreadsheet_id == SID + "2"
    assert setup_world.sheets.calls == []  # no status, read, write or anything else on the old sheet
    from assistant.tasks_store import backups_of

    assert backups_of(setup_world.data / "jobs.json")  # the earlier jobs.json is backed up


@pytest.mark.parametrize("granted", [(READONLY_SCOPE,), (READONLY_SCOPE, GMAIL_SCOPE), (READONLY_SCOPE, DRIVE_FILE_SCOPE)])
def test_setup_refuses_without_both_jobs_scopes(setup_world, monkeypatch, granted):
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(*granted))
    out = setup()
    assert out.exit_code == 1 and "doesn't include Gmail and Drive access" in out.output and setup_world.sheets.created == 0


def test_setup_refuses_without_a_terminal(setup_world, monkeypatch):
    monkeypatch.setattr(cli, "interactive", lambda: False)
    out = setup()
    assert out.exit_code == 1 and "terminal" in out.output and setup_world.sheets.created == 0


def test_setup_failure_saves_nothing(setup_world):
    setup_world.sheets.fail = SheetsError("HttpError")
    out = setup()
    assert out.exit_code == 1 and "couldn't be created" in out.output and load_jobs(setup_world.data).spreadsheet_id is None


def test_setup_half_made_sheet_says_what_to_delete_and_saves_nothing(setup_world):
    setup_world.sheets.fail = SheetCreateIncomplete(SID)
    out = setup()
    assert out.exit_code == 1 and f"/d/{SID}/edit" in out.output and "Delete it in Drive" in out.output
    assert load_jobs(setup_world.data).spreadsheet_id is None


def doctor_sheet_line(monkeypatch):
    monkeypatch.setattr(cli.runner, "login_status", lambda: type("L", (), {"ok": True, "summary": "ok"})())
    out = CliRunner().invoke(cli.app, ["doctor"])
    return out, next((l for l in out.output.splitlines() if "Job sheet" in l), None)


def test_doctor_before_setup(setup_world, monkeypatch):
    _, line = doctor_sheet_line(monkeypatch)
    assert line == "OK    Job sheet: not set up yet; run `assistant jobs setup`"


def test_doctor_ok_reads_headers_only(setup_world, monkeypatch):
    setup()
    setup_world.sheets.header[Tab.applications].append(EMAIL_SUBJECT)
    setup_world.sheets.header[Tab.direct].append(EMAIL_STATUS)
    _, line = doctor_sheet_line(monkeypatch)
    assert line == "OK    Job sheet: found, not in the trash, both tabs and all columns present"
    assert [c[0] for c in setup_world.sheets.calls] == ["status", "headers"]  # never `read`


def test_doctor_warns_while_an_optional_column_is_missing(setup_world, monkeypatch):
    setup()  # the fake sheet is made before both columns existed
    out, line = doctor_sheet_line(monkeypatch)
    assert line == "WARN  Job sheet: found, not in the trash; missing the Email subject and Email status column(s): run `assistant jobs setup --upgrade`"
    setup_world.sheets.header[Tab.applications].append(EMAIL_SUBJECT)  # like mine: Email subject added on 2026-12-01
    _, line = doctor_sheet_line(monkeypatch)
    assert line == "WARN  Job sheet: found, not in the trash; missing the Email status column(s): run `assistant jobs setup --upgrade`"
    assert out.exit_code == 0 or "FAIL" in out.output.replace("FAIL  Gmail", "")  # a warning, never a failure on its own


@pytest.mark.parametrize("status, text", [(SheetStatus.trashed, "in the Drive trash"), (SheetStatus.not_found, "wasn't found"), (SheetStatus.no_access, "can't be opened")])
def test_doctor_sheet_problems_warn_while_jobs_are_off(setup_world, monkeypatch, status, text):
    setup()
    setup_world.sheets.state = status
    _, line = doctor_sheet_line(monkeypatch)
    assert line.startswith("WARN  Job sheet:") and text in line


def test_doctor_names_a_renamed_column(setup_world, monkeypatch):
    setup()
    setup_world.sheets.header[Tab.direct] = [h if h != "Subject" else "Topic" for h in HEADERS[Tab.direct]]
    _, line = doctor_sheet_line(monkeypatch)
    assert line == "WARN  Job sheet: column(s) renamed or deleted: direct: Subject; rename them back"


def test_doctor_sheet_problem_fails_when_jobs_are_on(setup_world, monkeypatch):
    setup()
    prefs = setup_world.data / "preferences.yaml"
    prefs.write_text(prefs.read_text().replace("jobs:\n  enabled: false", "jobs:\n  enabled: true"))
    setup_world.sheets.state = SheetStatus.trashed
    out, line = doctor_sheet_line(monkeypatch)
    assert line.startswith("FAIL  Job sheet:") and out.exit_code == 1


def test_doctor_without_jobs_scopes_doesnt_call_the_sheet(setup_world, monkeypatch):
    setup()
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(READONLY_SCOPE))
    _, line = doctor_sheet_line(monkeypatch)
    assert "lacks Gmail and Drive access" in line and setup_world.sheets.calls == []


def test_doctor_has_no_sheet_line_without_a_jobs_block(setup_world, monkeypatch):
    shutil.copy(ROOT / "examples" / "preferences.yaml", setup_world.data / "preferences.yaml")
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(READONLY_SCOPE))
    _, line = doctor_sheet_line(monkeypatch)
    assert line is None


def test_the_sheets_client_factory_uses_the_saved_tab_ids(tmp_path):
    d = tmp_path / "data"
    config.ensure_data_dir(d)
    save_jobs(d, JobsState(spreadsheet_id=SID, tabs={Tab.applications: 7, Tab.direct: 9}))
    c = cli.sheets_client(d)
    assert isinstance(c, GoogleSheetsClient) and c.tabs == {Tab.applications: 7, Tab.direct: 9}


# --- M19 step 2: the Email subject column (PRD FR-70, §14.9 P8) ---------------------------------------------------


def test_upgrade_adds_the_header_in_the_first_empty_column_bold_and_green():
    g = FakeGoogle(tabs={APP: [list(HEADERS[Tab.applications]), ["", "2026-11-08", "Analyst", "Acme"]], DIR: [[*HEADERS[Tab.direct], EMAIL_STATUS]]})
    assert client(g).upgrade(SID) == [EMAIL_SUBJECT]
    assert g.values[APP][0][-1] == EMAIL_SUBJECT and len(g.values[APP][0]) == 9  # column I, after Row ID
    (up,) = g.calls("sheets.spreadsheets.values.batchUpdate")
    assert up[1]["body"] == {"valueInputOption": "RAW", "data": [{"range": f"'{APP}'!I1", "values": [[EMAIL_SUBJECT]]}]}
    (fmt,) = g.calls("sheets.spreadsheets.batchUpdate")
    assert fmt[1]["spreadsheetId"] == SID
    bold, rule = fmt[1]["body"]["requests"]
    assert bold["repeatCell"]["range"] == {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 8, "endColumnIndex": 9}
    assert bold["repeatCell"]["fields"] == "userEnteredFormat.textFormat.bold"
    r = rule["addConditionalFormatRule"]["rule"]
    assert r["ranges"] == [{"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 8, "endColumnIndex": 9}]
    assert r["booleanRule"]["condition"]["values"] == [{"userEnteredValue": '=$E2="Action needed"'}]
    assert g.values[APP][1] == ["", "2026-11-08", "Analyst", "Acme"]  # no existing cell touched


def test_upgrade_uses_the_status_column_where_it_is_now():
    moved = ["Company", "Job ID", "Date applied", "Job title", "Notes (mine)", "Application status", "Comment", "My action", "Row ID"]
    g = FakeGoogle(tabs={APP: [moved], DIR: [[*HEADERS[Tab.direct], EMAIL_STATUS]]})
    client(g).upgrade(SID)
    rule = g.calls("sheets.spreadsheets.batchUpdate")[0][1]["body"]["requests"][1]["addConditionalFormatRule"]["rule"]
    assert rule["booleanRule"]["condition"]["values"] == [{"userEnteredValue": '=$F2="Action needed"'}] and rule["ranges"][0]["startColumnIndex"] == 9
    assert g.calls("sheets.spreadsheets.values.batchUpdate")[0][1]["body"]["data"][0]["range"] == f"'{APP}'!J1"


def test_upgrade_twice_changes_nothing_the_second_time():
    g = FakeGoogle()
    assert client(g).upgrade(SID) == [EMAIL_SUBJECT, EMAIL_STATUS]
    before = len(g.calls())
    assert client(g).upgrade(SID) == []
    assert not [c for c in g.calls()[before:] if "batchUpdate" in c[0]]


@pytest.mark.parametrize("setup_, error", [
    ({"columns": 8}, "no_empty_column"),
    ({"tabs": {APP: [[h for h in HEADERS[Tab.applications] if h != "Application status"]]}}, "column_missing"),
    ({"titles": {1: DIR}}, "tab_missing"),
])  # fmt: skip
def test_upgrade_refuses_before_writing_anything(setup_, error):
    g = FakeGoogle(tabs=setup_.get("tabs"), titles=setup_.get("titles"))
    if "columns" in setup_:
        g.columns = setup_["columns"]
    with pytest.raises(SheetsError, match=error):
        client(g).upgrade(SID)
    assert not [c for c in g.calls() if "batchUpdate" in c[0]]


def test_upgrade_reports_when_only_the_formatting_failed():
    g = FakeGoogle(tabs={DIR: [[*HEADERS[Tab.direct], EMAIL_STATUS]]})
    g.errors["sheets.spreadsheets.batchUpdate"] = http_error(500)
    with pytest.raises(SheetsError, match="formatting_failed"):
        client(g).upgrade(SID)
    assert g.values[APP][0][-1] == EMAIL_SUBJECT  # the header is there; the column works anyway


def test_a_new_row_fills_email_subject_when_the_column_is_there():
    g = FakeGoogle(tabs={APP: [list(CREATE_HEADERS[Tab.applications])]})
    client(g).write(SID, [], [RowAppend(Tab.applications, {"Company": "Acme", EMAIL_SUBJECT: "Thanks for applying", ROW_ID: "r-000001"})])
    assert g.values[APP][1] == ["", "", "", "Acme", "", "", "", "r-000001", "Thanks for applying"]


def upgrade_cmd(*args, input=None):
    return CliRunner().invoke(cli.app, ["jobs", "setup", "--upgrade", *args], input=input)


def test_cli_upgrade_asks_and_no_changes_nothing(setup_world):
    setup()
    out = upgrade_cmd(input="n\n")
    assert "Add the Email subject column (Applications) and the Email status column (Direct emails" in out.output and "[y/N]" in out.output
    assert "Nothing was changed." in out.output
    assert setup_world.sheets.upgrades == 0


def test_cli_upgrade_yes_adds_the_column(setup_world):
    setup()
    out = upgrade_cmd(input="y\n")
    assert out.exit_code == 0, out.output
    assert "Added the Email subject column" in out.output and "Added the Email status column" in out.output and "Ignore → Ignored" in out.output
    assert setup_world.sheets.upgrades == 1 and EMAIL_SUBJECT in setup_world.sheets.header[Tab.applications]
    again = upgrade_cmd(input="y\n")
    assert "already has every column" in again.output and setup_world.sheets.upgrades == 1
    log = "\n".join(p.read_text() for p in (setup_world.data / "logs").iterdir())
    assert '"status": "upgraded"' in log and SID not in log


def test_cli_upgrade_needs_a_sheet_and_not_new(setup_world):
    out = upgrade_cmd(input="y\n")
    assert out.exit_code == 1 and "No job sheet is set up yet" in out.output and setup_world.sheets.calls == []
    out = CliRunner().invoke(cli.app, ["jobs", "setup", "--new", "--upgrade"])
    assert out.exit_code == 1 and "not both" in out.output


def test_cli_upgrade_needs_both_jobs_scopes(setup_world, monkeypatch):
    setup()
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(READONLY_SCOPE))
    out = upgrade_cmd(input="y\n")
    assert out.exit_code == 1 and "doesn't include Gmail and Drive access" in out.output and setup_world.sheets.upgrades == 0


def test_cli_upgrade_on_a_trashed_sheet_changes_nothing(setup_world):
    setup()
    setup_world.sheets.state = SheetStatus.trashed
    out = upgrade_cmd(input="y\n")
    assert out.exit_code == 1 and "can't be used (sheet_trashed)" in out.output and setup_world.sheets.upgrades == 0


def test_cli_upgrade_formatting_failure_says_the_column_still_works(setup_world):
    setup()
    setup_world.sheets.fail = SheetsError("formatting_failed:Email status")
    out = upgrade_cmd(input="y\n")
    assert out.exit_code == 1 and "The Email status header was added" in out.output and "the column works anyway" in out.output



# --- FR-57b (2026-12-09): the Email status column and the new My action dropdowns ---------------------------------


def _existing():
    """A sheet like mine: Email subject already added, data rows in both tabs, a column of my own on Direct emails."""
    apps = [[*HEADERS[Tab.applications], EMAIL_SUBJECT], ["", "2026-11-08", "Analyst", "Acme", "Action needed", "form", "In progress", "r-000001", "Next step"]]
    direct = [[*HEADERS[Tab.direct], "My notes"], ["Sam Lee", "Opportunity", "2026-11-18", "asking for resume", "Done", "r-000002", "call back"]]
    return FakeGoogle(tabs={APP: [list(r) for r in apps], DIR: [list(r) for r in direct]}), apps, direct


def test_upgrade_adds_email_status_without_touching_the_existing_sheet():
    g, apps, direct = _existing()
    assert client(g).upgrade(SID) == [EMAIL_STATUS]
    assert g.values[APP] == apps  # Applications unchanged
    assert g.values[DIR][0] == [*HEADERS[Tab.direct], "My notes", EMAIL_STATUS] and g.values[DIR][1] == direct[1]  # header in H; rows untouched
    (up,) = g.calls("sheets.spreadsheets.values.batchUpdate")
    assert up[1]["body"] == {"valueInputOption": "RAW", "data": [{"range": f"'{DIR}'!H1", "values": [[EMAIL_STATUS]]}]}
    (fmt,) = g.calls("sheets.spreadsheets.batchUpdate")
    reqs = fmt[1]["body"]["requests"]
    kinds = [next(iter(r)) for r in reqs]
    assert kinds == ["repeatCell", "setDataValidation", "addConditionalFormatRule", "setDataValidation", "setDataValidation"]
    assert not {k for k in kinds} & {"deleteDimension", "insertDimension", "updateCells", "deleteConditionalFormatRule"}
    drops = {(r["setDataValidation"]["range"]["sheetId"], r["setDataValidation"]["range"]["startColumnIndex"]): [v["userEnteredValue"] for v in r["setDataValidation"]["rule"]["condition"]["values"]]
             for r in reqs if "setDataValidation" in r}  # fmt: skip
    assert drops == {(1, 7): ["Action needed", "Replied", "Ignored"], (0, 6): ["In progress", "Done"], (1, 4): ["In progress", "Done", "Ignore"]}
    assert all(r["setDataValidation"]["rule"]["strict"] is False for r in reqs if "setDataValidation" in r)  # old To do values warn, nothing is rejected
    rule = reqs[2]["addConditionalFormatRule"]["rule"]
    assert rule["booleanRule"]["condition"]["values"] == [{"userEnteredValue": '=$H2="Action needed"'}]
    assert rule["ranges"] == [{"sheetId": 1, "startRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 8}]


def test_upgrade_finds_my_action_where_it_is_now():
    moved = ["Row ID", "My action", "Sender name", "Subject", "Date received", "Comment"]
    g = FakeGoogle(tabs={APP: [[*HEADERS[Tab.applications], EMAIL_SUBJECT]], DIR: [moved]})
    client(g).upgrade(SID)
    reqs = g.calls("sheets.spreadsheets.batchUpdate")[0][1]["body"]["requests"]
    drops = {(r["setDataValidation"]["range"]["sheetId"], r["setDataValidation"]["range"]["startColumnIndex"]) for r in reqs if "setDataValidation" in r}
    assert drops == {(1, 6), (0, 6), (1, 1)}  # Email status in G, My action in B on Direct emails


def test_upgrade_with_both_columns_missing_adds_both_and_a_second_time_nothing():
    g = FakeGoogle()
    assert client(g).upgrade(SID) == [EMAIL_SUBJECT, EMAIL_STATUS]
    assert len(g.calls("sheets.spreadsheets.batchUpdate")) == 2
    assert client(g).missing_columns(SID) == [] and client(g).upgrade(SID) == []


def test_upgrade_email_status_refuses_without_my_action_before_writing():
    g = FakeGoogle(tabs={APP: [[*HEADERS[Tab.applications], EMAIL_SUBJECT]], DIR: [[h for h in HEADERS[Tab.direct] if h != "My action"]]})
    with pytest.raises(SheetsError, match="column_missing"):
        client(g).upgrade(SID)
    assert not [c for c in g.calls() if "batchUpdate" in c[0]]


def test_a_new_direct_row_fills_email_status_after_the_upgrade():
    g = FakeGoogle(tabs={DIR: [list(CREATE_HEADERS[Tab.direct])]})
    client(g).write(SID, [], [RowAppend(Tab.direct, {"Sender name": "Sam", EMAIL_STATUS: "Action needed", ROW_ID: "r-000001"})])
    assert g.values[DIR][1] == ["Sam", "", "", "", "", "r-000001", "Action needed"]
