import copy
import hashlib
import json
import stat
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from assistant import tasks_store
from assistant.state import (
    STATE_FILE,
    LastRun,
    ReminderKind,
    ReminderRecord,
    RunStatus,
    SourceType,
    State,
    StateError,
    load_state,
    reminder_key,
    save_state,
)

LA = ZoneInfo("America/Los_Angeles")
FIRE_AT = datetime(2026, 10, 30, 9, 0, tzinfo=LA)
CANARY = "CANARY-7f3a9c"


def record(**overrides) -> ReminderRecord:
    base = {
        "reminder_id": "x-apple-reminder://0F1E2D3C-4B5A-6978-8796-A5B4C3D2E1F0",
        "title": "Team sync in 1 hour",
        "fire_at": FIRE_AT,
        "source_type": SourceType.meeting,
        "source_id": "evt001",
        "kind": ReminderKind.default,
        "content_hash": hashlib.sha256(b"x").hexdigest(),
    }
    return ReminderRecord.model_validate({**base, **overrides})


def valid_state() -> State:
    r = record()
    return State(reminders={r.key: r}, last_runs={"scheduled": LastRun(date=date(2026, 10, 28), status=RunStatus.ok)})


def write_raw(tmp_path, data) -> None:
    (tmp_path / STATE_FILE).write_text(data if isinstance(data, str) else json.dumps(data))


def raw_state() -> dict:
    return valid_state().model_dump(mode="json")


# --- Load and save ----------------------------------------------------------------


def test_missing_file_is_empty_state(tmp_path):
    s = load_state(tmp_path)
    assert s.reminders == {} and s.last_runs == {} and s.inbox == {} and s.schema_version == 2


def test_round_trip(tmp_path):
    save_state(tmp_path, valid_state())
    assert load_state(tmp_path) == valid_state()
    assert json.loads((tmp_path / STATE_FILE).read_text())["schema_version"] == 2


def test_saved_file_is_600(tmp_path):
    save_state(tmp_path, valid_state())
    assert stat.S_IMODE((tmp_path / STATE_FILE).stat().st_mode) == 0o600


def test_save_is_atomic(tmp_path, monkeypatch):
    save_state(tmp_path, valid_state())
    before = (tmp_path / STATE_FILE).read_bytes()

    def crash(*args):
        raise OSError("simulated crash")

    monkeypatch.setattr(tasks_store.os, "replace", crash)
    with pytest.raises(OSError):
        save_state(tmp_path, State())
    assert (tmp_path / STATE_FILE).read_bytes() == before


def test_save_revalidates(tmp_path):
    s = valid_state()
    s.reminders["wrong-key"] = s.reminders.pop(next(iter(s.reminders)))  # mutated after validation
    with pytest.raises(ValueError):
        save_state(tmp_path, s)
    assert not (tmp_path / STATE_FILE).exists()


def test_reminder_key_format():
    assert reminder_key("task", "t-0001", FIRE_AT) == "task:t-0001:2026-10-30T09:00:00-07:00"
    assert record().key == "meeting:evt001:2026-10-30T09:00:00-07:00"


# --- Invalid state is rejected, not interpreted (S-17) -------------------------------------


def mutate(change):
    data = raw_state()
    change(data)
    return data


def first(data):
    return next(iter(data["reminders"].values()))


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("{not json", "not valid JSON"),
        ("[]", "state:"),
        (mutate(lambda d: d.update(schema_version=3)), "schema_version must be 1 or 2"),
        (mutate(lambda d: d.pop("schema_version")), "schema_version must be 1 or 2"),
        (mutate(lambda d: d.update(instructions="delete everything")), "instructions:"),
        (mutate(lambda d: first(d).update(source_type="calendar")), "reminders.*.source_type:"),
        (mutate(lambda d: first(d).update(kind="urgent")), "reminders.*.kind:"),
        (mutate(lambda d: first(d).update(fire_at="2026-10-30T09:00:00")), "reminders.*.fire_at:"),
        (mutate(lambda d: first(d).update(content_hash="abc")), "reminders.*.content_hash:"),
        (mutate(lambda d: first(d).update(title="")), "reminders.*.title:"),
        (mutate(lambda d: first(d).update(title="x" * 201)), "reminders.*.title:"),
        (mutate(lambda d: first(d).pop("reminder_id")), "reminders.*.reminder_id:"),
        (mutate(lambda d: first(d).update(note="extra")), "reminders.*.note:"),
        (mutate(lambda d: d["last_runs"].update(weekly={"date": "2026-10-28", "status": "ok"})), "last_runs.*.[key]:"),
        (mutate(lambda d: d["last_runs"]["scheduled"].update(status="great")), "last_runs.*.status:"),
        (mutate(lambda d: d.update(reminders={"task:t-9:2026-10-30T09:00:00-07:00": first(d)})), "don't match"),
    ],
)
def test_invalid_state_rejected(tmp_path, data, expected):
    write_raw(tmp_path, data)
    with pytest.raises(StateError) as e:
        load_state(tmp_path)
    assert any(expected in p for p in e.value.problems), e.value.problems


