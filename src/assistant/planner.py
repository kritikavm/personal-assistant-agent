"""Reminder mechanics shared by the daily plan and the urgent re-checks, no AI (ARCHITECTURE §6.1, §13.4).

`plan.py` decides which reminders a day needs (M17). This module holds the parts
that don't depend on that: quiet hours, the planned-reminder record, the
reconciler, which diffs the plan against state.json and only ever updates or
deletes reminders recorded there (FR-16, S-4, safety test 7), and `apply_diff`.
The Phase 1 default and extra reminder rules were removed at the M17 switch-over.

Time arithmetic runs on real instants (UTC), and wall-clock times are built
per local day, so DST days come out right.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from zoneinfo import ZoneInfo

from assistant.integrations.reminders import ReminderNotFoundError, RemindersClient
from assistant.logging_setup import RunLog
from assistant.schemas import CalendarEvent, Preferences, TimeRange
from assistant.state import (
    ItemType,
    ReminderKind,
    ReminderRecord,
    SourceType,
    State,
    content_hash,
    marker,
    reminder_key,
)

WINDOW_DAYS = 7  # reminders fire no later than the end of today + 7 (FR-1)
JUST_BEFORE = timedelta(minutes=1)  # "just before quiet hours start" (PRD §8)


# --- Time helpers --------------------------------------------------------------------


def local_at(day: date, clock: time, tz: ZoneInfo) -> datetime:
    """A wall-clock time on a local day. A time skipped by DST moves forward."""
    return datetime.combine(day, clock, tzinfo=tz).astimezone(timezone.utc).astimezone(tz)


def shift(moment: datetime, delta: timedelta, tz: ZoneInfo) -> datetime:
    """`moment + delta` in real elapsed time, shown in `tz`."""
    return (moment.astimezone(timezone.utc) + delta).astimezone(tz)


def whole_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def window_end(now: datetime, tz: ZoneInfo) -> datetime:
    """Start of today + 8 (exclusive end of the 7-day window)."""
    return local_at(now.astimezone(tz).date() + timedelta(days=WINDOW_DAYS + 1), time.min, tz)


# --- Quiet hours (PRD §8) ------------------------------------------------------------------


class QuietOutcome(StrEnum):
    none = "none"
    to_end = "to_end"  # moved to the end of quiet hours
    to_before_start = "to_before_start"  # moved to just before quiet hours started


def in_quiet_hours(clock: time, quiet: TimeRange) -> bool:
    """Start is inside the window, end is not. The window may wrap past midnight."""
    if quiet.start < quiet.end:
        return quiet.start <= clock < quiet.end
    return clock >= quiet.start or clock < quiet.end


def _quiet_period(local: datetime, quiet: TimeRange, tz: ZoneInfo) -> tuple[datetime, datetime]:
    day, clock = local.date(), local.time()
    if quiet.start < quiet.end:
        return local_at(day, quiet.start, tz), local_at(day, quiet.end, tz)
    if clock >= quiet.start:
        return local_at(day, quiet.start, tz), local_at(day + timedelta(days=1), quiet.end, tz)
    return local_at(day - timedelta(days=1), quiet.start, tz), local_at(day, quiet.end, tz)


def apply_quiet_hours(fire_at: datetime, anchor: datetime | None, prefs: Preferences) -> tuple[datetime, QuietOutcome]:
    """Move a reminder out of quiet hours.

    To the end of quiet hours if that's still before `anchor` (the event start
    or deadline); otherwise to just before quiet hours started. With no anchor
    (the brief item), always to the end.
    """
    tz = prefs.tz
    local = whole_minute(fire_at.astimezone(tz))
    if not in_quiet_hours(local.time(), prefs.quiet_hours):
        return local, QuietOutcome.none
    start, end = _quiet_period(local, prefs.quiet_hours, tz)
    if anchor is None or end < anchor:
        return end, QuietOutcome.to_end
    return shift(start, -JUST_BEFORE, tz), QuietOutcome.to_before_start


# --- Planned reminders ---------------------------------------------------------------------


class Rule(StrEnum):
    birthday_evening_before = "birthday_evening_before"
    plan = "plan"
    timed_before = "timed_before"
    urgent_check = "urgent_check"
    job_first = "job_first"  # M18 (FR-58, Q9)
    job_second = "job_second"
    deadline_check = "deadline_check"  # M19 (FR-64)
    job_check = "job_check"  # M19 (FR-69)


@dataclass(frozen=True)
class PlannedReminder:
    title: str
    fire_at: datetime  # local time zone, whole minutes, after quiet hours
    source_type: SourceType
    source_id: str
    kind: ReminderKind
    rule: Rule
    quiet: QuietOutcome = QuietOutcome.none
    reason: str | None = None  # unused since the switch-over (Phase 1 extras); never written to Reminders or logs
    body: str | None = None  # clean notes text, no marker (FR-43); None = a Phase 1 `[pa:]` marker (tests only)
    item_type: ItemType | None = None  # M17: what the reminder is about, recorded in state.json
    anchor: datetime | None = None  # the event start, deadline or birthday it's about; write-time checks only, never stored
    due: datetime | date | None = None  # M18: a separate due date in Reminders (a job deadline); None = the fire time

    @property
    def key(self) -> str:
        return reminder_key(self.source_type, self.source_id, self.fire_at)

    @property
    def notes(self) -> str:
        return marker(self.kind, self.key) if self.body is None else self.body

    @property
    def content_hash(self) -> str:
        return content_hash(self.kind, self.key, self.title, fire_at=self.fire_at, notes=self.body, due=self.due)


class Skip(StrEnum):
    """Why a candidate reminder wasn't planned. Logged as counts."""

    past = "past"
    beyond_window = "beyond_window"
    duplicate = "duplicate"
    after_its_day = "after_its_day"  # the plan reminder would land on a later day (quiet hours on a late run)


