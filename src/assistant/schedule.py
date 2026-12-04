"""The launchd LaunchAgents: `assistant run scheduled` at the brief time (FR-12, ARCHITECTURE §1), and
(M17, ARCHITECTURE §13.1) `assistant check urgent` at each `reminders.urgent_checks` time.

`schedule install` renders `launchd/com.assistant.daily.plist.template` from
`morning_brief.time`, writes it to ~/Library/LaunchAgents and (re)loads it with
`launchctl`. The checks job is rendered the same way from `com.assistant.checks.plist.template`,
with one `StartCalendarInterval` entry per time. `doctor` compares both plists with the preferences.

The job runs the project's own `.venv/bin/assistant`, so it needs neither `uv`
nor a shell, and gets a fixed PATH and no other environment (S-7: no billing
variables). Its stdout (the brief) is discarded: the brief is saved in
`briefs/` anyway. Its stderr goes to `data/logs/launchd.err`, which `install`
creates as 600 itself (launchd would create it as 644); `Umask` 077 covers
everything the job writes.
"""

import os
import plistlib
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from string import Template
from xml.sax.saxutils import escape

LABEL = "com.assistant.daily"
REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "launchd" / f"{LABEL}.plist.template"
PROGRAM = REPO / ".venv" / "bin" / "assistant"
STDERR_FILE = Path("logs") / "launchd.err"  # under data/
TIMEOUT = 30  # seconds, for launchctl
CHECKS_LABEL = "com.assistant.checks"
CHECKS_TEMPLATE = REPO / "launchd" / f"{CHECKS_LABEL}.plist.template"


def plist_path(home: Path | None = None, label: str = LABEL) -> Path:
    return (home or Path.home()) / "Library" / "LaunchAgents" / f"{label}.plist"


def domain() -> str:
    return f"gui/{os.getuid()}"


def render(brief_time: time, data_dir: Path) -> bytes:
    """The plist text for this brief time. Values are XML-escaped; the result must parse as a plist."""
    values = {
        "label": LABEL,
        "program": str(PROGRAM),
        "repo": str(REPO),
        "hour": str(brief_time.hour),
        "minute": str(brief_time.minute),
        "stderr": str(data_dir / STDERR_FILE),
    }
    return _render(TEMPLATE, values)


def _render(template: Path, values: dict[str, str]) -> bytes:
    text = Template(template.read_text()).substitute({k: escape(v) for k, v in values.items()})
    data = text.encode()
    plistlib.loads(data)  # refuse to install anything launchd couldn't read
    return data


_INTERVAL = "        <dict>\n            <key>Hour</key>\n            <integer>{h}</integer>\n            <key>Minute</key>\n            <integer>{m}</integer>\n        </dict>\n"


def render_checks(times: Sequence[time], data_dir: Path) -> bytes:
    """The checks job's plist: one calendar interval per check time (at least one)."""
    if not times:
        raise ValueError("no check times")
    values = {"label": CHECKS_LABEL, "program": str(PROGRAM), "repo": str(REPO), "stderr": str(data_dir / STDERR_FILE)}
    intervals = "".join(_INTERVAL.format(h=int(t.hour), m=int(t.minute)) for t in times)  # integers only
    data = Template(CHECKS_TEMPLATE.read_text()).substitute({k: escape(v) for k, v in values.items()} | {"intervals": intervals}).encode()
    plistlib.loads(data)
    return data


# --- M19 (ARCHITECTURE §15.1): the per-time checks job. Built in step 4, not installed until the step 5 switch-over.

CHECKS_V3_TEMPLATE = REPO / "launchd" / f"{CHECKS_LABEL}.v3.plist.template"  # same label: it replaces the urgent-checks job
_DATED = ("        <dict>\n            <key>Month</key>\n            <integer>{mo}</integer>\n            <key>Day</key>\n            <integer>{d}</integer>\n"
          "            <key>Hour</key>\n            <integer>{h}</integer>\n            <key>Minute</key>\n            <integer>{m}</integer>\n        </dict>\n")  # fmt: skip


def schedule_entries(times: Sequence[datetime], daily: time | None) -> tuple[tuple[int, ...], ...]:
    """Each launchd entry as numbers: (month, day, hour, minute) for a dated check, (hour, minute) for the daily one.
    Sorted and unique, so two schedules compare equal exactly when launchd would run them at the same times."""
    dated = {(t.month, t.day, t.hour, t.minute) for t in times}
    out = sorted(dated) + ([(daily.hour, daily.minute)] if daily else [])
    return tuple(out)


