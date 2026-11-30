"""M18 step 7: the real Gmail client against a recording fake of googleapiclient (no network), its wiring
into the daily run, `jobs status` and `doctor`'s Gmail line (ARCHITECTURE §14.13, S-25)."""

import base64
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import httplib2
import pytest
from googleapiclient.errors import HttpError
from typer.testing import CliRunner

from assistant import cli, config
from assistant.guard import DRIVE_FILE_SCOPE, GMAIL_SCOPE, READONLY_SCOPE
from assistant.integrations.gmail import (
    FULL_FIELDS,
    LIST_FIELDS,
    METADATA_FIELDS,
    METADATA_HEADERS,
    GmailClient,
    GmailError,
    GoogleGmailClient,
    MessageRef,
)
from assistant.integrations.sheets import Tab
from assistant.jobs.store import JobRow, JobsState, RowOrigin, save_jobs
from tests.fakes.sheets import FakeSheets

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "assistant"


def b64(text: str, charset: str = "utf-8") -> str:
    return base64.urlsafe_b64encode(text.encode(charset)).decode().rstrip("=")


class FakeGmailApi:
    """service.users().messages().list/get(...).execute(); answers from `pages` and `messages`, records calls."""

    def __init__(self, pages=None, messages=None, error=None):
        self.pages = pages or [{"messages": []}]
        self.store = messages or {}
        self.error = error
        self.log: list[tuple[str, dict, int]] = []
        self.built = 0

    def build(self, creds):
        assert creds == "creds"
        self.built += 1
        return self

    def users(self):
        return self

    def messages(self):  # the googleapiclient chain
        return self

    def list(self, **kw):
        return _Exec(self, "list", kw)

    def get(self, **kw):
        return _Exec(self, "get", kw)

    def answer(self, name, kw):
        if self.error:
            raise self.error
        if name == "list":
            if kw.get("fields") == "resultSizeEstimate":
                return {"resultSizeEstimate": 0}
            i = 0 if kw.get("pageToken") is None else int(kw["pageToken"])
            return self.pages[i]
        return self.store[kw["id"]]


class _Exec:
    def __init__(self, api, name, kw):
        self.api, self.name, self.kw = api, name, kw

    def execute(self, num_retries=0):
        self.api.log.append((self.name, self.kw, num_retries))
        return self.api.answer(self.name, self.kw)


def client(api: FakeGmailApi) -> GoogleGmailClient:
    return GoogleGmailClient(lambda: "creds", build=api.build)


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": status}), b"{}")


# --- search ------------------------------------------------------------------------------------------------


def test_search_pages_through_ids_only():
    api = FakeGmailApi(pages=[
        {"messages": [{"id": "a1b2c3", "threadId": "t1"}, {"id": "a1b2c4", "threadId": "t1"}], "nextPageToken": "1"},
        {"messages": [{"id": "a1b2c5", "threadId": "t2"}]},
    ])  # fmt: skip
    refs = client(api).search("QUERY")
    assert refs == [MessageRef("a1b2c3", "t1"), MessageRef("a1b2c4", "t1"), MessageRef("a1b2c5", "t2")]
    assert [c[1]["pageToken"] for c in api.log] == [None, "1"]
    for name, kw, retries in api.log:
        assert name == "list" and retries == 2
        assert kw == {"userId": "me", "q": "QUERY", "maxResults": 500, "pageToken": kw["pageToken"], "includeSpamTrash": False, "fields": LIST_FIELDS}
    assert LIST_FIELDS == "messages(id,threadId),nextPageToken"


def test_search_with_no_hits():
    assert client(FakeGmailApi(pages=[{}])).search("Q") == []


# --- headers -----------------------------------------------------------------------------------------------


def meta(headers, internal="1795996800000"):
    return {"id": "abc123", "threadId": "t9", "internalDate": internal, "payload": {"headers": [{"name": n, "value": v} for n, v in headers]}}


