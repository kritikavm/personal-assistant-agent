"""Gmail, read-only (M18, PRD FR-47–FR-49, S-25).

Step 2 (2026-11-25): the interface, the data it returns and the From-header parser. The real client
(`users.messages.list` and `users.messages.get` only, `gmail.readonly`) is added in step 7. No other
Gmail method may ever appear in this module or be used outside it (codebase test, S-25).
"""

from dataclasses import dataclass
from datetime import datetime
from email.utils import getaddresses
from typing import Protocol, runtime_checkable

from assistant.schemas import normalize_domain

# The only headers ever requested (FR-48): `format=metadata` with this fixed list.
METADATA_HEADERS = ("From", "Subject", "Date", "List-Unsubscribe", "Precedence")


@dataclass(frozen=True)
class MessageRef:
    """One search hit: IDs only (`users.messages.list`)."""

    message_id: str
    thread_id: str


@dataclass(frozen=True)
class MessageHeaders:
    """FR-48: just enough to run the header check and fill the sheet's sender, subject and date."""

    message_id: str
    thread_id: str
    from_name: str
    from_address: str  # lowercased; used for the job-alert rule only, never stored or logged
    from_domain: str  # normalized (lowercase, no trailing dot)
    subject: str
    date: datetime
    bulk: bool  # List-Unsubscribe present or Precedence: bulk/list (a hint for suspicious, Q5)


@dataclass(frozen=True)
class MessageText:
    """FR-49: the `text/plain` and `text/html` body parts only. Attachments are never fetched."""

    plain: str | None = None
    html: str | None = None


class GmailError(Exception):
    """Gmail couldn't be read. Nothing is written for the run and the window doesn't move (FR-62)."""


@runtime_checkable
class GmailClient(Protocol):
    def search(self, query: str) -> list[MessageRef]:
        """`users.messages.list` with `q=query`, all pages. IDs only."""
        ...

    def headers(self, message_id: str) -> MessageHeaders:
        """`users.messages.get`, `format=metadata`, METADATA_HEADERS only."""
        ...

    def text(self, message_id: str) -> MessageText:
        """`users.messages.get`, `format=full` with a fields mask: text parts' `body.data` only."""
        ...


def parse_from(header: str) -> tuple[str, str, str]:
    """A From header → (display name, lowercased address, normalized domain). Unparseable → ("", "", "").

    Only the first address counts. A display name that looks like an address isn't trusted as the
    sender: the domain always comes from the address itself.
    """
    pairs = getaddresses([header or ""])
    if not pairs:
        return "", "", ""
    name, address = pairs[0]
    address = address.strip().lower()
    if address.count("@") != 1:
        return " ".join(name.split()), "", ""
    domain = normalize_domain(address.rsplit("@", 1)[1])
    return " ".join(name.split()), address, domain
