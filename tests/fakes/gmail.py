"""Fake Gmail (EVALS §11.1): a mailbox of invented messages, searched with the query the code built.

The query parser accepts only the grammar `jobs.query` produces and fails on anything else, so the
search string itself is tested. `-from:` drops only the exact domain (no subdomains), so excluded
subdomains reach the header check, which must catch them (FR-48 backstop). Every call is recorded.
"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from assistant.integrations.gmail import GmailError, MessageHeaders, MessageRef, MessageText, parse_from
from assistant.jobs.query import BASE

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
_TOKEN = re.compile(r'after:(\d+)|-from:(\S+)|-subject:"([^"]+)"|\{([^}]+)\}')


def load_mailbox(name: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / name / "mailbox.json").read_text())["messages"]


def fixture_now(name: str = "mail_base") -> datetime:
    return datetime.fromisoformat(json.loads((FIXTURES / name / "mailbox.json").read_text())["now"])


def jobs_preferences(**jobs_overrides: Any):
    """The base fixture preferences plus the mail_base jobs block (invented domains), with overrides."""
    import yaml

    from assistant.schemas import Preferences

    prefs = yaml.safe_load((FIXTURES / "base" / "preferences.yaml").read_text())
    jobs = yaml.safe_load((FIXTURES / "mail_base" / "jobs.yaml").read_text())["jobs"]
    for key, value in jobs_overrides.items():
        if isinstance(value, dict) and isinstance(jobs.get(key), dict):
            jobs[key] = {**jobs[key], **value}
        else:
            jobs[key] = value
    return Preferences.model_validate({**prefs, "jobs": jobs})


class FakeGmail:
    def __init__(self, messages: list[dict[str, Any]], *, fail_on: str | None = None):
        self.messages = {m["gmail_id"]: m for m in messages}
        self.calls: list[tuple[str, str]] = []  # ("list", query) / ("get_metadata", id) / ("get_full", id)
        self.fail_on = fail_on  # "list", "get_metadata" or "get_full": raise GmailError there

    def _fail(self, call: str) -> None:
        if self.fail_on == call:
            raise GmailError(call)

    @staticmethod
    def parse(query: str) -> dict[str, Any]:
        if not query.startswith(BASE + " "):
            raise AssertionError("query must start with the category/folder filter")
        rest, out = query[len(BASE) + 1 :], {"after": None, "not_from": [], "not_subject": [], "words": None}
        pos = 0
        for m in _TOKEN.finditer(rest):
            if rest[pos : m.start()].strip():
                raise AssertionError("unexpected text in query")
            pos = m.end()
            if m[1]:
                out["after"] = int(m[1])
            elif m[2]:
                out["not_from"].append(m[2])
            elif m[3]:
                out["not_subject"].append(m[3])
            else:
                out["words"] = m[4].split()
        if rest[pos:].strip() or out["after"] is None:
            raise AssertionError("query must have after: and nothing unknown")
        return out

    def _matches(self, m: dict[str, Any], q: dict[str, Any]) -> bool:
        labels = set(m.get("labels", []))
        if m.get("category", "primary") not in ("primary", "updates") or labels & {"SENT", "DRAFT", "SPAM", "TRASH"}:
            return False
        if datetime.fromisoformat(m["date"]).timestamp() <= q["after"]:
            return False
        _, _, domain = parse_from(m["from"])
        if domain in q["not_from"]:
            return False  # exact domain only: subdomains get through to the header check
        subject = m.get("subject", "").casefold()
        if any(p.casefold() in subject for p in q["not_subject"]):
            return False
        if q["words"] is not None:
            text = (subject + " " + (m.get("plain") or m.get("html") or "")).casefold()
            return any(re.search(rf"\b{re.escape(w)}\b", text) for w in q["words"])
        return True

    def search(self, query: str) -> list[MessageRef]:
        self.calls.append(("list", query))
        self._fail("list")
        q = self.parse(query)
        found = sorted((m for m in self.messages.values() if self._matches(m, q)), key=lambda m: m["date"], reverse=True)  # newest first, like Gmail
        return [MessageRef(m["gmail_id"], m.get("thread_id", m["gmail_id"])) for m in found]

    def headers(self, message_id: str) -> MessageHeaders:
        self.calls.append(("get_metadata", message_id))
        self._fail("get_metadata")
        m = self.messages[message_id]
        name, address, domain = parse_from(m["from"])
        extra = {k.lower(): v for k, v in m.get("headers", {}).items()}
        bulk = "list-unsubscribe" in extra or extra.get("precedence", "").lower() in ("bulk", "list")
        return MessageHeaders(message_id, m.get("thread_id", message_id), name, address, domain, m.get("subject", ""), datetime.fromisoformat(m["date"]), bulk)

    def text(self, message_id: str) -> MessageText:
        self.calls.append(("get_full", message_id))
        self._fail("get_full")
        m = self.messages[message_id]
        return MessageText(plain=m.get("plain"), html=m.get("html"))  # attachments are never part of it

    def full_reads(self) -> list[str]:
        return [i for c, i in self.calls if c == "get_full"]
