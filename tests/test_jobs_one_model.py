"""PRD FR-57b (2026-12-09): one model for both tabs, on a sheet upgraded with the Email status column.

My action is blank by default and only ever cleared by the agent; Done/Ignore go to Applied, Replied or Ignored;
any new message reopens a row (Action needed, green; Done/Ignore cleared, In progress kept). All data here is invented."""

from datetime import timedelta
from typing import Any

from assistant.integrations.sheets import EMAIL_STATUS, EMAIL_SUBJECT, HEADERS, VALUE_INPUT, Tab
from assistant.jobs import rules as R
from assistant.jobs.store import JobRow, JobsState, RowOrigin
from tests.fakes.gmail import fixture_now, load_mailbox
from tests.fakes.jobs_world import World
from tests.fakes.sheets import SHEET_ID, FakeSheets

NOW = fixture_now()  # Fri 2026-11-20 08:00 PT
APPS = [*HEADERS[Tab.applications], EMAIL_SUBJECT]
DIRECT = [*HEADERS[Tab.direct], EMAIL_STATUS]
PRIYA = load_mailbox("mail_base")[12]  # "Priya Raman", thread 7a11ce0000000001


class Recording(FakeSheets):
    """Keeps every value the agent writes."""

    def __init__(self, *a: Any, **k: Any):
        super().__init__(*a, **k)
        self.written: list[tuple[str, str]] = []

    def write(self, spreadsheet_id, cells, appends, value_input=VALUE_INPUT):
        self.written += [(c.column, c.value) for c in cells] + [(h, v) for a in appends for h, v in a.values.items()]
        super().write(spreadsheet_id, cells, appends, value_input)


def app(rid, company, status, action, comment="form"):
    return {"Job ID": "", "Date applied": "2026-11-01", "Job title": "Analyst", "Company": company, "Application status": status,
            "Comment": comment, "My action": action, "Row ID": rid, EMAIL_SUBJECT: "Next step"}  # fmt: skip


def direct(rid, sender, status, action, comment="asking for resume", thread=None):
    return {"Sender name": sender, "Subject": f"Hello from {sender}", "Date received": "2026-11-18", "Comment": comment,
            "My action": action, "Row ID": rid, EMAIL_STATUS: status}  # fmt: skip


def world(tmp_path, apps=(), directs=(), mailbox=(), threads=None, direct_header=DIRECT) -> World:
    sheet = Recording({Tab.applications: [[r.get(h, "") for h in APPS] for r in apps], Tab.direct: [[r.get(h, "") for h in direct_header] for r in directs]},
                      header={Tab.applications: APPS, Tab.direct: list(direct_header)})  # fmt: skip
    rows = {r["Row ID"]: JobRow(tab=Tab.applications, origin=RowOrigin.run) for r in apps}
    for r in directs:
        rows[r["Row ID"]] = JobRow(tab=Tab.direct, origin=RowOrigin.run, thread_id=(threads or {}).get(r["Row ID"]))
    jobs = JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1}, rows=rows, last_read=NOW - timedelta(days=14))
    return World(tmp_path, list(mailbox), sheet=sheet, jobs=jobs)


def by(w: World, tab: Tab, key: str) -> dict[str, dict[str, str]]:
    return {r[key]: r for r in (w.apps() if tab is Tab.applications else w.direct())}


def msg(base: dict, gid: str, minute: int, **kw: Any) -> dict:
    return {**base, "gmail_id": gid, "date": f"2026-11-20T07:{minute:02d}:00-08:00", **kw}


def ask(company: str, gid: str, minute: int = 30) -> dict:
    return msg(load_mailbox("mail_base")[10], gid, minute, thread_id=gid, subject="One more step",
               plain=f"Please complete an assessment for the Analyst role at {company}.")  # fmt: skip


# --- Applications ---------------------------------------------------------------------------------------------


