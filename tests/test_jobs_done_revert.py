"""FR-57a (2026-12-09): an Applications row with Action needed and My action Done goes back to Applied with My action
blank at the start of each daily jobs step. All data here is invented."""

from typing import Any

import pytest

from assistant.integrations.sheets import EMAIL_SUBJECT, HEADERS, VALUE_INPUT, Tab
from assistant.jobs import rules as R
from assistant.jobs.store import JobRow, JobsState, RowOrigin
from tests.fakes.gmail import fixture_now, load_mailbox
from tests.fakes.jobs_world import World
from tests.fakes.sheets import SHEET_ID, FakeSheets

NOW = fixture_now()
APPS = [*HEADERS[Tab.applications], EMAIL_SUBJECT]


def app(rid: str, company: str, status: str, action: str, comment: str = "form", subject: str = "Next step") -> dict[str, str]:
    return {"Job ID": "", "Date applied": "2026-11-01", "Job title": "Analyst", "Company": company, "Application status": status,
            "Comment": comment, "My action": action, "Row ID": rid, EMAIL_SUBJECT: subject}  # fmt: skip


ROWS = [
    app("r-000001", "Done Co", "Action needed", "Done", comment="pre-screening", subject="Pre-screening questions"),
    app("r-000002", "Progress Co", "Action needed", "In progress"),
    app("r-000003", "Todo Co", "Action needed", "To do"),
    app("r-000004", "Rejected Co", "Rejected", "Done", comment="not stated"),
    app("r-000005", "Closed Co", "Closed", "Done", comment="role closed"),
    app("r-000006", "Applied Co", "Applied", "Done", comment="application confirmed"),
    app("r-000007", "Lower Co", "Action needed", " done ", comment="form"),  # typed by hand
]
DIRECT = [{"Sender name": "Sam Lee", "Subject": "Opportunity", "Date received": "2026-11-18", "Comment": "asking for resume", "My action": "Done", "Row ID": "r-000008"}]


class Recording(FakeSheets):
    """Keeps every value the agent writes, to prove it never writes Done or In progress."""

    def __init__(self, *a: Any, **k: Any):
        super().__init__(*a, **k)
        self.written: list[tuple[str, str]] = []

    def write(self, spreadsheet_id, cells, appends, value_input=VALUE_INPUT):
        self.written += [(c.column, c.value) for c in cells] + [(h, v) for a in appends for h, v in a.values.items()]
        super().write(spreadsheet_id, cells, appends, value_input)


def world(tmp_path, mailbox: list[dict] | None = None) -> World:
    sheet = Recording({Tab.applications: [[r[h] for h in APPS] for r in ROWS], Tab.direct: [[r[h] for h in HEADERS[Tab.direct]] for r in DIRECT]},
                      header={Tab.applications: APPS, Tab.direct: list(HEADERS[Tab.direct])})  # fmt: skip
    rows = {r["Row ID"]: JobRow(tab=Tab.applications, origin=RowOrigin.run, action_since="2026-11-18" if r["Application status"] == "Action needed" else None) for r in ROWS}
    rows["r-000008"] = JobRow(tab=Tab.direct, origin=RowOrigin.run, action_since="2026-11-18", thread_id="aa00000000000d01")
    jobs = JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1}, rows=rows, last_read=NOW)
    return World(tmp_path, mailbox if mailbox is not None else [], sheet=sheet, jobs=jobs)


def by_company(w: World) -> dict[str, dict[str, str]]:
    return {r["Company"]: r for r in w.apps()}


def test_done_goes_back_to_applied_with_my_action_blank(tmp_path):
    w = world(tmp_path)
    out = w.run({})
    done = by_company(w)["Done Co"]
    assert done["Application status"] == "Applied" and done["My action"] == ""  # white: the green rule keys on Action needed
    assert done["Comment"] == "pre-screening" and done[EMAIL_SUBJECT] == "Pre-screening questions"  # kept
    assert w.jobs().rows["r-000001"].action_since is None and w.jobs().rows["r-000001"].deadline is None
    assert out.counts.reverted == 2  # Done Co and the hand-typed " done "
    lower = by_company(w)["Lower Co"]
    assert lower["Application status"] == "Applied" and lower["My action"] == ""
    assert out.rows is not None and "r-000001" not in {r.row_id for r in R.reminding_rows(out.rows, out.jobs)}


def test_in_progress_is_untouched_and_a_leftover_to_do_is_cleared(tmp_path):
    w = world(tmp_path)
    w.run({})
    rows = by_company(w)
    assert rows["Progress Co"] == ROWS[1]  # still Action needed (green); the 16:00 check applies
    assert rows["Todo Co"] == ROWS[2] | {"My action": ""}  # FR-57b: To do is gone; still Action needed


def test_rejected_closed_and_applied_rows_are_untouched_even_with_done(tmp_path):
    w = world(tmp_path)
    w.run({})
    rows = by_company(w)
    assert rows["Rejected Co"] == ROWS[3] and rows["Closed Co"] == ROWS[4] and rows["Applied Co"] == ROWS[5]


