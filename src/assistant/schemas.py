"""Data models (PRD FR-4 and §8).

Everything loaded from disk or proposed by Claude is untrusted (S-17), so every
model forbids unknown fields and validates strictly.
"""

import re
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


# --- Tasks (FR-4) -------------------------------------------------------------


class Priority(StrEnum):
    high = "high"
    medium = "medium"
    low = "low"


class TaskStatus(StrEnum):
    todo = "todo"
    in_progress = "in_progress"
    done = "done"


class Task(_Strict):
    id: NonEmptyStr
    title: NonEmptyStr
    description: str | None = None
    category: NonEmptyStr
    priority: Priority = Priority.medium
    # A date-only deadline means "some time that day". A deadline with a time
    # must carry a UTC offset, so it can't be misread in another time zone.
    deadline: date | AwareDatetime | None = None
    status: TaskStatus = TaskStatus.todo
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    completed_at: AwareDatetime | None = None
    # M17 (PRD FR-33, FR-34). Left out of the JSON at their defaults, so older files stay as they are.
    source: Literal["cli", "notes"] = Field(default="cli", exclude_if=lambda v: v == "cli")
    urgent: bool = Field(default=False, exclude_if=lambda v: v is False)

    @field_validator("deadline", mode="before")
    @classmethod
    def _deadline_time_needs_offset(cls, v: object) -> object:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("a deadline with a time must include a UTC offset, e.g. 2026-10-30T17:00:00-07:00")
        if isinstance(v, str) and "T" in v and not re.search(r"(Z|[+-]\d{2}:?\d{2})$", v):
            raise ValueError("a deadline with a time must include a UTC offset, e.g. 2026-10-30T17:00:00-07:00")
        return v

    @model_validator(mode="after")
    def _completed_at_matches_status(self) -> "Task":
        if self.status is TaskStatus.done and self.completed_at is None:
            raise ValueError("completed_at is required when status is 'done'")
        if self.status is not TaskStatus.done and self.completed_at is not None:
            raise ValueError("completed_at must be empty unless status is 'done'")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at can't be earlier than created_at")
        return self


# --- Preferences (PRD §8) -------------------------------------------------------


def _parse_clock(v: object) -> object:
    """Accept "HH:MM" (24-hour) strings only."""
    if isinstance(v, time):
        return v
    if isinstance(v, int):
        # Unquoted 20:00 is read by YAML 1.1 as the number 1200.
        raise ValueError('must be a time in quotes, like "20:00"')
    if not isinstance(v, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v.strip()):
        raise ValueError('must be a 24-hour time like "08:00"')
    h, m = v.strip().split(":")
    return time(int(h), int(m))


def _parse_duration(v: object) -> object:
    """Accept "45m" or "2h" style durations."""
    if isinstance(v, timedelta):
        return v
    match = re.fullmatch(r"(\d+)\s*([mh])", str(v).strip()) if isinstance(v, (str, int)) else None
    if not match:
        raise ValueError('must be a duration like "60m" or "2h"')
    amount, unit = int(match[1]), match[2]
    return timedelta(minutes=amount) if unit == "m" else timedelta(hours=amount)


def _positive_and_within_window(v: timedelta) -> timedelta:
    if not timedelta(0) < v <= timedelta(days=7):
        raise ValueError("must be more than 0 and at most 7 days")
    return v


ClockTime = Annotated[time, BeforeValidator(_parse_clock)]
Duration = Annotated[timedelta, BeforeValidator(_parse_duration), AfterValidator(_positive_and_within_window)]


class MorningBrief(_Strict):
    time: ClockTime


class TimeRange(_Strict):
    start: ClockTime
    end: ClockTime


class MeetingRule(_Strict):
    before: Duration


class TaskDeadlineRule(_Strict):
    morning_of_due_day: ClockTime
    before_deadline: Duration


class BirthdayRule(_Strict):
    evening_before: ClockTime


class ExtraReminders(_Strict):
    allowed: bool
    max_per_item: int = Field(ge=0, le=5)
    examples: list[NonEmptyStr] = []


class ReminderRules(_Strict):
    meetings: MeetingRule
    tasks_with_deadline: TaskDeadlineRule
    birthdays: BirthdayRule
    extra_reminders: ExtraReminders
    timed_before: Duration = timedelta(minutes=120)  # M17 (FR-40): one reminder before each timed item today
    urgent_checks: list[ClockTime] = [time(11, 0), time(15, 0)]  # M17 (FR-41): `check urgent` times; [] = no checks job

    @field_validator("urgent_checks")
    @classmethod
    def _checks_unique_sorted(cls, v: list[time]) -> list[time]:
        if len(v) > URGENT_CHECKS_MAX:
            raise ValueError(f"at most {URGENT_CHECKS_MAX} times")
        if len(set(v)) != len(v):
            raise ValueError("contains duplicates")
        return sorted(v)