def test_an_action_request_sets_action_needed_with_my_action_blank(tmp_path):
    m = ask("Acme", "aa000000000a0001")
    w = world(tmp_path, apps=[app("r-000001", "Acme", "Applied", "")], mailbox=[m])
    w.run({m["gmail_id"]: {"kind": "action_request", "company": "Acme", "job_title": "Analyst", "comment": "complete an assessment"}})
    row = by(w, Tab.applications, "Company")["Acme"]
    assert row["Application status"] == "Action needed" and row["My action"] == "" and row["Comment"] == "complete an assessment"


def test_applications_in_progress_stays_and_reminds(tmp_path):
    w = world(tmp_path, apps=[app("r-000001", "Acme", "Action needed", "In progress")])
    out = w.run({})
    assert by(w, Tab.applications, "Company")["Acme"]["My action"] == "In progress"
    assert [r.row_id for r in R.reminding_rows(out.rows, out.jobs)] == ["r-000001"]


def test_applications_done_goes_to_applied_and_rejected_closed_stay(tmp_path):
    w = world(tmp_path, apps=[app("r-000001", "Acme", "Action needed", "Done"), app("r-000002", "Globex", "Rejected", "Done"), app("r-000003", "Hooli", "Closed", "")])
    w.run({})
    rows = by(w, Tab.applications, "Company")
    assert (rows["Acme"]["Application status"], rows["Acme"]["My action"]) == ("Applied", "")
    assert (rows["Globex"]["Application status"], rows["Globex"]["My action"]) == ("Rejected", "Done")
    assert rows["Hooli"]["Application status"] == "Closed"


def test_a_request_for_a_rejected_row_changes_nothing(tmp_path):
    m = ask("Globex", "aa000000000a0002")
    w = world(tmp_path, apps=[app("r-000001", "Globex", "Rejected", "", comment="not stated")], mailbox=[m])
    out = w.run({m["gmail_id"]: {"kind": "action_request", "company": "Globex", "job_title": "Analyst", "comment": "next step"}})
    row = by(w, Tab.applications, "Company")["Globex"]
    assert row["Application status"] == "Rejected" and row["Comment"] == "not stated" and out.counts.final_ignored == 1


# --- Direct emails --------------------------------------------------------------------------------------------


def test_a_new_direct_email_needs_action_with_my_action_blank(tmp_path):
    w = world(tmp_path, mailbox=[PRIYA])
    w.run({PRIYA["gmail_id"]: {"kind": "direct", "comment": "asking for resume", "asks_new": True}})
    (row,) = w.direct()
    assert row[EMAIL_STATUS] == "Action needed" and row["My action"] == ""


def test_suspicious_and_not_understood_rows_need_action_and_keep_their_comments(tmp_path):
    mails = load_mailbox("mail_suspicious")
    w = world(tmp_path, mailbox=mails)
    script = w.script({mails[0]["gmail_id"]: {"kind": "direct", "suspicious": True, "comment": "mass blast", "asks_new": False}}, omit={mails[1]["gmail_id"]})
    w.run(script)
    comments = {r["Comment"]: r for r in w.direct()}
    assert comments["suspicious: mass blast"][EMAIL_STATUS] == "Action needed" and comments["suspicious: mass blast"]["My action"] == ""
    review = comments[R.NOT_UNDERSTOOD]
    assert review[EMAIL_STATUS] == "Action needed" and review["My action"] == ""


def test_any_new_message_in_a_thread_reopens_it_even_a_thanks(tmp_path):
    """No AI judgment (FR-57b): `asks_new` false ("thanks") still sets Action needed."""
    thanks = msg(PRIYA, "aa000000000d0001", 40, subject="Re: Data role at a fintech", plain="Thanks, talk soon.")
    w = world(tmp_path, directs=[direct("r-000001", "Priya Raman", "Replied", "")], mailbox=[thanks], threads={"r-000001": PRIYA["thread_id"]})
    w.run({thanks["gmail_id"]: {"kind": "direct", "comment": "thanks", "asks_new": False}})
    (row,) = w.direct()
    assert row[EMAIL_STATUS] == "Action needed" and row["My action"] == "" and len(w.direct()) == 1