def _birthday_date(event: CalendarEvent, tz: ZoneInfo) -> date:
    return event.start if isinstance(event.start, date) and not isinstance(event.start, datetime) else event.start.astimezone(tz).date()


def _birthday_title(event: CalendarEvent) -> str:
    name = event.title if "birthday" in event.title.lower() else f"{event.title}'s birthday"
    return f"Tomorrow: {name}"


@dataclass
class Plan:
    """The day's planned reminders (built by `plan.build_day_plan`) and why candidates were skipped (counts)."""

    reminders: list[PlannedReminder] = field(default_factory=list)
    skipped_defaults: Counter = field(default_factory=Counter)


def _sorted(reminders: Iterable[PlannedReminder]) -> list[PlannedReminder]:
    return sorted(reminders, key=lambda r: (r.fire_at, r.key))



# --- Reconcile (FR-15, FR-16, FR-22) ---------------------------------------------------------


@dataclass
class Diff:
    create: list[PlannedReminder] = field(default_factory=list)
    update: list[tuple[str, PlannedReminder]] = field(default_factory=list)  # (key in state, new plan)
    delete: list[str] = field(default_factory=list)  # keys in state
    kept: list[str] = field(default_factory=list)  # not planned, kept because the source was unavailable
    forget: list[str] = field(default_factory=list)  # past: left alone in Reminders, dropped from state

    @property
    def writes(self) -> int:
        return len(self.create) + len(self.update) + len(self.delete)


DAILY_TYPES = (SourceType.brief, SourceType.plan)  # one a day; a past one we track is deleted