def test_the_direct_emails_tab_is_untouched(tmp_path):
    w = world(tmp_path)
    w.run({})
    assert w.direct() == DIRECT and w.jobs().rows["r-000008"].action_since is not None


def _ask(company: str, gid: str, minute: int) -> dict[str, Any]:
    return {**load_mailbox("mail_base")[10], "gmail_id": gid, "thread_id": gid, "date": f"2026-11-20T07:{minute:02d}:00-08:00",
            "subject": "One more step", "plain": f"Please complete an assessment for the Analyst role at {company}."}  # fmt: skip


def test_a_new_action_email_in_the_same_run_wins(tmp_path):
    mail = _ask("Done Co", "aa0000000000fd01", 30)
    w = world(tmp_path, [mail])
    out = w.run({mail["gmail_id"]: {"kind": "action_request", "company": "Done Co", "job_title": "Analyst", "comment": "complete an assessment"}})
    done = by_company(w)["Done Co"]
    assert done["Application status"] == "Action needed" and done["My action"] == "" and done["Comment"] == "complete an assessment"
    assert done[EMAIL_SUBJECT] == "One more step" and w.jobs().rows["r-000001"].action_since is not None
    assert out.counts.reverted == 2 and out.counts.actions == 1


def test_the_cycle_repeats_over_runs(tmp_path):
    w = world(tmp_path)
    w.run({})
    assert by_company(w)["Done Co"]["Application status"] == "Applied"
    mail = _ask("Done Co", "aa0000000000fd02", 40)
    w.gmail.messages[mail["gmail_id"]] = mail
    w.run({mail["gmail_id"]: {"kind": "action_request", "company": "Done Co", "job_title": "Analyst", "comment": "pick a slot"}}, now=NOW.replace(minute=50))
    assert by_company(w)["Done Co"]["Application status"] == "Action needed" and by_company(w)["Done Co"]["My action"] == ""
    col = APPS.index("My action")
    next(r for r in w.sheets.tabs[Tab.applications] if "Done Co" in r)[col] = "Done"  # I finish it again
    w.run({}, now=NOW.replace(hour=NOW.hour + 1))
    done = by_company(w)["Done Co"]
    assert done["Application status"] == "Applied" and done["My action"] == "" and done["Comment"] == "pick a slot"


@pytest.mark.parametrize("mailbox", [False, True])
def test_the_agent_never_writes_done_or_in_progress(tmp_path, mailbox):
    mail = [_ask("Done Co", "aa0000000000fd03", 30), _ask("Progress Co", "aa0000000000fd04", 31)] if mailbox else []
    w = world(tmp_path, mail)
    results = {m["gmail_id"]: {"kind": "action_request", "company": c, "job_title": "Analyst", "comment": "next step"} for m, c in zip(mail, ("Done Co", "Progress Co"))}
    w.run(results)
    my_action = [v for col, v in w.sheets.written if col == "My action"]
    assert my_action and set(my_action) == {""}  # only ever a blank (FR-57b)
    assert not any(v.strip().casefold() in ("done", "in progress") for _, v in w.sheets.written)


def test_the_backfill_doesnt_revert(tmp_path):
    w = world(tmp_path)
    w.run({}, origin=RowOrigin.backfill, after=NOW)
    assert by_company(w)["Done Co"] == ROWS[0]


def test_the_log_counts_reverted_rows(tmp_path):
    from assistant.logging_setup import RunLog

    w = world(tmp_path)
    with RunLog(w.data, "run.scheduled", NOW.tzinfo) as log:
        w.run({}, log=log)
    text = "".join(p.read_text() for p in (w.data / "logs").glob("*.jsonl"))
    assert '"reverted": 2' in text and "Done Co" not in text


def test_changes_writes_my_action_only_as_a_blank_the_run_cleared():
    """Defence in depth for FR-52: whatever the cells say, `changes()` writes My action only as To do, or blank on a
    row `revert_done` cleared; never Done, In progress or a blank on another row."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from assistant.integrations.sheets import SheetRead

    read = SheetRead(header={Tab.applications: list(HEADERS[Tab.applications]), Tab.direct: list(HEADERS[Tab.direct])},
                     rows={Tab.applications: [[r[h] for h in HEADERS[Tab.applications]] for r in ROWS], Tab.direct: []})  # fmt: skip
    jobs = JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1})
    t = R.Tracker(R.parse_sheet(read, jobs), jobs, ZoneInfo("America/Los_Angeles"), today=date(2026, 11, 20))
    t.start()
    rows = {r.cells["Company"]: r for r in t.rows.rows}
    rows["Applied Co"].cells["My action"] = ""  # not cleared by the run: a blank must not be written
    rows["Progress Co"].cells["My action"] = "Done"
    rows["Rejected Co"].cells["My action"] = "In progress"
    cells, _ = t.changes()
    my_action = {(c.row, c.value) for c in cells if c.column == "My action"}
    assert my_action == {(2, ""), (4, ""), (8, "")}  # Done Co, Todo Co (leftover To do) and Lower Co only