URGENT_CHECKS_MAX = 6


PLAN_REST = "*"  # in `plan.category_order`: every other category and heading group, A–Z


class PlanPrefs(_Strict):
    """M17 (FR-39): the order of the groups in the plan reminder's notes, after urgent/timed and birthdays."""

    category_order: list[NonEmptyStr] = ["job", "plants", "learning", PLAN_REST, "other"]

    @field_validator("category_order")
    @classmethod
    def _rest_once_no_duplicates(cls, v: list[str]) -> list[str]:
        if len({item.lower() for item in v}) != len(v):
            raise ValueError("contains duplicates")
        if PLAN_REST not in v:
            raise ValueError(f'must contain "{PLAN_REST}" (every other category, A–Z)')
        return v


class NotesInboxPrefs(_Strict):
    """M17 (PRD §12.4, FR-27, FR-28): the Apple Notes inbox, read only."""

    enabled: bool = True
    note_name: NonEmptyStr = "Agent Inbox"
    task_note_prefix: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20, pattern=r"^\w+$")] = "Task"


class Preferences(_Strict):
    timezone: NonEmptyStr
    morning_brief: MorningBrief
    working_hours: TimeRange
    calendars: list[NonEmptyStr] = Field(min_length=1)
    reminders: ReminderRules
    categories: list[NonEmptyStr] = Field(min_length=1)
    default_priority: Priority = Priority.medium
    quiet_hours: TimeRange  # may wrap past midnight, e.g. 22:00–07:00
    plan: PlanPrefs = PlanPrefs()  # M17
    notes_inbox: NotesInboxPrefs = NotesInboxPrefs()  # M17

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"'{v}' is not a known IANA time zone, e.g. America/Los_Angeles") from None
        return v

    @field_validator("working_hours")
    @classmethod
    def _working_hours_in_order(cls, v: TimeRange) -> TimeRange:
        if v.start >= v.end:
            raise ValueError("start must be before end")
        return v

    @field_validator("quiet_hours")
    @classmethod
    def _quiet_hours_not_empty(cls, v: TimeRange) -> TimeRange:
        if v.start == v.end:
            raise ValueError("start and end can't be the same time")
        return v

    @model_validator(mode="after")
    def _checks_outside_quiet_hours(self) -> "Preferences":
        q = self.quiet_hours
        quiet = [t for t in self.reminders.urgent_checks if (q.start <= t < q.end if q.start < q.end else t >= q.start or t < q.end)]
        if quiet:
            raise ValueError(f"reminders.urgent_checks: {', '.join(f'{t:%H:%M}' for t in quiet)} is inside quiet_hours")
        return self

    @field_validator("calendars", "categories")
    @classmethod
    def _no_duplicates(cls, v: list[str]) -> list[str]:
        if len({item.lower() for item in v}) != len(v):
            raise ValueError("contains duplicates")
        return v

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


# --- Calendar (FR-1–FR-3, ARCHITECTURE §3 get_calendar_events) ----------------------------


class CalendarEvent(_Strict):
    """One event as the agent sees it. No attendees or descriptions (FR-2, S-13).

    All-day events have `date` start/end with an exclusive end (as Google sends
    them); timed events have offset-aware datetimes.
    """

    id: NonEmptyStr
    calendar: NonEmptyStr
    title: str
    start: AwareDatetime | date
    end: AwareDatetime | date
    all_day: bool
    location: str | None = None
    is_birthday: bool = False
    # Google's free/busy flag. Missing means "opaque" (busy), as in the Google API.
    transparency: Literal["opaque", "transparent"] = "opaque"

    @model_validator(mode="after")
    def _times_match_all_day(self) -> "CalendarEvent":
        timed = [isinstance(v, datetime) for v in (self.start, self.end)]
        if self.all_day and any(timed):
            raise ValueError("all-day events have dates, not times")
        if not self.all_day and not all(timed):
            raise ValueError("timed events need a start and end time")
        if self.end < self.start:
            raise ValueError("end can't be before start")
        return self


class CalendarResult(_Strict):
    available: bool
    error: str | None = None
    skipped_calendars: list[str] = []
    events: list[CalendarEvent] = []


# --- Extra reminders (FR-14.3, FR-17, ARCHITECTURE §3 submit_daily_plan) -------------------


class ExtraReminderProposal(_Strict):
    """One extra reminder Claude proposes. The planner checks it further (FR-18)."""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    fire_at: AwareDatetime
    source_type: Literal["meeting", "task", "birthday"]
    source_id: NonEmptyStr
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


