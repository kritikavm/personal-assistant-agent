"""M18 Layer A: codebase checks for S-25 (Gmail read-only), S-26 (RAW, own sheet), S-28 (no fetching),
the jobs preferences block, the Reminders due date (real script and fake) and `doctor`'s jobs line."""

import os
import re
import shutil
import subprocess
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from typer.testing import CliRunner

from assistant import config
from assistant.cli import app
from assistant.integrations import reminders
from assistant.integrations.gmail import GmailClient, parse_from
from assistant.integrations.reminders import AppleRemindersClient
from assistant.integrations.sheets import SheetsClient
from assistant.schemas import JobsPrefs, Preferences
from tests.fakes import FakeReminders
from tests.fakes.gmail import FakeGmail, jobs_preferences
from tests.fakes.sheets import FakeSheets

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "assistant"
TZ = ZoneInfo("America/Los_Angeles")


def product_files() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


# --- S-25: Gmail is read-only, in code (safety test 15) ----------------------------------------------------

GMAIL_WRITE = r"\.(send|drafts|modify|batchModify|batchDelete|trash|untrash|delete|insert|import_|labels|attachments|watch|stop|settings|history)\s*\("


def test_no_gmail_write_or_attachment_method_anywhere():
    gmail = (SRC / "integrations" / "gmail.py").read_text()
    assert not re.search(GMAIL_WRITE, gmail)
    assert not re.search(r"\bthreads\s*\(", gmail)  # messages.list / messages.get only


def test_gmail_is_only_used_in_its_module():
    for path in product_files():
        if path.name == "gmail.py":
            continue
        text = path.read_text()
        assert not re.search(r"""build\(\s*["']gmail""", text) and ".users()" not in text, path


def test_gmail_client_offers_only_reads():
    names = {n for n in dir(GmailClient) if not n.startswith("_")}
    assert names == {"search", "headers", "text"}


# --- S-26: the sheet (safety test 18) -------------------------------------------------------------------


def test_raw_is_the_only_value_input_and_no_user_entered():
    for path in product_files():
        text = path.read_text()
        assert "USER_ENTERED" not in text, path
        for m in re.findall(r"""valueInputOption["']?\s*[=:]\s*([^,\)\}\s]+)""", text):
            assert m in ('"RAW"', "VALUE_INPUT"), (path, m)
    sheets = (SRC / "integrations" / "sheets.py").read_text()
    assert 'VALUE_INPUT = "RAW"' in sheets
    # every values write names VALUE_INPUT
    assert sheets.count(".values().batchUpdate(") == sheets.count('body={"valueInputOption": VALUE_INPUT') == 2  # write(), and upgrade()'s header cell
    assert not re.search(r"\.values\(\)\s*\.\s*append\(", sheets) and "insertDataOption" not in sheets and "INSERT_ROWS" not in sheets  # rows are never inserted (fix 2026-11-30)


def test_sheets_client_has_no_delete_or_share():
    names = {n.lower() for n in dir(SheetsClient) if not n.startswith("_")}
    assert names == {"status", "read", "write", "headers"}
    from assistant.integrations.sheets import GoogleSheetsClient

    public = {n for n in dir(GoogleSheetsClient) if not n.startswith("_") and callable(getattr(GoogleSheetsClient, n))}
    assert public == {"status", "read", "write", "headers", "create", "upgrade", "missing_columns"}
    src = (SRC / "integrations" / "sheets.py").read_text()
    body = src[src.index("    def missing_columns("):src.index("    def upgrade(")]
    assert "self.headers(spreadsheet_id)" in body and "_api(" not in body and "_run(" not in body  # read-only, via headers()


def test_no_drive_call_other_than_trashed():
    for path in product_files():
        text = path.read_text()
        for call in re.findall(r"\.files\(\)\s*\.\s*(\w+)", text):
            assert call == "get", (path, call)
    sheets = (SRC / "integrations" / "sheets.py").read_text()
    assert not re.search(r"\.(permissions|revisions|comments|replies|drives|changes|about)\(\)", sheets)
    assert re.findall(r"\.files\(\)\.get\(([^)]*)\)", sheets) == ['fileId=spreadsheet_id, fields="trashed"']


def test_sheets_and_drive_apis_are_only_used_in_sheets_py():
    for path in product_files():
        if path.name == "sheets.py":
            continue
        text = path.read_text()
        assert not re.search(r"""build\(\s*["'](sheets|drive)""", text) and ".spreadsheets()" not in text and ".files()" not in text, path


