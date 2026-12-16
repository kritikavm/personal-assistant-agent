"""M18 Layer A (EVALS §11.2): result checks (S-29), cells (Q13), matching (FR-54), sheet parsing,
My action (FR-57, Q10, Q11) and job reminders (FR-58, Q9)."""

from datetime import date, datetime, timedelta

import pytest

from assistant.integrations.gmail import MessageHeaders
from assistant.integrations.sheets import HEADERS, SheetRead, Tab
from assistant.jobs.reminders import _times, job_held, plan_job_reminders, title_for
from assistant.jobs.rules import (
    Email,
    JobKind,
    SheetLayoutError,
    cell_text,
    check_results,
    norm_company,
    norm_job_id,
    norm_title,
    parse_sheet,
    open_rows,
    reminding_rows,
    sender_rules,
)
from assistant.jobs.store import JobsState, RowOrigin
from assistant.planner import QuietOutcome, reconcile
from assistant.state import ItemType, ReminderKind, ReminderRecord, SourceType, State, content_hash
from tests.fakes.gmail import fixture_now, jobs_preferences
from tests.fakes.sheets import load_sheet_states

P = jobs_preferences()
TZ = P.tz
NOW = fixture_now()  # Fri 2026-11-20 08:00 PT
TODAY = NOW.date()


def email(text="Thank you for applying for Data Analyst at Acme Corp, job REQ-1042.", subject="Thanks", sender="careers@acme.example", name="Acme", when=None, eid="e-001"):
    h = MessageHeaders("aa11", "tt11", name, sender, sender.split("@")[1], subject, when or NOW - timedelta(days=1), False)
    return Email(eid, "aa11", "tt11", h, text)


def check(*results, e=None, refs=frozenset()):
    e = e or email()
    return check_results({"results": list(results)}, {e.email_id: e}, set(refs), TZ)


# --- S-29 ---------------------------------------------------------------------------------------------


def test_a_good_application_passes():
    valid, problems = check({"email_id": "e-001", "kind": "application", "company": "Acme Corp", "job_title": "Data Analyst", "job_id": "REQ-1042"})
    assert problems == [] and valid["e-001"].result.company == "Acme Corp"


@pytest.mark.parametrize("result,path", [
    ({"email_id": "e-009", "kind": "not_relevant"}, "results[0].email_id"),
    ({"email_id": "e-001", "kind": "hired"}, "results[0].kind"),
    ({"email_id": "e-001", "kind": "application", "company": "Initrode", "job_title": "Data Analyst"}, "results[0].company"),
    ({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "job_title": "Chief Wizard"}, "results[0].job_title"),  # FR-54a: applications only
    ({"email_id": "e-001", "kind": "rejection"}, "results[0].company"),
    ({"email_id": "e-001", "kind": "application", "company": "Acme Corp", "job_title": "Data Analyst", "job_id": "REQ-9999"}, "results[0].job_id"),
    ({"email_id": "e-001", "kind": "direct", "comment": "line one\nline two"}, "results[0].comment"),
    ({"email_id": "e-001", "kind": "direct", "comment": "x" * 61}, "results[0].comment"),
    ({"email_id": "e-001", "kind": "rejection", "company": "Acme Corp", "comment": "they hated it"}, "results[0].comment"),
    ({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "deadline": "2026-11-01"}, "results[0].deadline"),
    ({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "deadline": "2027-06-01"}, "results[0].deadline"),
    ({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "deadline": "next Friday"}, "results[0].deadline"),
    ({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "row_ref": "r-000099"}, "results[0].row_ref"),
    ({"email_id": "e-001", "kind": "application", "company": "Acme Corp", "job_title": "Data Analyst", "suspicious": True}, "results[0].suspicious"),
    ({"email_id": "e-001", "kind": "rejection", "company": "Acme Corp", "asks_new": True}, "results[0].asks_new"),
    ({"email_id": "e-001", "kind": "application", "company": "Acme Corp", "job_title": "Data Analyst", "extra": 1}, "results[0].extra"),
])  # fmt: skip
def test_bad_results_are_rejected_with_field_paths(result, path):
    valid, problems = check(result)
    assert valid == {} and path in {p for p, _ in problems}
    assert all("Initrode" not in m and "Wizard" not in m and "hated" not in m for _, m in problems)  # messages never echo values


