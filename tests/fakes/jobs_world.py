"""A jobs test world: a data folder, a fake mailbox, a fake sheet and a scripted classifier.

The classifier stands in for the step 3 `jobs` session: it answers with results written in the test,
by Gmail ID, and runs them through the real S-29 checks, so a scripted result that breaks a rule is
dropped exactly as Claude's would be.
"""

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from assistant.integrations.sheets import Tab
from assistant.jobs.flow import JobsOutcome, JobsSessionError, run_jobs
from assistant.jobs.rules import Checked, Email, check_results
from assistant.jobs.store import JOBS_FILE, JobsState, load_jobs, save_jobs
from assistant.schemas import Preferences
from tests.fakes.gmail import FakeGmail, fixture_now, jobs_preferences, load_mailbox
from tests.fakes.sheets import SHEET_ID, FakeSheets


class Script:
    """Results by Gmail ID ({kind, company, ...} without email_id). Unknown IDs get `not_relevant`."""

    def __init__(self, results: dict[str, dict[str, Any]], tz, *, fail_on_batch: int | None = None, omit: set[str] = frozenset()):
        self.results, self.tz, self.fail_on_batch, self.omit = results, tz, fail_on_batch, omit
        self.batches: list[list[Email]] = []
        self.views: list[dict[str, Any]] = []
        self.problems: list[tuple[str, str]] = []

    async def __call__(self, batch: list[Email], view: dict[str, Any]) -> dict[str, Checked]:
        self.batches.append(batch)
        self.views.append(view)
        if self.fail_on_batch is not None and len(self.batches) == self.fail_on_batch:
            raise JobsSessionError("usage_unavailable")
        raw = {"results": [{"email_id": e.email_id, **self.results.get(e.gmail_id, {"kind": "not_relevant"})} for e in batch if e.gmail_id not in self.omit]}
        refs = {r["row_ref"] for r in view["applications"] + view["direct"]}
        valid, problems = check_results(raw, {e.email_id: e for e in batch}, refs, self.tz)
        self.problems += problems
        return valid

    def texts(self) -> list[str]:
        return [e.text for b in self.batches for e in b]


class World:
    def __init__(self, tmp: Path, mailbox: str | list[dict[str, Any]] = "mail_base", *, prefs: Preferences | None = None, sheet: FakeSheets | None = None,
                 jobs: JobsState | dict | None = None, last_read: datetime | None = None, now: datetime | None = None):
        self.data = tmp / "data"
        self.data.mkdir(mode=0o700, exist_ok=True)
        self.messages = load_mailbox(mailbox) if isinstance(mailbox, str) else mailbox
        self.ids = [m["gmail_id"] for m in self.messages]
        self.gmail = FakeGmail(self.messages)
        self.sheets = sheet or FakeSheets()
        self.prefs = prefs or jobs_preferences()
        self.now = now or fixture_now()
        state = JobsState.model_validate(jobs) if isinstance(jobs, dict) else (jobs or JobsState(spreadsheet_id=SHEET_ID, tabs={Tab.applications: 0, Tab.direct: 1}))
        if last_read is not None:
            state.last_read = last_read
        save_jobs(self.data, state)

    def run(self, results: dict[int | str, dict[str, Any]] | Script | None = None, *, now: datetime | None = None, log=None, **kw: Any) -> JobsOutcome:
        script = results if isinstance(results, Script) or callable(results) else self.script(results or {})  # any classifier
        self.last_script = script
        return asyncio.run(run_jobs(self.data, self.prefs, now or self.now, gmail=self.gmail, sheets=self.sheets, classify=script, log=log, **kw))

    def script(self, results: dict[int | str, dict[str, Any]], **kw: Any) -> Script:
        by_id = {(self.ids[k] if isinstance(k, int) else k): v for k, v in results.items()}
        return Script(by_id, self.prefs.tz, **kw)

    def jobs(self) -> JobsState:
        return load_jobs(self.data)

    def jobs_text(self) -> str:
        return (self.data / JOBS_FILE).read_text()

    def apps(self) -> list[dict[str, str]]:
        return self.sheets.rows(Tab.applications)

    def direct(self) -> list[dict[str, str]]:
        return self.sheets.rows(Tab.direct)

    def app(self, company: str) -> dict[str, str]:
        (row,) = [r for r in self.apps() if r["Company"] == company]
        return row