def test_headers_asks_for_the_fixed_list_only_and_parses():
    api = FakeGmailApi(messages={"abc123": meta([
        ("From", '"Priya Raman" <Priya@TalentCo.Example>'), ("Subject", "  Next   steps "), ("Date", "Mon, 30 Nov 2026 09:15:00 -0800"),
        ("List-Unsubscribe", "<mailto:x@y.example>"),
    ])})  # fmt: skip
    h = client(api).headers("abc123")
    assert (h.message_id, h.thread_id, h.from_name, h.from_address, h.from_domain, h.subject) == ("abc123", "t9", "Priya Raman", "priya@talentco.example", "talentco.example", "Next steps")
    assert h.date == datetime(2026, 11, 30, 17, 15, tzinfo=UTC) and h.bulk
    (name, kw, _), = api.log
    assert name == "get" and kw == {"userId": "me", "id": "abc123", "format": "metadata", "metadataHeaders": list(METADATA_HEADERS), "fields": METADATA_FIELDS}


def test_encoded_subject_and_name_are_decoded():
    api = FakeGmailApi(messages={"abc123": meta([("From", "=?utf-8?q?Jos=C3=A9?= <j@acme.example>"), ("Subject", "=?utf-8?b?SW50ZXJ2aWV3IOKAkyBuZXh0?="), ("Date", "x")])})
    h = client(api).headers("abc123")
    assert h.from_name == "José" and h.subject == "Interview – next"


def test_an_unreadable_date_falls_back_to_gmails_received_time():
    api = FakeGmailApi(messages={"abc123": meta([("From", "a@b.example"), ("Date", "not a date")], internal="1795996800000")})
    assert client(api).headers("abc123").date == datetime(2026, 11, 30, tzinfo=UTC)


@pytest.mark.parametrize("headers, bulk", [([("Precedence", "bulk")], True), ([("Precedence", "List")], True), ([("Precedence", "junk")], False), ([], False)])
def test_bulk_hint(headers, bulk):
    api = FakeGmailApi(messages={"abc123": meta([("From", "a@b.example"), *headers])})
    assert client(api).headers("abc123").bulk is bulk


# --- text --------------------------------------------------------------------------------------------------


def full(payload):
    return {"payload": payload}


def test_text_takes_plain_and_html_parts_with_the_fields_mask():
    api = FakeGmailApi(messages={"abc123": full({"mimeType": "multipart/alternative", "parts": [
        {"mimeType": "text/plain", "body": {"data": b64("Hello plain")}}, {"mimeType": "text/html", "body": {"data": b64("<p>Hello</p>")}}]})})  # fmt: skip
    t = client(api).text("abc123")
    assert (t.plain, t.html) == ("Hello plain", "<p>Hello</p>")
    (name, kw, _), = api.log
    assert kw == {"userId": "me", "id": "abc123", "format": "full", "fields": FULL_FIELDS}


def test_attachments_and_named_parts_are_skipped_and_never_fetched():
    api = FakeGmailApi(messages={"abc123": full({"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/plain", "filename": "notes.txt", "body": {"data": b64("ATTACHED FILE")}},
        {"mimeType": "text/plain", "body": {"attachmentId": "big1", "size": 900000, "data": b64("STORED SEPARATELY")}},
        {"mimeType": "application/pdf", "filename": "cv.pdf", "body": {"attachmentId": "pdf1"}},
        {"mimeType": "multipart/alternative", "parts": [{"mimeType": "text/html", "body": {"data": b64("<b>body</b>")}}]},
    ]})})  # fmt: skip
    t = client(api).text("abc123")
    assert t.plain is None and t.html == "<b>body</b>"
    assert [c[0] for c in api.log] == ["get"]  # one message get; nothing else (no attachments.get exists)


def test_nested_parts_four_levels_deep():
    leaf = {"mimeType": "text/plain", "body": {"data": b64("deep")}}
    payload = {"mimeType": "multipart/mixed", "parts": [{"mimeType": "multipart/related", "parts": [{"mimeType": "multipart/alternative", "parts": [leaf]}]}]}
    assert client(FakeGmailApi(messages={"abc123": full(payload)})).text("abc123").plain == "deep"