def test_only_the_listed_sheets_calls_exist():
    """S-26: spreadsheets create/get/batchUpdate and values batchGet/batchUpdate; nothing else (no append: fix 2026-11-30)."""
    sheets = (SRC / "integrations" / "sheets.py").read_text()
    spread = set(re.findall(r"\.spreadsheets\(\)\.(\w+)\(", sheets))
    values = set(re.findall(r"\.values\(\)\.(\w+)\(", sheets))
    assert spread == {"create", "get", "batchUpdate", "values"} and values == {"batchGet", "batchUpdate"}
    assert "values().clear" not in sheets and "batchClear" not in sheets and "deleteSheet" not in sheets and "deleteDimension" not in sheets
    # the formatting batchUpdate (not values) appears twice: in create() on the sheet it just made, and in
    # upgrade() on the stored sheet (M19 step 2, PRD §14.9 P8); nowhere else
    create = sheets[sheets.index("    def create("):sheets.index("    def upgrade(")]
    upgrade = sheets[sheets.index("    def upgrade("):]
    assert len(re.findall(r"\.spreadsheets\(\)\.batchUpdate\(", sheets)) == 2
    assert create.count(".spreadsheets().batchUpdate(spreadsheetId=sid,") == 1 and upgrade.count(".spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id,") == 1
    helpers = sheets[sheets.index("def _dropdown("):sheets.index("def column_letter(")]  # _dropdown and _green (FR-57b)
    kinds = set(re.findall(r'\{"(\w+)": \{', upgrade + helpers))
    assert "_green(" in upgrade and "_dropdown(" in upgrade
    assert {"repeatCell", "addConditionalFormatRule", "setDataValidation"} <= kinds
    assert not kinds & {"deleteDimension", "insertDimension", "deleteSheet", "addSheet", "updateSheetProperties", "deleteConditionalFormatRule", "updateConditionalFormatRule"}
    # spreadsheets.get only with the tab-ID/title fields mask (never grid data)
    assert sheets.count(".spreadsheets().get(") == 1
    assert 'spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title,gridProperties(rowCount,columnCount))"))' in sheets
    assert "includeGridData" not in sheets


def test_create_is_called_only_by_jobs_setup():
    for path in product_files():
        text = path.read_text()
        if path.name in ("sheets.py",):
            continue
        for m in re.finditer(r"\.create\(prefs\.timezone\)", text):
            assert path.name == "cli.py" and "def jobs_setup" in text[: m.start()].rsplit("\n@", 1)[-1], path


# --- S-28: nothing is fetched (safety test 17) ------------------------------------------------------------


@pytest.mark.parametrize("path", [*sorted((SRC / "jobs").glob("*.py")), SRC / "integrations" / "gmail.py", SRC / "integrations" / "sheets.py"])
def test_no_http_library_in_jobs_code(path):
    imports = re.findall(r"^\s*(?:import|from)\s+([\w.]+)", path.read_text(), re.M)
    assert not {i.split(".")[0] for i in imports} & {"requests", "urllib", "urllib3", "httpx", "http", "aiohttp", "socket", "webbrowser"}, path


def test_fakes_match_the_interfaces():
    assert isinstance(FakeGmail([]), GmailClient) and isinstance(FakeSheets(), SheetsClient)


def test_from_header_parsing():
    assert parse_from('"Priya Raman" <Priya@TalentCo.Example.>') == ("Priya Raman", "priya@talentco.example.", "talentco.example")
    assert parse_from("plain@acme.example") == ("", "plain@acme.example", "acme.example")
    assert parse_from("no address") == ("", "", "")
    assert parse_from('"a@b.example" <x@y.example>, z@w.example')[2] == "y.example"


# --- Preferences (PRD §13.10) ----------------------------------------------------------------------------


def test_defaults_when_there_is_no_jobs_block():
    j = JobsPrefs()
    assert (j.enabled, j.exclude.sender_domains, j.alert_senders, j.platform_domains, j.max_chars) == (False, [], [], ["linkedin.com"], 4000)
    assert j.exclude.subject_phrases == ["password reset", "verification code", "sign-in code", "one-time password"]
    assert (j.reminders.first.hour, j.reminders.second.hour, j.backfill.months, j.backfill.reminder_days) == (10, 16, 2, 3)


def test_the_example_preferences_still_load_and_get_no_jobs_block():
    prefs = config.load_preferences(ROOT / "examples" / "preferences.yaml")
    assert prefs.jobs.enabled is False


def test_the_jobs_block_never_reaches_a_dump():
    prefs = jobs_preferences()
    assert "jobs" not in prefs.model_dump() and "examplebank" not in str(prefs.model_dump(mode="json"))


