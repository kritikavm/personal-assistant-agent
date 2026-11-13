"""M17 step 5 Layer A: the real read-only Notes client with osascript replaced, safety test 11
(Notes is read-only and addressed in one module only), and the `doctor` Notes line. No real Notes."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from assistant import cli, config
from assistant.inbox import lines_of
from assistant.integrations import notes
from assistant.integrations.notes import MacNotesClient, NoteKind, NotesStatus, parse_read
from tests.fakes import FakeReminders
from tests.fakes.notes import FakeNote, FakeNotes, FakeRead

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
FS, RS = "\x1f", "\x1e"
REAL_RUN_OSASCRIPT = notes.run_osascript  # taken at import, before the autouse block replaces it
INBOX_ID = "x-coredata://ABC/ICNote/p11"
TASK_ID = "x-coredata://ABC/ICNote/p12"


class Recorder:
    """Stands in for osascript: records each argument list, answers from a queue."""

    def __init__(self, *answers):
        self.calls: list[list[str]] = []
        self.answers = list(answers)

    def __call__(self, args):
        self.calls.append(list(args))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        code, out, err = answer
        return subprocess.CompletedProcess(args, code, out + "\n" if out else "", err)


def rec(kind, nid, text):
    return FS.join([kind, nid, text])


def ok(*records):
    return (0, RS.join(records), "")


def err(code):
    return (1, "", f"execution error: something ({code})")


# --- The client --------------------------------------------------------------------------------------------


def test_read_passes_name_and_prefix_as_arguments_never_as_source():
    evil = 'Agent Inbox" & (do shell script "touch /tmp/pwned") & "'
    r = Recorder(ok(rec("inbox", INBOX_ID, "Agent Inbox\nmilk")))
    MacNotesClient(r).read(evil, "Task")
    assert r.calls == [["/usr/bin/osascript", "-e", notes.READ_SCRIPT, evil, "Task"]]
    assert "pwned" not in notes.READ_SCRIPT


def test_read_ok_inbox_first_then_task_notes():
    r = Recorder(ok(rec("inbox", INBOX_ID, "Agent Inbox\nmilk\n🌱 repot the fern"), rec("task", TASK_ID, "Task buy stamps")))
    got = MacNotesClient(r).read("Agent Inbox", "Task")
    assert got.status is NotesStatus.ok
    assert [(n.note_id, n.kind, n.text) for n in got.notes] == [
        (INBOX_ID, NoteKind.inbox, "Agent Inbox\nmilk\n🌱 repot the fern"),
        (TASK_ID, NoteKind.task, "Task buy stamps"),
    ]
    assert [line.text for line in lines_of(got.notes, "Task")] == ["milk", "🌱 repot the fern", "buy stamps"]


def test_note_text_keeps_its_own_trailing_newline():
    got = MacNotesClient(Recorder(ok(rec("inbox", INBOX_ID, "Agent Inbox\nmilk\n")))).read("Agent Inbox", "Task")
    assert got.notes[0].text == "Agent Inbox\nmilk\n"


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (err(-1743), NotesStatus.access_denied),  # Automation → Notes not allowed
        (err(9001), NotesStatus.missing),
        (err(9002), NotesStatus.not_unique),
        (err(9003), NotesStatus.error),  # a locked note
        (err(-2753), NotesStatus.error),  # any other script error
        ((0, "", ""), NotesStatus.error),  # no inbox record
        ((0, "garbage", ""), NotesStatus.error),
    ],
)
def test_read_statuses(answer, status):
    got = MacNotesClient(Recorder(answer)).read("Agent Inbox", "Task")
    assert got.status is status and got.notes == ()


@pytest.mark.parametrize(
    "output",
    [
        rec("task", TASK_ID, "Task x"),  # no inbox note
        RS.join([rec("inbox", INBOX_ID, "a"), rec("inbox", TASK_ID, "b")]),  # two inbox notes
        RS.join([rec("task", TASK_ID, "x"), rec("inbox", INBOX_ID, "a")]),  # inbox not first
        RS.join([rec("inbox", INBOX_ID, "a"), rec("task", INBOX_ID, "b")]),  # the same note twice
        rec("inbox", "", "a"),  # no ID
        rec("calendar", INBOX_ID, "a"),  # unknown kind
        FS.join(["inbox", INBOX_ID, "a", "extra"]),  # a separator left in the text
    ],
)
def test_malformed_output_is_never_guessed(output):
    assert parse_read(output) is None
    assert MacNotesClient(Recorder((0, output, ""))).read("Agent Inbox", "Task").status is NotesStatus.error


def test_timeout_raises_for_the_caller_to_handle():
    r = Recorder(subprocess.TimeoutExpired("osascript", notes.TIMEOUT))
    with pytest.raises(subprocess.TimeoutExpired):
        MacNotesClient(r).read("Agent Inbox", "Task")


def test_run_osascript_decodes_utf8_with_a_timeout(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(notes.subprocess, "run", fake_run)
    REAL_RUN_OSASCRIPT(["/usr/bin/osascript", "-e", "x"])  # the autouse block replaced notes.run_osascript
    assert seen["encoding"] == "utf-8" and seen["timeout"] == notes.TIMEOUT and seen["check"] is False


def test_the_script_skips_recently_deleted_and_locked_notes_and_reads_no_html():
    s = notes.READ_SCRIPT
    assert s.count('is not "Recently Deleted"') == 2
    assert s.count("if password protected of n then error \"locked\" number 9003") == 2  # the inbox note and each Task note
    assert "plaintext of n" in s and not re.search(r"\bbody\b", s)  # the HTML body is never read (heading hint deferred)
    # the inbox count is checked before any text is read
    assert s.index("number 9001") < s.index("number 9002") < s.index("plaintext of n")


def test_the_scripts_task_word_rule_matches_python():
    # "Task" alone, or followed by a space, colon, dash, tab, en or em dash (PRD Q1); see inbox.is_task_note
    assert '{" ", ":", "-", tab, character id 8211, character id 8212} contains c' in notes.READ_SCRIPT
    assert "if my isTaskName(name of n, prefix) then" in notes.READ_SCRIPT  # and the loop applies it


def test_client_has_only_read():
    public = {n for n in dir(MacNotesClient) if not n.startswith("_")}
    assert public == {"read"}


# --- Safety test 11: Notes is read-only and addressed in one module only (S-21, SECURITY §13.2) ----------

NOTES_REF = re.compile(r"""application\s+(?:id\s+)?["']?(?:Notes|com\.apple\.Notes)["']?|Application\(\s*["'](?:Notes|com\.apple\.Notes)["']\s*\)|com\.apple\.Notes""", re.IGNORECASE)
FORBIDDEN = re.compile(r"\b(make|delete|move|duplicate|save|close|open|activate|copy)\b|do\s+shell\s+script|\b(run|load|store)\s+script\b", re.IGNORECASE)
SET = re.compile(r"\bset\b", re.IGNORECASE)
ALLOWED_SET = re.compile(r"set\s+(?:[A-Za-z_][A-Za-z0-9_]*|AppleScript's\s+text\s+item\s+delimiters)\s+to\b", re.IGNORECASE)
NOTES_MODULE = ROOT / "src" / "assistant" / "integrations" / "notes.py"