def test_direct_done_replied_ignore_ignored_in_progress_stays(tmp_path):
    rows = [direct("r-000001", "A", "Action needed", "Done"), direct("r-000002", "B", "Action needed", "Ignore"),
            direct("r-000003", "C", "Action needed", "In progress"), direct("r-000004", "D", "Action needed", "")]  # fmt: skip
    w = world(tmp_path, directs=rows)
    out = w.run({})
    got = {r["Sender name"]: (r[EMAIL_STATUS], r["My action"]) for r in w.direct()}
    assert got == {"A": ("Replied", ""), "B": ("Ignored", ""), "C": ("Action needed", "In progress"), "D": ("Action needed", "")}
    assert [r.row_id for r in R.reminding_rows(out.rows, out.jobs)] == ["r-000003"]  # the 16:00 check: In progress only
    assert sorted(r.row_id for r in R.open_rows(out.rows, out.jobs)) == ["r-000003", "r-000004"]
    assert out.counts.reverted == 2


def test_a_new_message_after_replied_or_ignored_reopens(tmp_path):
    t1, t2 = "aa000000000d0010", "aa000000000d0020"
    m1 = msg(PRIYA, "aa000000000d0011", 41, thread_id=t1)
    m2 = msg(PRIYA, "aa000000000d0021", 42, thread_id=t2)
    w = world(tmp_path, directs=[direct("r-000001", "A", "Replied", ""), direct("r-000002", "B", "Ignored", "")], mailbox=[m1, m2], threads={"r-000001": t1, "r-000002": t2})
    w.run({m1["gmail_id"]: {"kind": "direct", "comment": "follow-up"}, m2["gmail_id"]: {"kind": "direct", "comment": "follow-up"}})
    assert {r["Sender name"]: (r[EMAIL_STATUS], r["My action"]) for r in w.direct()} == {"A": ("Action needed", ""), "B": ("Action needed", "")}


# --- Same-run conflicts -----------------------------------------------------------------------------------------


def test_done_or_ignore_plus_a_new_message_in_the_same_run_ends_action_needed(tmp_path):
    t1, t2 = "aa000000000d0030", "aa000000000d0040"
    m1, m2 = msg(PRIYA, "aa000000000d0031", 43, thread_id=t1), msg(PRIYA, "aa000000000d0041", 44, thread_id=t2)
    m3 = ask("Acme", "aa000000000a0003", 45)
    w = world(tmp_path, apps=[app("r-000003", "Acme", "Action needed", "Done")],
              directs=[direct("r-000001", "A", "Action needed", "Done"), direct("r-000002", "B", "Action needed", "Ignore")],
              mailbox=[m1, m2, m3], threads={"r-000001": t1, "r-000002": t2})  # fmt: skip
    w.run({m1["gmail_id"]: {"kind": "direct", "comment": "one more question"}, m2["gmail_id"]: {"kind": "direct", "comment": "still interested?"},
           m3["gmail_id"]: {"kind": "action_request", "company": "Acme", "job_title": "Analyst", "comment": "complete an assessment"}})  # fmt: skip
    assert {r["Sender name"]: (r[EMAIL_STATUS], r["My action"]) for r in w.direct()} == {"A": ("Action needed", ""), "B": ("Action needed", "")}
    acme = by(w, Tab.applications, "Company")["Acme"]
    assert (acme["Application status"], acme["My action"]) == ("Action needed", "")


def test_a_new_message_keeps_in_progress_on_direct(tmp_path):
    t = "aa000000000d0050"
    m = msg(PRIYA, "aa000000000d0051", 46, thread_id=t)
    w = world(tmp_path, directs=[direct("r-000001", "A", "Replied", "In progress")], mailbox=[m], threads={"r-000001": t})
    out = w.run({m["gmail_id"]: {"kind": "direct", "comment": "new date"}})
    assert (w.direct()[0][EMAIL_STATUS], w.direct()[0]["My action"], w.direct()[0]["Comment"]) == ("Action needed", "In progress", "new date")
    assert [r.row_id for r in R.reminding_rows(out.rows, out.jobs)] == ["r-000001"]  # the 16:00 check keeps reminding


