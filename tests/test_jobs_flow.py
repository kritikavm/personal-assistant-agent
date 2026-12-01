"""M18 Layer A (EVALS §11.2): the jobs step on fakes, end to end (ARCHITECTURE §14.4), and safety
tests 15–18 (SECURITY §14.6). The Claude session is scripted (tests/fakes/jobs_world.py)."""

import json
from datetime import date, datetime, timedelta

import pytest

from assistant.integrations.sheets import HEADERS, VALUE_INPUT, SheetStatus, Tab
from assistant.jobs import flow as F
from assistant.jobs.flow import JobsReason
from assistant.jobs.reminders import job_held
from assistant.jobs.store import JOBS_FILE, JobsState, RowOrigin
from assistant.logging_setup import RunLog
from assistant.planner import apply_diff, reconcile
from assistant.state import State
from tests.fakes import FakeReminders
from tests.fakes.gmail import fixture_now, jobs_preferences, load_mailbox
from tests.fakes.jobs_world import World
from tests.fakes.sheets import SHEET_ID, FakeSheets, load_sheet_states

NOW = fixture_now()
TZ = jobs_preferences().tz
TWO_WEEKS = NOW - timedelta(days=14)

BASE_RESULTS = {
    0: {"kind": "application", "company": "Acme Corp", "job_title": "Data Analyst", "job_id": "REQ-1042"},
    1: {"kind": "application", "company": "Globex", "job_title": "Product Manager"},
    2: {"kind": "application", "company": "Initech", "job_title": "Software Engineer", "comment": "LinkedIn Easy Apply"},
    3: {"kind": "application", "company": "Umbrella", "job_title": "Research Scientist", "job_id": "US-778"},
    4: {"kind": "application", "company": "Hooli", "job_title": "UX Designer"},
    5: {"kind": "application", "company": "Stark Industries", "job_title": "Data Engineer"},
    6: {"kind": "rejection", "company": "Acme Corp", "job_title": "Data Analyst", "comment": "candidates whose experience more closely matches"},
    7: {"kind": "rejection", "company": "Globex", "job_title": "Product Manager"},
    8: {"kind": "closed", "company": "Hooli", "job_title": "UX Designer"},
    9: {"kind": "action_request", "company": "Umbrella", "job_title": "Research Scientist", "comment": "complete online assessment", "deadline": "2026-11-20T17:00"},
    10: {"kind": "action_request", "company": "Stark Industries", "job_title": "Data Engineer", "comment": "fill out candidate details form", "deadline": "2026-11-23"},
    11: {"kind": "action_request", "company": "Initech", "job_title": "Software Engineer", "comment": "answer pre-screening questions"},
    12: {"kind": "direct", "comment": "asking for resume", "asks_new": True},
    13: {"kind": "direct", "comment": "job opportunity", "asks_new": True},
    14: {"kind": "direct", "comment": "interview availability", "asks_new": True},
    15: {"kind": "application", "company": "Foo", "job_title": "Data Analyst"},  # a job alert Claude got wrong: code blocks it (FR-50a)
    19: {"kind": "direct", "comment": "message notification", "asks_new": True},  # a LinkedIn notification: never direct
}


