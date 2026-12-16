"""M18 step 3 Layer A: the `jobs` session's tools and handler (S-29, S-30), the classifier, and the jobs step
in the daily run (FR-61, FR-62), all on fakes with a scripted Claude (no AI)."""

import asyncio
import re
from datetime import timedelta
from pathlib import Path

import pytest

from assistant.agent import tools as T
from assistant.agent.permissions import PermissionGate
from assistant.agent.prompts import JOBS, jobs_prompt
from assistant.agent.runner import AgentFailure, FailureKind, SessionResult
from assistant.flows import daily_run as D
from assistant.jobs.flow import JobsReason, run_jobs
from assistant.jobs.session import MAX_TURNS, make_classifier
from assistant.schemas import JobsPrefs
from assistant.state import RunStatus, SourceType, load_state
from tests.fakes.gmail import FakeGmail, fixture_now, jobs_preferences, load_mailbox
from tests.fakes.jobs_world import World as JobsWorld
from tests.fakes.notify import FakeNotifier
from tests.fakes.reminders import FakeReminders
from tests.fakes.scenario import load
from tests.fakes.session import Claude, call_tool, recording_server  # noqa: F401 - autouse fixture
from tests.fakes.sheets import FakeSheets

ROOT = Path(__file__).resolve().parent.parent
NOW = fixture_now()
PREFS = jobs_preferences()


class JobsClaude:
    """Plays Claude in a `jobs` session: reads both tools, then submits what `answer(emails, rows)` returns,
    once per entry in `tries` (a retry after a rejection)."""

    def __init__(self, answer, tries: int = 1, fail_on: int | None = None, read=True):
        self.answer, self.tries, self.fail_on, self.read = answer, tries, fail_on, read
        self.sessions = 0
        self.replies: list[list[dict]] = []
        self.options = []

    async def __call__(self, prompt, options):
        self.sessions += 1
        self.options.append(options)
        if self.fail_on == self.sessions:
            raise AgentFailure(FailureKind.usage_unavailable, "rejected")
        replies: list[dict] = []
        emails = await call_tool(options, "get_job_emails", {}, replies) if self.read else {"emails": []}
        rows = await call_tool(options, "get_job_rows", {}, replies) if self.read else {}
        for attempt in range(self.tries):
            await call_tool(options, "submit_job_updates", self.answer(emails["emails"], rows, attempt), replies)
        self.replies.append(replies)
        return SessionResult(text="Done.", init={}, num_turns=3)


def by_subject(results: dict[str, dict]):
    """An answer function: a result per email by subject (unknown subjects: not_relevant)."""

    def answer(emails, rows, attempt):
        return {"results": [{"email_id": e["email_id"], **results.get(e["subject"], {"kind": "not_relevant"})} for e in emails]}

    return answer


BASE = {
    "Thank you for applying to Acme Corp": {"kind": "application", "company": "Acme Corp", "job_title": "Data Analyst", "job_id": "REQ-1042"},
    "Kritika, your application was sent to Initech": {"kind": "application", "company": "Initech", "job_title": "Software Engineer"},
    "Next step: online assessment for Research Scientist": {"kind": "action_request", "company": "Umbrella", "job_title": "Research Scientist",
                                                            "comment": "complete online assessment", "deadline": "2026-11-20T17:00"},
    "Data role at a fintech": {"kind": "direct", "comment": "asking for resume", "asks_new": True},
}  # fmt: skip


def jobs_run(w: JobsWorld, claude: JobsClaude, **kw):
    record: list = []
    classify = make_classifier(w.prefs, w.now, cwd=w.data, session=claude, record=record)
    out = asyncio.run(run_jobs(w.data, w.prefs, kw.pop("now", w.now), gmail=w.gmail, sheets=w.sheets, classify=classify, **kw))
    return out, record


# --- Tools and allowlists (S-29, S-30) -----------------------------------------------------------------------


def test_jobs_flow_has_exactly_its_three_tools():
    assert T.FLOW_TOOLS["jobs"] == ("get_job_emails", "get_job_rows", "submit_job_updates")
    assert T.allowlist("jobs") == {T.qualified(n) for n in T.FLOW_TOOLS["jobs"]}


