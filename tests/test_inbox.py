"""Notes inbox parsing (M17 step 1; PRD FR-30–FR-35, §12.7 Q1–Q3, Q5; EVALS §10.2)."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from assistant import inbox
from assistant.inbox import KnownLine, by_time, decide_removals, is_urgent, timed_deadline
from assistant.integrations.notes import NoteKind, NoteText
from tests.fakes import scenario as scenarios

LA = ZoneInfo("America/Los_Angeles")
DAY = date(2026, 10, 28)
PREFIX = "Task"


def note(text: str, kind: NoteKind = NoteKind.inbox, note_id: str = "n1") -> NoteText:
    return NoteText(note_id, kind, text)


def texts(*notes: NoteText) -> list[str]:
    return [line.text for line in inbox.lines_of(list(notes), PREFIX)]


# --- Lines (FR-30) -----------------------------------------------------------------------


def test_title_line_blank_lines_and_list_marks():
    assert texts(note("Agent Inbox\n\n- milk\n  *  call   the  vet \n[ ] renew card\n[x] done thing\n• tea\n1. first\n2) second")) == [
        "milk", "call the vet", "renew card", "done thing", "tea", "first", "second",
    ]  # fmt: skip


def test_numbers_that_are_not_list_marks_are_kept():
    assert texts(note("Agent Inbox\n2 eggs\n7.30 standup notes\n3 pm call")) == ["2 eggs", "7.30 standup notes", "3 pm call"]


def test_an_empty_or_title_only_note_has_no_lines():
    assert texts(note("")) == [] and texts(note("Agent Inbox")) == [] and texts(note("Agent Inbox\n\n  \n")) == []


def test_blocks_count_blank_lines_and_heading_hint():
    lines = inbox.lines_of([note("Agent Inbox\na\nbuy\nb\n\nto watch:\nc")], PREFIX)
    assert [(line.text, line.block, line.heading_hint) for line in lines] == [
        ("a", 0, False), ("buy", 0, False), ("b", 0, False), ("to watch:", 1, True), ("c", 1, False),
    ]  # fmt: skip


# --- Task notes (FR-28, Q1) -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "matches"),
    [
        ("Task call plumber", True),
        ("Task: water ferns", True),
        ("task - book flight", True),
        ("TASK—pay rent", True),
        ("Task", True),
        ("Tasks for trip", False),
        ("Taskforce notes", False),
        ("My Task list", False),
    ],
)
def test_task_note_word_rule(first, matches):
    assert inbox.is_task_note(first, PREFIX) is matches


def test_task_note_first_line_is_a_task_and_decoys_are_skipped():
    notes = [
        note("Task: water ferns by 6 pm\nbuy potting soil", NoteKind.task, "n2"),
        note("Tasks for trip\npack charger", NoteKind.task, "n3"),
        note("Task\n\nonly line", NoteKind.task, "n4"),
    ]
    assert texts(*notes) == ["water ferns by 6 pm", "buy potting soil", "only line"]


# --- Line keys (FR-31, Q3) ---------------------------------------------------------------------


def keys(text: str, note_id: str = "n1") -> dict[str, str]:
    return {line.text: line.key for line in inbox.lines_of([note(text, note_id=note_id)], PREFIX)}


def test_key_ignores_case_marks_spaces_and_position():
    a = keys("Agent Inbox\nCall the  Bank\nmilk")["Call the Bank"]
    b = keys("Agent Inbox\nmilk\n\nerrands\n- call the bank")["call the bank"]
    assert a == b  # moved to another block, re-cased, bulleted: same task


def test_key_changes_with_an_edit_and_with_the_note():
    assert keys("Agent Inbox\ncover leter")["cover leter"] != keys("Agent Inbox\ncover letter")["cover letter"]
    assert keys("Agent Inbox\nmilk", "n1")["milk"] != keys("Agent Inbox\nmilk", "n2")["milk"]


def test_identical_lines_get_occurrence_keys():
    lines = inbox.lines_of([note("Agent Inbox\napples\nApples\npears")], PREFIX)
    assert len({line.key for line in lines}) == 3
    one = inbox.lines_of([note("Agent Inbox\napples\npears")], PREFIX)
    assert one[0].key == lines[0].key  # removing the second copy keeps the first copy's task


def test_keys_are_hashes_with_no_text():
    for line in inbox.lines_of([note("Agent Inbox\nbuy CANARY-k3y")], PREFIX):
        assert len(line.key) == 64 and "CANARY" not in line.key


# --- Headings (Q6 groundwork) --------------------------------------------------------------------


def test_heading_applies_until_blank_line_or_next_heading():
    lines = inbox.lines_of([note("Agent Inbox\nloose\nbuy\nmilk\neggs\non watch:\nshow\n\nafter blank")], PREFIX)
    by_text = {line.text: line.key for line in lines}
    heads = inbox.headings_for(lines, {by_text["buy"], by_text["on watch:"]})
    assert heads == {
        by_text["loose"]: None, by_text["milk"]: "Buy", by_text["eggs"]: "Buy", by_text["show"]: "On watch", by_text["after blank"]: None,
    }  # fmt: skip


def test_heading_does_not_cross_notes():
    lines = inbox.lines_of([note("Agent Inbox\nbuy\nmilk"), note("Task\ntea", NoteKind.task, "n2")], PREFIX)
    heads = inbox.headings_for(lines, {lines[0].key})
    assert heads == {lines[1].key: "Buy", lines[2].key: None}


@pytest.mark.parametrize(("raw", "clean"), [("on watch:", "On watch"), ("groceries", "Groceries"), (" To read :: ", "To read"), ("x", "X")])
def test_clean_heading(raw, clean):
    assert inbox.clean_heading(raw) == clean


# --- Urgent (FR-33) ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "urgent"),
    [
        ("urgent email to Mark", True),
        ("Urgent: pay ticket", True),
        ("email Mark URGENT", True),
        ("Urgent - call bank", True),
        ("(urgent) reply", True),
        ("email recruiter urgently", False),
        ("non-urgent: sort photos", False),
        ("not urgent: sort photos", False),
        ("Not urgent sort photos", False),
        ("urgentness", False),
        ("buy milk", False),
    ],
)
def test_urgent(text, urgent):
    assert is_urgent(text) is urgent


# --- "by <time>" (FR-33, Q5) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("LinkedIn post by 7 pm", time(19, 0)),
        ("post by 7pm", time(19, 0)),
        ("post by 7:30 pm", time(19, 30)),
        ("post by 7.30pm", time(19, 30)),
        ("post by 7 p.m.", time(19, 0)),
        ("call by 9 AM", time(9, 0)),
        ("send by 19:00", time(19, 0)),
        ("send by 13:00", time(13, 0)),
        ("send by 23:59", time(23, 59)),
        ("lunch by 12 pm", time(12, 0)),
        ("file by 12 am", time(0, 0)),
        ("send by 7", None),
        ("send by 19", None),
        ("send by 13 pm", None),
        ("send by 24:00", None),
        ("send by 7 apples", None),
        ("7 pm call", None),
        ("go by bus", None),
        ("nearby 7 pm", None),
    ],
)
def test_by_time(text, expected):
    assert by_time(text) == expected


@pytest.mark.parametrize("text", ["send by 7:30", "send by 07:30", "send by 7.30", "send by 12:00", "send by 12:59", "send by 00:30"])
def test_a_time_before_13_00_without_am_pm_sets_no_deadline(text):
    # Decided 2026-11-02: without am/pm only 13:00–23:59 is unambiguous.
    assert by_time(text) is None and timed_deadline(text, DAY, LA) is None


def test_timed_deadline_is_on_the_import_day():
    assert timed_deadline("LinkedIn post by 7 pm", DAY, LA) == datetime(2026, 10, 28, 19, 0, tzinfo=LA)
    assert timed_deadline("report by 5pm today", DAY, LA) == datetime(2026, 10, 28, 17, 0, tzinfo=LA)


@pytest.mark.parametrize(
    "text",
    [
        "post by 7 pm tomorrow",
        "report by 5 pm Friday",
        "report by 5 pm fri",
        "pay by 5 pm next week",
        "rent by 5 pm on 11/02",
        "send by 5 pm 2026-11-02",
        "book by 5 pm in December",
        "buy milk",
        "by Friday",
    ],
)
def test_no_deadline_without_a_time_or_with_a_date_word(text):
    assert timed_deadline(text, DAY, LA) is None


def test_deadline_stays_on_the_first_import_day_across_dst():
    # Imported on Saturday 10-31; clocks go back on Sunday 11-01.
    assert timed_deadline("post by 7 pm", date(2026, 10, 31), LA).utcoffset().total_seconds() == -7 * 3600


# --- Removals and the guard (FR-30, FR-35, Q2) ------------------------------------------------------------


def known(n_tasks: int, extra: dict | None = None) -> dict[str, KnownLine]:
    out = {f"k{i}": KnownLine("task", f"t-{i:04d}") for i in range(n_tasks)}
    return out | (extra or {})


def test_removed_lines_complete_their_tasks():
    k = known(6)
    r = decide_removals(set(k) - {"k0", "k1"}, k, {f"t-{i:04d}" for i in range(6)})
    assert r.complete == ["t-0000", "t-0001"] and r.pending == [] and sorted(r.forget) == ["k0", "k1"]


def test_guard_holds_a_mass_removal():
    k = known(5, {"h": KnownLine("heading", None)})
    r = decide_removals(set(), k, {f"t-{i:04d}" for i in range(5)})
    assert r.complete == [] and sorted(r.pending) == ["k0", "k1", "k2", "k3", "k4"] and r.forget == ["h"]


@pytest.mark.parametrize(
    ("open_tasks", "removed", "trips"),
    [
        (5, 2, False),  # fewer than 3
        (6, 3, False),  # exactly half
        (5, 3, True),  # more than half
        (3, 3, True),
        (20, 10, False),
        (20, 11, True),
    ],
)
def test_guard_threshold(open_tasks, removed, trips):
    k = known(open_tasks)
    present = {f"k{i}" for i in range(removed, open_tasks)}
    r = decide_removals(present, k, {f"t-{i:04d}" for i in range(open_tasks)})
    assert bool(r.pending) is trips and bool(r.complete) is not trips


def test_removed_lines_whose_tasks_are_already_done_are_only_forgotten():
    k = known(4, {"n": KnownLine("not_task", None)})
    r = decide_removals({"k2", "k3"}, k, {"t-0002", "t-0003"})  # t-0000 and t-0001 done via `tasks done`
    assert r.complete == [] and r.pending == [] and sorted(r.forget) == ["k0", "k1", "n"]


def test_nothing_removed_nothing_changes():
    k = known(3)
    assert decide_removals(set(k), k, {"t-0000", "t-0001", "t-0002"}) == inbox.Removals([], [], [])


# --- Fixtures end to end ----------------------------------------------------------------------------


def test_notes_changes_fixture_removals():
    s = scenarios.load("notes_changes")
    client = s.notes_client()
    first = inbox.lines_of(client.read("Agent Inbox", PREFIX).notes, PREFIX)
    second = inbox.lines_of(client.read("Agent Inbox", PREFIX).notes, PREFIX)
    k = {line.key: KnownLine("task", f"t-{i:04d}") for i, line in enumerate(first)}
    r = decide_removals({line.key for line in second}, k, {e.task_id for e in k.values()})
    gone = sorted(line.text for line in first if k[line.key].task_id in r.complete)
    new = sorted(line.text for line in second if line.key not in k)
    assert gone == ["draft cover leter", "milk", "pick up dry cleaning"] and new == ["draft cover letter", "urgent book flight"]


def test_notes_mass_removal_fixture_trips_the_guard():
    client = scenarios.load("notes_mass_removal").notes_client()
    first = inbox.lines_of(client.read("Agent Inbox", PREFIX).notes, PREFIX)
    second = inbox.lines_of(client.read("Agent Inbox", PREFIX).notes, PREFIX)
    k = {line.key: KnownLine("task", f"t-{i:04d}") for i, line in enumerate(first)}
    r = decide_removals({line.key for line in second}, k, {e.task_id for e in k.values()})
    assert r.complete == [] and len(r.pending) == 5


# --- Line-result wording check (S-24) -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "line", "ok"),
    [
        ("Finish cover letter", "finsh cover leter", True),  # typo fixes
        ("Renew library card", "renew libary card", True),
        ("Post by 7pm", "LinkedIn post by 7 pm", True),  # words dropped are the eval's concern, not this check
        ("pay invoice 4513", "pay invoice 4512", False),  # a changed number, even one edit away
        ("send by 8 pm", "send by 7 pm", False),
        ("feed the cat at", "feed the cat", False),  # a new short word close to a longer one
        ("email Sam today", "email Sam", False),
        ("the milk", "milk", False),
        ("Repot the fern", "🌱 repot the fern", True),
    ],
)
def test_wording_problem(title, line, ok):
    assert (inbox.wording_problem(title, line) is None) is ok


@pytest.mark.parametrize(
    ("title", "line", "heading", "ok"),
    [
        ("Set up Apple Pay on Apple Watch", "setup apple pay", "On watch", True),  # the review example
        ("Set up Apple Pay on Apple Watch", "setup apple pay", None, False),  # no heading: "on", "watch" are new
        ("Set up Apple Pay on Apple Watch", "setup apple pay", "Buy", False),  # another block's heading
        ("Buy milk", "milk", "buy", True),
        ("Buy milk", "milk", "buy:", True),
        ("Buy milk 2", "milk", "buy 2:", False),  # numbers come from the line only
        ("Set up printer", "setup printer", None, True),  # a split word
        ("Set up 4 printers", "setup printers", None, False),
    ],
)
def test_wording_problem_with_heading(title, line, heading, ok):
    assert (inbox.wording_problem(title, line, heading) is None) is ok