def render_checks_v3(times: Sequence[datetime], daily: time | None, data_dir: Path) -> bytes:
    """The checks job for M19: one dated interval per pending deadline check (local times; a dated entry launchd
    would repeat next year is removed by the next refresh), plus the daily job check. At least one entry."""
    entries = schedule_entries(times, daily)
    if not entries:
        raise ValueError("no check times")
    intervals = "".join(_DATED.format(mo=e[0], d=e[1], h=e[2], m=e[3]) if len(e) == 4 else _INTERVAL.format(h=e[0], m=e[1]) for e in entries)
    values = {"label": CHECKS_LABEL, "program": str(PROGRAM), "repo": str(REPO), "stderr": str(data_dir / STDERR_FILE)}
    data = Template(CHECKS_V3_TEMPLATE.read_text()).substitute({k: escape(v) for k, v in values.items()} | {"intervals": intervals}).encode()
    plistlib.loads(data)
    return data


def installed_entries(home: Path | None = None) -> tuple[tuple[int, ...], ...] | None:
    """The installed checks job's entries in `schedule_entries` form, or None if there's none."""
    path = plist_path(home, CHECKS_LABEL)
    if not path.exists():
        return None
    with path.open("rb") as f:
        plist = plistlib.load(f)
    when = plist.get("StartCalendarInterval", [])
    when = when if isinstance(when, list) else [when]
    dated = sorted((int(w["Month"]), int(w["Day"]), int(w["Hour"]), int(w["Minute"])) for w in when if "Month" in w)
    daily = sorted((int(w["Hour"]), int(w["Minute"])) for w in when if "Month" not in w)
    return tuple(dated) + tuple(daily)


def refresh_checks(times: Sequence[datetime], daily: time | None, data_dir: Path, home: Path | None = None, launchctl: Callable | None = None) -> bool:
    """Rewrite and reload the checks job only when its entries change (no entries: remove it), and load it again if the
    entries match but it isn't loaded. True if it changed or was reloaded. Never called from inside the checks job."""
    launchctl = launchctl or (lambda args: run_launchctl(args))
    wanted = schedule_entries(times, daily)
    try:
        have = installed_entries(home)
    except Exception:  # noqa: BLE001 - an unreadable plist is rewritten
        have = None
    if not wanted:
        return uninstall(home, launchctl, CHECKS_LABEL)
    if have == wanted:
        if loaded(launchctl, CHECKS_LABEL):
            return False
        # Same times but not loaded (2026-12-04: the job had unloaded itself on 1 Dec): load it again.
        _load(CHECKS_LABEL, plist_path(home, CHECKS_LABEL), launchctl)
        return True
    if not PROGRAM.exists():
        raise ScheduleError(f"{PROGRAM} doesn't exist; run `uv sync` in {REPO} first")
    _write_and_load(CHECKS_LABEL, render_checks_v3(times, daily, data_dir), data_dir, home, launchctl)
    return True


@dataclass(frozen=True)
class Installed:
    hour: int
    minute: int
    program: str


def installed(home: Path | None = None) -> Installed | None:
    """The installed job's time and program, or None if there's no plist. Raises on an unreadable one."""
    path = plist_path(home)
    if not path.exists():
        return None
    with path.open("rb") as f:
        plist = plistlib.load(f)
    when = plist["StartCalendarInterval"]
    return Installed(int(when["Hour"]), int(when["Minute"]), plist["ProgramArguments"][0])


@dataclass(frozen=True)
class InstalledChecks:
    times: tuple[tuple[int, int], ...]
    program: str


def installed_checks(home: Path | None = None) -> InstalledChecks | None:
    """The installed checks job's times and program, or None. Raises on an unreadable plist."""
    path = plist_path(home, CHECKS_LABEL)
    if not path.exists():
        return None
    with path.open("rb") as f:
        plist = plistlib.load(f)
    when = plist["StartCalendarInterval"]
    when = when if isinstance(when, list) else [when]
    return InstalledChecks(tuple(sorted((int(w["Hour"]), int(w["Minute"])) for w in when)), plist["ProgramArguments"][0])


def _hhmm(times) -> str:
    return ", ".join(f"{h:02d}:{m:02d}" for h, m in times) or "none"


