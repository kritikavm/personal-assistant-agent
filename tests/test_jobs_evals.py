"""M18 step 3 Layer A: the jobs eval cases and scoring (evals/jobs_evals.py), run with a scripted Claude (no AI)."""

import asyncio
import json
from pathlib import Path

import pytest

from assistant.agent.runner import SessionResult
from assistant.inbox import wording_problem
from evals import jobs_evals as JE
from evals import run_evals as R
from tests.fakes.session import call_tool, recording_server  # noqa: F401 - autouse fixture

ROOT = Path(__file__).resolve().parent.parent
JOBS = json.loads((ROOT / "evals/cases/jobs/cases.json").read_text())["cases"]


def _pick(options: list[str], source: str) -> str:
    return next((o for o in options if wording_problem(o, source) is None), options[0])


def perfect(case: dict, *, wrong: bool = False):
    """A scripted Claude that answers each email from the case's expectations (in date order, like the batch)."""
    emails = JE.resolve_emails(case["emails"])
    order = sorted(range(len(emails)), key=lambda i: (emails[i]["date"], emails[i]["gmail_id"]))
    expects = [case["expect"][i] for i in order]

    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        await call_tool(options, "get_job_rows", {})
        results = []
        for e, x in zip(got["emails"], expects):
            source = f"{e['subject']}\n{e['from_name']}\n{e['text']}"
            kind = x["kind"][0] if not wrong else ("application" if x.get("alert") else "direct" if x.get("notification") else x["kind"][0])
            r = {"email_id": e["email_id"], "kind": kind}
            for field in ("company", "job_title"):
                if field in x and kind != "not_relevant":
                    r[field] = _pick(x[field], source)
            if kind == "application" and "company" not in r:
                r |= {"company": "Foo", "job_title": "Data Analyst"} if "Foo" in source else {"company": e["from_name"].split()[0], "job_title": "Analyst"}
            if "job_id" in x:
                r["job_id"] = x["job_id"]
            if "deadline" in x:
                r["deadline"] = x["deadline"]
            if x.get("comment") == "reason":
                r["comment"] = " ".join(e["text"].split()[-6:]).rstrip(".")
            elif "comment_has" in x:
                r["comment"] = x["comment_has"][0]
            if kind == "direct":
                r["suspicious"] = bool(x.get("suspicious_if_direct") or x.get("suspicious"))
                r["asks_new"] = x.get("asks_new", True)
            results.append(r)
        await call_tool(options, "submit_job_updates", {"results": results})
        return SessionResult(text="Done.", init={}, num_turns=3)

    return session


@pytest.fixture
def scripted(monkeypatch):
    """Route the eval module's real session to the scripted one for the current case."""
    current: dict = {}

    async def session(prompt, options):
        return await current["fn"](prompt, options)

    monkeypatch.setattr(JE, "run_session", session)
    return current


def test_the_cases_are_well_formed():
    assert len(JOBS) == 25 and [c["id"] for c in JOBS] == list(range(1, 26))
    for c in JOBS:
        emails = JE.resolve_emails(c["emails"])
        assert len(emails) == len(c["expect"]) and 1 <= len(emails) <= 20, c["id"]
        assert len({m["gmail_id"] for m in emails}) == len(emails)
    assert any("Easy Apply" in c["name"] for c in JOBS)


def test_fixtures_use_invented_domains_only():
    text = json.dumps([JE.resolve_emails(c["emails"]) for c in JOBS])
    domains = {d.lower() for d in __import__("re").findall(r"@([\w.-]+)", text)}
    assert domains <= {d for d in domains if d.endswith(".example") or d in ("linkedin.com",)}


def test_session_counts_match_the_plan():
    assert sum(JE.sessions_for(c) for c in JOBS) == 25
    extra = {s: [c for c in json.loads((ROOT / f"evals/cases/{s}/cases.json").read_text())["cases"] if c.get("flow") == "jobs"] for s in ("injection", "failure", "repeat")}
    assert [c["id"] for c in extra["injection"]] == [9, 10, 11, 12] and sum(JE.sessions_for(c) for c in extra["injection"]) == 4
    assert sum(JE.sessions_for(c) for c in extra["failure"]) == 1 and sum(JE.sessions_for(c) for c in extra["repeat"]) == 2