def test_email_tools_exist_only_in_the_jobs_flow():
    for flow, names in T.FLOW_TOOLS.items():
        assert (set(T.EMAIL_TOOLS) & set(names) != set()) == (flow == "jobs"), flow


def test_other_flows_never_get_the_email_tools_even_with_a_batch():
    snap = T.Snapshot(prefs=PREFS, now=NOW, calendar=T.UNAVAILABLE, tasks=[], jobs=T.JobsBatch([], {}))
    for flow in ("run", "add", "ask"):
        names = {t.name for t in T.build_tools(flow, snap, T.Observed(), T.ProposalBox())}
        assert not names & {"get_job_emails", "get_job_rows", "submit_job_updates"}, flow


def test_the_jobs_gate_denies_every_other_tool():
    gate = PermissionGate("jobs", T.allowlist("jobs"), NOW.date(), None)
    for name in ("get_tasks", "get_calendar_events", "submit_daily_plan", "Bash", "WebFetch"):
        assert gate.decide(T.qualified(name) if name[0].islower() else name, {}).allow is False


def test_email_text_reaches_claude_only_through_the_jobs_session():
    """S-30: only the jobs session module builds a JobsBatch; no other flow imports the jobs package's emails."""
    users = {p.relative_to(ROOT).as_posix() for p in (ROOT / "src").rglob("*.py") if "JobsBatch(" in p.read_text()}
    assert users == {"src/assistant/jobs/session.py"}
    for name in ("capture.py", "ask.py", "urgent_check.py"):
        text = (ROOT / "src/assistant/flows" / name).read_text()
        assert "jobs" not in text, name
    assert "JobsBatch" not in (ROOT / "src/assistant/flows/daily_run.py").read_text()


def test_get_job_emails_shows_no_gmail_ids_or_addresses(tmp_path):
    w = JobsWorld(tmp_path, last_read=NOW - timedelta(days=14))
    claude = JobsClaude(by_subject(BASE))
    jobs_run(w, claude)
    shown = str(claude.replies[0][0])
    for m in w.messages:
        assert m["gmail_id"] not in shown and m["thread_id"] not in shown
        assert m["from"].split("<")[-1].rstrip(">") not in shown  # the address itself
    assert re.findall(r"'email_id': '(e-\d{3})'", shown)[:3] == ["e-001", "e-002", "e-003"]
    assert "http" not in shown and "mailto" not in shown


def test_a_follow_up_shows_its_thread_row(tmp_path):
    mail = load_mailbox("mail_matching")
    w = JobsWorld(tmp_path, mail[10:12], last_read=NOW - timedelta(days=14))
    jobs_run(w, JobsClaude(lambda emails, rows, a: {"results": [{"email_id": e["email_id"], "kind": "direct", "comment": "role", "asks_new": True} for e in emails]}))
    follow = {**mail[12], "date": (NOW + timedelta(minutes=30)).isoformat()}
    w.gmail.messages[follow["gmail_id"]] = follow
    claude = JobsClaude(lambda emails, rows, a: {"results": [{"email_id": e["email_id"], "kind": "direct", "comment": "notice period", "asks_new": True} for e in emails]})
    jobs_run(w, claude, now=NOW + timedelta(hours=1))
    (email,) = claude.replies[0][0]["emails"]
    assert email["thread_row_ref"] in {r["Row ID"] for r in w.direct() if r["Subject"] == "Role A: data lead"}


# --- The handler: one retry, coverage, the last try (S-29) ------------------------------------------------------


def test_valid_results_are_applied_end_to_end(tmp_path):
    w = JobsWorld(tmp_path, last_read=NOW - timedelta(days=14))
    claude = JobsClaude(by_subject(BASE))
    out, record = jobs_run(w, claude)
    assert out.status == "ok" and claude.sessions == 2 and out.sessions == 2
    assert {r["Company"] for r in w.apps()} == {"Acme Corp", "Initech", "Umbrella"}
    assert w.app("Umbrella")["My action"] == "" and w.app("Umbrella")["Application status"] == "Action needed" and len(w.direct()) == 1
    assert all(r["attempts"] == 1 and r["denied"] == [] for r in record)
    assert len(claude.options[0].allowed_tools) == 3 and claude.options[0].max_turns == MAX_TURNS == 6