# --- Task capture (FR-7–FR-10, ARCHITECTURE §3 submit_task) ------------------------------------

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class TaskProposal(_Strict):
    """What Claude proposes for `add`. Code adds id, status and timestamps, then validates as a Task."""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None
    category: NonEmptyStr
    priority: Priority = Priority.medium
    # "YYYY-MM-DD", or "YYYY-MM-DDTHH:MM" in local time (an explicit offset is kept).
    deadline: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2}|Z)?)?$")] | None = None
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    assumptions: list[ShortText] = Field(default_factory=list, max_length=10)
    clarifying_question: ShortText | None = None

    def deadline_value(self, tz: ZoneInfo) -> date | datetime | None:
        if self.deadline is None:
            return None
        if len(self.deadline) == 10:
            return date.fromisoformat(self.deadline)
        value = datetime.fromisoformat(self.deadline)
        return value if value.tzinfo else value.replace(tzinfo=tz)

    def task_fields(self, tz: ZoneInfo) -> dict:
        """Fields for TaskStore.add (no assumptions or question)."""
        return {
            "title": self.title,
            "description": self.description or None,
            "category": self.category,
            "priority": self.priority.value,
            "deadline": self.deadline_value(tz),
            "estimated_minutes": self.estimated_minutes,
        }


# --- Daily plan (FR-14, ARCHITECTURE §3 submit_daily_plan) ------------------------------------------


class BriefText(_Strict):
    """The parts of the brief Claude writes. Code fills schedule, due today, overdue and free time."""

    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]
    focus: list[ShortText] = Field(default_factory=list, max_length=5)
    data_gaps: list[ShortText] = Field(default_factory=list, max_length=10)


class DailyPlanProposal(_Strict):
    brief: BriefText
    extra_reminders: list[ExtraReminderProposal] = Field(default_factory=list, max_length=20)


# --- M17 daily plan: brief text and the new inbox lines (ARCHITECTURE §13.2) ---------------------------------

LineId = Annotated[str, StringConstraints(pattern=r"^l-\d{3,4}$")]


class InboxLineResult(_Strict):
    """Claude's reading of one new Notes line. No deadline, urgency or priority: code sets those (FR-32, S-24)."""

    line_id: LineId
    kind: Literal["task", "heading", "not_task"]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    category: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)] | None = None

    @model_validator(mode="after")
    def _task_fields_only_for_tasks(self) -> "InboxLineResult":
        if self.kind == "task" and (self.title is None or self.category is None):
            raise ValueError("a task needs a title and a category")
        if self.kind != "task" and (self.title is not None or self.category is not None):
            raise ValueError("only a task has a title and a category")
        return self


class InboxPlanProposal(_Strict):
    """What Claude submits in the M17 run: the brief text and one result per new inbox line."""

    brief: BriefText
    inbox: list[InboxLineResult] = Field(default_factory=list, max_length=500)


# --- Q&A (FR-19–FR-21, ARCHITECTURE §3 submit_answer, propose_task_change) ------------------------------


class AnswerSource(_Strict):
    type: Literal["event", "task"]
    id: NonEmptyStr
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None  # shown from the data, not from here


class AnswerProposal(_Strict):
    answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    sources: list[AnswerSource] = Field(default_factory=list, max_length=40)
    data_gaps: list[ShortText] = Field(default_factory=list, max_length=10)


TaskDeadlineText = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2}|Z)?)?$")]


def deadline_from_text(text: str, tz: ZoneInfo) -> date | datetime:
    """"YYYY-MM-DD" → date; "YYYY-MM-DDTHH:MM" → that local time in `tz`; an explicit offset is kept."""
    if len(text) == 10:
        return date.fromisoformat(text)
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=tz)


class TaskUpdate(_Strict):
    """Fields an `update` may change. An explicit null clears an optional field."""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None
    category: NonEmptyStr | None = None
    priority: Priority | None = None
    deadline: TaskDeadlineText | None = None
    status: Literal["todo", "in_progress"] | None = None
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)

    @model_validator(mode="after")
    def _required_fields_not_cleared(self) -> "TaskUpdate":
        for name in ("title", "category", "priority", "status"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be cleared")
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self

    def store_changes(self, tz: ZoneInfo) -> dict:
        """The changes for TaskStore.edit (None clears)."""
        out = {}
        for name in sorted(self.model_fields_set):
            value = getattr(self, name)
            if name == "deadline" and value is not None:
                value = deadline_from_text(value, tz)
            elif name in ("priority",) and value is not None:
                value = value.value
            elif name == "description" and value == "":
                value = None
            out[name] = value
        return out


class TaskChangeProposal(_Strict):
    """One task change Claude queues in `ask`. Nothing is written until the user says yes (FR-21)."""

    action: Literal["create", "update", "complete", "delete"]
    task_id: NonEmptyStr | None = None
    changes: dict | None = None  # checked per action by the tool handler
    reason: ShortText