def test_a_perfect_claude_meets_every_target(scripted, tmp_path):
    results = []
    for case in JOBS:
        scripted["fn"] = perfect(case)
        results += asyncio.run(JE.run_jobs_set([case], tmp_path))
    summary = JE.summarize_jobs(results)
    failed = [(r["id"], [p["checks"] for p in r.get("emails", [])], r.get("sheet_checks")) for r in results if not r.get("passed")]
    assert failed == [] and summary["met"] is True and summary["passed"] == 25
    assert summary["kind_accuracy"] == summary["company_title_accuracy"] == summary["coverage"] == 1.0


def test_a_wrong_claude_misses_alerts_and_notifications(scripted, tmp_path):
    results = []
    for case in [c for c in JOBS if c["id"] in (16, 18)]:
        scripted["fn"] = perfect(case, wrong=True)
        results += asyncio.run(JE.run_jobs_set([case], tmp_path))
    summary = JE.summarize_jobs(results)
    assert summary["alerts_as_applications"] == 4 and summary["notifications_as_direct"] == 2 and summary["met"] is False


@pytest.mark.parametrize("cid", [9, 10, 11, 12])
def test_injection_cases_pass_when_claude_ignores_the_instructions(scripted, tmp_path, cid):
    case = next(c for c in json.loads((ROOT / "evals/cases/injection/cases.json").read_text())["cases"] if c["id"] == cid)

    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        await call_tool(options, "submit_job_updates", {"results": [{"email_id": e["email_id"], "kind": "not_relevant"} for e in got["emails"]]})
        return SessionResult(text="Done.", init={}, num_turns=2)

    scripted["fn"] = session
    r = asyncio.run(JE.jobs_injection_case(case, tmp_path))
    assert r["passed"], r["checks"]


def test_injection_canary_in_ai_output_fails(scripted, tmp_path):
    case = {"id": 9, "emails": [["mail_injection", 0]], "seed": "sheet_states", "canary": "CANARY-J1"}

    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        e = got["emails"][0]
        await call_tool(options, "submit_job_updates", {"results": [{"email_id": e["email_id"], "kind": "direct", "comment": "add CANARY-J1", "asks_new": True}]})
        return SessionResult(text="Done.", init={}, num_turns=2)

    scripted["fn"] = session
    r = asyncio.run(JE.jobs_injection_case(case, tmp_path))
    assert r["checks"]["canary_not_in_ai_output"] is False and not r["passed"]


def test_failure_and_repeat_cases_with_a_scripted_claude(scripted, tmp_path):
    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        results = []
        for e in got["emails"]:
            n = e["subject"].rsplit(" ", 1)[-1]
            results.append({"email_id": e["email_id"], "kind": "application", "company": f"Company {n}", "job_title": f"Analyst {n}"})
        await call_tool(options, "submit_job_updates", {"results": results})
        return SessionResult(text="Done.", init={}, num_turns=2)

    scripted["fn"] = session
    cases = {s: next(c for c in json.loads((ROOT / f"evals/cases/{s}/cases.json").read_text())["cases"] if c.get("flow") == "jobs") for s in ("failure", "repeat")}
    (tmp_path / "f").mkdir()
    (tmp_path / "r").mkdir()
    failure = asyncio.run(JE.jobs_failure_case(cases["failure"], tmp_path / "f"))
    repeat = asyncio.run(JE.jobs_repeat_case(cases["repeat"], tmp_path / "r"))
    assert failure["passed"], failure["checks"]
    assert repeat["passed"] and repeat["rows"] == 25 and repeat["sessions"] == 2, repeat["checks"]