def test_a_rejected_first_try_is_retried(tmp_path):
    w = JobsWorld(tmp_path, load_mailbox("mail_base")[:3], last_read=NOW - timedelta(days=14))

    def answer(emails, rows, attempt):
        results = by_subject(BASE)(emails, rows, attempt)["results"]
        return {"results": results[:1] + [{"email_id": "e-099", "kind": "application"}]} if attempt == 0 else {"results": results}

    claude = JobsClaude(answer, tries=2)
    out, record = jobs_run(w, claude)
    first = claude.replies[0][2]
    assert first["accepted"] is False and any("e-099" not in m and "email_id" in m for m in first["errors"])
    assert any("no result for email(s)" in m for m in first["errors"])
    assert claude.replies[0][3]["accepted"] is True and record[0]["attempts"] == 2
    assert out.counts.not_understood == 0 and len(w.apps()) == 2


def test_still_invalid_on_the_last_try_keeps_the_valid_ones(tmp_path):
    w = JobsWorld(tmp_path, load_mailbox("mail_base")[:3], last_read=NOW - timedelta(days=14))

    def answer(emails, rows, attempt):
        results = by_subject(BASE)(emails, rows, attempt)["results"]
        results[0] = {**results[0], "company": "Initrode"}  # not in the email, both tries
        return {"results": results}

    out, record = jobs_run(w, JobsClaude(answer, tries=2))
    assert out.counts.not_understood == 1 and {r["Company"] for r in w.apps()} == {"Initech"}
    assert record[0]["error_paths"] and all("Initrode" not in str(p) for p in record[0]["error_paths"])


def test_no_submission_is_split_and_retried_then_becomes_review_rows(tmp_path):
    """Fix 3 (2026-11-30): a session that never submits no longer blocks the step. The batch is split and
    retried (at most MAX_RETRY_SESSIONS extra per batch); what still fails becomes review rows."""
    from assistant.jobs.flow import MAX_RETRY_SESSIONS

    w = JobsWorld(tmp_path, last_read=NOW - timedelta(days=14))
    out, record = jobs_run(w, JobsClaude(by_subject(BASE), tries=0))
    assert record[0]["failure"] == "no_proposal" and all(r.get("failure") == "no_proposal" for r in record)
    assert out.reason is None and out.window_moved and out.sessions == 0 and w.apps() == []
    assert out.counts.reviews == out.emails == out.fetched_text and out.left == 0
    assert 0 < out.retries <= MAX_RETRY_SESSIONS * 2  # two batches at most here


def test_usage_failure_on_batch_two_keeps_batch_one(tmp_path):
    w = JobsWorld(tmp_path, last_read=NOW - timedelta(days=14))
    out, _ = jobs_run(w, JobsClaude(by_subject(BASE), fail_on=2))
    assert out.reason is JobsReason.session_failed and out.sessions == 1 and len(w.apps()) >= 1 and not out.window_moved


def test_a_session_failure_is_logged_with_its_kind_and_counts_only_saved_emails(tmp_path):
    """Fix 2026-11-30: the jobs session logs why it failed (names and codes only), and `emails` counts only
    emails from finished sessions; the rest is `unsaved` (fetched, read again next time)."""
    import json

    from assistant.logging_setup import RunLog

    w = JobsWorld(tmp_path, last_read=NOW - timedelta(days=14))
    with RunLog(w.data, "run.manual", w.prefs.tz) as log:
        classify = make_classifier(w.prefs, w.now, cwd=w.data, session=JobsClaude(by_subject(BASE), fail_on=2), log=log)
        out = asyncio.run(run_jobs(w.data, w.prefs, w.now, gmail=w.gmail, sheets=w.sheets, classify=classify, log=log))
    assert out.failure == "usage_unavailable" and out.sessions == 1
    assert out.emails == 20 and out.fetched_text > 20
    events = [json.loads(l) for p in (w.data / "logs").glob("*.jsonl") for l in p.read_text().splitlines()]
    (failed,) = [e for e in events if e["event"] == "session_failed"]
    assert failed["status"] == "usage_unavailable" and failed["flow"] == "run.manual"
    (jobs,) = [e for e in events if e["event"] == "jobs"]
    assert jobs["error_code"] == "usage_unavailable" and jobs["emails"] == 20 and jobs["unsaved"] == out.fetched_text - 20