def test_a_repeated_email_id_keeps_only_the_first():
    valid, problems = check({"email_id": "e-001", "kind": "not_relevant"}, {"email_id": "e-001", "kind": "application", "company": "Acme Corp", "job_title": "Data Analyst"})
    assert valid["e-001"].result.kind is JobKind.not_relevant and problems == [("results[1].email_id", "has more than one result")]


def test_not_a_results_list_is_one_problem():
    assert check_results({"results": "x"}, {}, set(), TZ) == ({}, [("results", "must be a list of results")])
    assert check_results({"results": [], "note": "hi"}, {}, set(), TZ)[1] == [("results", "must be a list of results")]


def test_rejection_reason_from_the_email_or_not_stated():
    e = email("We decided to move forward with candidates whose experience more closely matches.")
    for comment in ("not stated", "candidates whose experience more closely matches"):
        valid, problems = check({"email_id": "e-001", "kind": "rejection", "company": "Acme Corp", "comment": comment}, e=email("Acme Corp: " + e.text))
        assert problems == [], comment


def test_deadline_naive_is_local_and_a_date_stays_a_date():
    valid, _ = check({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "deadline": "2026-11-20T17:00"})
    assert valid["e-001"].deadline == datetime(2026, 11, 20, 17, tzinfo=TZ)
    valid, _ = check({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "deadline": "2026-11-23"})
    assert valid["e-001"].deadline == date(2026, 11, 23)


# --- FR-50a: sender rules after Claude ------------------------------------------------------------------------


def _checked(kind, sender, **kw):
    e = email(sender=sender, text="Your application was sent to Initech. Software Engineer. Data Analyst at Foo.")
    valid, problems = check({"email_id": "e-001", "kind": kind, **kw}, e=e)
    assert problems == []
    return sender_rules(valid["e-001"], e, P.jobs).result.kind


def test_linkedin_easy_apply_is_still_an_application():
    assert _checked("application", "jobs-noreply@linkedin.com", company="Initech", job_title="Software Engineer") is JobKind.application
    assert _checked("rejection", "jobs-noreply@linkedin.com", company="Initech") is JobKind.rejection


def test_platform_senders_are_never_direct_and_alert_senders_never_applications():
    assert _checked("direct", "messages-noreply@linkedin.com") is JobKind.not_relevant
    assert _checked("direct", "x@mail.linkedin.com") is JobKind.not_relevant
    assert _checked("application", "alerts@jobboard.example", company="Foo", job_title="Data Analyst") is JobKind.not_relevant
    assert _checked("application", "noreply@jobboard.example", company="Foo", job_title="Data Analyst") is JobKind.application


# --- Cells (Q13) and normalizing (FR-54) ----------------------------------------------------------------------


@pytest.mark.parametrize("value", ['=HYPERLINK("http://x","y")', "+1 role", "-2 days", "@SUM(A1:A9)"])
def test_formula_looking_values_get_the_prefix(value):
    assert cell_text(value) == "'" + value


def test_cells_are_one_line_and_capped():
    assert cell_text("a\nb\t c") == "a b c"
    assert len(cell_text("x" * 500)) == 200 and len(cell_text("=" + "x" * 500)) == 201
    assert cell_text(None) == "" and cell_text("Plain") == "Plain"


def test_normalizing_names():
    assert norm_company("Globex, Inc.") == norm_company("GLOBEX") == "globex"
    assert norm_company("Stark Industries LLC") == "stark industries"
    assert norm_title("Data  Analyst!") == norm_title("data analyst")
    assert norm_job_id("REQ-1042") == norm_job_id("req 1042") == norm_job_id("#REQ1042")
    assert norm_company("'=Formula Co") == norm_company("=Formula Co")


# --- The sheet as read ------------------------------------------------------------------------------------


def seeded():
    s = load_sheet_states()
    jobs = JobsState.model_validate(s["jobs"])
    read = SheetRead(
        header={t: list(HEADERS[t]) for t in Tab},
        rows={Tab.applications: [[r[h] for h in HEADERS[Tab.applications]] for r in s["applications"]], Tab.direct: [[r[h] for h in HEADERS[Tab.direct]] for r in s["direct"]]},
    )
    return read, jobs