def test_a_new_message_keeps_in_progress_on_applications(tmp_path):
    m = ask("Acme", "aa000000000a0009")
    w = world(tmp_path, apps=[app("r-000001", "Acme", "Applied", "In progress")], mailbox=[m])
    out = w.run({m["gmail_id"]: {"kind": "action_request", "company": "Acme", "job_title": "Analyst", "comment": "complete an assessment"}})
    row = by(w, Tab.applications, "Company")["Acme"]
    assert (row["Application status"], row["My action"], row["Comment"]) == ("Action needed", "In progress", "complete an assessment")
    assert [r.row_id for r in R.reminding_rows(out.rows, out.jobs)] == ["r-000001"]
    assert not any(col == "My action" for col, _ in w.sheets.written)  # nothing written to My action


def test_a_new_message_clears_only_done_and_ignore_before_the_upgrade(tmp_path):
    """Without the Email status column, start() leaves Direct Done/Ignore; a new message still clears them, never In progress."""
    t1, t2, t3 = "aa000000000d0070", "aa000000000d0072", "aa000000000d0074"
    mails = [msg(PRIYA, "aa000000000d0071", 46, thread_id=t1), msg(PRIYA, "aa000000000d0073", 47, thread_id=t2), msg(PRIYA, "aa000000000d0075", 48, thread_id=t3)]
    w = world(tmp_path, directs=[direct("r-000001", "A", "", "Done"), direct("r-000002", "B", "", "Ignore"), direct("r-000003", "C", "", "In progress")],
              mailbox=mails, threads={"r-000001": t1, "r-000002": t2, "r-000003": t3}, direct_header=list(HEADERS[Tab.direct]))  # fmt: skip
    w.run({m["gmail_id"]: {"kind": "direct", "comment": "x"} for m in mails})
    assert {r["Sender name"]: r["My action"] for r in w.direct()} == {"A": "", "B": "", "C": "In progress"}


# --- Existing rows: the first run after the upgrade -------------------------------------------------------------


def test_migration_fills_email_status_from_my_action(tmp_path):
    rows = [direct("r-000001", "A", "", "Done"), direct("r-000002", "B", "", ""), direct("r-000003", "C", "", "In progress"),
            direct("r-000004", "D", "", "To do"), direct("r-000005", "E", "", "Ignore"), direct("r-000006", "F", "", "", comment="suspicious")]  # fmt: skip
    w = world(tmp_path, directs=rows)
    out = w.run({})
    got = {r["Sender name"]: (r[EMAIL_STATUS], r["My action"]) for r in w.direct()}
    assert got == {"A": ("Replied", ""), "B": ("Action needed", ""), "C": ("Action needed", "In progress"), "D": ("Action needed", ""),
                   "E": ("Ignored", ""), "F": ("Action needed", "")}  # fmt: skip
    assert out.counts.migrated == 4 and out.counts.reverted == 2
    assert [c for c in w.direct() if c["Comment"] == "suspicious"]  # comments kept


def test_before_the_upgrade_the_direct_tab_still_works(tmp_path):
    """No Email status column yet: nothing is written to it, Done/Ignore stay until the upgrade, To do is cleared."""
    rows = [direct("r-000001", "A", "", "Done"), direct("r-000002", "B", "", "To do")]
    w = world(tmp_path, directs=rows, mailbox=[PRIYA], direct_header=list(HEADERS[Tab.direct]))
    w.run({PRIYA["gmail_id"]: {"kind": "direct", "comment": "asking for resume"}})
    got = {r["Sender name"]: r["My action"] for r in w.direct()}
    assert got == {"A": "Done", "B": "", "Priya Raman": ""}
    assert EMAIL_STATUS not in {c for c, _ in w.sheets.written}


# --- The agent never writes In progress, Done or Ignore ----------------------------------------------------------