def checks_mismatch(current: InstalledChecks | None, times: Sequence[time]) -> list[str]:
    """What differs between the installed checks job and `reminders.urgent_checks`."""
    wanted = tuple(sorted((t.hour, t.minute) for t in times))
    have = current.times if current else ()
    problems = []
    if have != wanted:
        problems.append(f"urgent checks run at {_hhmm(have)} but reminders.urgent_checks is {_hhmm(wanted)}")
    if current is not None and current.program != str(PROGRAM):
        problems.append(f"the checks job starts {current.program}, not this project's {PROGRAM}")
    return problems


def mismatch(current: Installed, brief_time: time) -> list[str]:
    """What differs between the installed job and what `schedule install` would write now."""
    problems = []
    if (current.hour, current.minute) != (brief_time.hour, brief_time.minute):
        problems.append(f"it runs at {current.hour:02d}:{current.minute:02d} but morning_brief.time is {brief_time:%H:%M}")
    if current.program != str(PROGRAM):
        problems.append(f"it starts {current.program}, not this project's {PROGRAM}")
    return problems


# --- launchctl ------------------------------------------------------------------------------------------


def run_launchctl(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=TIMEOUT, check=False)


class ScheduleError(Exception):
    pass


def install(brief_time: time, data_dir: Path, home: Path | None = None, launchctl: Callable | None = None) -> Path:
    """Write the plist (644, as launchd expects) and (re)load it. Returns the plist path."""
    launchctl = launchctl or (lambda args: run_launchctl(args))
    if not PROGRAM.exists():
        raise ScheduleError(f"{PROGRAM} doesn't exist; run `uv sync` in {REPO} first")
    return _write_and_load(LABEL, render(brief_time, data_dir), data_dir, home, launchctl)


def install_checks(times: Sequence[time], data_dir: Path, home: Path | None = None, launchctl: Callable | None = None) -> Path | None:
    """Write and (re)load the checks job, or remove it if there are no check times. Returns its path, or None."""
    launchctl = launchctl or (lambda args: run_launchctl(args))
    if not times:
        uninstall(home, launchctl, CHECKS_LABEL)
        return None
    if not PROGRAM.exists():
        raise ScheduleError(f"{PROGRAM} doesn't exist; run `uv sync` in {REPO} first")
    return _write_and_load(CHECKS_LABEL, render_checks(times, data_dir), data_dir, home, launchctl)


def _write_and_load(label: str, data: bytes, data_dir: Path, home: Path | None, launchctl: Callable) -> Path:
    # launchd opens StandardErrorPath before applying the job's Umask, so it would create it as 644.
    # Create it first as 600 (S-10); launchd then appends to it and keeps the mode.
    stderr = data_dir / STDERR_FILE
    stderr.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stderr.touch(mode=0o600, exist_ok=True)
    stderr.chmod(0o600)
    path = plist_path(home, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".plist.tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o644)
    _refuse_own_job(label)
    os.replace(tmp, path)
    _load(label, path, launchctl)
    return path


def inside_job(label: str) -> bool:
    """True when this process is that launchd job (launchd sets XPC_SERVICE_NAME to the job's label)."""
    return os.environ.get("XPC_SERVICE_NAME") == label


def _refuse_own_job(label: str) -> None:
    # `launchctl bootout` on the job this process runs in stops the process before `bootstrap`, leaving the job
    # unloaded (2026-12-01 12:00). Refuse instead; the caller's log records it and another process reloads.
    if inside_job(label):
        raise ScheduleError(f"won't reload {label} from inside its own job")


def _load(label: str, path: Path, launchctl: Callable) -> None:
    _refuse_own_job(label)
    launchctl(["bootout", f"{domain()}/{label}"])  # not loaded yet is fine
    out = launchctl(["bootstrap", domain(), str(path)])
    if out.returncode != 0:
        raise ScheduleError(f"launchctl bootstrap failed (exit {out.returncode}): {(out.stderr or '').strip()}")


def uninstall(home: Path | None = None, launchctl: Callable | None = None, label: str = LABEL) -> bool:
    """Unload the job and remove its plist. False if nothing was installed."""
    launchctl = launchctl or (lambda args: run_launchctl(args))
    path = plist_path(home, label)
    _refuse_own_job(label)
    launchctl(["bootout", f"{domain()}/{label}"])
    if not path.exists():
        return False
    path.unlink()
    return True


def loaded(launchctl: Callable | None = None, label: str = LABEL) -> bool:
    launchctl = launchctl or (lambda args: run_launchctl(args))
    return launchctl(["print", f"{domain()}/{label}"]).returncode == 0