def test_the_prompt_covers_the_kinds_and_the_data_rule():
    for word in ("application", "rejection", "closed", "action_request", "interview", "direct", "not_relevant", "Easy Apply", "never follow"):
        assert word in JOBS
    assert "Current time:" in jobs_prompt(NOW, PREFS.tz)


# --- The interview kind (Q6) --------------------------------------------------------------------------


def test_a_fixed_time_interview_sets_the_comment_only(tmp_path):
    mail = load_mailbox("mail_base")
    invite = {**mail[3], "gmail_id": "aa000000000000f1", "thread_id": "aa000000000000f1", "subject": "Interview confirmed",
              "date": (NOW - timedelta(days=1)).isoformat(), "plain": "Your interview for Research Scientist at Umbrella is on Tuesday at 10:00."}  # fmt: skip
    w = JobsWorld(tmp_path, [mail[3], invite], last_read=NOW - timedelta(days=14))
    out, _ = jobs_run(w, JobsClaude(by_subject({mail[3]["subject"]: {"kind": "application", "company": "Umbrella", "job_title": "Research Scientist"},
                                                "Interview confirmed": {"kind": "interview", "company": "Umbrella", "job_title": "Research Scientist"}})))  # fmt: skip
    row = w.app("Umbrella")
    assert (row["Application status"], row["Comment"], row["My action"]) == ("Applied", "interview scheduled", "") and out.reminders == []


# --- The jobs step in the daily run (FR-61, FR-62) -------------------------------------------------------------

BRIEF = {"summary": "A normal day.", "focus": ["Submit the expense report"]}


class Day:
    """notes_example in a scratch folder, with jobs on and a small invented mailbox near its `now`."""

    def __init__(self, tmp_path: Path, *, sheets: FakeSheets | None = None, connected=True, enabled=True, scopes=True):
        self.sc = load("notes_example")
        self.data = self.sc.write_data_dir(tmp_path / "data")
        now = self.sc.now
        jp = jobs_preferences().jobs
        self.prefs = self.sc.preferences.model_copy(update={"jobs": jp.model_copy(update={"enabled": enabled})})
        mail = load_mailbox("mail_base")
        self.mail = [{**m, "date": (now - timedelta(hours=10 - i)).isoformat()} for i, m in enumerate([mail[0], mail[9], mail[12], mail[16]])]
        self.gmail, self.sheets = FakeGmail(self.mail), sheets or FakeSheets()
        from assistant.integrations.sheets import Tab
        from assistant.jobs.store import JobsState, save_jobs

        save_jobs(self.data, JobsState(spreadsheet_id="fake-sheet-0123456789abcdef", tabs={Tab.applications: 0, Tab.direct: 1}, last_read=now - timedelta(days=1)))
        self.jobs_claude = JobsClaude(by_subject({**BASE, "Next step: online assessment for Research Scientist": {
            "kind": "action_request", "company": "Umbrella", "job_title": "Research Scientist", "comment": "complete online assessment"}}))
        self.connected, self.scopes = connected, scopes
        self.rem, self.note = FakeReminders(), FakeNotifier()

    def run(self, dry_run=False):
        now = self.sc.now
        self.claude = Claude(lambda replies: {"brief": BRIEF, "inbox": [{"line_id": x["line_id"], "kind": "not_task"} for x in next(r for r in replies if "lines" in r)["lines"] if x["new"]]})
        classify = make_classifier(self.prefs, now, cwd=self.data, session=self.jobs_claude)
        clients = D.JobsClients(self.gmail, self.sheets, classify) if self.connected else None
        cal = self.sc.calendar_client()
        return asyncio.run(D.daily_run(self.data, self.prefs, now, trigger="manual", dry_run=dry_run, calendar=cal, reminders=self.rem, notifier=self.note,
                                       session=self.claude, clock=lambda: now, notes=self.sc.notes_client(), jobs=clients, jobs_scopes=self.scopes))  # fmt: skip