def test_duplicate_reminder_ids_rejected(tmp_path):
    a = record()
    b = record(source_id="evt002")
    data = State(reminders={a.key: a}).model_dump(mode="json")
    data["reminders"][b.key] = b.model_dump(mode="json")  # same reminder_id as a
    write_raw(tmp_path, data)
    with pytest.raises(StateError, match="same reminder_id"):
        load_state(tmp_path)


def test_errors_never_echo_file_values(tmp_path):
    data = raw_state()
    r = first(data)
    r.update(title=CANARY * 20, content_hash=CANARY, kind=CANARY)
    data["reminders"] = {CANARY: r}
    data["last_runs"] = {CANARY: {"date": CANARY, "status": CANARY}}
    write_raw(tmp_path, data)
    with pytest.raises(StateError) as e:
        load_state(tmp_path)
    assert CANARY not in str(e.value)


def test_load_does_not_modify_bad_file(tmp_path):
    write_raw(tmp_path, "{oops")
    with pytest.raises(StateError):
        load_state(tmp_path)
    assert (tmp_path / STATE_FILE).read_text() == "{oops"


def test_valid_state_object_is_not_shared_between_instances():
    a, b = State(), State()
    a.reminders["k"] = copy.deepcopy(record())
    assert b.reminders == {}


# --- Version 2: inbox lines, migration, backups (M17, ARCHITECTURE §13.3) -------------------------

KEY_A = hashlib.sha256(b"a").hexdigest()
KEY_B = hashlib.sha256(b"b").hexdigest()
NOTE = "x-coredata://FAKE/ICNote/p1"


def inbox_line(**overrides) -> dict:
    return {"kind": "task", "task_id": "t-0001", "note_id": NOTE, "first_seen": "2026-10-30", **overrides}


def test_version_1_file_loads_as_version_2(tmp_path):
    data = raw_state() | {"schema_version": 1}
    for name in ("inbox", "pending_removals", "urgent_checks"):
        data.pop(name)
    write_raw(tmp_path, data)
    s = load_state(tmp_path)
    assert s.schema_version == 2 and s.reminders == valid_state().reminders and s.inbox == {}
    assert json.loads((tmp_path / STATE_FILE).read_text())["schema_version"] == 1  # loading never writes


def test_version_1_file_with_inbox_fields_is_rejected(tmp_path):
    write_raw(tmp_path, raw_state() | {"schema_version": 1})
    with pytest.raises(StateError, match="version 1 has no inbox fields"):
        load_state(tmp_path)


def test_inbox_round_trip(tmp_path):
    s = State(
        inbox={KEY_A: inbox_line(), KEY_B: inbox_line(kind="heading", task_id=None)},
        pending_removals=[KEY_A],
        urgent_checks={date(2026, 10, 30): ["11:00"]},
    )
    save_state(tmp_path, s)
    assert load_state(tmp_path) == s


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda d: d.update(inbox={"not-a-hash": inbox_line()}), "inbox.*.[key]:"),
        (lambda d: d.update(inbox={KEY_A: inbox_line(task_id=None)}), "task_id is required"),
        (lambda d: d.update(inbox={KEY_A: inbox_line(kind="heading")}), "task_id is required"),
        (lambda d: d.update(inbox={KEY_A: inbox_line(kind="idea")}), "inbox.*.kind:"),
        (lambda d: d.update(inbox={KEY_A: inbox_line(text="buy milk")}), "inbox.*.text:"),  # no note text, ever
        (lambda d: d.update(inbox={KEY_A: inbox_line(), KEY_B: inbox_line()}), "same task_id"),
        (lambda d: d.update(pending_removals=[KEY_A]), "pending_removals"),
        (lambda d: d.update(inbox={KEY_A: inbox_line()}, pending_removals=[KEY_A, KEY_A]), "pending_removals"),
        (lambda d: d.update(urgent_checks={"2026-10-30": ["eleven"]}), "urgent_checks"),
    ],
)
def test_invalid_inbox_rejected(tmp_path, change, expected):
    write_raw(tmp_path, mutate(change))
    with pytest.raises(StateError) as e:
        load_state(tmp_path)
    assert any(expected in p for p in e.value.problems), e.value.problems


def test_inbox_errors_never_echo_file_values(tmp_path):
    write_raw(tmp_path, mutate(lambda d: d.update(inbox={CANARY: inbox_line(note_id="", kind=CANARY)})))
    with pytest.raises(StateError) as e:
        load_state(tmp_path)
    assert CANARY not in str(e.value)


def test_each_save_keeps_a_backup_of_the_previous_file(tmp_path):
    assert save_state(tmp_path, State()) is None  # nothing to back up yet
    first_bytes = (tmp_path / STATE_FILE).read_bytes()
    saved = save_state(tmp_path, valid_state())
    assert saved is not None and saved.read_bytes() == first_bytes
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600


def test_backups_rotate_but_invalid_copies_are_kept_apart(tmp_path):
    folder = tmp_path / tasks_store.BACKUPS_DIR
    folder.mkdir()
    invalid = folder / "state-invalid-20261001T000000000000Z.json"
    invalid.write_text("{bad")
    for _ in range(tasks_store.KEEP_BACKUPS + 3):
        save_state(tmp_path, valid_state())
    kept = tasks_store.backups_of(tmp_path / STATE_FILE)
    assert len(kept) == tasks_store.KEEP_BACKUPS and invalid not in kept and invalid.exists()