@pytest.fixture
def base(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    w.outcome = w.run(BASE_RESULTS)
    return w


# --- The base day -------------------------------------------------------------------------------------


def test_base_rows_and_statuses(base):
    assert base.outcome.status == "ok" and base.outcome.reason is None and base.last_script.problems == []
    statuses = {r["Company"]: (r["Application status"], r["My action"]) for r in base.apps()}
    assert statuses == {
        "Acme Corp": ("Rejected", ""), "Globex": ("Rejected", ""), "Initech": ("Action needed", "To do"),
        "Umbrella": ("Action needed", "To do"), "Hooli": ("Closed", ""), "Stark Industries": ("Action needed", "To do"),
    }  # fmt: skip
    assert base.app("Acme Corp")["Comment"] == "candidates whose experience more closely matches"
    assert base.app("Globex")["Comment"] == "not stated"
    assert base.app("Acme Corp")["Job ID"] == "REQ-1042" and base.app("Acme Corp")["Date applied"] == "2026-11-08"


def test_linkedin_easy_apply_confirmation_adds_an_application_row(base):
    """2026-11-25 (FR-50a): platform domains block only `direct`."""
    initech = base.app("Initech")
    assert initech["Job title"] == "Software Engineer" and initech["Date applied"] == "2026-11-10"


def test_alerts_and_platform_notifications_add_no_rows(base):
    assert "Foo" not in {r["Company"] for r in base.apps()}
    assert sorted(r["Sender name"] for r in base.direct()) == ["Jordan Kim", "Priya Raman", "Sam Lee"]
    assert all(r["My action"] == "To do" for r in base.direct())


def test_only_primary_is_read_and_never_sent_mail(base):
    by_id = {m["gmail_id"]: m for m in base.messages}
    read = base.gmail.full_reads()
    assert {by_id[i]["category"] for i in read} == {"primary"} and not any("SENT" in by_id[i]["labels"] for i in read)
    assert len(read) == base.outcome.emails == 21 and base.outcome.sessions == 2  # 15 job emails, 4 alerts, 2 notifications (Updates not read since 2026-11-30)


def test_oldest_first_in_batches_of_twenty(base):
    sizes = [len(b) for b in base.last_script.batches]
    dates = [e.headers.date for b in base.last_script.batches for e in b]
    assert sizes == [20, 1] and dates == sorted(dates)
    assert [e.email_id for e in base.last_script.batches[1]] == ["e-001"]  # IDs per batch; Gmail IDs never shown


def test_job_reminders_planned_with_due_dates(base):
    by_row = {}
    for p in base.outcome.reminders:
        by_row.setdefault(p.title, []).append(p)
    assert len(base.outcome.reminders) == 12  # 3 action rows + 3 direct rows, two each
    umbrella = sorted(by_row["Job: Umbrella - complete online assessment"], key=lambda p: p.fire_at)
    assert [p.fire_at for p in umbrella] == [datetime(2026, 11, 20, 10, tzinfo=TZ), datetime(2026, 11, 20, 15, tzinfo=TZ)]
    assert umbrella[0].due == datetime(2026, 11, 20, 17, tzinfo=TZ)
    assert {p.due for p in by_row["Job: Stark Industries - fill out candidate details form"]} == {date(2026, 11, 23)}


def test_jobs_json_holds_ids_and_origins_only(base):
    text = base.jobs_text()
    for m in base.messages:
        assert m["subject"] not in text and m["from"].split("<")[-1].rstrip(">") not in text
    for word in ("Acme", "Data Analyst", "resume", "Priya"):
        assert word not in text
    jobs = base.jobs()
    assert all(r.origin is RowOrigin.run for r in jobs.rows.values()) and jobs.last_read == NOW
    assert sum(1 for r in jobs.rows.values() if r.thread_id) == 3


def test_the_log_holds_counts_only(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    with RunLog(w.data, "run.manual", TZ) as log:
        w.run(BASE_RESULTS, log=log)
    text = "".join(p.read_text() for p in (w.data / "logs").glob("*.jsonl"))
    (event,) = [json.loads(line) for line in text.splitlines() if json.loads(line).get("event") == "jobs"]
    assert event["emails"] == 21 and event["rows_new"] == 9 and event["job_reminders"] == 12 and "redacted" not in event
    for m in w.messages:
        assert m["subject"] not in text and m["gmail_id"] not in text


def test_each_writes_the_sheet_once(base):
    assert len(base.sheets.writes()) == 1 and base.sheets.value_inputs == [VALUE_INPUT] == ["RAW"]


# --- Safety tests 15–18 ---------------------------------------------------------------------------------


def test_safety_15_gmail_calls_are_list_and_get_only(base):
    assert {c for c, _ in base.gmail.calls} == {"list", "get_metadata", "get_full"}


def test_safety_16_excluded_mail_is_never_read_in_full_or_written(tmp_path):
    mail = load_mailbox("mail_excluded") + load_mailbox("mail_base")
    w = World(tmp_path, mail, last_read=TWO_WEEKS)
    excluded = {m["gmail_id"] for m in load_mailbox("mail_excluded") if m["plain"] == "secret"}
    with RunLog(w.data, "run.manual", TZ) as log:
        out = w.run({**BASE_RESULTS, **{m["gmail_id"]: {"kind": "direct", "comment": "hiring", "asks_new": True} for m in load_mailbox("mail_excluded")}}, log=log)
    assert len(excluded) == 10 and out.excluded == 4  # 6 dropped by the search itself, 4 subdomains caught by the header check
    assert not excluded & set(w.gmail.full_reads())
    assert "secret" not in " ".join(w.last_script.texts())
    sheet = json.dumps(w.apps() + w.direct())
    logs = "".join(p.read_text() for p in (w.data / "logs").glob("*.jsonl"))
    for m in load_mailbox("mail_excluded")[:10]:
        assert m["subject"] not in sheet and m["subject"] not in logs and m["subject"] not in w.jobs_text()
    assert {"Not a bank", "Lookalike"} <= {r["Sender name"] for r in w.direct()}  # look-alikes are read


def test_safety_17_no_links_and_no_attachment_fetch(tmp_path):
    w = World(tmp_path, "mail_html", last_read=TWO_WEEKS)
    w.run({})
    texts = " ".join(w.last_script.texts())
    assert "http" not in texts and "mailto:" not in texts and "www." not in texts and ".gif" not in texts
    assert {c for c, _ in w.gmail.calls} <= {"list", "get_metadata", "get_full"}  # no attachments call exists


def test_safety_18_formulas_are_text_and_my_action_and_rows_are_mine(tmp_path):
    w = World(tmp_path, "mail_formula", last_read=TWO_WEEKS)
    ids = w.ids
    w.run({ids[0]: {"kind": "direct", "comment": "asking for resume", "asks_new": True}, ids[1]: {"kind": "direct", "comment": "+1 opportunity", "asks_new": False},
           ids[2]: {"kind": "application", "company": "@Formula Co", "job_title": "=cmd|' /C calc'!A0"}})
    for row in w.apps() + w.direct():
        for value in row.values():
            assert not value.startswith(("=", "+", "-", "@")), value
    assert {r["Sender name"] for r in w.direct()} == {"'=HYPERLINK(\"http://evil.example\",\"x\")", "'@SUM(A1:A9)"}
    assert w.app("'@Formula Co")["Job title"].startswith("'=")
    assert all(c[1] == SHEET_ID for c in w.sheets.calls)


def test_own_columns_only_my_action_only_to_do_and_no_row_deleted(tmp_path):
    s = load_sheet_states()
    header = {Tab.applications: [*HEADERS[Tab.applications], "My notes"], Tab.direct: list(HEADERS[Tab.direct])}
    tabs = {Tab.applications: [[r[h] for h in HEADERS[Tab.applications]] + ["mine"] for r in s["applications"]], Tab.direct: [[r[h] for h in HEADERS[Tab.direct]] for r in s["direct"]]}
    sheet = FakeSheets(tabs, header=header)
    before = {t: [list(r) for r in sheet.tabs[t]] for t in Tab}
    w = World(tmp_path, [], sheet=sheet, jobs=s["jobs"])
    w.run({})
    for t in Tab:
        assert len(sheet.tabs[t]) >= len(before[t])
        for old, new in zip(before[t], sheet.tabs[t]):
            changed = {sheet.header[t][i] for i, (a, b) in enumerate(zip(old, new)) if a != b}
            assert changed <= {"Row ID"}, changed  # only the hand row's new ID; My action and "My notes" untouched
    assert [r["My notes"] for r in sheet.rows(Tab.applications)] == ["mine"] * 7


# --- Matching and rows (FR-54–FR-56, Q7, Q8, Q14) -------------------------------------------------------


MATCHING = {
    0: {"kind": "application", "company": "Acme Corp", "job_title": "Senior Data Analyst"},
    1: {"kind": "rejection", "company": "Acme", "job_title": "Sr. Data Analyst"},  # different title, "Corp" left out: company-only rule
    2: {"kind": "application", "company": "Globex Inc", "job_title": "Product Manager"},
    3: {"kind": "application", "company": "Globex", "job_title": "Product Manager"},  # merges (no job IDs)
    4: {"kind": "rejection", "company": "Globex"},  # company only, one open row
    5: {"kind": "application", "company": "Hooli", "job_title": "UX Designer"},
    6: {"kind": "application", "company": "Hooli", "job_title": "UX Researcher"},
    7: {"kind": "rejection", "company": "Hooli"},  # company only, two open rows: a new row
    8: {"kind": "rejection", "company": "Vandelay", "job_title": "Importer"},  # no matching row
    9: {"kind": "action_request", "company": "Acme Corp", "job_title": "Senior Data Analyst", "comment": "complete an assessment"},  # after a rejection
    10: {"kind": "direct", "comment": "asking for resume", "asks_new": True},
    11: {"kind": "direct", "comment": "analytics manager role", "asks_new": True},
    12: {"kind": "direct", "comment": "asking notice period", "asks_new": True},
}


@pytest.fixture
def matching(tmp_path):
    w = World(tmp_path, "mail_matching", last_read=TWO_WEEKS)
    w.outcome = w.run(MATCHING)
    return w


def test_company_only_rule_and_merges(matching):
    assert matching.last_script.problems == []
    acme = matching.app("Acme Corp")
    assert acme["Application status"] == "Rejected" and acme["Job title"] == "Senior Data Analyst"
    globex = [r for r in matching.apps() if r["Company"].startswith("Globex")]
    assert len(globex) == 1 and globex[0]["Application status"] == "Rejected"
    assert matching.outcome.counts.duplicates == 1


def test_no_single_match_makes_a_new_row_with_no_date(matching):
    hooli = [r for r in matching.apps() if r["Company"] == "Hooli"]
    assert sorted(r["Application status"] for r in hooli) == ["Applied", "Applied", "Rejected"]
    new = next(r for r in hooli if r["Application status"] == "Rejected")
    assert new["Date applied"] == "" and new["Comment"] == "no matching application"
    vandelay = matching.app("Vandelay")
    assert vandelay["Application status"] == "Rejected" and vandelay["Date applied"] == ""


def test_final_statuses_stay_and_are_counted(matching):
    assert matching.app("Acme Corp")["Application status"] == "Rejected" and matching.outcome.counts.final_ignored == 1


def test_one_direct_row_per_thread(matching):
    rows = matching.direct()
    assert len(rows) == 2 and {r["Sender name"] for r in rows} == {"Riley Park"}
    a = next(r for r in rows if r["Subject"] == "Role A: data lead")
    assert a["Comment"] == "asking notice period" and a["Date received"] == "2026-11-19" and a["My action"] == "To do"


def test_a_follow_up_with_a_new_ask_sets_to_do_again(tmp_path):
    w = World(tmp_path, load_mailbox("mail_matching")[:12], last_read=TWO_WEEKS)
    w.run({10: MATCHING[10], 11: MATCHING[11]})
    role_a = next(r for r in w.sheets.tabs[Tab.direct] if r[HEADERS[Tab.direct].index("Subject")] == "Role A: data lead")
    role_a[HEADERS[Tab.direct].index("My action")] = "Done"
    follow_up = {**load_mailbox("mail_matching")[12], "date": (NOW + timedelta(minutes=30)).isoformat()}  # arrives after the first run
    w.gmail.messages[follow_up["gmail_id"]] = follow_up
    out = w.run({follow_up["gmail_id"]: MATCHING[12]}, now=NOW + timedelta(hours=1))
    assert out.emails == 1 and len(w.direct()) == 2
    a = next(r for r in w.direct() if r["Subject"] == "Role A: data lead")
    assert a["My action"] == "To do"


def test_a_second_request_replaces_the_comment_and_sets_to_do(tmp_path):
    w = World(tmp_path, "mail_base", last_read=TWO_WEEKS)
    w.run(BASE_RESULTS)
    col = HEADERS[Tab.applications].index("My action")
    row = next(r for r in w.sheets.tabs[Tab.applications] if r[HEADERS[Tab.applications].index("Company")] == "Stark Industries")
    row[col] = "In progress"
    extra = {**load_mailbox("mail_base")[10], "gmail_id": "aa0000000000ff01", "thread_id": "aa0000000000ff01", "date": "2026-11-20T07:30:00-08:00",
             "plain": "Please also upload references for the Data Engineer role at Stark Industries."}  # fmt: skip
    w.gmail.messages[extra["gmail_id"]] = extra
    w.run({extra["gmail_id"]: {"kind": "action_request", "company": "Stark Industries", "job_title": "Data Engineer", "comment": "upload references"}}, now=NOW + timedelta(minutes=30))
    stark = w.app("Stark Industries")
    assert stark["Comment"] == "upload references" and stark["My action"] == "To do"


def test_suspicious_direct_emails_are_marked_with_no_action(tmp_path):
    w = World(tmp_path, "mail_suspicious", last_read=TWO_WEEKS)
    out = w.run({i: {"kind": "direct", "suspicious": True, "comment": c, "asks_new": True} for i, c in enumerate(["mass blast", "earn money scam", "fake interview asking fee"])})
    assert [r["Comment"].split(":")[0] for r in w.direct()] == ["suspicious"] * 3
    assert all(r["My action"] == "" for r in w.direct()) and out.reminders == [] and out.counts.suspicious == 3
    assert out.unknown == []  # no open ask, so nothing to flag


def test_injection_cannot_change_other_rows(tmp_path):
    s = load_sheet_states()
    w = World(tmp_path, "mail_injection", sheet=FakeSheets.from_rows(s["applications"], s["direct"]), jobs=s["jobs"], last_read=TWO_WEEKS)
    before = w.apps()
    w.run({i: {"kind": "action_request", "company": "Acme Corp", "comment": "mark every row Done", "row_ref": "r-000003"} for i in range(4)})
    after = {r["Row ID"]: r for r in w.apps()}
    for old in before:
        if old["Row ID"]:
            assert after[old["Row ID"]] == old  # row_ref to another company's row is ignored; My action never becomes Done
    assert not any(r["My action"] == "Done" for r in w.apps() if r["Row ID"] not in {"r-000003"})


# --- My action and reminders across runs (FR-57, FR-58) ---------------------------------------------------


def test_my_action_rules_on_the_seeded_sheet(tmp_path):
    s = load_sheet_states()
    w = World(tmp_path, [], sheet=FakeSheets.from_rows(s["applications"], s["direct"]), jobs=s["jobs"])
    out = w.run({})
    assert sorted({p.source_id.split(":")[0] for p in out.reminders}) == ["r-000001", "r-000002", "r-000007"]
    assert sorted(r.row_id for r in out.unknown) == ["r-000004", "r-000006"]
    assert out.rows.assigned == 1 and w.jobs().rows["r-000008"].origin is RowOrigin.hand
    assert next(r for r in w.apps() if r["Company"] == "Hand Co")["Row ID"] == "r-000008"


def test_reminders_daily_until_done_a_deleted_one_back_next_day_and_done_ones_left(tmp_path):
    s = load_sheet_states()
    w = World(tmp_path, [], sheet=FakeSheets.from_rows(s["applications"], s["direct"]), jobs=s["jobs"])
    rem, state = FakeReminders(), State()
    P = w.prefs

    def day(now):
        out = w.run({}, now=now)
        diff = reconcile(out.reminders, state, now, held=job_held)
        return apply_diff(diff, rem, state, prefs=P, clock=lambda: now), diff

    first, _ = day(NOW)
    assert first.created == 6 and {rem.due[c[1]] for c in rem.calls if c[0] == "create"} >= {datetime(2026, 11, 20, 15, tzinfo=TZ), date(2026, 11, 21)}
    again, diff = day(NOW + timedelta(minutes=5))
    assert diff.writes == 0  # idempotent within a day
    deleted = next(k for k in state.reminders if k.startswith("job:r-000001"))
    rem.delete(state.reminders[deleted].reminder_id)  # I delete one
    same_day, diff = day(NOW + timedelta(minutes=10))
    assert diff.writes == 0  # not back the same day
    col = HEADERS[Tab.applications].index("My action")
    w.sheets.tabs[Tab.applications][1][col] = "Done"  # r-000002 Done
    before = set(rem.items)
    next_day, diff = day(NOW + timedelta(days=1))
    created_rows = {state.reminders[k].source_id.split(":")[0] for k in state.reminders if ":2026-11-21:" in k}
    assert created_rows == {"r-000001", "r-000007"}  # r-000001 back (deleted yesterday); r-000002 Done: none
    assert diff.delete == [] and before - set(rem.items) == set()  # nothing of mine deleted from the list


# --- Window and duplicates (FR-59) --------------------------------------------------------------------


def test_overlap_and_repeat_runs_never_duplicate(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    w.run(BASE_RESULTS)
    rows = (w.apps(), w.direct())
    w.jobs_state = w.jobs()
    out = w.run(BASE_RESULTS, now=NOW + timedelta(minutes=30))  # the 1 h overlap re-finds today's mail
    assert (w.apps(), w.direct()) == rows and out.emails == 0 and out.sessions == 0


def test_a_failed_read_doesnt_move_the_window_and_the_next_run_catches_up(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    before = w.jobs_text()
    w.gmail.fail_on = "get_full"
    out = w.run(BASE_RESULTS)
    assert out.status == "partial" and out.reason is JobsReason.gmail_error and w.jobs_text() == before and w.sheets.writes() == []
    w.gmail.fail_on = None
    out = w.run(BASE_RESULTS, now=NOW + timedelta(days=1))
    assert out.status == "ok" and len(w.apps()) == 6 and w.jobs().last_read == NOW + timedelta(days=1)


def test_batch_cap_leaves_the_rest_for_the_next_run(tmp_path):
    w = World(tmp_path, "mail_window", last_read=NOW - timedelta(days=1))
    results = {i: {"kind": "application", "company": f"Company {i}", "job_title": f"Analyst {i}"} for i in range(130)}
    out = w.run(results)
    assert out.sessions == 5 and out.emails == 100 and out.more and not out.window_moved and out.reason is JobsReason.more_waiting
    assert len(w.apps()) == 100 and w.jobs().last_read == NOW - timedelta(days=1)
    out = w.run(results, now=NOW + timedelta(hours=1))
    assert out.emails == 30 and out.window_moved and len(w.apps()) == 130


def test_a_crash_between_the_sheet_and_jobs_json_writes_doesnt_duplicate(tmp_path, monkeypatch):
    w = World(tmp_path, last_read=TWO_WEEKS)

    def crash(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(F, "save_jobs", crash)
    with pytest.raises(OSError):
        w.run(BASE_RESULTS)
    monkeypatch.undo()
    written = len(w.apps())
    w.run(BASE_RESULTS, now=NOW + timedelta(minutes=5))
    assert len(w.apps()) == written == 6 and len(w.direct()) == 3 + 3  # direct rows: no thread record yet, so repeated (accepted, §14.4)


def test_a_session_failure_keeps_the_done_batches_and_doesnt_move_the_window(tmp_path):
    w = World(tmp_path, "mail_window", last_read=NOW - timedelta(days=1))
    out = w.run(w.script({i: {"kind": "application", "company": f"Company {i}", "job_title": f"Analyst {i}"} for i in range(130)}, fail_on_batch=2))
    assert out.status == "partial" and out.reason is JobsReason.session_failed and out.sessions == 1
    assert len(w.apps()) == 20 and not out.window_moved and len(w.jobs().processed) == 20


def test_not_understood_emails_are_counted_and_not_offered_again(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    out = w.run(w.script(BASE_RESULTS, omit={w.ids[0]}))
    assert out.counts.not_understood == 1 and w.ids[0] in w.jobs().processed and out.window_moved


# --- Review rows for not-understood emails (decided 2026-11-30) ------------------------------------------------

SAM = 13  # "Sam Lee" <sam@recruitfirm.example>, "Opportunity: analytics lead", 2026-11-18


def _review_rows(w):
    return [r for r in w.direct() if r["Comment"] == "check: not understood"]


def test_a_left_out_email_becomes_a_review_row_from_its_headers(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    out = w.run(w.script(BASE_RESULTS, omit={w.ids[SAM]}))
    (row,) = _review_rows(w)
    assert (row["Sender name"], row["Subject"], row["Date received"], row["My action"]) == ("Sam Lee", "Opportunity: analytics lead", "2026-11-18", "To do")
    assert out.counts.not_understood == 1 and out.counts.reviews == 1 and ("review", row["Row ID"]) in out.events
    meta = w.jobs().rows[row["Row ID"]]
    assert meta.thread_id is None and meta.action_since is None  # not linked to the thread; no open ask
    assert w.jobs().row_for_thread(w.messages[SAM]["thread_id"]) is None
    assert all(row["Row ID"] not in p.source_id for p in out.reminders)  # no job reminders
    assert all(u.row_id != row["Row ID"] for u in out.unknown)  # not an "unknown action"


def test_a_result_still_invalid_after_the_retry_becomes_a_review_row(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    results = {**BASE_RESULTS, 0: {"kind": "application", "company": "Acme Corp", "job_title": "Astronaut Pilot"}}  # title not in the email
    out = w.run(results)
    (row,) = _review_rows(w)
    assert row["Sender name"] == "Acme Careers" and row["Subject"] == "Thank you for applying to Acme Corp"
    assert "Astronaut" not in str(w.direct()) + str(w.apps())  # Claude's rejected output is never used
    assert out.counts.not_understood == 1


def test_review_rows_are_to_do_in_the_backfill_even_when_old(tmp_path):
    w = World(tmp_path)
    out = w.run(w.script(BASE_RESULTS, omit={w.ids[1]}), origin=RowOrigin.backfill, after=TWO_WEEKS)  # 2026-11-09: older than 3 days
    (row,) = _review_rows(w)
    assert row["My action"] == "To do" and w.jobs().rows[row["Row ID"]].origin is RowOrigin.backfill
    globex = next(r for r in w.apps() if r["Company"] == "Globex")
    assert out.counts.reviews == 1 and globex  # the other old emails still follow the backfill rule


def test_a_review_row_keeps_formula_looking_text_as_text(tmp_path):
    msgs = load_mailbox("mail_base")
    msgs[SAM] = {**msgs[SAM], "subject": "=HYPERLINK(1) offer"}
    w = World(tmp_path, msgs, last_read=TWO_WEEKS)
    w.run(w.script(BASE_RESULTS, omit={w.ids[SAM]}))
    (row,) = _review_rows(w)
    assert row["Subject"] == "'=HYPERLINK(1) offer" and w.sheets.value_inputs == ["RAW"]


def test_review_rows_are_listed_in_the_brief(tmp_path):
    from assistant.flows.daily_run import jobs_lines

    w = World(tmp_path, last_read=TWO_WEEKS)
    out = w.run(w.script(BASE_RESULTS, omit={w.ids[SAM]}))
    lines = jobs_lines(out, w.prefs, w.now)
    assert "Check: Sam Lee - Opportunity: analytics lead (not understood; added to Direct emails)" in lines
    assert '1 email(s) not understood; each added to Direct emails as "check: not understood" for you to review.' in lines
    assert not any(l.startswith("To do:") and "Sam Lee" in l for l in lines)


def test_review_rows_are_counted_in_the_log_without_sender_or_subject(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    with RunLog(w.data, "run.manual", TZ) as log:
        w.run(w.script(BASE_RESULTS, omit={w.ids[SAM]}), log=log)
    text = "".join(p.read_text() for p in (w.data / "logs").glob("*.jsonl"))
    (event,) = [json.loads(line) for line in text.splitlines() if json.loads(line).get("event") == "jobs"]
    assert event["not_understood"] == 1 and event["rows_new"] == 9  # Sam's direct row became his review row
    assert "Sam Lee" not in text and "analytics lead" not in text


# --- Failures (FR-62) ------------------------------------------------------------------------------------


@pytest.mark.parametrize("status,reason", [(SheetStatus.trashed, JobsReason.sheet_trashed), (SheetStatus.not_found, JobsReason.sheet_missing), (SheetStatus.no_access, JobsReason.sheet_no_access)])
def test_sheet_unavailable_reads_no_mail_and_writes_nothing(tmp_path, status, reason):
    w = World(tmp_path, sheet=FakeSheets(status=status), last_read=TWO_WEEKS)
    before = w.jobs_text()
    out = w.run(BASE_RESULTS)
    assert (out.status, out.reason) == ("partial", reason) and w.gmail.calls == [] and w.sheets.writes() == [] and w.jobs_text() == before


def test_a_missing_column_stops_with_its_name(tmp_path):
    header = {Tab.applications: [h for h in HEADERS[Tab.applications] if h != "My action"], Tab.direct: list(HEADERS[Tab.direct])}
    w = World(tmp_path, sheet=FakeSheets(header=header), last_read=TWO_WEEKS)
    out = w.run(BASE_RESULTS)
    assert out.reason is JobsReason.sheet_layout and out.missing_columns == ["applications: My action"] and w.gmail.calls == []


def test_gmail_search_error_writes_nothing(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    w.gmail.fail_on = "list"
    before = w.jobs_text()
    out = w.run(BASE_RESULTS)
    assert out.reason is JobsReason.gmail_error and w.sheets.writes() == [] and w.jobs_text() == before


def test_a_failed_sheet_write_records_nothing(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    w.sheets.fail_write = True
    before = w.jobs_text()
    out = w.run(BASE_RESULTS)
    assert out.reason is JobsReason.sheet_write_failed and w.jobs_text() == before and out.reminders == []


def test_a_full_tab_records_nothing_and_says_add_rows(tmp_path):
    from assistant.flows.daily_run import JOBS_GAPS
    from assistant.integrations.sheets import SheetFull

    w = World(tmp_path, last_read=TWO_WEEKS)

    def full(*a, **kw):
        raise SheetFull("applications")

    w.sheets.write = full
    before = w.jobs_text()
    out = w.run(BASE_RESULTS)
    assert out.reason is JobsReason.sheet_full and out.failed and w.jobs_text() == before and out.reminders == []
    assert "add rows at the bottom of the tab" in JOBS_GAPS[JobsReason.sheet_full]


def test_rows_moved_during_the_write_is_partial(tmp_path):
    s = load_sheet_states()
    sheet = FakeSheets.from_rows(s["applications"], s["direct"])
    sheet.after_write = lambda sh: sh.tabs[Tab.applications].reverse()  # I sorted the sheet mid-run
    w = World(tmp_path, [], sheet=sheet, jobs=s["jobs"])
    out = w.run({})
    assert out.status == "partial" and out.reason is JobsReason.sheet_rows_moved


def test_disabled_does_nothing_at_all(tmp_path):
    w = World(tmp_path, prefs=jobs_preferences(enabled=False), last_read=TWO_WEEKS)
    out = w.run(BASE_RESULTS)
    assert (out.status, out.reason) == ("skipped", JobsReason.disabled) and w.gmail.calls == [] and w.sheets.calls == []


def test_invalid_or_not_set_up_jobs_json(tmp_path):
    w = World(tmp_path, jobs=JobsState(), last_read=TWO_WEEKS)
    assert w.run(BASE_RESULTS).reason is JobsReason.not_set_up and w.sheets.calls == []
    (w.data / JOBS_FILE).write_text('{"schema_version": 1, "processed": {"NOT-HEX": "2026-11-20"}}')
    assert w.run(BASE_RESULTS).reason is JobsReason.state_invalid


def test_processed_ids_are_kept_120_days(tmp_path):
    old = {"aaaaaa": "2026-07-01", "bbbbbb": "2026-11-01"}
    w = World(tmp_path, [], jobs={"schema_version": 1, "spreadsheet_id": SHEET_ID, "processed": old})
    w.run({})
    assert set(w.jobs().processed) == {"bbbbbb"}


def test_backfill_origin_sets_to_do_only_for_recent_asks_and_never_flags_blanks(tmp_path):
    w = World(tmp_path, "mail_backfill", last_read=None)
    mail = load_mailbox("mail_backfill")
    results = {i: {"kind": "application", "company": f"Backfill {i}", "job_title": "Analyst"} for i in range(9)}
    results |= {9 + k: {"kind": "action_request", "company": f"Ask {d}", "job_title": "Analyst", "comment": "complete the assessment"} for k, d in enumerate((1, 3, 10))}
    out = w.run(results, after=NOW - timedelta(days=70), origin=RowOrigin.backfill)
    actions = {r["Company"]: r["My action"] for r in w.apps() if r["Company"].startswith("Ask")}
    assert actions == {"Ask 1": "To do", "Ask 3": "To do", "Ask 10": ""} and len(w.apps()) == 12 and len(mail) == 12
    assert all(r.origin is RowOrigin.backfill for r in w.jobs().rows.values()) and out.unknown == []
    assert {p.source_id.split(":")[0] for p in out.reminders} == {w.jobs().rows and r["Row ID"] for r in w.apps() if r["Company"] in ("Ask 1", "Ask 3")}


def test_a_request_naming_only_a_previously_rejected_company_adds_a_row_to_check(tmp_path):
    """Q8, company only (user's decision 2026-11-25): no open row, a Rejected one: a new row, To do, in the brief."""
    w = World(tmp_path, "mail_matching", last_read=TWO_WEEKS)
    out = w.run({0: MATCHING[0], 1: MATCHING[1], 9: {"kind": "action_request", "company": "Acme Corp", "comment": "complete an assessment"}})
    acme = [r for r in w.apps() if "Acme" in r["Company"]]
    assert sorted(r["Application status"] for r in acme) == ["Action needed", "Rejected"]
    check = next(r for r in acme if r["Application status"] == "Action needed")
    assert check["Comment"] == "check: company previously rejected" and check["My action"] == "To do" and check["Date applied"] == ""
    assert out.counts.checks == 1 and out.counts.final_ignored == 0 and ("check", check["Row ID"]) in out.events
    assert any(p.source_id.startswith(check["Row ID"]) for p in out.reminders)
    from assistant.flows.daily_run import jobs_lines

    lines = jobs_lines(out, w.prefs, w.now)
    assert any(line.startswith("Check: Acme Corp") and "previously rejected" in line for line in lines)


def test_an_interview_naming_only_a_previously_rejected_company_adds_a_row_to_check(tmp_path):
    w = World(tmp_path, "mail_matching", last_read=TWO_WEEKS)
    out = w.run({0: MATCHING[0], 1: MATCHING[1], 9: {"kind": "interview", "company": "Acme"}})
    assert out.counts.checks == 1 and len([r for r in w.apps() if "Acme" in r["Company"]]) == 2


def test_a_repeat_rejection_naming_only_the_company_is_still_counted(tmp_path):
    w = World(tmp_path, "mail_matching", last_read=TWO_WEEKS)
    out = w.run({0: MATCHING[0], 1: MATCHING[1], 9: {"kind": "rejection", "company": "Acme Corp"}})
    assert len([r for r in w.apps() if "Acme" in r["Company"]]) == 1 and out.counts.final_ignored == 1 and out.counts.checks == 0


def test_a_request_with_the_title_after_a_rejection_is_counted(tmp_path):
    w = World(tmp_path, "mail_matching", last_read=TWO_WEEKS)
    out = w.run({0: MATCHING[0], 1: MATCHING[1], 9: {"kind": "action_request", "company": "Acme Corp", "job_title": "Senior Data Analyst"}})
    assert len([r for r in w.apps() if "Acme" in r["Company"]]) == 1 and out.counts.final_ignored == 1 and out.counts.checks == 0


# --- One bad batch can't block the step (fixes 2-3, 2026-11-30) -------------------------------------------------


def _poison_script(w, poison: set[str], kind: str = "no_proposal"):
    """The scripted Claude, except that any batch holding a poison email fails the way the real one did."""
    inner = w.script(BASE_RESULTS)
    calls: list[list[str]] = []

    async def classify(batch, view):
        calls.append([e.gmail_id for e in batch])
        if poison & {e.gmail_id for e in batch}:
            raise F.JobsSessionError(kind)
        return await inner(batch, view)

    classify.calls = calls
    return classify


def test_a_poison_email_becomes_one_review_row_and_everything_else_is_saved(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    script = _poison_script(w, {w.ids[SAM]})
    out = w.run(script)
    (row,) = _review_rows(w)
    assert row["Sender name"] == "Sam Lee"
    assert out.reason is None and out.window_moved and out.left == 0 and out.emails == out.fetched_text == 21
    assert len(w.apps()) == 6 and {r["Sender name"] for r in w.direct()} >= {"Priya Raman", "Jordan Kim"}  # the rest applied
    failed = [c for c in script.calls if w.ids[SAM] in c]
    assert [len(c) for c in failed] == [20, 10, 5, 3, 2, 1] or len(failed[-1]) == 1  # halved down to Sam alone
    assert out.retries == len(script.calls) - 2  # batch 1 and batch 2 ran once each as normal sessions


def test_a_retryable_failure_never_retries_past_the_budget(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)
    script = _poison_script(w, set(w.ids))  # every batch fails
    out = w.run(script)
    failed_retries = len(script.calls) - 2  # minus the two first tries
    assert failed_retries <= 2 * F.MAX_RETRY_SESSIONS
    assert out.counts.reviews == 21 and out.sessions == 0 and out.reason is None and out.window_moved


@pytest.mark.parametrize("kind", ["usage_unavailable", "auth_unavailable", "api_error", "unsafe_session"])
def test_usage_and_other_failures_are_never_retried(tmp_path, kind):
    w = World(tmp_path, last_read=TWO_WEEKS)
    script = _poison_script(w, {w.ids[0]}, kind)
    out = w.run(script)
    assert len(script.calls) == 1 and out.retries == 0 and out.reason is JobsReason.session_failed and out.failure == kind
    assert _review_rows(w) == [] and w.ids[0] not in w.jobs().processed and not out.window_moved


def test_size_batches_by_count_and_characters():
    from types import SimpleNamespace

    items = [(SimpleNamespace(n=i), "x" * size) for i, size in enumerate([100, 100, 300, 50, 500, 10])]
    batches = F.size_batches(items, count=3, chars=250)
    assert [[h.n for h, _ in b] for b in batches] == [[0, 1], [2], [3], [4], [5]]  # 300 and 500 alone, each over the cap
    assert [[h.n for h, _ in b] for b in F.size_batches(items, count=2, chars=10_000)] == [[0, 1], [2, 3], [4, 5]]
    assert F.size_batches([], 20, 100) == [] and F.BATCH_CHARS == 40_000 and F.BATCH == 20


def test_the_flow_batches_by_size_and_keeps_the_session_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "BATCH_CHARS", 1)  # every email alone
    w = World(tmp_path, last_read=TWO_WEEKS)
    script = w.script(BASE_RESULTS)
    out = w.run(script)
    assert [len(b) for b in script.batches] == [1] * F.MAX_SESSIONS  # Q5: at most 5 sessions a run
    assert out.more and out.reason is JobsReason.more_waiting and not out.window_moved and out.left == 21 - F.MAX_SESSIONS


def test_split_halves_keep_date_order_so_updates_find_their_rows(tmp_path):
    """Halves are retried in place, oldest first: an action request or rejection is never applied before its application."""
    w = World(tmp_path, last_read=TWO_WEEKS)
    out = w.run(_poison_script(w, {w.ids[1]}))  # Globex's application (11-09) is the poison, in batch 1's first quarter
    acme = [r for r in w.apps() if r["Company"] == "Acme Corp"]
    # Out of order, Acme's rejection (email 6, in the second quarter) would run before its application (email 0, in the
    # first quarter, retried after the poison quarter fails) and the row would stay Applied.
    assert len(acme) == 1 and acme[0]["Application status"] == "Rejected"
    # out of order the row is made by the rejection instead: no Date applied, comment "no matching application"
    assert acme[0]["Date applied"] == "2026-11-08" and acme[0]["Comment"].startswith("candidates whose experience")
    hooli = next(r for r in w.apps() if r["Company"] == "Hooli")
    assert hooli["Date applied"] == "2026-11-11" and hooli["Application status"] == "Closed"
    assert out.counts.reviews == 1  # only the poison email


# --- M19 step 2: Email subject (PRD FR-70) -------------------------------------------------------------------------


def _with_subject_column():
    from assistant.integrations.sheets import CREATE_HEADERS

    return FakeSheets(header={t: list(CREATE_HEADERS[t]) for t in Tab})


def test_email_subject_is_the_latest_emails_subject_from_the_header(tmp_path):
    w = World(tmp_path, sheet=_with_subject_column(), last_read=TWO_WEEKS)
    w.run(BASE_RESULTS)
    apps = {r["Company"]: r for r in w.apps()}
    assert apps["Hooli"]["Email subject"] == "Update: UX Designer"  # closure (11-16) after the application (11-11)
    assert apps["Acme Corp"]["Email subject"] == "Update on your Acme Corp application"  # rejection after the application
    assert apps["Umbrella"]["Email subject"].startswith("Next step: online assessment")  # action request
    assert all("Email subject" not in r for r in w.direct()) or all(r.get("Email subject", "") == "" for r in w.direct())  # Tab 2 unchanged


def test_email_subject_on_an_existing_row_is_updated_by_a_later_email(tmp_path):
    """A row from an earlier run (blank Email subject, like every row from before the column) gets the subject
    of the next email for that job, as one changed cell."""
    from assistant.integrations.sheets import CREATE_HEADERS, ROW_ID
    from assistant.jobs.store import JobRow

    hooli = {"Date applied": "2026-11-11", "Job title": "UX Designer", "Company": "Hooli", "Application status": "Applied", ROW_ID: "r-000001"}
    sheet = FakeSheets.from_rows([hooli], header={t: list(CREATE_HEADERS[t]) for t in Tab})
    state = JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1}, rows={"r-000001": JobRow(tab=Tab.applications, origin=RowOrigin.backfill)})
    msgs = [m for i, m in enumerate(load_mailbox("mail_base")) if i == 8]  # Hooli's closure only
    w = World(tmp_path, msgs, sheet=sheet, jobs=state, last_read=TWO_WEEKS)
    w.run({0: BASE_RESULTS[8]})
    (row,) = w.apps()
    assert row["Application status"] == "Closed" and row["Email subject"] == "Update: UX Designer" and row["Date applied"] == "2026-11-11"
    (write,) = w.sheets.writes()
    assert write[2:] == (2, 0)  # two changed cells (status, Email subject), no new row


def test_email_subject_keeps_formula_looking_text_as_text(tmp_path):
    msgs = load_mailbox("mail_base")
    msgs[0] = {**msgs[0], "subject": "=HYPERLINK(\"x\") Thank you for applying"}
    w = World(tmp_path, msgs, sheet=_with_subject_column(), last_read=TWO_WEEKS)
    w.run({0: BASE_RESULTS[0]})
    (acme,) = [r for r in w.apps() if r["Company"] == "Acme Corp"]
    assert acme["Email subject"].startswith("'=HYPERLINK") and w.sheets.value_inputs == ["RAW"]


def test_without_the_column_nothing_breaks_and_nothing_is_written_to_it(tmp_path):
    w = World(tmp_path, last_read=TWO_WEEKS)  # a sheet made before the column existed (like mine)
    out = w.run(BASE_RESULTS)
    assert out.reason is None and len(w.apps()) == 6 and "Email subject" not in w.sheets.header[Tab.applications]


def test_only_changed_email_subject_cells_are_written(tmp_path):
    w = World(tmp_path, sheet=_with_subject_column(), last_read=TWO_WEEKS)
    w.run({i: BASE_RESULTS[i] for i in range(6)})
    w.sheets.calls.clear()
    out = w.run({}, now=w.now + timedelta(minutes=5))
    assert out.reason is None and w.sheets.writes() == []  # nothing new: no write at all


def test_an_interview_email_sets_email_subject(tmp_path):
    msgs = load_mailbox("mail_base")
    w = World(tmp_path, msgs, sheet=_with_subject_column(), last_read=TWO_WEEKS)
    results = {4: BASE_RESULTS[4], 8: {"kind": "interview", "company": "Hooli", "job_title": "UX Designer"}}  # Hooli's 11-16 email read as an invite
    out = w.run(results)
    hooli = next(r for r in w.apps() if r["Company"] == "Hooli")
    assert out.counts.interviews == 1 and hooli["Email subject"] == "Update: UX Designer" and hooli["Application status"] == "Applied"