def test_hand_added_rows_get_an_id_and_origin_hand():
    read, jobs = seeded()
    rows = parse_sheet(read, jobs)
    hand = [r for r in rows.rows if r.get("Company") == "Hand Co"][0]
    assert hand.row_id == "r-000008" and jobs.rows["r-000008"].origin is RowOrigin.hand and rows.assigned == 1
    assert hand.original["Row ID"] == "" and hand.cells["Row ID"] == "r-000008"


def test_a_copied_row_id_gets_a_new_one_and_deleted_rows_are_dropped():
    read, jobs = seeded()
    read.rows[Tab.applications].append(list(read.rows[Tab.applications][0]))  # I copied a row
    del read.rows[Tab.direct][0]  # I deleted the direct row
    rows = parse_sheet(read, jobs)
    ids = [r.row_id for r in rows.tab(Tab.applications)]
    assert len(ids) == len(set(ids)) and rows.dropped == 1 and "r-000007" not in jobs.rows


def test_columns_are_found_by_header_and_a_missing_one_stops():
    read, jobs = seeded()
    read.header[Tab.applications] = list(reversed(read.header[Tab.applications]))
    read.rows[Tab.applications] = [list(reversed(r)) for r in read.rows[Tab.applications]]
    assert parse_sheet(read, jobs).by_id("r-000001").get("Company") == "Todo Co"
    read, jobs = seeded()
    read.header[Tab.direct] = [h for h in read.header[Tab.direct] if h != "Row ID"]
    with pytest.raises(SheetLayoutError) as e:
        parse_sheet(read, jobs)
    assert e.value.missing == ["direct: Row ID"]


def test_extra_columns_i_add_are_ignored():
    read, jobs = seeded()
    read.header[Tab.applications].append("My notes")
    read.rows[Tab.applications][0].append("call Tuesday")
    assert "My notes" not in parse_sheet(read, jobs).by_id("r-000001").cells


# --- My action (FR-57, Q10, Q11) ------------------------------------------------------------------------------


def test_only_in_progress_reminds_and_blank_is_normal():
    """FR-57b (2026-12-09): the 16:00 check reminds In progress only; every open row (blank or In progress) is
    listed for the plan and brief; there's no "unknown action" any more."""
    read, jobs = seeded()
    rows = parse_sheet(read, jobs)
    assert sorted(r.row_id for r in reminding_rows(rows, jobs)) == ["r-000002"]
    assert sorted(r.row_id for r in open_rows(rows, jobs)) == ["r-000002", "r-000004", "r-000005"]  # To do, Done and "maybe" aren't
    import assistant.jobs.rules as R

    assert not hasattr(R, "unknown_actions")


# --- Job reminders (FR-58, Q9) --------------------------------------------------------------------------


def plan(now=NOW, prefs=P):
    """The retired FR-58 planner (not called by the product since M19). Its seeded To do rows are set to In progress,
    the only value that reminds since FR-57b, so the timing tests keep their sample rows."""
    read, jobs = seeded()
    rows = parse_sheet(read, jobs)
    for rid in ("r-000001", "r-000007"):
        rows.by_id(rid).cells["My action"] = "In progress"
    return plan_job_reminders(rows, jobs, prefs, now)


def test_two_a_day_with_a_deadline_today_moving_the_second():
    by_key = {p.key: p for p in plan()}
    assert set(by_key) == {f"job:{r}:2026-11-20:{s}" for r in ("r-000001", "r-000002", "r-000007") for s in (1, 2)}
    assert by_key["job:r-000001:2026-11-20:1"].fire_at == datetime(2026, 11, 20, 10, tzinfo=TZ)
    assert by_key["job:r-000001:2026-11-20:2"].fire_at == datetime(2026, 11, 20, 16, tzinfo=TZ)
    assert by_key["job:r-000002:2026-11-20:2"].fire_at == datetime(2026, 11, 20, 13, tzinfo=TZ)  # deadline 15:00 − 2 h
    assert by_key["job:r-000002:2026-11-20:1"].fire_at == datetime(2026, 11, 20, 10, tzinfo=TZ)