def reconcile(
    planned: list[PlannedReminder],
    state: State,
    now: datetime,
    unavailable: frozenset[SourceType] = frozenset(),
    held: Callable[[ReminderRecord], bool] | None = None,
) -> Diff:
    """Compare the plan with the reminders we created. Touches only keys in state.

    - planned key not in state → create; same key with a changed title → update
    - a future reminder no longer planned → delete, unless its source type is
      `unavailable` this run (calendar outage keeps meeting and birthday ones, FR-22)
      or `held(record)` is true (M17: the same rule per item, `plan.held`)
    - a deleted and a created reminder for the same item and kind are paired into
      one update, so a moved event or deadline moves its reminder (FR-15)
    - past reminders are never changed; they're dropped from state. Exception: a past brief item or
      plan reminder (`DAILY_TYPES`) we created and track is deleted, so "Agent Reminders" doesn't collect
      one old item per day; today's plan reminder, already past on a later run, is updated instead,
      or kept as it is when `held` says so (a late run that skips today's plan). Only keys in state are
      ever deleted.
    """
    diff = Diff()
    by_key = {p.key: p for p in planned}
    removed: list[str] = []
    for key, record in state.reminders.items():
        if record.fire_at <= now:
            if record.source_type in DAILY_TYPES and key in by_key:
                diff.update.append((key, by_key[key]))
            elif record.source_type in DAILY_TYPES and held is not None and held(record):
                diff.kept.append(key)
            elif record.source_type in DAILY_TYPES:
                diff.delete.append(key)
            else:
                diff.forget.append(key)
        elif key in by_key:
            if by_key[key].content_hash != record.content_hash:
                diff.update.append((key, by_key[key]))
        elif record.source_type in unavailable or (held is not None and held(record)):
            diff.kept.append(key)
        else:
            removed.append(key)
    new = [p for p in planned if p.key not in state.reminders]

    def item(source_type: SourceType, source_id: str, kind: ReminderKind) -> tuple:
        return (source_type, source_id, kind)

    gone: dict[tuple, list[str]] = {}
    for key in sorted(removed, key=lambda k: (state.reminders[k].fire_at, k)):
        r = state.reminders[key]
        gone.setdefault(item(r.source_type, r.source_id, r.kind), []).append(key)
    for p in _sorted(new):
        keys = gone.get(item(p.source_type, p.source_id, p.kind))
        if keys:
            diff.update.append((keys.pop(0), p))
        else:
            diff.create.append(p)
    diff.delete += [k for keys in gone.values() for k in keys]
    return diff


@dataclass
class ApplyResult:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    forgotten: int = 0
    missing: int = 0  # recorded reminders I'd already removed by hand
    late: int = 0  # plan reminders not written: at write time they'd have landed on a later day
    moved: int = 0  # reminders whose time had passed at write time, moved to now + 1 min (before or right after the write)
    past: int = 0  # other reminders not written, or left as written, because their item had started by then
    error: str | None = None  # exception class name if a write failed; later writes were skipped


def _record(p: PlannedReminder, reminder_id: str) -> ReminderRecord:
    return ReminderRecord(
        reminder_id=reminder_id,
        title=p.title,
        fire_at=p.fire_at,
        source_type=p.source_type,
        source_id=p.source_id,
        kind=p.kind,
        content_hash=p.content_hash,
        item_type=p.item_type,
    )


BRIEF_LEAD = timedelta(minutes=1)  # a brief item is always written at least this far ahead, so its alert fires


def not_past(p: PlannedReminder, now: datetime, prefs: Preferences) -> PlannedReminder | None:
    """A reminder due less than BRIEF_LEAD after `now` (the moment it's written) moves to the first whole
    minute at least BRIEF_LEAD away, then out of quiet hours (towards its `anchor`, like when it was
    planned). A slow run (e.g. one that sleeps between dark wakes) would otherwise write it already past,
    and Reminders would never alert. Returns None if the reminder shouldn't be written any more:
    - a plan or brief item the move lands on a later day than its own (its `source_id` date): skipped
      rather than written for tomorrow (the late-run skip, decided 2026-11-15);
    - any other reminder the move lands at or after its anchor (the event or deadline has come), or
      still in the past (quiet hours moved it back to before they started).
    Reminders at least BRIEF_LEAD ahead are returned unchanged. A move changes the key of every type but
    the plan (`plan:<date>`); the state key and marker follow.
    """
    if p.fire_at >= now + BRIEF_LEAD:
        return p
    tz = prefs.tz
    earliest = (now + BRIEF_LEAD).astimezone(tz)
    at = whole_minute(earliest)
    if at < earliest:  # round up, never down
        at = shift(at, timedelta(minutes=1), tz)
    daily = p.source_type in DAILY_TYPES
    at, quiet = apply_quiet_hours(at, None if daily else p.anchor, prefs)
    if daily:
        if at.astimezone(tz).date() > date.fromisoformat(p.source_id):
            return None
    elif at < earliest or (p.anchor is not None and at >= p.anchor):
        return None
    return replace(p, fire_at=at, quiet=quiet)