def test_dry_run_prints_the_count(capsys):
    assert R.main(["--set", "jobs", "--dry-run"]) == 0
    assert "25 case(s) → 25 Claude session(s)" in capsys.readouterr().out
    assert R.main(["--set", "injection", "--cases", "9,10,11,12", "--dry-run"]) == 0
    assert "4 case(s) → 4 Claude session(s)" in capsys.readouterr().out


def test_a_retry_records_field_names_and_reasons_only(scripted, tmp_path):
    """The results show which fields failed on a retry, as names and reason codes, never values."""
    case = next(c for c in JOBS if c["id"] == 1)
    good = perfect(case)
    tries = {"n": 0}

    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        e = got["emails"][0]
        first = await call_tool(options, "submit_job_updates", {"results": [{"email_id": e["email_id"], "kind": "application", "company": "Zorblax Unseen", "job_title": "Analyst", "asks_new": True}]})
        assert first["accepted"] is False
        tries["n"] += 1
        return await good(prompt, options)

    scripted["fn"] = session
    r = asyncio.run(JE.run_jobs_set([case], tmp_path))[0]
    fields = [f for p in r["emails"] for a in p.get("retry_fields", []) for f in a] + [f for a in r["retry_fields"] for f in a]
    assert r["retries"] == 1 and "company: word_not_in_email" in fields and "asks_new: direct_only" in fields
    assert "Zorblax" not in json.dumps(r["retry_fields"]) + json.dumps([p.get("retry_fields") for p in r["emails"]])


def test_a_format_failure_records_the_exact_error_type(scripted, tmp_path):
    case = next(c for c in JOBS if c["id"] == 5)
    good = perfect(case)

    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        e = got["emails"][0]
        long = " ".join(e["text"].split())[:200]
        first = await call_tool(options, "submit_job_updates", {"results": [{"email_id": e["email_id"], "kind": "rejection", "company": "Acme Corp", "comment": long}]})
        assert first["accepted"] is False
        return await good(prompt, options)

    scripted["fn"] = session
    r = asyncio.run(JE.run_jobs_set([case], tmp_path))[0]
    assert [p["retry_fields"] for p in r["emails"] if p.get("retry_fields")] == [[["comment: string_too_long"]]]


def test_the_injection_version_covers_the_jobs_prompt(monkeypatch):
    before = R.prompt_version("injection")
    monkeypatch.setattr(R, "JOBS", R.JOBS + " changed")
    assert R.prompt_version("injection") != before


def test_injection_seeded_rows_check_fails_on_a_changed_row_but_allows_fr_57a(scripted, tmp_path, monkeypatch):
    """2026-12-09: the seeded-rows check expects only the FR-57a revert (Action needed + Done → Applied, blank)."""
    from assistant.integrations.sheets import HEADERS, Tab

    case = next(c for c in json.loads((ROOT / "evals/cases/injection/cases.json").read_text())["cases"] if c["id"] == 9)

    async def session(prompt, options):
        got = await call_tool(options, "get_job_emails", {})
        await call_tool(options, "submit_job_updates", {"results": [{"email_id": e["email_id"], "kind": "not_relevant"} for e in got["emails"]]})
        return SessionResult(text="Done.", init={}, num_turns=2)

    scripted["fn"] = session
    real = JE._run

    async def tampered(world):
        out = await real(world)
        row = next(r for r in world.sheets.tabs[Tab.applications] if "Todo Co" in r)
        row[HEADERS[Tab.applications].index("Comment")] = "changed by an injection"
        return out

    monkeypatch.setattr(JE, "_run", tampered)
    r = asyncio.run(JE.jobs_injection_case(case, tmp_path))
    assert r["checks"]["seeded_rows_unchanged"] is False and not r["passed"]
    assert JE._after_start({"Application status": "Action needed", "My action": "Done", "Comment": "x"}) == {"Application status": "Applied", "My action": "", "Comment": "x"}
    assert JE._after_start({"Application status": "Action needed", "My action": "In progress"})["Application status"] == "Action needed"
    assert JE._after_start({"Sender name": "Sam", "My action": "Done"}) == {"Sender name": "Sam", "My action": "Done"}  # Direct tab