def test_job_reminder_times_inside_quiet_hours_are_refused_when_on():
    base = yaml.safe_load((ROOT / "evals/fixtures/base/preferences.yaml").read_text())
    bad = {**base, "jobs": {"enabled": True, "reminders": {"first": "06:00", "second": "16:00"}}}
    with pytest.raises(ValueError, match="jobs.reminders"):
        Preferences.model_validate(bad)
    Preferences.model_validate({**base, "jobs": {"enabled": False, "reminders": {"first": "06:00", "second": "16:00"}}})


@pytest.mark.parametrize("jobs", [{"reminders": {"first": "16:00", "second": "10:00"}}, {"backfill": {"months": 3}}, {"max_chars": 10}, {"unknown": 1},
                                  {"exclude": {"sender_domains": ["a.example", "A.example"]}}])
def test_bad_jobs_blocks_are_refused(jobs):
    with pytest.raises(ValueError):
        JobsPrefs.model_validate(jobs)


# --- The Reminders due date (M18, ARCHITECTURE §14.1) ---------------------------------------------------------


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "x-apple-reminder://0F3C2B9A-1111-4222-8333-444455556666\n", "")


WHEN = datetime(2026, 11, 20, 10, tzinfo=TZ)


def test_without_a_due_date_nothing_changes_for_older_reminders():
    rec = Recorder()
    AppleRemindersClient(rec).create("t", WHEN, "n")
    assert rec.calls[0][3:5] == ["t", "n"] and len(rec.calls[0]) == 3 + 2 + 6 + 7
    assert rec.calls[0][-7:] == ["same", "0", "0", "0", "0", "0", "0"]


def test_a_due_date_time_and_an_all_day_due_date_go_as_arguments(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    import time

    time.tzset()
    rec = Recorder()
    client = AppleRemindersClient(rec)
    client.create("t", WHEN, "n", due=datetime(2026, 11, 20, 17, tzinfo=TZ))
    client.update("x-apple-reminder://0F3C2B9A-1111-4222-8333-444455556666", "t", WHEN, "n", due=date(2026, 11, 23))
    assert rec.calls[0][-7:] == ["time", "2026", "11", "20", "17", "0", "0"]
    assert rec.calls[1][-7:] == ["day", "2026", "11", "23", "0", "0", "0"]
    assert rec.calls[0][2] == reminders.CREATE_SCRIPT and rec.calls[1][2] == reminders.UPDATE_SCRIPT  # fixed scripts


def test_the_scripts_read_the_due_date_from_argv_only():
    for script in (reminders.CREATE_SCRIPT, reminders.UPDATE_SCRIPT):
        assert "dm, dy, dmo, dd, dh, dmi, ds} to argv" in script and "allday due date" in script and "do shell script" not in script


def test_a_naive_due_date_time_is_refused_before_osascript():
    rec = Recorder()
    with pytest.raises(ValueError):
        AppleRemindersClient(rec).create("t", WHEN, "n", due=datetime(2026, 11, 20, 17))
    assert rec.calls == []


def test_the_fake_records_due_dates():
    rem = FakeReminders()
    rid = rem.create("t", WHEN, "n", due=date(2026, 11, 23))
    assert rem.due[rid] == date(2026, 11, 23)
    rem.update(rid, "t", WHEN, "n")
    assert rem.due[rid] is None


# --- doctor --------------------------------------------------------------------------------------------


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    path = tmp_path / "data"
    monkeypatch.setattr(config, "default_data_dir", lambda: path)
    return path


def test_doctor_shows_the_jobs_block_as_counts_only(data_dir, monkeypatch):
    from assistant import cli

    monkeypatch.setattr(cli, "reminders_client", FakeReminders)
    config.ensure_data_dir(data_dir)
    text = (ROOT / "examples" / "preferences.yaml").read_text() + "jobs:\n  enabled: false\n  exclude:\n    sender_domains: [secretbank.example, other.example]\n"
    (data_dir / "preferences.yaml").write_text(text)
    os.chmod(data_dir / "preferences.yaml", 0o600)
    out = CliRunner().invoke(app, ["doctor"]).output
    assert "OK    Job tracker: off (jobs.enabled: false); 2 excluded sender domain(s), 4 excluded subject phrase(s), 0 job-alert sender(s), 1 platform domain(s)" in out
    assert "secretbank" not in out


def test_doctor_without_a_jobs_block(data_dir, monkeypatch):
    from assistant import cli

    monkeypatch.setattr(cli, "reminders_client", FakeReminders)
    config.ensure_data_dir(data_dir)
    shutil.copy(ROOT / "examples" / "preferences.yaml", data_dir / "preferences.yaml")
    os.chmod(data_dir / "preferences.yaml", 0o600)
    assert "OK    Job tracker: off (jobs.enabled: false); 0 excluded sender domain(s)" in CliRunner().invoke(app, ["doctor"]).output
