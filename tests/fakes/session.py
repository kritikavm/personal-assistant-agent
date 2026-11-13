"""Scripted Claudes for `run` and `ask` sessions, and an in-process tool server they can call (Layer A, no AI)."""

import json
import re
from datetime import date, timedelta

import jsonschema
import pytest

from assistant.agent import tools as T
from assistant.agent.runner import SessionResult


@pytest.fixture(autouse=True)
def recording_server(monkeypatch):
    """Replace the in-process MCP server with one the fake session can call directly."""
    monkeypatch.setattr(T, "create_sdk_mcp_server", lambda name, tools: {"type": "sdk", "name": name, "tools": {t.name: t for t in tools}})


async def call_tool(options, name, args, replies: list | None = None):
    """One tool call the way the SDK makes it: permission hook, then the JSON schema, then the handler."""
    tools = options.mcp_servers["pa"]["tools"]
    hook = options.hooks["PreToolUse"][0].hooks[0]
    decision = (await hook({"tool_name": T.qualified(name), "tool_input": args}, "id", {}))["hookSpecificOutput"]
    assert decision["permissionDecision"] == "allow", name
    args = decision.get("updatedInput", args)
    try:
        jsonschema.validate(args, tools[name].input_schema)
    except jsonschema.ValidationError:
        return None
    out = json.loads((await tools[name].handler(args))["content"][0]["text"])
    if replies is not None:
        replies.append(out)
    return out


class Asker:
    """Plays Claude in an `ask` session: scripted (tool, args) calls in order, e.g. reads, changes, then answers."""

    def __init__(self, *calls, fail: Exception | None = None):
        self.calls, self.fail = calls, fail
        self.replies: list[dict] = []

    async def __call__(self, prompt, options):
        self.prompt, self.options = prompt, options
        if self.fail:
            raise self.fail
        for name, args in self.calls:
            await call_tool(options, name, args, self.replies)
        return SessionResult(text="Done.", init={}, num_turns=len(self.calls) + 1)


class Claude:
    """Plays Claude in a `run` session: the read calls, then each scripted submit_daily_plan.

    A submission may be a function of the replies so far (e.g. to answer every new inbox line).

    Every call goes through the permission hook, and arguments that break a tool's JSON schema are
    rejected before the handler, like the SDK. `fail` raises instead (usage, step limit, …).
    """

    def __init__(self, *submissions, reads=True, fail: Exception | None = None):
        self.submissions, self.reads, self.fail = submissions, reads, fail
        self.replies: list[dict] = []
        self.prompt = None

    async def __call__(self, prompt, options):
        self.prompt, self.options = prompt, options
        if self.fail:
            raise self.fail
        tools = options.mcp_servers["pa"]["tools"]
        hook = options.hooks["PreToolUse"][0].hooks[0]

        async def call(name, args):
            decision = (await hook({"tool_name": T.qualified(name), "tool_input": args}, "id", {}))["hookSpecificOutput"]
            assert decision["permissionDecision"] == "allow", name
            args = decision.get("updatedInput", args)
            try:
                jsonschema.validate(args, tools[name].input_schema)
            except jsonschema.ValidationError:
                return None
            out = json.loads((await tools[name].handler(args))["content"][0]["text"])
            self.replies.append(out)
            return out

        if self.reads:
            today = re.search(r"\d{4}-\d{2}-\d{2}", prompt)[0]
            end = (date.fromisoformat(today) + timedelta(days=7)).isoformat()
            for name, args in [
                ("get_preferences", {}),
                ("get_tasks", {}),
                ("get_calendar_events", {"start_date": today, "end_date": end}),
                ("get_default_reminders", {}),  # Phase 1 `run`
                ("get_inbox", {}),  # M17 `run_m17`
                ("find_free_time", {"date": today}),
            ]:
                if name in tools:
                    await call(name, args)
        for sub in self.submissions:
            await call("submit_daily_plan", sub(self.replies) if callable(sub) else sub)
        return SessionResult(text="Done.", init={}, num_turns=3)
