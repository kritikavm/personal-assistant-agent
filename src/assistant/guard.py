"""Startup guard (ARCHITECTURE §2, §8; SECURITY §3).

Runs before any AI call: lock → billing check → preferences → calendar scope
check. Refuses to start when billing or calendar safety is at risk. No Google
token is not an error: the calendar is treated as unavailable (FR-22).
"""

import fcntl
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from assistant import config
from assistant.config import FILE_MODE
from assistant.schemas import Preferences

LOCK_FILE = ".run.lock"

# --- Single-run lock ------------------------------------------------------------------


class RunLockedError(Exception):
    def __init__(self) -> None:
        super().__init__("another run is in progress")


@contextmanager
def run_lock(data_dir: Path) -> Iterator[None]:
    """Hold an exclusive `fcntl` lock on `data/.run.lock`, or fail at once.

    The OS releases the lock if the process dies, so a crash never leaves a
    stale lock. The file itself stays; only the lock on it matters.
    """
    fd = os.open(data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunLockedError() from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# --- Billing check (S-7, S-8) ------------------------------------------------------------

# Any of these lets the SDK use billable access instead of my subscription (SECURITY §3).
BILLING_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


class BillingCredentialError(Exception):
    """A billing variable is set. Names the variables, never their values."""

    def __init__(self, names: list[str]):
        self.names = names
        super().__init__(
            f"refusing to start: {', '.join(names)} {'is' if len(names) == 1 else 'are'} set. "
            "This agent runs only on the Claude subscription; unset "
            f"{'it' if len(names) == 1 else 'them'} and try again."
        )


def billing_variables(env: Mapping[str, str]) -> list[str]:
    """The billing variables present in `env`, even if empty."""
    return [name for name in BILLING_VARS if name in env]


def check_billing(env: Mapping[str, str]) -> None:
    names = billing_variables(env)
    if names:
        raise BillingCredentialError(names)


def sdk_env(env: Mapping[str, str]) -> dict[str, str]:
    """The environment for the Agent SDK, with every billing variable removed (backstop)."""
    return {k: v for k, v in env.items() if k not in BILLING_VARS}


# --- Google scope check (S-1, S-2, S-31) ---------------------------------------------------

READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"  # M18: messages.list/get only
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"  # M18: only the files this app creates (the job sheet)
JOBS_SCOPES = frozenset({GMAIL_SCOPE, DRIVE_FILE_SCOPE})
CALENDAR_ONLY = frozenset({READONLY_SCOPE})
WITH_JOBS = CALENDAR_ONLY | JOBS_SCOPES  # never anything beyond these three (CLAUDE.md rule 1)


def jobs_configured(prefs: Preferences | None) -> bool:
    """A `jobs:` block is in preferences.yaml (on or off). Then the login asks for, and the guard allows,
    the two jobs scopes as well (M18 step 5, PRD §13 FR-46; decided 2026-11-29). Without it: calendar only."""
    return prefs is not None and "jobs" in prefs.model_fields_set


def allowed_scopes(prefs: Preferences | None) -> frozenset[str]:
    return WITH_JOBS if jobs_configured(prefs) else CALENDAR_ONLY


def login_scopes(prefs: Preferences | None, calendar_only: bool = False) -> list[str]:
    """What `assistant auth google` asks Google for, in a fixed order (calendar first)."""
    wanted = CALENDAR_ONLY if calendar_only else allowed_scopes(prefs)
    return [READONLY_SCOPE] + sorted(wanted - CALENDAR_ONLY)


def short_scope(scope: str) -> str:
    """`calendar.events.readonly`, `gmail.readonly`, `drive.file` (scope names only, for output)."""
    return scope.removeprefix("https://www.googleapis.com/auth/")


class TokenInfoSource(Protocol):
    def tokeninfo(self) -> dict[str, Any] | None:
        """Google's tokeninfo response for the stored token, or None if there's no token."""
        ...


class NoGoogleToken:
    """No Google token: the calendar is "not connected" (used by tests and before `auth google`)."""

    def tokeninfo(self) -> dict[str, Any] | None:
        return None


class CalendarAccess(StrEnum):
    connected = "connected"
    not_connected = "not_connected"  # no token in the Keychain yet
    unverified = "unverified"  # token present but its scopes couldn't be read: not used this run
    expired = "expired"  # Google refused the refresh token (revoked or expired): run `assistant auth google`


class GoogleLoginExpired(Exception):
    """The stored Google token was revoked or can't be refreshed."""


class ScopeError(Exception):
    """The token carries a scope beyond the allowed ones. Scope names only."""

    def __init__(self, extra: list[str], allowed: frozenset[str] = CALENDAR_ONLY):
        self.extra = extra
        names = ", ".join(short_scope(s) for s in [READONLY_SCOPE, *sorted(allowed - CALENDAR_ONLY)])
        super().__init__(
            f"refusing to start: the Google token has scope(s) beyond the allowed read-only access ({names}): {', '.join(extra)}. "
            "Revoke it and reconnect with `assistant auth google`."
        )


def scopes_from_tokeninfo(info: dict[str, Any]) -> set[str] | None:
    """The granted scopes, or None if the response has no readable `scope` field."""
    scope = info.get("scope")
    if not isinstance(scope, str):
        return None
    return set(scope.split())


@dataclass(frozen=True)
class GoogleAccess:
    calendar: CalendarAccess
    scopes: frozenset[str] = frozenset()  # what Google granted (empty unless the scopes were read)

    @property
    def jobs_missing(self) -> list[str]:
        """The jobs scopes not granted (all of them when the scopes couldn't be read)."""
        return sorted(JOBS_SCOPES - self.scopes)


def check_google_scopes(source: TokenInfoSource, allowed: frozenset[str] = CALENDAR_ONLY) -> GoogleAccess:
    """Refuse (ScopeError) on any scope outside `allowed` (decision §4.1; with a `jobs:` block also
    gmail.readonly and drive.file, S-31). No token → not connected. A refused refresh token → expired.
    A token whose scopes can't be read, or without the calendar scope, isn't used.
    """
    try:
        info = source.tokeninfo()
    except GoogleLoginExpired:
        return GoogleAccess(CalendarAccess.expired)
    except Exception:  # noqa: BLE001 - network or Keychain trouble: don't use the token this run
        return GoogleAccess(CalendarAccess.unverified)
    if info is None:
        return GoogleAccess(CalendarAccess.not_connected)
    scopes = scopes_from_tokeninfo(info)
    if scopes is None:
        return GoogleAccess(CalendarAccess.unverified)
    extra = sorted(scopes - allowed)
    if extra:
        raise ScopeError(extra, allowed)
    if READONLY_SCOPE not in scopes:
        return GoogleAccess(CalendarAccess.unverified)
    return GoogleAccess(CalendarAccess.connected, frozenset(scopes))


def check_calendar_scope(source: TokenInfoSource, allowed: frozenset[str] = CALENDAR_ONLY) -> CalendarAccess:
    return check_google_scopes(source, allowed).calendar


# --- The guard -------------------------------------------------------------------------------


@dataclass
class StartupResult:
    prefs: Preferences
    calendar: CalendarAccess
    sdk_env: dict[str, str]
    scopes: frozenset[str] = frozenset()

    @property
    def jobs_scopes(self) -> bool:
        """gmail.readonly and drive.file were both granted (and checked against the allowed set)."""
        return self.calendar is CalendarAccess.connected and JOBS_SCOPES <= self.scopes

    @property
    def calendar_available(self) -> bool:
        return self.calendar is CalendarAccess.connected


def startup_checks(
    data_dir: Path,
    env: Mapping[str, str] | None = None,
    tokens: TokenInfoSource | None = None,
) -> StartupResult:
    """Billing → preferences → scope, without the lock (for flows that lock only to write)."""
    env = os.environ if env is None else env
    check_billing(env)
    prefs = config.load_preferences(data_dir / config.PREFERENCES_FILE)
    access = check_google_scopes(tokens or NoGoogleToken(), allowed_scopes(prefs))
    return StartupResult(prefs, access.calendar, sdk_env(env), access.scopes)


@contextmanager
def startup_guard(
    data_dir: Path,
    env: Mapping[str, str] | None = None,
    tokens: TokenInfoSource | None = None,
) -> Iterator[StartupResult]:
    """Lock → billing → preferences → scope (ARCHITECTURE §6.1 step 1). Holds the lock throughout.

    Raises RunLockedError, BillingCredentialError, config.PreferencesError or
    ScopeError. Nothing else runs when it raises.
    """
    with run_lock(data_dir):
        yield startup_checks(data_dir, env, tokens)
