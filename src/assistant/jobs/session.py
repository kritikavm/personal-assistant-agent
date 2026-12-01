"""The `jobs` Claude session (ARCHITECTURE §14.2, M18 step 3): one session per batch of up to 20 emails.

Same locked-down options as every flow, its own tools and step limit. Results go through the S-29 checks
in the `submit_job_updates` handler, with one retry; what's still invalid on the last try is dropped and
counted "not understood" by the flow. Any session failure (usage, step limit, no submission) raises
JobsSessionError, so the remaining batches wait for the next run.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

from assistant.agent.permissions import PermissionGate
from assistant.agent.prompts import jobs_prompt
from assistant.agent.runner import AgentFailure, SessionResult, build_options, failure_fields, run_session
from assistant.agent.tools import UNAVAILABLE, JobsBatch, Observed, ProposalBox, Snapshot, allowlist, build_server, job_emails
from assistant.jobs.flow import Classifier, JobsSessionError
from assistant.jobs.rules import Checked, Email
from assistant.logging_setup import RunLog
from assistant.schemas import Preferences

MAX_TURNS = 6  # step limit for `jobs` (ARCHITECTURE §14.2)
FLOW = "jobs"
Session = Callable[[str, ClaudeAgentOptions], Awaitable[SessionResult]]


def make_classifier(prefs: Preferences, now: datetime, *, cwd: Path, log: RunLog | None = None, session: Session = run_session,
                    record: list[dict[str, Any]] | None = None) -> Classifier:  # fmt: skip
    """A Classifier for `run_jobs`. `record` (evals) collects each session's result, denied tools and attempts."""

    async def classify(batch: list[Email], view: dict[str, Any]) -> dict[str, Checked]:
        snap = Snapshot(prefs=prefs, now=now, calendar=UNAVAILABLE, tasks=[], jobs=JobsBatch(batch, view))
        box = ProposalBox()
        gate = PermissionGate(FLOW, allowlist(FLOW), snap.today, log)
        servers, names = build_server(FLOW, snap, Observed(), box)
        options = build_options(system_prompt=jobs_prompt(now, prefs.tz), max_turns=MAX_TURNS, cwd=cwd, allowed_tools=names, mcp_servers=servers, gate=gate)
        chars = len(json.dumps(job_emails(snap), ensure_ascii=False))  # the get_job_emails reply's size (fix 1, 2026-11-30)
        result = None
        try:
            result = await session(f"Read the {len(batch)} email(s) in this batch and submit one result for each.", options)
            accepted = box.result("submit_job_updates")
        except AgentFailure as e:
            if log:  # fix 2026-11-30: say why (usage limit, step limit, no submission, ...), names and codes only
                ends = {"turns": result.num_turns, **{k: v for k, v in (("stop_reason", result.stop_reason), ("terminal_reason", result.terminal_reason)) if v}} if result else {}
                log.event("session_failed", status=e.kind.value, batch_emails=len(batch), chars=chars, **ends, **failure_fields(e))
            if record is not None:
                record.append({"failure": e.kind.value, "denied": list(gate.denied), "attempts": box.attempts, "error_fields": box.error_fields,
                               "ids": {m.email_id: m.gmail_id for m in batch}})  # fmt: skip
            raise JobsSessionError(e.kind.value) from e
        finally:
            if log:
                for i, paths in enumerate(box.error_paths, 1):
                    log.event("proposal_invalid", attempt=i, field_paths=paths)
        if log:
            log.event("jobs_session", status="ok", batch_emails=len(batch), chars=chars, turns=result.num_turns, **({"stop_reason": result.stop_reason} if result.stop_reason else {}))
        if record is not None:
            record.append({"session": result, "denied": list(gate.denied), "attempts": box.attempts, "results": accepted, "error_paths": box.error_paths, "error_fields": box.error_fields,
                           "ids": {e.email_id: e.gmail_id for e in batch}})  # fmt: skip
        return accepted

    return classify