def test_the_agent_only_ever_clears_my_action(tmp_path):
    t = "aa000000000d0060"
    m = msg(PRIYA, "aa000000000d0061", 47, thread_id=t)
    a = ask("Acme", "aa000000000a0004", 48)
    w = world(tmp_path, apps=[app("r-000010", "Acme", "Action needed", "In progress"), app("r-000011", "Globex", "Action needed", "Done")],
              directs=[direct("r-000001", "A", "Action needed", "In progress"), direct("r-000002", "B", "", "Ignore"), direct("r-000003", "C", "Replied", "Done")],
              mailbox=[m, a, PRIYA], threads={"r-000001": t})  # fmt: skip
    w.run({m["gmail_id"]: {"kind": "direct", "comment": "x"}, a["gmail_id"]: {"kind": "action_request", "company": "Acme", "job_title": "Analyst", "comment": "y"},
           PRIYA["gmail_id"]: {"kind": "direct", "comment": "asking for resume"}})  # fmt: skip
    my_action = [v for col, v in w.sheets.written if col == "My action"]
    assert my_action and set(my_action) == {""}
    assert not any(v.strip().casefold() in ("in progress", "done", "ignore", "to do") for _, v in w.sheets.written)


def test_the_brief_has_no_unknown_action_line(tmp_path):
    from assistant.flows.daily_run import jobs_lines

    w = world(tmp_path, apps=[app("r-000001", "Acme", "Action needed", "")], directs=[direct("r-000002", "B", "Action needed", "")])
    out = w.run({})
    lines = jobs_lines(out, w.prefs, w.now)
    assert not any("Unknown action" in line or "To do" in line for line in lines)
    assert "Action needed: Job: Acme - form" in lines and "Action needed: Reply: B - asking for resume" in lines


def test_the_16_00_check_reminds_in_progress_direct_rows_only(tmp_path):
    from assistant.jobs.rules import needs_action, parse_sheet

    rows = [direct("r-000001", "A", "Action needed", "In progress"), direct("r-000002", "B", "Replied", "In progress"), direct("r-000003", "C", "Action needed", "")]
    w = world(tmp_path, directs=rows)
    parsed = parse_sheet(w.sheets.read(SHEET_ID), w.jobs())
    working = [r.row_id for r in parsed.rows if needs_action(r, w.jobs()) and r.get("My action").strip() == "In progress"]  # as check_jobs does
    assert working == ["r-000001"]


def test_new_rows_never_carry_my_action():
    """Defence in depth: even if a rule put a value in a new row's My action, the append leaves it out."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from assistant.integrations.sheets import SheetRead

    read = SheetRead(header={Tab.applications: APPS, Tab.direct: DIRECT}, rows={Tab.applications: [], Tab.direct: []})
    jobs = JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1})
    t = R.Tracker(R.parse_sheet(read, jobs), jobs, ZoneInfo("America/Los_Angeles"), today=date(2026, 11, 20))
    for tab, value in ((Tab.applications, "In progress"), (Tab.direct, "Done")):
        t._new_row(tab, {"Comment": "x", "My action": value})
    _, appends = t.changes()
    assert len(appends) == 2 and all("My action" not in a.values for a in appends)


def test_untitled_confirmations_get_one_applications_row(tmp_path):
    """FR-54a (2026-12-16): a confirmation with no job title gets an Applications row, title blank; a second one
    from the same company merges; no review row on Direct emails."""
    a, b = ask("Merge", "aa000000000a0021", 40), ask("Merge", "aa000000000a0022", 41)
    w = world(tmp_path, mailbox=[a, b])
    out = w.run({a["gmail_id"]: {"kind": "application", "company": "Merge"}, b["gmail_id"]: {"kind": "application", "company": "Merge", "job_title": "Chief Wizard"}})
    rows = [r for r in w.apps() if r["Company"] == "Merge"]
    assert len(rows) == 1 and rows[0]["Job title"] == "" and rows[0]["Application status"] == "Applied" and rows[0][EMAIL_SUBJECT] == "One more step"
    assert out.counts.untitled == 1 and out.counts.duplicates == 1 and out.counts.not_understood == 0 and w.direct() == []