def test_a_single_part_message():
    api = FakeGmailApi(messages={"abc123": full({"mimeType": "text/plain", "body": {"data": b64("just text")}})})
    assert client(api).text("abc123").plain == "just text"


def test_charset_from_the_parts_own_header_then_cp1252():
    koi = {"mimeType": "text/plain", "headers": [{"name": "Content-Type", "value": 'text/plain; charset="koi8-r"'}], "body": {"data": b64("Привет", "koi8-r")}}
    assert client(FakeGmailApi(messages={"a1": full({"mimeType": "multipart/mixed", "parts": [koi]})})).text("a1").plain == "Привет"
    top = {"mimeType": "text/plain", "body": {"data": b64("naïve “quotes”", "cp1252")}}
    assert client(FakeGmailApi(messages={"a2": full(top)})).text("a2").plain == "naïve “quotes”"


def test_no_text_parts_gives_empty_text():
    t = client(FakeGmailApi(messages={"abc123": full({"mimeType": "image/png", "body": {"attachmentId": "x"}})})).text("abc123")
    assert t.plain is None and t.html is None


def test_the_fields_mask_never_asks_for_attachment_bytes_or_raw():
    assert "raw" not in FULL_FIELDS and "attachmentId" in FULL_FIELDS and FULL_FIELDS.count("parts(") == 4
    assert METADATA_FIELDS == "id,threadId,internalDate,payload/headers"


# --- errors and the login ----------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [http_error(403), http_error(404), http_error(500), OSError("offline")])
def test_every_failure_is_a_gmail_error(error):
    api = FakeGmailApi(error=error)
    with pytest.raises(GmailError):
        client(api).search("Q")
    with pytest.raises(GmailError):
        client(api).headers("abc123")
    with pytest.raises(GmailError):
        client(api).text("abc123")


def test_no_keychain_login_never_builds_a_service():
    """Without our own token, Google's library must never look for another login (found 2026-11-30)."""
    api = FakeGmailApi()
    with pytest.raises(GmailError, match="not_connected"):
        GoogleGmailClient(lambda: None, build=api.build).search("Q")
    assert api.built == 0


def test_a_keychain_problem_is_a_gmail_error():
    def broken():
        raise RuntimeError("keychain")

    with pytest.raises(GmailError):
        GoogleGmailClient(broken, build=FakeGmailApi().build).search("Q")


def test_reachable_asks_for_the_estimate_only():
    api = FakeGmailApi()
    assert client(api).reachable("Q after:9") is True
    (name, kw, _), = api.log
    assert kw == {"userId": "me", "q": "Q after:9", "maxResults": 1, "includeSpamTrash": False, "fields": "resultSizeEstimate"}


def test_the_real_client_fits_the_interface_and_offers_only_reads():
    assert isinstance(client(FakeGmailApi()), GmailClient)
    public = {n for n in dir(GoogleGmailClient) if not n.startswith("_") and callable(getattr(GoogleGmailClient, n))}
    assert public == {"search", "headers", "text", "reachable"}


def test_the_sheets_client_also_refuses_without_a_login():
    from assistant.integrations.sheets import GoogleSheetsClient, SheetsError

    built = []
    with pytest.raises(SheetsError, match="not_connected"):
        GoogleSheetsClient(lambda: None, {}, build=lambda *a: built.append(a)).status("x" * 30)
    assert built == []


# --- CLI: wiring, jobs status, doctor ----------------------------------------------------------------------


class Tokens:
    def __init__(self, *scopes):
        self.scopes = scopes

    def tokeninfo(self):
        return {"scope": " ".join(self.scopes)}


ALL = (READONLY_SCOPE, GMAIL_SCOPE, DRIVE_FILE_SCOPE)