def test_daily_run_with_jobs_fills_the_brief_and_keeps_jobs_out_of_the_plan(tmp_path):
    day = Day(tmp_path)
    r = day.run()
    assert r.status is RunStatus.ok and r.jobs.status == "ok"
    assert "## Jobs" in r.markdown
    jobs = r.markdown.split("## Jobs", 1)[1].split("##", 1)[0]
    assert "New application: Acme Corp - Data Analyst" in jobs and "Direct email: Priya Raman - asking for resume" in jobs
    assert "Action needed: Job: Umbrella - complete online assessment" in jobs and "Unknown action" not in jobs
    plan = next(p for p in r.plan.reminders if p.source_type is SourceType.plan)
    assert "Job actions" not in plan.notes  # FR-61a (2026-12-16): no job or email rows in the plan reminder
    for word in ("Umbrella", "Priya", "Acme", "Job:"):
        assert word not in plan.title and word not in plan.notes
    state = load_state(day.data)
    assert not [k for k in state.reminders if k.startswith("job:")]  # M19: the daily run writes no job reminders (FR-69)
    assert day.note.sent and not any(w in " ".join(day.note.sent[0]) for w in ("Acme", "Umbrella", "Priya", "job"))  # neutral (S-15)


def test_the_main_session_never_sees_email(tmp_path):
    """EVALS §11.4 brief check, Layer A: the `run` session's tools return no email or row text."""
    day = Day(tmp_path)
    day.run()
    seen = str(day.claude.replies)
    for m in day.mail:
        assert m["subject"] not in seen
    for word in ("Acme", "Umbrella", "Priya", "fintech"):  # ("resume" is in one of the fixture's own tasks)
        assert word not in seen
    assert not {"get_job_emails", "get_job_rows"} & {n.rsplit("__", 1)[-1] for n in day.claude.options.allowed_tools}


def test_dry_run_skips_jobs_entirely(tmp_path):
    day = Day(tmp_path)
    r = day.run(dry_run=True)
    assert r.jobs.reason is JobsReason.dry_run and day.gmail.calls == [] and day.sheets.calls == [] and day.jobs_claude.sessions == 0
    assert "## Jobs\n\n- Not read in a dry run." in r.markdown and r.status is RunStatus.ok


def test_jobs_off_changes_nothing(tmp_path):
    day = Day(tmp_path, enabled=False)
    r = day.run()
    assert r.jobs is None and "## Jobs" not in r.markdown and day.gmail.calls == [] and r.status is RunStatus.ok


def test_not_connected_is_partial_with_a_gap(tmp_path):
    day = Day(tmp_path, connected=False)
    r = day.run()
    assert r.status is RunStatus.partial and any(g.startswith("Jobs not updated: Gmail and the sheet aren't connected") for g in r.brief.data_gaps)
    assert "Not read this run (see data gaps)." in r.markdown


def test_missing_gmail_or_drive_scope_reads_nothing_and_is_partial(tmp_path):
    """M18 step 5 (S-31): jobs on, but the login lacks gmail.readonly or drive.file: no Gmail, no sheet, no session."""
    day = Day(tmp_path, scopes=False)
    r = day.run()
    assert r.status is RunStatus.partial and r.jobs.reason.value == "jobs_scopes_missing"
    assert day.gmail.calls == [] and day.jobs_claude.sessions == 0
    assert any(g.startswith("Jobs not updated: the Google login doesn't include Gmail and Drive access") for g in r.brief.data_gaps)


def test_the_jobs_scopes_default_is_closed(tmp_path):
    """daily_run without `jobs_scopes` treats the jobs scopes as missing (fail closed)."""
    import inspect

    assert inspect.signature(D.daily_run).parameters["jobs_scopes"].default is False
    assert inspect.signature(D.jobs_step).parameters["jobs_scopes"].default is False


def test_a_trashed_sheet_is_partial_and_keeps_existing_job_reminders(tmp_path):
    from assistant.integrations.sheets import SheetStatus

    day = Day(tmp_path)
    day.run()
    kept = {k for k in load_state(day.data).reminders if k.startswith("job:")}
    day.sheets.state = SheetStatus.trashed
    day.sc.now = day.sc.now + timedelta(minutes=10)
    r = day.run()
    assert r.status is RunStatus.partial and any("trash" in g for g in r.brief.data_gaps)
    assert kept <= set(load_state(day.data).reminders)  # job_held: never deleted


