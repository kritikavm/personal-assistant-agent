"""Gmail, read-only (M18, PRD FR-47–FR-49, S-25).

Step 2 (2026-11-25): the interface, the data it returns and the From-header parser. Step 7
(2026-11-30): the real client, `GoogleGmailClient` (ARCHITECTURE §14.13): `users.messages.list` and
`users.messages.get` only, `gmail.readonly`, `userId="me"`. No other Gmail method may ever appear in
this module or be used outside it (codebase test, S-25). Email text is returned to the caller only:
never logged, never written.
"""

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, Protocol, runtime_checkable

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


# --- The real client (step 7) ----------------------------------------------------------------------------

PAGE = 500  # messages.list maxResults
LIST_FIELDS = "messages(id,threadId),nextPageToken"
METADATA_FIELDS = "id,threadId,internalDate,payload/headers"
_PART = "mimeType,filename,headers(name,value),body(data,attachmentId)"
# format=full, text parts only, four levels of nesting; the top level gets no headers (they're the message's).
FULL_FIELDS = f"payload(mimeType,filename,body(data,attachmentId),parts({_PART},parts({_PART},parts({_PART},parts({_PART})))))"
TEXT_TYPES = ("text/plain", "text/html")


def _decode_header(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - a malformed encoded word: keep the raw text
        return value


def _date(value: str, internal_ms: str | None) -> datetime:
    try:
        d = parsedate_to_datetime(value)
        if d is not None and d.tzinfo is not None:
            return d
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return datetime.fromtimestamp(int(internal_ms or "") / 1000, UTC)
    except ValueError:
        return datetime.fromtimestamp(0, UTC)


def _charset(part: dict[str, Any]) -> str | None:
    for h in part.get("headers") or []:
        if str(h.get("name", "")).lower() == "content-type":
            m = Message()
            m["Content-Type"] = str(h.get("value", ""))
            return m.get_content_charset()
    return None


def _body_text(part: dict[str, Any]) -> str | None:
    data = (part.get("body") or {}).get("data")
    if not data:
        return None
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    charset = _charset(part)
    if charset:
        try:
            return raw.decode(charset, errors="replace")
        except LookupError:
            pass
    return raw.decode("cp1252", errors="replace")


def _text_parts(payload: dict[str, Any]) -> MessageText:
    """The first text/plain and text/html parts that aren't attachments (no filename, no attachmentId)."""
    found: dict[str, str] = {}

    def walk(part: dict[str, Any]) -> None:
        mime = str(part.get("mimeType", "")).lower()
        body = part.get("body") or {}
        if mime in TEXT_TYPES and mime not in found and not part.get("filename") and not body.get("attachmentId"):
            text = _body_text(part)
            if text is not None:
                found[mime] = text
        for child in part.get("parts") or []:
            walk(child)

    walk(payload or {})
    return MessageText(plain=found.get("text/plain"), html=found.get("text/html"))


def _default_build(credentials: Any) -> Any:
    from googleapiclient.discovery import build

    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


class GoogleGmailClient:
    """The real read-only client (S-25). Built on first use; every failure becomes GmailError."""

    RETRIES = 2

    def __init__(self, credentials: Callable[[], Any], build: Callable[[Any], Any] | None = None):
        self.credentials, self.build = credentials, build
        self._service = None

    def _messages(self) -> Any:
        if self._service is None:
            creds = self.credentials()
            if creds is None:  # no Keychain login: never let Google's library look for another one
                raise GmailError("not_connected")
            self._service = (self.build or _default_build)(creds)  # looked up at call time (tests block it)
        return self._service.users().messages()

    def _run(self, make: Callable[[], Any]) -> dict[str, Any]:
        try:
            return make().execute(num_retries=self.RETRIES)
        except GmailError:
            raise
        except Exception as e:  # noqa: BLE001 - HttpError, transport, login: one error type for the caller
            raise GmailError(e.__class__.__name__) from None

    def search(self, query: str) -> list[MessageRef]:
        refs: list[MessageRef] = []
        token: str | None = None
        while True:
            page = self._run(lambda: self._messages().list(userId="me", q=query, maxResults=PAGE, pageToken=token, includeSpamTrash=False, fields=LIST_FIELDS))
            refs += [MessageRef(m["id"], m["threadId"]) for m in page.get("messages") or []]
            token = page.get("nextPageToken")
            if not token:
                return refs

    def headers(self, message_id: str) -> MessageHeaders:
        msg = self._run(lambda: self._messages().get(userId="me", id=message_id, format="metadata", metadataHeaders=list(METADATA_HEADERS), fields=METADATA_FIELDS))
        heads: dict[str, str] = {}
        for h in (msg.get("payload") or {}).get("headers") or []:
            name = str(h.get("name", ""))
            if name.lower() in {m.lower() for m in METADATA_HEADERS} and name.lower() not in heads:
                heads[name.lower()] = str(h.get("value", ""))
        from_name, address, domain = parse_from(_decode_header(heads.get("from", "")))
        bulk = bool(heads.get("list-unsubscribe", "").strip()) or heads.get("precedence", "").strip().lower() in ("bulk", "list")
        return MessageHeaders(
            message_id=msg.get("id", message_id), thread_id=msg.get("threadId", ""), from_name=from_name, from_address=address, from_domain=domain,
            subject=" ".join(_decode_header(heads.get("subject", "")).split()), date=_date(heads.get("date", ""), msg.get("internalDate")), bulk=bulk,
        )  # fmt: skip

    def text(self, message_id: str) -> MessageText:
        msg = self._run(lambda: self._messages().get(userId="me", id=message_id, format="full", fields=FULL_FIELDS))
        return _text_parts(msg.get("payload") or {})

    def reachable(self, query: str) -> bool:
        """`doctor` only: one list call that asks for the size estimate only (no message IDs). Raises GmailError."""
        self._run(lambda: self._messages().list(userId="me", q=query, maxResults=1, includeSpamTrash=False, fields="resultSizeEstimate"))
        return True
