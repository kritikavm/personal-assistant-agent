"""M18 step 4: `jobs backfill` on fakes (PRD FR-60, ARCHITECTURE §14.5). No AI: a scripted classifier."""

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from assistant import cli, config
from assistant.cli import app
from assistant.guard import DRIVE_FILE_SCOPE, GMAIL_SCOPE, READONLY_SCOPE, WITH_JOBS
from assistant.jobs import backfill as B
from assistant.jobs.flow import BATCH, MAX_SESSIONS, JobsReason, run_jobs
from assistant.jobs.store import JOBS_FILE, RowOrigin
from tests.fakes.gmail import fixture_now, jobs_preferences, load_mailbox
from tests.fakes.jobs_world import World

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("America/Los_Angeles")
NOW = fixture_now("mail_backfill")  # Fri 2026-11-20 08:00 PT


def mailbox(n: int, *, excluded: int = 0, days: int = 50) -> list[dict]:
    """n invented applications spread over `days` days, plus `excluded` messages from excluded senders."""
    out = []
    for i in range(n):
        when = NOW - timedelta(days=days) + timedelta(minutes=i * (days * 24 * 60 // max(n, 1)))
        out.append({"gmail_id": f"{0xbf00000000 + i:x}", "thread_id": f"{0xbf00000000 + i:x}", "date": when.isoformat(), "category": "primary", "labels": ["INBOX"],
                    "from": f'"Co {i}" <hr@co{i}.example>', "subject": f"Application received {i}", "plain": f"Thanks for applying for Analyst {i} at Company {i}."})  # fmt: skip
    for i in range(excluded):
        out.append({"gmail_id": f"{0xee00000000 + i:x}", "thread_id": f"{0xee00000000 + i:x}", "date": (NOW - timedelta(days=3)).isoformat(), "category": "primary",
                    "labels": ["INBOX"], "from": f'"Bank" <no-reply@{"" if i % 2 else "mail."}examplebank.example>', "subject": "Your statement", "plain": "secret"})  # fmt: skip
    return out


def apps_script(world: World, **kw):
    results = {m["gmail_id"]: {"kind": "application", "company": f"Company {m['subject'].rsplit(' ', 1)[-1]}", "job_title": f"Analyst {m['subject'].rsplit(' ', 1)[-1]}"}
               for m in world.messages if m["subject"].startswith("Application received")}  # fmt: skip
    return world.script(results, **kw)


def backfill(world: World, script, *, months: int = 2, now: datetime = NOW, **kw):
    return asyncio.run(B.run_backfill(world.data, world.prefs, now, gmail=world.gmail, sheets=world.sheets, classify=script, months=months, **kw))


# --- The window (choice C) ------------------------------------------------------------------------------


@pytest.mark.parametrize("now,months,start", [
    ("2026-11-29T14:00", 2, "2026-09-29"),
    ("2026-11-29T14:00", 1, "2026-10-29"),
    ("2026-12-31T09:00", 1, "2026-11-30"),  # the day clamped to the month's length
    ("2026-01-15T09:00", 2, "2025-11-15"),  # across a year
    ("2026-04-30T23:30", 2, "2026-02-28"),
])  # fmt: skip
def test_the_window_is_calendar_months_back_from_local_midnight(now, months, start):
    got = B.backfill_start(datetime.fromisoformat(now).replace(tzinfo=TZ), months, TZ)
    assert got == datetime.fromisoformat(start).replace(tzinfo=TZ)


# --- Dry run --------------------------------------------------------------------------------------------


def test_the_dry_run_counts_2_and_1_months_reads_no_text_and_writes_nothing(tmp_path):
    w = World(tmp_path, load_mailbox("mail_backfill") + mailbox(0, excluded=2), now=NOW)
    before = w.jobs_text()
    counts = B.dry_run(w.data, w.prefs, NOW, w.gmail)
    assert [(c.months, c.matching, c.excluded, c.sessions) for c in counts] == [(2, 12, 1, 1), (1, 8, 1, 1)]  # the exact excluded domain is dropped by the search itself; the subdomain by the header check
    assert [c.with_words for c in counts] == [9, 5]  # the "Application received" ones; information only (Q4)
    assert w.gmail.full_reads() == [] and w.sheets.calls == [] and w.jobs_text() == before
    assert {c for c, _ in w.gmail.calls} == {"list", "get_metadata"}
    ids = [i for c, i in w.gmail.calls if c == "get_metadata"]
    assert len(ids) == len(set(ids))  # headers fetched once for both windows


def test_the_dry_run_skips_what_is_already_processed(tmp_path):
    w = World(tmp_path, "mail_backfill", now=NOW, jobs={"spreadsheet_id": "fake-sheet-0123456789abcdef", "processed": {"18c00000000000c4": "2026-11-19"}})
    assert B.dry_run(w.data, w.prefs, NOW, w.gmail)[0].matching == 11


# --- The real run ---------------------------------------------------------------------------------------


def test_the_backfill_runs_in_chunks_each_written_before_the_next(tmp_path):
    w = World(tmp_path, mailbox(130, excluded=2), now=NOW)
    seen: list[tuple[int, int]] = []
    r = backfill(w, apps_script(w), progress=lambda r: seen.append((r.sessions, len(w.apps()))))
    assert r.done and r.reason is None and r.chunks == 2 and r.sessions == 7 and r.emails == 130 and r.excluded == 1 and r.left == 0
    assert seen == [(MAX_SESSIONS, BATCH * MAX_SESSIONS)]  # chunk 1 was in the sheet before chunk 2 started
    assert len([c for c in w.sheets.calls if c[0] == "write"]) == 2 and len(w.apps()) == 130 and r.counts.applications == 130
    assert all(m.origin is RowOrigin.backfill for m in w.jobs().rows.values())
    assert w.jobs().backfilled_at == NOW and w.jobs().last_read == NOW
    meta = [i for c, i in w.gmail.calls if c == "get_metadata"]
    assert len(meta) == len(set(meta)) == 131  # headers once, across chunks
    assert not any(i.startswith("ee") for i in w.gmail.full_reads())  # excluded senders never read in full


def test_a_failed_session_keeps_what_is_done_and_a_rerun_continues(tmp_path):
    w = World(tmp_path, mailbox(130), now=NOW)
    first = apps_script(w, fail_on_batch=7)  # chunk 2, its second batch
    r = backfill(w, first)
    assert not r.done and r.reason is JobsReason.session_failed and r.sessions == 6 and r.left == 10
    # fix 2026-11-30: only emails from finished sessions count as read; chunk 2 fetched 10 it couldn't save
    assert r.emails == 120 and r.unsaved == 10 and r.failure == "usage_unavailable"
    assert len(w.apps()) == 120 and w.jobs().backfilled_at is None and w.jobs().last_read is None
    second = apps_script(w)
    r2 = backfill(w, second)
    assert r2.done and r2.emails == 10 and len(w.apps()) == 130 and w.jobs().backfilled_at == NOW
    sent = lambda s: [e.gmail_id for b in s.batches for e in b]  # noqa: E731
    assert not set(sent(second)) & set(sent(first)[: 120])  # nothing classified twice
    assert len({r["Company"] for r in w.apps()}) == 130  # no duplicate rows


def test_a_second_backfill_is_refused(tmp_path):
    w = World(tmp_path, mailbox(3), now=NOW)
    backfill(w, apps_script(w))
    with pytest.raises(B.BackfillRefused):
        backfill(w, apps_script(w))
    assert len(w.apps()) == 3


def test_the_backfill_runs_while_jobs_are_off_and_the_daily_step_still_does_not(tmp_path):
    prefs = jobs_preferences(enabled=False)
    w = World(tmp_path, mailbox(3), prefs=prefs, now=NOW)
    assert backfill(w, apps_script(w)).done and len(w.apps()) == 3
    out = asyncio.run(run_jobs(w.data, prefs, NOW, gmail=w.gmail, sheets=w.sheets, classify=apps_script(w)))
    assert out.reason is JobsReason.disabled


def test_last_read_never_moves_back(tmp_path):
    later = NOW + timedelta(hours=2)
    w = World(tmp_path, mailbox(3), now=NOW, last_read=later)
    assert backfill(w, apps_script(w)).done and w.jobs().last_read == later


def test_to_do_only_for_requests_from_the_last_3_days_and_backfilled_blanks_not_flagged(tmp_path):
    w = World(tmp_path, "mail_backfill", now=NOW)
    mail = load_mailbox("mail_backfill")
    results = {m["gmail_id"]: {"kind": "application", "company": f"Backfill {m['subject'][-1]}", "job_title": "Analyst"} for m in mail if m["subject"].startswith("Application")}
    for m, n in zip([m for m in mail if m["subject"] == "Next step"], (1, 3, 10)):
        results[m["gmail_id"]] = {"kind": "action_request", "company": f"Ask {n}", "comment": "complete an assessment"}
    r = backfill(w, w.script(results))
    actions = {row["Company"]: row["My action"] for row in w.apps() if row["Company"].startswith("Ask")}
    assert r.done and actions == {"Ask 1": "To do", "Ask 3": "To do", "Ask 10": ""}
    daily = asyncio.run(run_jobs(w.data, w.prefs, NOW + timedelta(minutes=5), gmail=w.gmail, sheets=w.sheets, classify=w.script({})))
    assert daily.unknown == [] and {p.source_id.split(":")[0] for p in daily.reminders} == {
        row["Row ID"] for row in w.apps() if row["Company"] in ("Ask 1", "Ask 3")}  # the next daily run plans them (choice B)


def test_no_sheet_yet_stops_before_reading(tmp_path):
    w = World(tmp_path, mailbox(3), now=NOW, jobs={})
    r = backfill(w, apps_script(w))
    assert not r.done and r.reason is JobsReason.not_set_up and w.gmail.calls == []


def test_the_log_holds_counts_only(tmp_path):
    from assistant.logging_setup import RunLog

    w = World(tmp_path, mailbox(25), now=NOW)
    with RunLog(w.data, "jobs.backfill", TZ) as log:
        backfill(w, apps_script(w), log=log)
    text = "".join(p.read_text() for p in (w.data / "logs").glob("*.jsonl"))
    line = next(json.loads(x) for x in text.splitlines() if '"jobs_backfill"' in x)
    assert line["status"] == "done" and line["sessions"] == 2 and line["emails"] == 25 and line["rows_new"] == 25 and line["left"] == 0
    for word in ("Company", "Analyst", "Application received", "co1.example"):
        assert word not in text
    # full Gmail IDs, not a prefix: the random 32-hex run ID can contain "bf0" (a flaky check, fixed 2026-11-30)
    assert not any(m["gmail_id"] in text or m["thread_id"] in text for m in w.messages)


# --- CLI ------------------------------------------------------------------------------------------------


class _NoToken:
    def tokeninfo(self):
        return None


B_NO_TOKEN = _NoToken()


class Tokens:
    def __init__(self, scope):
        self.scope = scope

    def tokeninfo(self):
        return {"scope": self.scope}


@pytest.fixture
def cli_world(tmp_path, monkeypatch):
    w = World(tmp_path, mailbox(12, excluded=2), now=NOW)
    prefs_text = (ROOT / "evals/fixtures/base/preferences.yaml").read_text() + "\n" + (ROOT / "evals/fixtures/mail_base/jobs.yaml").read_text()
    (w.data / "preferences.yaml").write_text(prefs_text)
    os.chmod(w.data / "preferences.yaml", 0o600)
    for key in [k for k in os.environ if k.startswith("ANTHROPIC") or k.startswith("CLAUDE_CODE_USE")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(config, "default_data_dir", lambda: w.data)
    monkeypatch.setattr(cli, "jobs_clients", lambda prefs, data: (w.gmail, w.sheets))
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(" ".join(sorted(WITH_JOBS))))
    monkeypatch.setattr(cli, "interactive", lambda: True)
    monkeypatch.setattr(cli, "backfill_now", lambda tz: NOW)
    w.claude = []

    def make_classifier(prefs, now, **kw):
        s = apps_script(w)
        w.claude.append(s)
        return s

    monkeypatch.setattr("assistant.jobs.session.make_classifier", make_classifier)
    return w


def test_cli_dry_run_prints_counts_only(cli_world):
    out = CliRunner().invoke(app, ["jobs", "backfill", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "2 month(s): 12 email(s) to read in 1 Claude session(s); 1 excluded" in out.output
    assert "1 month(s): 7 email(s)" in out.output and "no email text was read" in out.output
    assert cli_world.gmail.full_reads() == [] and cli_world.claude == [] and "Application received" not in out.output and "Company" not in out.output


def test_cli_asks_first_and_no_reads_nothing(cli_world):
    out = CliRunner().invoke(app, ["jobs", "backfill"], input="n\n")
    assert "Read 12 emails in 1 Claude sessions? [y/N]" in out.output and "Nothing was read." in out.output
    assert cli_world.gmail.full_reads() == [] and cli_world.apps() == [] and cli_world.jobs().backfilled_at is None


def test_cli_yes_runs_the_backfill(cli_world):
    out = CliRunner().invoke(app, ["jobs", "backfill", "--months", "1"], input="y\n")
    assert out.exit_code == 0, out.output
    assert "Read 7 emails in 1 Claude sessions?" in out.output and "7 email(s) read and saved in 1 Claude session(s). applications 7" in out.output
    assert "Backfill done" in out.output and "none written now" in out.output and len(cli_world.apps()) == 7
    assert CliRunner().invoke(app, ["jobs", "backfill"], input="y\n").exit_code != 0  # refused the second time


def test_cli_stop_names_the_failure_counts_saved_and_unsaved_and_ends_partial(tmp_path, monkeypatch, cli_world):
    """Fixes 2026-11-30: the stop says why, counts only saved emails as read, and the run ends partial."""
    import json

    def failing(prefs, now, **kw):
        s = apps_script(cli_world, fail_on_batch=1)
        cli_world.claude.append(s)
        return s

    monkeypatch.setattr("assistant.jobs.session.make_classifier", failing)
    out = CliRunner().invoke(app, ["jobs", "backfill", "--months", "1"], input="y\n")
    assert out.exit_code == 1
    assert "Backfill stopped: jobs_session_failed (usage_unavailable)." in out.output
    assert "7 email(s) were fetched but not saved; they're read again next time." in out.output and "7 email(s) left" in out.output
    assert "0 email(s) read and saved in 0 Claude session(s)" in out.output
    events = [json.loads(l) for p in (cli_world.data / "logs").glob("*.jsonl") for l in p.read_text().splitlines()]
    bf = [e for e in events if e.get("event") == "jobs_backfill"][-1]
    assert bf["status"] == "jobs_session_failed" and bf["error_code"] == "usage_unavailable" and bf["unsaved"] == 7 and bf["emails"] == 0
    end = [e for e in events if e.get("event") == "run_end" and e.get("flow") == "jobs.backfill"][-1]
    assert end["status"] == "partial"


def test_cli_done_backfill_ends_ok(cli_world):
    import json

    CliRunner().invoke(app, ["jobs", "backfill", "--months", "1"], input="y\n")
    events = [json.loads(l) for p in (cli_world.data / "logs").glob("*.jsonl") for l in p.read_text().splitlines()]
    assert [e for e in events if e.get("event") == "run_end" and e.get("flow") == "jobs.backfill"][-1]["status"] == "ok"


def test_cli_refuses_without_a_terminal(cli_world, monkeypatch):
    monkeypatch.setattr(cli, "interactive", lambda: False)
    out = CliRunner().invoke(app, ["jobs", "backfill"])
    assert out.exit_code != 0 and "run it in a terminal" in out.output and cli_world.gmail.calls == []


@pytest.mark.parametrize("granted", [[READONLY_SCOPE], [READONLY_SCOPE, GMAIL_SCOPE], [READONLY_SCOPE, DRIVE_FILE_SCOPE], None])
@pytest.mark.parametrize("args", [["--dry-run"], []])
def test_cli_refuses_without_both_jobs_scopes(cli_world, monkeypatch, granted, args):
    """M18 step 5 (S-31): no Gmail ID, header or text is read unless gmail.readonly and drive.file were both granted."""
    if granted is None:
        monkeypatch.setattr(cli, "google_tokens", lambda: B_NO_TOKEN)
    else:
        monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(" ".join(granted)))
    out = CliRunner().invoke(app, ["jobs", "backfill", *args], input="y\n")
    assert out.exit_code != 0 and "doesn't include Gmail and Drive access" in out.output and "Nothing was read." in out.output
    assert cli_world.gmail.calls == [] and cli_world.claude == []


def test_cli_refuses_a_wider_grant(cli_world, monkeypatch):
    monkeypatch.setattr(cli, "google_tokens", lambda: Tokens(" ".join([*sorted(WITH_JOBS), "https://www.googleapis.com/auth/gmail.modify"])))
    out = CliRunner().invoke(app, ["jobs", "backfill", "--dry-run"])
    assert out.exit_code != 0 and "refusing to start" in out.output and cli_world.gmail.calls == []


def test_cli_before_gmail_is_connected(cli_world, monkeypatch):
    monkeypatch.setattr(cli, "jobs_clients", lambda prefs, data: None)
    out = CliRunner().invoke(app, ["jobs", "backfill", "--dry-run"])
    assert out.exit_code != 0 and "aren't connected yet" in out.output


def test_months_must_be_1_or_2(cli_world):
    assert CliRunner().invoke(app, ["jobs", "backfill", "--months", "3", "--dry-run"]).exit_code != 0


def test_jobs_json_is_not_written_by_the_dry_run_even_with_no_file(tmp_path):
    w = World(tmp_path, mailbox(2), now=NOW)
    (w.data / JOBS_FILE).unlink()
    B.dry_run(w.data, w.prefs, NOW, w.gmail)
    assert not (w.data / JOBS_FILE).exists()