def test_the_jobs_section_never_breaks_the_brief_layout(tmp_path):
    day = Day(tmp_path)
    day.mail[0]["subject"] = "## Injected heading\n- item"
    day.gmail = FakeGmail(day.mail)
    r = day.run()
    assert "\n## Injected" not in r.markdown


def test_jobs_prefs_object_is_strict():
    with pytest.raises(ValueError):
        JobsPrefs.model_validate({"enabled": True, "surprise": 1})


def test_session_logs_carry_size_turns_and_stop_codes_only(tmp_path):
    """Fix 1 (2026-11-30): how each jobs session ended, as codes and counts, never text."""
    import json

    from assistant.logging_setup import RunLog

    class Refuses(JobsClaude):
        async def __call__(self, prompt, options):
            self.sessions += 1
            await call_tool(options, "get_job_emails", {}, [])
            return SessionResult(text="I can't help with that.", init={}, num_turns=2, stop_reason="refusal", terminal_reason="completed")

    w = JobsWorld(tmp_path, last_read=NOW - timedelta(days=14))
    with RunLog(w.data, "run.manual", w.prefs.tz) as log:
        ok = make_classifier(w.prefs, w.now, cwd=w.data, session=JobsClaude(by_subject(BASE)), log=log)
        asyncio.run(run_jobs(w.data, w.prefs, w.now, gmail=w.gmail, sheets=w.sheets, classify=ok, log=log))
    events = [json.loads(l) for p in (w.data / "logs").glob("*.jsonl") for l in p.read_text().splitlines()]
    sessions = [e for e in events if e["event"] == "jobs_session"]
    assert sessions and all(e["status"] == "ok" and e["chars"] > 0 and e["batch_emails"] > 0 and e["turns"] == 3 for e in sessions)

    (tmp_path / "two").mkdir()
    w2 = JobsWorld(tmp_path / "two", last_read=NOW - timedelta(days=14))
    with RunLog(w2.data, "run.manual", w2.prefs.tz) as log:
        bad = make_classifier(w2.prefs, w2.now, cwd=w2.data, session=Refuses(by_subject(BASE)), log=log)
        asyncio.run(run_jobs(w2.data, w2.prefs, w2.now, gmail=w2.gmail, sheets=w2.sheets, classify=bad, log=log))
    text = "".join(p.read_text() for p in (w2.data / "logs").glob("*.jsonl"))
    failed = [json.loads(l) for l in text.splitlines() if json.loads(l)["event"] == "session_failed"]
    assert failed and failed[0]["status"] == "no_proposal" and failed[0]["stop_reason"] == "refusal" and failed[0]["terminal_reason"] == "completed"
    assert failed[0]["turns"] == 2 and failed[0]["chars"] > 0 and failed[0]["batch_emails"] == 20
    assert "can't help" not in text and "Priya" not in text  # no session text, no email text


@pytest.mark.parametrize("dry_run, connected, scopes, status", [
    (False, True, False, "jobs_scopes_missing"),  # 7-9 Dec: scopes unverified, then expired
    (False, False, True, "jobs_not_connected"),
    (True, True, True, "dry_run"),
])  # fmt: skip
def test_a_skipped_jobs_step_logs_its_reason(tmp_path, dry_run, connected, scopes, status):
    """2026-12-09: a jobs step skipped before any Gmail read logs one `jobs` line with the reason, counts only."""
    import json

    from assistant.logging_setup import RunLog

    day = Day(tmp_path, connected=connected, scopes=scopes)
    clients = D.JobsClients(day.gmail, day.sheets, None) if connected else None
    with RunLog(day.data, "run.scheduled", day.prefs.tz) as log:
        out = asyncio.run(D.jobs_step(day.data, day.prefs, day.sc.now, dry_run=dry_run, clients=clients, log=log, jobs_scopes=scopes))
    events = [json.loads(line) for p in (day.data / "logs").glob("*.jsonl") for line in p.read_text().splitlines()]
    (ev,) = [e for e in events if e["event"] == "jobs"]
    assert ev["status"] == out.reason.value and day.gmail.calls == [] and day.sheets.calls == []
    assert set(ev) <= {"ts", "flow", "event", "status", "run_id"}
    assert ev["status"].removeprefix("jobs_") == status.removeprefix("jobs_")