class StubGmail:
    def __init__(self, error=None):
        self.queries, self.error = [], error

    def reachable(self, query):
        self.queries.append(query)
        if self.error:
            raise self.error
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    d = tmp_path / "data"
    config.ensure_data_dir(d)
    text = (ROOT / "examples" / "preferences.yaml").read_text() + "\n" + (ROOT / "evals/fixtures/mail_base/jobs.yaml").read_text()
    (d / "preferences.yaml").write_text(text.replace("jobs:\n  enabled: true", "jobs:\n  enabled: false"))
    os.chmod(d / "preferences.yaml", 0o600)
    for key in [k for k in os.environ if k.startswith("ANTHROPIC") or k.startswith("CLAUDE_CODE_USE")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(config, "default_data_dir", lambda: d)
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(*ALL))
    w = type("W", (), {})()
    w.data, w.gmail, w.sheets = d, StubGmail(), FakeSheets()
    monkeypatch.setattr(cli, "gmail_client", lambda: w.gmail)
    monkeypatch.setattr(cli, "sheets_client", lambda data_dir: w.sheets)
    return w


def jobs_on(w):
    p = w.data / "preferences.yaml"
    p.write_text(p.read_text().replace("jobs:\n  enabled: false", "jobs:\n  enabled: true"))


def test_jobs_clients_are_the_real_gmail_and_sheet_clients(world):
    assert cli.jobs_clients(None, world.data) == (world.gmail, world.sheets)


def _start(prefs_on: bool, scopes: bool):
    from types import SimpleNamespace

    return SimpleNamespace(prefs=SimpleNamespace(jobs=SimpleNamespace(enabled=prefs_on)), jobs_scopes=scopes)


@pytest.mark.parametrize("on, scopes, built", [(True, True, True), (True, False, False), (False, True, False), (False, False, False)])
def test_the_daily_run_gets_jobs_clients_only_when_on_with_both_scopes(world, on, scopes, built):
    clients = cli._daily_jobs(_start(on, scopes), world.data)
    assert (clients is not None) is built
    if built:
        assert clients.gmail is world.gmail and clients.sheets is world.sheets and clients.classify is None  # the real session


def test_run_now_passes_the_jobs_clients(world, monkeypatch):
    jobs_on(world)
    from assistant.flows import daily_run as D

    seen = {}

    async def capture(*a, **kw):
        seen.update(kw)
        return D.RunResult(skipped=True)

    monkeypatch.setattr(cli, "daily_run", capture)
    monkeypatch.setattr(cli, "calendar_client", lambda prefs, today: None)
    out = CliRunner().invoke(cli.app, ["run", "now"])
    assert out.exit_code == 0, out.output
    assert seen["jobs"].gmail is world.gmail and seen["jobs_scopes"] is True


def test_run_now_with_jobs_off_builds_no_jobs_clients(world, monkeypatch):
    from assistant.flows import daily_run as D

    seen = {}

    async def capture(*a, **kw):
        seen.update(kw)
        return D.RunResult(skipped=True)

    monkeypatch.setattr(cli, "daily_run", capture)
    monkeypatch.setattr(cli, "calendar_client", lambda prefs, today: None)
    monkeypatch.setattr(cli, "jobs_clients", lambda *a: pytest.fail("jobs clients built while jobs are off"))
    assert CliRunner().invoke(cli.app, ["run", "now"]).exit_code == 0
    assert seen["jobs"] is None