def script_problems(script: str) -> list[str]:
    """Write commands, shell escapes, and any `set` that isn't `set <local> to` (or text item delimiters)."""
    problems = [f"forbidden: {m.group(0)}" for m in FORBIDDEN.finditer(script)]
    for m in SET.finditer(script):
        if not ALLOWED_SET.match(script, m.start()):
            problems.append("set on a property: " + script[m.start() : m.start() + 40].splitlines()[0])
    return problems


def scanned_files() -> list[Path]:
    files = [p for folder in ("src", "evals", "launchd") for p in (ROOT / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    return sorted(p for p in files if p.suffix in (".py", ".applescript", ".scpt", ".js", ".sh", ".template", ".plist", ".json", ".yaml", ""))


@pytest.mark.parametrize(
    "bad",
    [
        'tell application "Notes" to make new note with properties {body:"x"}',
        'tell application "Notes" to delete n',
        "move n to folder \"Archive\"",
        'set body of n to "x"',
        'set name of n to "x"',
        "set n's body to \"x\"",
        'do shell script "touch /tmp/pwned"',
        'run script "x"',
        "duplicate n",
        "copy \"x\" to body of n",
        "close every window",
        "activate",
    ],
)
def test_scanner_catches_writes(bad):
    assert script_problems(notes.READ_SCRIPT + "\n" + bad)


@pytest.mark.parametrize("ref", ['tell application "Notes"', "tell application id \"com.apple.Notes\"", "Application('Notes')", 'application "notes"'])
def test_scanner_finds_notes_references(ref):
    assert NOTES_REF.search(ref)


def test_notes_read_script_has_no_write_command():
    assert script_problems(notes.READ_SCRIPT) == []


def test_notes_is_addressed_only_in_the_notes_module():
    found = sorted(str(p.relative_to(ROOT)) for p in scanned_files() if p != NOTES_MODULE and NOTES_REF.search(p.read_text(errors="ignore")))
    assert found == []


def test_the_notes_module_has_one_script_only():
    text = NOTES_MODULE.read_text()
    assert len(NOTES_REF.findall(text)) == 1 and text.count('"""\non ') == 1  # one `tell application "Notes"`, one script


# --- doctor -------------------------------------------------------------------------------------------------


@pytest.fixture
def doctor_data(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(config, "default_data_dir", lambda: data)
    monkeypatch.setattr(cli, "reminders_client", FakeReminders)
    config.ensure_data_dir(data)
    shutil.copy(EXAMPLES / "preferences.yaml", data / "preferences.yaml")
    os.chmod(data / "preferences.yaml", 0o600)
    return data


def notes_lines(monkeypatch, client):
    monkeypatch.setattr(cli, "notes_client", lambda: client)
    out = CliRunner().invoke(cli.app, ["doctor"])
    return [line for line in out.output.splitlines() if "Notes" in line]


SECRET_LINE = "call the bank about the 4512 card"


def test_doctor_ok_shows_counts_and_no_note_text(doctor_data, monkeypatch):
    fake = FakeNotes([FakeRead(notes=(
        FakeNote(INBOX_ID, f"Agent Inbox\n{SECRET_LINE}\nbuy\nmilk"),
        FakeNote(TASK_ID, "Task renew passport"),
        FakeNote("x-coredata://ABC/ICNote/p13", "Taskforce minutes"),  # fails the word rule
        FakeNote("x-coredata://ABC/ICNote/p14", "Task old", folder="Recently Deleted"),
    ))])  # fmt: skip
    lines = notes_lines(monkeypatch, fake)
    assert lines == ['OK    Notes: "Agent Inbox" found (one note), 1 Task note(s), 4 line(s); read-only']
    assert fake.calls == [("read", "Agent Inbox", "Task")]
    out = CliRunner().invoke(cli.app, ["doctor"]).output
    assert SECRET_LINE not in out and "renew passport" not in out and "milk" not in out


@pytest.mark.parametrize(
    ("status", "words"),
    [
        (NotesStatus.access_denied, "Automation → allow Notes"),
        (NotesStatus.missing, 'no note is named "Agent Inbox"'),
        (NotesStatus.not_unique, "more than one note"),
        (NotesStatus.error, "couldn't be read"),
    ],
)
def test_doctor_problems(doctor_data, monkeypatch, status, words):
    (line,) = notes_lines(monkeypatch, FakeNotes([FakeRead(status)]))
    assert line.startswith("WARN  Notes: ") and words in line and "import nothing" in line


def test_doctor_retries_a_timeout_once(doctor_data, monkeypatch):
    calls = []

    class Slow:
        def read(self, name, prefix):
            calls.append(1)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("osascript", 60)
            return FakeNotes([FakeRead(notes=(FakeNote(INBOX_ID, "Agent Inbox"),))]).read(name, prefix)

    lines = notes_lines(monkeypatch, Slow())
    assert len(calls) == 2 and "Notes didn't answer in time" in lines[0] and lines[1].startswith("OK    Notes:")


def test_doctor_reports_a_crash(doctor_data, monkeypatch):
    class Broken:
        def read(self, name, prefix):
            raise OSError("boom")

    assert notes_lines(monkeypatch, Broken()) == ["WARN  Notes: couldn't check (OSError); runs import nothing from Notes until this works"]


def test_doctor_notes_turned_off(doctor_data, monkeypatch):
    p = doctor_data / "preferences.yaml"
    p.write_text(p.read_text() + "\nnotes_inbox:\n  enabled: false\n") if "notes_inbox:" not in p.read_text() else p.write_text(p.read_text().replace("notes_inbox:\n", "notes_inbox:\n  enabled: false\n", 1))
    fake = FakeNotes()
    lines = notes_lines(monkeypatch, fake)
    assert lines == ["OK    Notes: inbox turned off in preferences (notes_inbox.enabled: false)"] and fake.calls == []


def test_doctor_shows_held_back_removals(doctor_data, monkeypatch):
    class St:
        pending_removals = ["k1", "k2"]

    monkeypatch.setattr(cli, "load_state", lambda data_dir: St())
    lines = notes_lines(monkeypatch, FakeNotes([FakeRead(notes=(FakeNote(INBOX_ID, "Agent Inbox"),))]))
    assert lines[1] == "WARN  Notes: 2 removed line(s) held back by the mass-removal guard; nothing is marked done until you accept them"