def test_the_deadline_is_the_due_date():
    by_key = {p.key: p for p in plan()}
    assert by_key["job:r-000002:2026-11-20:1"].due == datetime(2026, 11, 20, 15, tzinfo=TZ)
    assert by_key["job:r-000007:2026-11-20:2"].due == date(2026, 11, 21)
    assert by_key["job:r-000001:2026-11-20:1"].due is None


def test_titles_and_types():
    p = {p.key: p for p in plan()}["job:r-000001:2026-11-20:1"]
    assert p.title == "Job: Todo Co - send form" and p.item_type is ItemType.job and p.source_type is SourceType.job
    read, jobs = seeded()
    assert title_for(parse_sheet(read, jobs).by_id("r-000007")) == "Reply: Dana - asking for resume"


def test_first_moves_when_the_second_is_earlier():
    at10_30 = datetime(2026, 11, 20, 10, 30, tzinfo=TZ)
    times = dict(_times(at10_30, TODAY, NOW, P))
    assert times == {1: datetime(2026, 11, 20, 8, 1, tzinfo=TZ), 2: datetime(2026, 11, 20, 8, 30, tzinfo=TZ)}


def test_a_deadline_too_close_still_gets_one_reminder():
    at9 = datetime(2026, 11, 20, 9, tzinfo=TZ)
    assert dict(_times(at9, TODAY, NOW, P)) == {2: datetime(2026, 11, 20, 8, 1, tzinfo=TZ)}
    assert _times(datetime(2026, 11, 20, 8, 0, 30, tzinfo=TZ), TODAY, NOW, P) == []  # no time left


def test_a_late_run_plans_only_what_is_ahead():
    assert {p.key.rsplit(":", 1)[1] for p in plan(now=datetime(2026, 11, 20, 12, tzinfo=TZ))} == {"2"}
    assert plan(now=datetime(2026, 11, 20, 17, tzinfo=TZ)) == []


def test_quiet_hours_apply():
    prefs = jobs_preferences(reminders={"second": "21:00"})
    quiet = prefs.model_copy(update={"quiet_hours": prefs.quiet_hours.model_copy(update={"start": prefs.quiet_hours.start.replace(hour=20)})})
    second = {p.key: p for p in plan(prefs=quiet)}["job:r-000001:2026-11-20:2"]
    assert second.quiet is QuietOutcome.to_before_start and second.fire_at == datetime(2026, 11, 20, 19, 59, tzinfo=TZ)  # kept today


def test_next_day_repeats_and_done_plans_none():
    tomorrow = plan(now=NOW + timedelta(days=1))
    assert {p.key.split(":")[1] for p in tomorrow} == {"r-000001", "r-000002", "r-000007"}
    assert all(":2026-11-21:" in p.key for p in tomorrow)
    assert not any("r-000003" in p.key for p in plan())  # Done


def _record(p, rid="x-apple-reminder://00000000-0000-4000-8000-000000000001"):
    return ReminderRecord(reminder_id=rid, title=p.title, fire_at=p.fire_at, source_type=p.source_type, source_id=p.source_id, kind=ReminderKind.default, content_hash=p.content_hash, item_type=ItemType.job)


def test_reconcile_is_idempotent_within_a_day_and_keeps_a_done_rows_reminders():
    planned = plan()
    state = State(reminders={p.key: _record(p, f"x-apple-reminder://00000000-0000-4000-8000-{i:012d}") for i, p in enumerate(planned)})
    assert reconcile(planned, state, NOW, held=job_held).writes == 0
    done = [p for p in planned if "r-000001" not in p.key]  # I marked r-000001 Done
    diff = reconcile(done, state, NOW, held=job_held)
    assert diff.delete == [] and sorted(diff.kept) == ["job:r-000001:2026-11-20:1", "job:r-000001:2026-11-20:2"]