def _due(p: PlannedReminder) -> dict:
    """The due-date argument only when a reminder has one (M18), so older clients and calls are unchanged."""
    return {} if p.due is None else {"due": p.due}


def _rekey(state: State, old: PlannedReminder, new: PlannedReminder, reminder_id: str) -> PlannedReminder:
    if new is not old:
        del state.reminders[old.key]
        state.reminders[new.key] = _record(new, reminder_id)
    return new


def apply_diff(
    diff: Diff,
    client: RemindersClient,
    state: State,
    log: RunLog | None = None,
    *,
    prefs: Preferences | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ApplyResult:
    """Make the Reminders writes and update `state` to match what actually happened.

    Updates and deletes only ever use reminder IDs from `state` (FR-16). If a
    write fails, the rest are skipped and `state` still describes the list
    correctly, so the caller can save it. With `prefs` and `clock`, each reminder's
    time is checked against the clock right before it's written (`not_past`), and again right after:
    a Reminders call can stall for minutes while the Mac sleeps (11-17 and 11-18: 16 min inside one
    create), so a reminder that came back already past is moved once more with one update.
    """
    result = ApplyResult()
    checked = prefs is not None and clock is not None

    def timed(p: PlannedReminder) -> PlannedReminder | None:
        if not checked:
            return p
        q = not_past(p, clock(), prefs)
        if q is None:
            if p.source_type in DAILY_TYPES:
                result.late += 1
            else:
                result.past += 1
        elif q is not p:
            result.moved += 1
        return q

    def recheck(p: PlannedReminder, reminder_id: str) -> PlannedReminder:
        """Right after a write: if its time has passed, move it with one update (not repeated)."""
        if not checked:
            return p
        now = clock()
        if p.fire_at > now:
            return p
        q = not_past(p, now, prefs)
        if q is None:  # too late to move: left as written, and counted
            if p.source_type in DAILY_TYPES:
                result.late += 1
            else:
                result.past += 1
            return p
        client.update(reminder_id, q.title, q.fire_at, q.notes, **_due(q))
        result.moved += 1
        return q

    def note(name: str, key: str, reminder_id: str, kind: ReminderKind, source_type: SourceType) -> None:
        if log:
            log.event(name, key=key, reminder_id=reminder_id, kind=kind.value, source_type=source_type.value)

    for key in diff.forget:
        del state.reminders[key]
        result.forgotten += 1
    try:
        for key in diff.delete:
            record = state.reminders[key]
            try:
                client.delete(record.reminder_id)
            except ReminderNotFoundError:
                result.missing += 1
            del state.reminders[key]
            result.deleted += 1
            note("reminder_deleted", key, record.reminder_id, record.kind, record.source_type)
        for old_key, p in diff.update:
            p = timed(p)
            if p is None:  # too late (see not_past): leave the reminder as it is
                continue
            record = state.reminders[old_key]
            reminder_id = record.reminder_id
            try:
                client.update(reminder_id, p.title, p.fire_at, p.notes, **_due(p))
            except ReminderNotFoundError:
                result.missing += 1
                reminder_id = client.create(p.title, p.fire_at, p.notes, **_due(p))
            del state.reminders[old_key]
            state.reminders[p.key] = _record(p, reminder_id)  # the write happened, whatever the recheck does
            p = _rekey(state, p, recheck(p, reminder_id), reminder_id)
            result.updated += 1
            note("reminder_updated", p.key, reminder_id, p.kind, p.source_type)
        for p in diff.create:
            p = timed(p)
            if p is None:  # too late (see not_past): not written
                continue
            reminder_id = client.create(p.title, p.fire_at, p.notes, **_due(p))
            state.reminders[p.key] = _record(p, reminder_id)  # the write happened, whatever the recheck does
            p = _rekey(state, p, recheck(p, reminder_id), reminder_id)
            result.created += 1
            note("reminder_created", p.key, reminder_id, p.kind, p.source_type)
    except Exception as e:  # noqa: BLE001 - any Reminders failure stops the writes; state stays true
        result.error = e.__class__.__name__
        if log:
            log.error(e)
    return result
