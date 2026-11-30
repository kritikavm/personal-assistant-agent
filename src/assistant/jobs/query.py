"""The Gmail search (FR-47) and the header check behind it (FR-48, S-27). Pure functions.

Excluded senders are excluded twice: in the search string, and again on each message's headers before
its text is ever requested. The header check is the guarantee; Gmail's own `-from:` matching (and
whether it drops subdomains) isn't relied on.
"""

from datetime import datetime, timedelta
from enum import StrEnum

from assistant.integrations.gmail import MessageHeaders
from assistant.schemas import JobsPrefs, normalize_domain

BASE = "category:primary -in:sent -in:drafts -in:spam -in:trash"  # Primary only (changed 2026-11-30: no job email in Updates)
OVERLAP = timedelta(hours=1)  # FR-59
FIRST_WINDOW = timedelta(days=1)  # no successful read yet and no backfill: read the last day (build choice, step 2)
# Backfill dry run only, for information (Q4, decided 2026-11-25: a fixed list, not a preference).
INFO_WORDS = ("applied", "application", "interview", "recruiter", "position", "role", "resume", "opportunity")


def window_start(last_read: datetime | None, now: datetime) -> datetime:
    """FR-59: the last successful read minus 1 hour."""
    return (last_read - OVERLAP) if last_read is not None else now - FIRST_WINDOW


def build_query(prefs: JobsPrefs, after: datetime) -> str:
    """FR-47. Domains and phrases are validated in preferences (no quotes, brackets or spaces in domains)."""
    parts = [BASE, f"after:{int(after.timestamp())}"]
    parts += [f"-from:{d}" for d in prefs.exclude.sender_domains]
    parts += [f'-subject:"{p}"' for p in prefs.exclude.subject_phrases]
    return " ".join(parts)


def query_with_words(prefs: JobsPrefs, after: datetime) -> str:
    """The dry run's information count only (Q4). Never used to read mail."""
    return build_query(prefs, after) + " {" + " ".join(INFO_WORDS) + "}"


def domain_matches(domain: str, listed: str) -> bool:
    """`domain` is `listed` or a subdomain of it, at a label boundary (any case, trailing dot ignored)."""
    d, l = normalize_domain(domain), normalize_domain(listed)
    return bool(d) and bool(l) and (d == l or d.endswith("." + l))


def in_domains(domain: str, domains: list[str]) -> bool:
    return any(domain_matches(domain, listed) for listed in domains)


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def subject_excluded(subject: str, phrases: list[str]) -> bool:
    folded = _fold(subject)
    return any(_fold(p) in folded for p in phrases)


class Excluded(StrEnum):
    domain = "domain"
    subject = "subject"
    no_sender = "no_sender"  # a From header with no usable address: never read (fail closed)


def header_check(h: MessageHeaders, prefs: JobsPrefs) -> Excluded | None:
    """FR-48: None if the message may be read in full."""
    if not h.from_domain:
        return Excluded.no_sender
    if in_domains(h.from_domain, prefs.exclude.sender_domains):
        return Excluded.domain
    if subject_excluded(h.subject, prefs.exclude.subject_phrases):
        return Excluded.subject
    return None


def is_alert_sender(h: MessageHeaders, prefs: JobsPrefs) -> bool:
    """FR-50a: an address listed exactly, or a listed domain (and its subdomains)."""
    for s in prefs.alert_senders:
        if ("@" in s and h.from_address == s) or ("@" not in s and domain_matches(h.from_domain, s)):
            return True
    return False


def is_platform_sender(h: MessageHeaders, prefs: JobsPrefs) -> bool:
    """FR-50a: never a direct email (applications from a platform still count)."""
    return in_domains(h.from_domain, prefs.platform_domains)