def test_a_changed_deadline_updates_in_place():
    planned = plan()
    p = next(p for p in planned if p.key == "job:r-000002:2026-11-20:2")
    state = State(reminders={p.key: _record(p)})
    moved = p.__class__(**{**p.__dict__, "fire_at": p.fire_at + timedelta(hours=1), "due": p.due + timedelta(hours=1)})
    diff = reconcile([moved], state, NOW, held=job_held)
    assert diff.update == [(p.key, moved)] and diff.create == []


def test_due_date_changes_the_content_hash_only_when_present():
    base = content_hash("default", "plan:2026-11-20", "t", fire_at=NOW, notes="n")
    assert base == content_hash("default", "plan:2026-11-20", "t", fire_at=NOW, notes="n", due=None)
    assert base != content_hash("default", "plan:2026-11-20", "t", fire_at=NOW, notes="n", due=date(2026, 11, 21))


def test_job_keys_are_validated_in_state():
    p = plan()[0]
    assert State(reminders={p.key: _record(p)}).reminders[p.key].key == p.key
    with pytest.raises(ValueError):
        ReminderRecord(reminder_id="x-apple-reminder://00000000-0000-4000-8000-000000000001", title="t", fire_at=NOW, source_type=SourceType.job,
                       source_id="r-1:today", kind=ReminderKind.default, content_hash="0" * 64, item_type=ItemType.job)


def test_changes_never_write_my_action_except_a_blank_the_run_cleared():
    """FR-52, FR-57b guard: whatever a rule puts in My action, only a blank on a row the run cleared is written;
    never To do, In progress, Done or Ignore."""
    from assistant.jobs.rules import Tracker

    read, jobs = seeded()
    rows = parse_sheet(read, jobs)
    rows.by_id("r-000001").cells["My action"] = "Done"  # was To do
    rows.by_id("r-000004").cells["My action"] = "To do"  # was blank
    rows.by_id("r-000002").cells["My action"] = ""  # was In progress, not cleared by the run
    rows.by_id("r-000007").cells["My action"] = "Ignore"
    t = Tracker(rows, jobs, TZ, today=TODAY)
    cells, appends = t.changes()
    assert [c for c in cells if c.column == "My action"] == []
    t.cleared.add("r-000002")
    assert [(c.row, c.value) for c in t.changes()[0] if c.column == "My action"] == [(3, "")]


@pytest.mark.parametrize("kind", ["direct", "not_relevant"])
def test_company_title_and_job_id_are_dropped_for_direct_and_not_relevant(kind):
    """Decision 2026-11-25: these kinds never use them, so they're dropped, not checked (no retry)."""
    valid, problems = check({"email_id": "e-001", "kind": kind, "company": "Talentco Inc", "job_title": "x" * 500, "job_id": "NOPE-9"})
    r = valid["e-001"].result
    assert problems == [] and r.company is None and r.job_title is None and r.job_id is None


def test_the_rejection_reason_check_stays_strict():
    valid, problems = check({"email_id": "e-001", "kind": "rejection", "company": "Acme Corp", "comment": "they chose someone else"})
    assert problems == [("results[0].comment", 'must be "not stated" or words from the email')] and valid == {}


@pytest.mark.parametrize("title", [None, "Chief Wizard", "", "a" * 200, "two\nlines"])
def test_an_application_with_a_missing_or_unmatched_title_keeps_its_row_title_blank(title):
    """FR-54a (2026-12-16): the result stays valid with job_title none; no review row."""
    item = {"email_id": "e-001", "kind": "application", "company": "Acme Corp"} | ({} if title is None else {"job_title": title})
    valid, problems = check(item)
    assert problems == [] and valid["e-001"].result.job_title is None and valid["e-001"].result.company == "Acme Corp"


def test_an_untitled_application_with_another_problem_is_still_invalid():
    valid, problems = check({"email_id": "e-001", "kind": "application", "company": "Initrode", "job_title": "Chief Wizard"})
    assert valid == {} and "results[0].company" in {p for p, _ in problems}


def test_a_bad_title_on_another_kind_is_still_rejected():
    """FR-54a drops a bad title for applications only."""
    valid, problems = check({"email_id": "e-001", "kind": "action_request", "company": "Acme Corp", "job_title": ""})
    assert valid == {} and "results[0].job_title" in {p for p, _ in problems}