def test_jobs_status_counts_only_and_no_google_call(world, monkeypatch):
    monkeypatch.setattr(cli, "google_tokens", lambda: pytest.fail("jobs status called Google"))
    monkeypatch.setattr(cli, "gmail_client", lambda: pytest.fail("jobs status built a Gmail client"))
    now = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
    save_jobs(world.data, JobsState(spreadsheet_id="S" * 30, tabs={Tab.applications: 0, Tab.direct: 1}, last_read=now, backfilled_at=now,
                                    processed={"abc123": now.date(), "abc124": now.date()},
                                    rows={"r-000001": JobRow(tab=Tab.applications, origin=RowOrigin.backfill), "r-000002": JobRow(tab=Tab.applications, origin=RowOrigin.run),
                                          "r-000003": JobRow(tab=Tab.direct, origin=RowOrigin.hand)}))  # fmt: skip
    out = CliRunner().invoke(cli.app, ["jobs", "status"])
    assert out.exit_code == 0, out.output
    assert "Jobs:           off" in out.output and "Sheet:          set up" in out.output
    assert "Last read:      Mon 30 Nov 10:00" in out.output and "Backfill:       done Mon 30 Nov 10:00" in out.output
    assert "Emails handled: 2 remembered (each kept 120 days)" in out.output
    assert "Rows:           2 applications, 1 direct emails (1 backfill, 1 hand, 1 run)" in out.output
    assert "abc123" not in out.output and "S" * 30 not in out.output


def test_jobs_status_before_anything(world):
    out = CliRunner().invoke(cli.app, ["jobs", "status"])
    assert "not set up" in out.output and "Last read:      never" in out.output and "none yet" in out.output


def gmail_line(out):
    return next((l for l in out.output.splitlines() if l.split("  ", 1)[-1].strip().startswith("Gmail:")), None)


def test_doctor_gmail_line_ok_uses_an_after_now_search(world):
    out = CliRunner().invoke(cli.app, ["doctor"])
    assert gmail_line(out) == "OK    Gmail: reachable (read-only); last successful read: never"
    (q,) = world.gmail.queries
    after = int(re.search(r"after:(\d+)", q).group(1))
    assert abs(after - datetime.now(UTC).timestamp()) < 120  # after now: no message can match
    assert q.startswith("(category:primary OR category:updates)") and "-from:examplebank.example" in q  # the real job search


def test_doctor_gmail_unreachable_warns_while_off_and_fails_when_on(world):
    world.gmail.error = GmailError("HttpError")
    out = CliRunner().invoke(cli.app, ["doctor"])
    assert gmail_line(out) == "WARN  Gmail: couldn't be reached (HttpError)"
    jobs_on(world)
    out = CliRunner().invoke(cli.app, ["doctor"])
    assert gmail_line(out).startswith("FAIL  Gmail:") and out.exit_code == 1


def test_doctor_gmail_not_checked_without_the_scopes(world, monkeypatch):
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(READONLY_SCOPE))
    out = CliRunner().invoke(cli.app, ["doctor"])
    assert "lacks Gmail and Drive access" in gmail_line(out) and world.gmail.queries == []


def test_doctor_job_tracker_line_when_on(world):
    jobs_on(world)
    out = CliRunner().invoke(cli.app, ["doctor"])
    assert any(l.startswith("OK    Job tracker: on;") for l in out.output.splitlines())


# --- S-25 codebase checks, stricter in step 7 ---------------------------------------------------------------


def test_gmail_module_calls_only_messages_list_and_get():
    text = (SRC / "integrations" / "gmail.py").read_text()
    calls = set(re.findall(r"\._?messages\(\)\s*\.\s*(\w+)\(", text))
    assert calls == {"list", "get"}
    assert set(re.findall(r'format="(\w+)"', text)) == {"metadata", "full"} and "raw" not in re.findall(r'format="(\w+)"', text)
    for bad in ("attachments", "threads()", "history", "getProfile", "labels", "drafts", "send", "modify", "trash", "delete", "insert", "import_", "watch", "settings"):
        assert not re.search(rf"\.{re.escape(bad)}\b", text), bad
    assert 'METADATA_HEADERS = ("From", "Subject", "Date", "List-Unsubscribe", "Precedence")' in text
    assert len(re.findall(r'\._?messages\(\)\.(?:list|get)\(userId="me", ', text)) == len(re.findall(r"\._?messages\(\)\.(?:list|get)\(", text)) == 4
    assert ".users().messages()" in text and text.count(".users()") == 1  # one place builds the chain
