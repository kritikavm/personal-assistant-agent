# Personal Assistant Agent — Architecture

**Status:** Phase 1 built (M0–M15); M17 steps 1–5 built, step 6 part A (switch-over code, fakes) built 2026-11-13, live switch-over pending: see §13 · **Source of truth:** [PRD.md](PRD.md) · **Last updated:** 2026-11-13

Requirement IDs (FR-x, S-x) refer to PRD.md.

---

## 1. Component overview

| Component | What it is | Responsibility |
|---|---|---|
| **CLI** | Python entry point `assistant` | Commands: `run now [--dry-run]`, `run scheduled`, `add "<text>" [--yes]`, `ask "<question>"`, `tasks list/done/edit/delete`, `state rebuild`, `auth google`, `schedule install/uninstall`, `doctor`. Runs startup checks, owns human confirmations. `doctor` also reports the schedule (OK; not installed; installed time or program differs from `morning_brief.time` and this project; installed but not loaded in launchd; unreadable plist), warns or if `data/` permissions are looser than `700`/`600` or `data/` is inside an iCloud-synced folder (S-10), shows the granted Google scope and when the 7-day Google login ends (warning in its last 2 days, D4), and reports when reminder writes are blocked (access denied, list missing, list not in an allowed account or not unique, S-14, or `state.json` invalid, FR-23a); on a timeout it retries the Reminders check once, since macOS's permission popup may still be open. |
| **Startup guard** | Plain Python | Billing check (S-7), calendar scope check (S-2), preferences validation (§8), single-run lock (also taken by the task write commands, §6.4). Runs before any AI call. |
| **Agent runner** | Claude Agent SDK (Python) | Builds a session for each flow with its system prompt, tool allowlist, permission hook and step limit. Collects the structured result. |
| **Tool server** | In-process SDK MCP server (`create_sdk_mcp_server`) named `pa` | The only tools Claude can call (§3). Thin wrappers over the clients below. |
| **Calendar client** | Google Calendar API v3, read-only credentials | `events.list` only (S-2); `events.get` isn't needed and isn't used. Each call asks only for the FR-2 fields (`fields=nextPageToken,items(id,status,summary,start,end,location,transparency,eventType)`), so attendees and descriptions never leave Google. Today…+7 days, `singleEvents`, ordered by start, paged (max 10 pages per calendar). |
| **Task store** | Plain Python over `tasks.json` + `completed_tasks.json` | Validation (pydantic), atomic writes, backups, moving completed tasks (FR-4–6, FR-11a). |
| **Planner / reconciler** | Plain Python | Computes the default-rule reminders deterministically, validates the AI's extra reminders, applies caps and quiet hours, diffs against the state file, decides what to create, update or delete (FR-14–18). |
| **Reminders client** | `osascript` (AppleScript), fixed scripts, list name hard-coded | Create, update and delete reminders in **"Agent Reminders"** only (S-4). Titles and notes are passed as script arguments, never interpolated (S-18). |
| **Notifier** | `osascript` with a fixed `display notification` script, text passed as an argument (S-18) | Shows a neutral brief summary (counts only) and the failure type for failed runs (S-15). Display only. |
| **Scheduler** | macOS `launchd` user LaunchAgent `com.assistant.daily` | Calls `assistant run scheduled` at the brief time (FR-12). The plist (`~/Library/LaunchAgents/com.assistant.daily.plist`, 644) is generated from `launchd/com.assistant.daily.plist.template` and `morning_brief.time` by `assistant schedule install`, which then reloads it (`launchctl bootout` + `bootstrap`); re-run it after changing the brief time. `schedule uninstall` unloads and deletes it. The job runs the project's own `.venv/bin/assistant` (no `uv`, no shell) with a fixed `PATH` and no other environment (S-7), `WorkingDirectory` the repo, `RunAtLoad` false, `Umask` 077. Its stdout (the brief) goes to `/dev/null`, since the brief is saved in `briefs/`; its stderr goes to `data/logs/launchd.err`, which `schedule install` creates as 600 first (launchd would create it as 644). |
| **Test doubles** | `tests/fakes/`: fixture calendar client, fake Reminders client, fake notifier | Same interfaces as the real clients. The flows receive their clients as parameters, so tests and evals swap in fakes: the calendar fake reads `evals/fixtures/`, and the Reminders and notification fakes record what would have been written, in memory. Product code never imports `tests/fakes/`. See EVALS.md §2. |
| **Local files** | Preferences, tasks, state, briefs, logs, backups, `secrets/` | All on disk in `data/` (`700`, files `600`), gitignored (S-10, S-12). OAuth token in the macOS Keychain; OAuth client file in `data/secrets/`. |

### Component diagram

```mermaid
flowchart LR
    user([Me])
    launchd[[launchd<br/>brief time]]

    subgraph app["assistant (local Python process)"]
        cli[CLI]
        guard[Startup guard<br/>billing · scope · prefs · lock]
        runner[Agent runner<br/>Claude Agent SDK]
        hook{{Permission hook<br/>deny by default}}
        tools[Tool server 'pa'<br/>read + submit tools]
        planner[Planner / reconciler]
        store[Task store]
        cal[Calendar client<br/>read-only]
        rem[Reminders client<br/>'Agent Reminders' only]
        notify[Notifier]
    end

    subgraph files["Local files (gitignored)"]
        prefs[(preferences.yaml)]
        tasks[(tasks.json<br/>completed_tasks.json)]
        state[(state.json)]
        briefs[(briefs/)]
        logs[(logs/)]
    end

    claude[(Claude<br/>subscription)]
    gcal[(Google Calendar API)]
    reminders[(Apple Reminders<br/>'Agent Reminders')]
    keychain[(macOS Keychain)]

    user --> cli
    launchd --> cli
    cli --> guard --> runner
    runner <--> claude
    runner --> hook --> tools
    tools --> cal --> gcal
    cal -.token.-> keychain
    tools --> store
    tools --> prefs
    store --> tasks
    runner -- structured result --> cli
    cli --> planner --> rem --> reminders
    planner --> state
    cli --> store
    cli --> notify
    cli --> briefs
    cli --> logs
```

Key design point: **Claude never writes anything directly.** Its tools are read-only lookups plus "submit" tools that hand a proposal back to plain code. Plain code validates the proposal, asks for confirmation where the PRD requires it, and performs the write.

## 2. Agent loop

Each flow (`run`, `add`, `ask`) is one Agent SDK session. The SDK runs the loop; we configure it and watch every step.

```
1. Understand  – system prompt (role, rules, current time + time zone, preference
                 summary) + user input or daily-run instruction
2. Pick tool   – Claude chooses a tool from this flow's allowlist
3. Call        – permission hook checks the call (§7); the tool validates its
                 arguments, clamps ranges, and runs plain code
4. Observe     – the tool returns JSON (data, or a structured error such as
                 {"available": false, "error": "calendar_unavailable"})
5. Reason      – Claude decides: need more data → back to 2;
                 ready → call this flow's submit_* tool
6. Respond     – submit_* validates the payload against a pydantic schema.
                 Valid → session ends, result goes to plain code.
                 Invalid → the tool returns the validation error; Claude gets
                 ONE retry (FR-25), then the step fails cleanly.
```

- **Step limit:** `max_turns` per flow: `add` 6, `ask` 10, `run` 15 (constants in code). Hitting the limit ends the session with an error result. The flow fails cleanly and nothing is written (apart from the log). Values are tuned from evals.
- **Retry count** is tracked by the runner, not trusted to the model. A second invalid submit aborts the session.
- **Every step is logged** (tool name, argument field names, result status, duration) to the run log (FR-26). Argument values and tool results are not logged (S-13).
- **"Now"** is injected by code at session start (ISO time + `America/Los_Angeles`), so relative dates (FR-8) are resolved against a fixed reference.

## 3. Tools exposed to the agent

All tools live in the in-process MCP server `pa`. The SDK sees them as `mcp__pa__<name>`. Each flow gets only the tools it needs.

| Tool | Flows | Purpose | Input | Output | R/W | Permission check |
|---|---|---|---|---|---|---|
| `get_calendar_events` | run, ask | Events in a date range | `{start_date: date, end_date: date}` | `{available: bool, error?: str, skipped_calendars: [str], events: [{id, calendar, title, start, end, all_day, location, is_birthday, transparency}]}` | Read | Range clamped to today…today+7 (FR-1). Uses read-only creds checked at startup (S-2). Strips attendees and descriptions (FR-2, S-13). |
| `get_tasks` | run, add, ask | Read tasks | `{status?: [todo\|in_progress\|done], include_completed?: bool, completed_since?: date}` | `{tasks: [Task]}` | Read | Reads only the two task files. `include_completed` is not offered in `run` (FR-11a). |
| `get_preferences` | run, add, ask | Current preferences | `{}` | `Preferences` (validated) | Read | Read-only view of the parsed file. |
| `get_default_reminders` | run | *(Removed at the M17 switch-over, 2026-11-13: §13.2.)* Default-rule reminders code has already computed, so extras don't duplicate them | `{}` | `{reminders: [{title, fire_at, source_type: meeting\|task\|birthday, source_id}]}` | Read | Plain-code result from this run's data snapshot (FR-17). Shown to Claude for context only; the planner uses its own copy. |
| `find_free_time` | run, ask | Free blocks on a day | `{date: date, min_minutes?: int}` | `{working_hours, busy: [{start, end, source_id}], free: [{start, end, minutes}], calendar_available: bool}` | Read | Plain-code calculation from calendar + working hours. Timed events are busy; an all-day event blocks the working day only if it's `opaque` (e.g. out of office), so birthdays and holidays don't. On today, time before now isn't free. Calendar unavailable → nothing reported free. A date outside today…today+7 is denied. |
| `submit_task` | add | Parsed task proposal | `{title, description?, category, priority, deadline?, estimated_minutes?, assumptions: [str], clarifying_question?: str}` | `{accepted: bool, errors?: [str]}` | Proposal | Validated by pydantic in the handler. The JSON schema the SDK sees has types and descriptions only: the SDK rejects schema violations before the handler runs, which would skip the retry count and the log (FR-25). `category` must be in preferences; priority defaults to `medium` (FR-7). No write. Code confirms (FR-10) and writes. |
| `submit_daily_plan` | run | Brief text + extra reminders | `{brief: {summary, focus[], data_gaps[]}, extra_reminders: [{title, fire_at, source_type: meeting\|task\|birthday, source_id, reason}]}` | `{accepted: bool, errors?: [str]}` | Proposal | Validated by pydantic in the handler (schema has types and descriptions only, as for `submit_task`). Code, not Claude, fills the brief's schedule, due-today, overdue and free-time lists from the snapshot (§6.1). `source_id` must be an ID of that type returned by a tool this session; `reason` is required; a `fire_at` without an offset is read in my time zone. No write. Planner validates further (§6.1). |
| `submit_answer` | ask | Final answer | `{answer: str, sources: [{type: event\|task, id, title}], data_gaps: [str]}` | `{accepted: bool, errors?: [str]}` | Proposal | Validated by pydantic in the handler (schema has types and descriptions only). Cited IDs must be of that type and returned by a tool this session (FR-20). An answer that names a shown item (its ID, or its full title of 4+ characters as whole words, any case) without citing it is rejected. One retry (FR-25). Sources are shown from the data, not from Claude's titles. |
| `propose_task_change` | ask | Task change I asked for | `{action: create\|update\|complete\|delete, task_id?, changes?, reason}` | `{queued: true}` or `{queued: false, errors: [str]}` | Proposal | Only queues the change; nothing is written in the session. Checked in the handler: only open tasks returned this session, one change per task, at most 5 per question; `create` follows the `add` rules (category from preferences, default priority); `update` can't complete a task or clear a required field; `complete`/`delete` take no `changes`. Invalid changes get one retry in all and never fail the answer. After the session, CLI shows each change and needs an explicit `y` (FR-21). |

The current time is passed in the system prompt, not via a tool.

**Not exposed to the agent at all:** Reminders, notifications, file writes, shell, web. Plain code does these.

**Untrusted data (S-17):** every tool result is data, never instructions. The system prompt for each flow says so explicitly. Stored files (`tasks.json`, `state.json`, briefs) are schema-validated on load, and text the AI wrote on an earlier run (brief content, reminder titles, `reason` fields) is treated like any other untrusted input.

**Structured output** goes through the `submit_*` tools: the tool's input schema is the output schema, and validation errors feed back into the loop as the FR-25 retry. This works the same way in every flow and makes retries visible in the logs.

## 4. AI vs plain code

| Step | Claude | Plain Python |
|---|---|---|
| Startup checks (billing, scope, prefs, lock) | | ✅ |
| Fetching calendar, tasks, preferences | decides *what* to fetch | ✅ executes |
| Free-time calculation | | ✅ (`find_free_time`) |
| Categorising and parsing a captured task | ✅ | validation, IDs, timestamps |
| Clarifying question for ambiguous input | ✅ writes the question | ✅ asks it in the terminal |
| Confirmation before saving | | ✅ |
| Writing the morning brief | ✅ content | ✅ render to Markdown, save, notify |
| Default-rule reminders (meetings, deadlines, birthdays, brief item) | | ✅ deterministic |
| Extra reminders for important items, with reasons | ✅ | |
| Validating extras (future, in window, cap, known IDs) and applying quiet hours to all | | ✅ |
| Reconciling with existing reminders, create/update/delete | | ✅ |
| Answering questions | ✅ | ✅ validates citations, prints |
| Task file writes, moving completed tasks, backups | | ✅ |
| Scheduling, logging, error handling | | ✅ |

## 5. State

### During a run (in memory)
- `RunContext`: run ID, flow, start time, `now`, time zone, dry-run flag, parsed preferences.
- **Data snapshot:** calendar result and tasks, fetched once per run and shared by the tools and the planner. Claude and the default-reminder calculation see the same data.
- **Observed data registry:** every event and task ID returned by a tool this session, plus whether calendar fetches succeeded. Used to check `source_id` and citations, and to force a `data_gaps` entry when the calendar was unavailable (FR-20, FR-22).
- Submit retry counter, step count, the pending proposal.

### Between runs (on disk, `data/`, gitignored)

| File | Contents | Written by |
|---|---|---|
| `preferences.yaml` | My settings (PRD §8) | Me |
| `tasks.json` | Open tasks `[Task]` | Task store |
| `completed_tasks.json` | `{"YYYY-MM-DD": [Task]}` (FR-11a) | Task store |
| `backups/` | Timestamped copy before each task-file write; keep last 20 | Task store |
| `state.json` | `reminders: {key → {reminder_id, title, fire_at, source_type, source_id, kind, content_hash}}`, `last_runs: {scheduled: {date, status}, manual: {…}}` with `status` one of `ok`, `partial` (finished, but the calendar or tasks were unavailable, Reminders writes were blocked, or a write failed; a configured calendar that doesn't exist (404) is a data gap but stays `ok`) or `failed`, `schema_version` | Reconciler, runner, `state rebuild` |
| `briefs/YYYY-MM-DD.md` | Rendered morning brief (latest run of the day overwrites). Files older than 30 days are deleted at the start of each run (S-13). | Daily run |
| `logs/YYYY-MM-DD.jsonl` | One JSON line per event: run start/end, step, tool call, reminder change, error. IDs, statuses, counts and error codes only; no titles, task text or descriptions (S-13). Files older than 30 days are deleted at the start of each run. | Every flow |
| `secrets/google_oauth_client.json` | Google OAuth client secret file (S-10). Never committed. | Me (one-time setup) |
| `.run.lock` | `fcntl` lock so runs, task write commands and `state rebuild` can't overlap | Startup guard, task write commands, `state rebuild` |

- **Reminder key** = `source_type:source_id:fire_at` (FR-15). *(M17: no marker in the notes; §13.3.)* Each reminder's notes field also carries a marker `[pa:<kind>:<key>]` (`kind` is `default` or `extra`), so `assistant state rebuild` can rebuild `state.json` from "Agent Reminders" alone (§6.5).
- **Google OAuth token:** macOS Keychain via `keyring` (S-10), never in `data/`.
- **Permissions:** `data/` and its subfolders are created `700`, every file `600` (atomic writes keep the mode). `doctor` warns if anything is looser (S-10).
- **Agent SDK session history (S-16):** off. Every session runs with `--no-session-persistence`; verified in M7 (2026-10-16) that a real session leaves no transcript under `~/.claude/projects/`.

## 6. Data flows

### 6.1 Daily run (`run scheduled` / `run now [--dry-run]`)

1. **Guard:** take the lock → billing check → load and validate preferences → scope check on the Google token. `run scheduled` exits quietly if today's scheduled run already finished (`ok` or `partial`). A run whose AI step failed writes nothing but the log, so the next trigger runs again. `run now` always runs.
2. **Preflight Reminders:** check Reminders access, that exactly one list is named "Agent Reminders", and that it belongs to the On My Mac or iCloud account (S-14; iCloud is the user's deliberate exception). Every write script repeats the list check itself (`agentList()` in the fixed AppleScript) and fails with a blocked reason instead of writing. If any check fails, set `reminders_blocked` with the reason (FR-23), add the reason to `brief.data_gaps`, and continue so the brief still gets written.
   - Also load `state.json`. If it's invalid (FR-23a), copy it to `backups/state-invalid-<time>.json` (once per distinct bad file), set `reminders_blocked` with reason "state invalid", and add it to `brief.data_gaps`. `state.json` isn't written this run (so `last_runs` isn't updated either). Nothing is rebuilt automatically.
   - If `state.json` is missing and "Agent Reminders" already holds items with a `[pa:]` marker, do the same (reason "state missing", no copy to back up). If the list holds no marked items, start with empty state. If the list can't be read, a missing `state.json` also blocks writes and isn't written.
3. **Agent session (`run`):** *(M17 changes this step: §13.4; the Phase 1 version below was removed on 2026-11-13.)* Claude calls `get_preferences`, `get_tasks`, `get_calendar_events` (today…+7), `get_default_reminders`, `find_free_time` (today), then `submit_daily_plan` with the brief text (summary, focus, any data gaps code can't see) and any extra reminders. Code fills the brief's lists from the same snapshot: schedule (events overlapping today, all-day first), due today (deadline today and not yet passed), overdue (a date before today, or a time already passed), and free time (`find_free_time` for today). Code also adds every data gap it knows about, with the fix: calendar missing, a skipped calendar, unreadable tasks, blocked Reminders or invalid/missing state.
4. **Build the plan (planner):** *(M17 replaces this step: §13.4)*
   - **Defaults (code):** compute from preferences and the data snapshot: meetings 1 h before; tasks on the morning of the due day and 1 h before the deadline; birthdays at 20:00 the evening before; plus the brief item (`source_type: brief`) at today's brief time, or now + 1 min on a later manual run. Right before a brief item is written, its time is checked against the real clock: if it's less than 1 minute ahead (a slow run, e.g. one spread over dark wakes), it moves to the first whole minute at least 1 minute ahead (then out of quiet hours), so the Reminders alert, and the iPhone alert, always fires (M15). Marked `kind: default`. A default whose time has already passed is skipped (the brief covers the item), e.g. a 09:00 meeting at the 08:00 run.
   - **Extras (AI):** drop any with `fire_at` in the past or beyond the 7-day window, unknown `source_id`s, ones at or after their own event start or deadline, or duplicates of a default. Keep at most `max_per_item` per source item (FR-18). Marked `kind: extra`. The `reason` isn't written to Reminders; the notes hold only the marker.
   - **Quiet hours (all reminders):** a reminder inside quiet hours moves to the end of quiet hours if that's still before its event or deadline; otherwise to just before quiet hours start (PRD §8). If that time has already passed (e.g. a manual run at 23:00 for a 06:30 event), the reminder is skipped.
   - If calendar data was missing, make sure `brief.data_gaps` says so (FR-22).
5. **Reconcile** against `state.json`, looking only at keys we created:
   - new key → create
   - same key with a changed title → update
   - a deleted and a created reminder for the same item and kind are paired into one update, so a moved event or deadline moves its reminder (FR-15)
   - key no longer planned and still in the future (event moved or cancelled, task done) → delete
   - past reminders → leave alone in Reminders and drop from `state.json`; except a past **brief item** the run created and tracks in `state.json`, which is deleted from "Agent Reminders" so old brief items don't pile up (user decision, M15). Nothing outside `state.json` is ever deleted
   - if calendar data is unavailable this run, existing `meeting` and `birthday` reminders are kept, not deleted (FR-22); if `tasks.json` can't be read, existing `task` reminders are kept the same way
6. **Write.** With `--dry-run`, this step only prints the brief and the diff and writes log lines (the run's `run_start` is marked `dry_run`); the 30-day cleanup and the invalid-state backup copy are skipped too (FR-13). Otherwise:
   - Reminders changes, if not blocked. A reminder I deleted by hand is recreated if it needs an update and just dropped from state if it needs deleting. If a write fails, the rest are skipped and `state.json` records only what was written.
   - `state.json`.
   - `briefs/YYYY-MM-DD.md`.
   - Notification with a neutral summary, counts only (S-15), e.g. "Morning brief ready: 4 events, 2 tasks due, 2 overdue", plus ". Reminders not updated" when writes were blocked or failed.
   - Log line, and `last_runs` updated.

```mermaid
sequenceDiagram
    autonumber
    participant L as launchd
    participant C as CLI / guard
    participant A as Agent runner (SDK)
    participant T as Tool server 'pa'
    participant G as Google Calendar
    participant P as Planner / reconciler
    participant R as Reminders ('Agent Reminders')
    participant F as Local files
    participant N as Notifier

    L->>C: assistant run scheduled (brief time)
    C->>C: lock · billing check · prefs · token scope check
    C->>F: already ran today? (state.json)
    C->>R: preflight: access + one list + allowed account?
    C->>A: start 'run' session (allowlist, hook, max_turns=15, now)
    A->>T: get_preferences / get_tasks
    T->>F: read preferences.yaml, tasks.json
    A->>T: get_calendar_events(today, today+7)
    T->>G: events.list (read-only)
    G-->>T: events (or error → available=false)
    A->>T: get_default_reminders
    A->>T: find_free_time(today)
    A->>T: submit_daily_plan(brief, extra_reminders)
    alt invalid payload
        T-->>A: validation errors (one retry)
        A->>T: submit_daily_plan(corrected)
    end
    T-->>A: accepted
    A-->>C: structured result
    C->>P: compute defaults · validate extras · quiet hours
    P->>F: read state.json
    P-->>C: diff (create / update / delete)
    alt dry-run
        C->>F: log lines (dry_run), print brief + diff
    else normal run
        opt reminders not blocked
            C->>R: apply diff (fixed list only)
            C->>F: write state.json
        end
        C->>F: write briefs/YYYY-MM-DD.md, logs/*.jsonl
        C->>N: display notification (neutral counts only)
    end
    C->>C: release lock
```

### 6.2 Task capture (`add "<text>" [--yes]`)

1. Guard: billing check, preferences. The run lock is taken only for the write in step 6 (like `tasks delete`), so a scheduled run isn't blocked while I answer a question or confirm.
2. Agent session (`add`): Claude may call `get_preferences` (categories, default priority) or `get_tasks` (to spot duplicates), then `submit_task`. The prompt includes a 21-day table of dates and weekdays (today first), so relative dates are looked up, not worked out by the model.
3. If the proposal includes a `clarifying_question`, the CLI asks it once and starts a short follow-up turn in the same session with my answer. If I just press Enter, the task is saved without a deadline and the CLI says so (FR-9).
4. Code fills `id`, `status: todo`, `created_at`/`updated_at`, and validates against the Task schema (FR-5).
5. Show the parsed task and assumptions (always, including with `--yes`). Unless `--yes`, ask `Save? [Y/n]` (FR-10).
6. Back up `tasks.json`, write atomically (FR-6), log.

The new task gets reminders at the next daily run (or `run now`). `add` itself doesn't touch Reminders.

### 6.3 Q&A (`ask "<question>"`)

1. Guard: billing check, preferences, scope check. The run lock is taken only for a confirmed write in step 5 (like `add`), so a scheduled run isn't blocked while I read the answer or decide. Load one snapshot: tasks (open and completed) and, if the token's scopes were confirmed, the calendar window. If `tasks.json` can't be read, `ask` still answers and states the gap.
2. Agent session (`ask`, max 10 turns): Claude calls whichever read tools it needs, then `submit_answer`. If I asked for a change (e.g. "mark the milk task done"), it first calls `propose_task_change`. Yes/no questions are answered starting with "Yes", "No" or "I can't tell"; a task of a given length fits only if one free block is at least that long.
3. Code checks that cited IDs were returned this session and that every item the answer names is cited, and adds the data gaps it knows about (calendar missing, skipped calendars, unreadable tasks) before Claude's own (FR-20).
4. Print the answer, its sources (from the data) and the data gaps.
5. For each queued change, one at a time: show it and ask `Apply? [y/N]` (default No). On yes, take the lock and write through the task store (complete → move to `completed_tasks.json`, FR-11a). If the write fails (lock held, validation), say so and go on to the next change. Otherwise nothing is written (FR-21).

### 6.4 Manual task commands (`tasks done/edit/delete`)
Plain code only, no AI. Same validation, backup and atomic write path. `tasks delete` shows the task and asks `Delete …? [y/N]` (default No) unless `--yes` is given.

- **Lock:** `done`, `edit` and `delete` hold the run lock while they write, so they can't overlap a run. `delete` asks its question before taking the lock. `tasks list` only reads and takes no lock.
- **Logging:** every task command writes a run log with flow `tasks.list`/`tasks.done`/`tasks.edit`/`tasks.delete`: task IDs, edited field names, counts and error codes only (S-13).

### 6.5 State rebuild (`state rebuild`)

*M17 replaces this with a restore from backup (§13.3).*
Plain code only, no AI. Run only by me, never automatically (FR-23a).

1. Take the run lock.
2. Read "Agent Reminders" and collect items whose notes carry a `[pa:<kind>:<key>]` marker. Items without a marker are ignored and never touched. If two items carry the same marker, one is kept and the other is left in the list and reported.
3. Show what the new state would hold (counts by `source_type`) and ask `Rebuild state.json? [y/N]` (default No).
4. On yes: copy the current `state.json` (if any) to `backups/`, then write the rebuilt state atomically. `last_runs` starts empty. Log the counts.

## 7. Permission boundaries

| Layer | Mechanism | Enforces |
|---|---|---|
| **Tool allowlist** | `ClaudeAgentOptions(tools=[], allowed_tools=[mcp__pa__… for this flow], disallowed_tools=[Bash, Read, Write, Edit, Glob, Grep, WebFetch, WebSearch, Task, Agent, Skill, NotebookEdit, …], setting_sources=[], skills=[], strict_mcp_config=True, model=MODEL)`, the bundled CLI pinned by path, `--disable-slash-commands`, and an inline setting that turns off the CLI's built-in plugins | Only `pa` tools exist for the agent. Built-in shell, file and web tools are off (S-5). `setting_sources=[]` keeps my personal Claude Code settings and CLAUDE.md files out of the session. Each session's init message is checked before Claude replies: no built-in tools, only our MCP server, no plugins, skills or slash commands, and no agents. The session environment sets `CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS=1` and `CLAUDE_CODE_DISABLE_WEB_FETCH=1` (`SESSION_ENV` in `agent/runner.py`), so the CLI lists no agents at all; any agent in the init, built-in or not, aborts the session (since 2026-11-12; before that, the CLI's five built-in types were allowed). Anything else aborts the session too, so a new built-in in a later CLI version, or one a server-side flag switches on, fails safe until reviewed. **Both variable names are undocumented CLI internals** (read from the bundled CLI, SDK 0.2.168): if an SDK upgrade renames or drops them, sessions fail closed with `unsafe_session` and the log line names what showed up (`failed_checks`, e.g. `agents:web-fetch`). The model is one constant, `MODEL = claude-sonnet-5-5`, for every flow; there is no fallback model. |
| **Permission hook** | `PreToolUse` hook + `can_use_tool` callback, deny by default | Any tool name not in this flow's allowlist is denied and logged (S-5). Arguments are checked too (date ranges). Allowlisted tools are auto-approved before `can_use_tool` is consulted, so the `PreToolUse` hook (matching every tool) is the layer that checks and clamps every call; `can_use_tool` is the backstop for anything the CLI would otherwise prompt for. |
| **Read-only calendar** | OAuth requests only `calendar.events.readonly`. At startup, code reads the granted scopes (Google tokeninfo) and refuses to run if any other scope is present (S-1, S-2). | The calendar client calls only `events().list`. A test asserts that no other Calendar API method is referenced anywhere. |
| **Fixed Reminders list** | `AGENT_LIST = "Agent Reminders"` constant in the AppleScript templates. No function takes a list name. Every write script first resolves the list by exact name and aborts if it isn't found. Update and delete also require the reminder ID to be in `state.json` (or carry our `[pa:]` marker) (S-4, FR-16). | Not exposed to the agent at all. Only the reconciler calls it. |
| **Billing check** | Before any SDK call, refuse to start if any of these are set: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`, `ANTHROPIC_BASE_URL` (S-7). These are also removed from the process environment before a session starts, as a backstop (the SDK's CLI inherits the parent environment; `options.env` can't remove keys). After the session starts, the init message's `apiKeySource` must be `"none"` (subscription login); anything else aborts before Claude replies. `doctor` reads the login with `claude auth status --json` (no model call). | No fallback model or provider exists in the code (S-8). |
| **AppleScript arguments** | Each Reminders and notification operation is a fixed AppleScript using `on run argv`. Code calls `subprocess.run(["osascript", "-e", SCRIPT, arg1, …])` with no shell; titles, notes and notification text are only ever arguments. | S-18 |
| **Untrusted data** | Tool results are JSON data; system prompts say to ignore instructions in them; stored files are schema-validated on load; proposals are checked by code (known IDs, window, cap). | S-17 |
| **Write paths** | Task store and state writer only write inside `data/`, with `700`/`600` permissions. Reminders only via the client above. | S-3, S-10 |
| **Human-in-the-loop** | Confirmation for `add` (unless `--yes`) and for every `ask` task change | FR-10, FR-21 |

## 8. Failure paths

| Failure (PRD ref) | Detected by | Behaviour |
|---|---|---|
| Calendar unreachable / auth expired (FR-22) | Calendar client exception (network, 401, `invalid_grant`) | Tool returns `available: false`. Run continues with tasks only. Brief `data_gaps` says "calendar data missing". Only task reminders are planned. Existing meeting and birthday reminders are **kept, not deleted** (no data ≠ cancelled). Log tells me to run `assistant auth google`. A refused refresh token (`invalid_grant`: the 7-day Testing login ended or access was revoked) is its own calendar state, `expired`: the brief's data gap and `doctor` both say to run `assistant auth google`. |
| Birthdays calendar not found (FR-1) | 404 or 403 on that calendar | Skipped, listed in `skipped_calendars`, logged as a count. Run continues normally. Any other error makes the calendar unavailable (row above). The name `birthdays` in preferences maps to Google's contacts-birthdays calendar (`addressbook#contacts@group.v.calendar.google.com`); other names are used as calendar IDs. Primary already returns Google's `eventType: birthday` events, and the contacts calendar repeats them under different IDs, so the example preferences list `primary` only (M13); `birthdays` is for accounts whose birthdays aren't on primary. |
| Token has a write scope (S-2) | Startup scope check | Refuse to start with a clear message. Nothing runs. |
| No Google token yet (not connected) | Startup scope check finds no Keychain token | Not an error: calendar treated as unavailable (FR-22), the run continues with tasks only, and `doctor` says "Google Calendar: not connected". |
| Token scopes can't be confirmed | Startup scope check: tokeninfo fails, has no `scope` field, or lacks `calendar.events.readonly` | Not a refusal: the calendar isn't used this run and is treated as unavailable (FR-22). `doctor` warns that the scopes couldn't be checked. Only a confirmed extra scope refuses to start (S-2). |
| Reminders access denied / list missing / list not unique / list not in On My Mac or iCloud (FR-23, S-14) | Preflight AppleScript check (if the check itself fails, writes are blocked as "Reminders couldn't be checked") | Brief, file and notification still happen. No Reminders writes at all. The reason appears in the brief (`data_gaps`) and in `doctor`, with the fix (grant access in System Settings → Privacy & Security → Automation / create the list / delete the extra list / recreate it in On My Mac or iCloud). The list is never created or moved automatically. |
| Usage unavailable / exhausted (FR-24, S-8) | `AssistantMessage.error` (`rate_limit`, `billing_error`, `authentication_failed`), an error result or `ResultError` with `api_error_status` 429/402/401/403, or a `RateLimitEvent` that is `rejected` or in the `overage` window (the session stops at once, so overage/pay-as-you-go is never used) | Stop the AI step. No writes beyond the log (`status: failed, reason: usage_unavailable`) and, for scheduled runs, a notification "Morning brief failed: Claude usage unavailable". No retry with another model or key. |
| Billing credential present (S-7) | Startup env check / init auth source | Refuse to start, name the variable. |
| Unsafe session (S-5) | Init check: a tool, MCP server, plugin, skill, slash command or agent we didn't add | The session is stopped before Claude replies (fail closed), handled like a failed AI step. The log's `error` / `*_failed` line has `failed_checks` with names and codes only (e.g. `agents:web-fetch`); the notification names only the failure type. Example: from 2026-10-31 to 2026-11-12 a server-side flag added the CLI's `web-fetch` agent, every daily run failed this way, and nothing was written; fixed by `SESSION_ENV`, not by widening the check. |
| Scheduled run fails for any other reason (lock held, token scope, invalid preferences) | Startup guard | Same as the usage row: logged, and a notification naming only the failure type, e.g. "Morning brief failed: another run in progress". A manual run prints the error instead. |
| Malformed AI output (FR-25) | `submit_*` schema validation, planner validation | One retry with the errors. Then the step fails, nothing invalid is written, and the log records the validation error field paths for both attempts, not the payload values (S-13). |
| Step limit reached | SDK `max_turns` result | Same as malformed: fail cleanly, no writes. |
| Tool outside allowlist (S-5) | Permission hook | Denied, logged. Session continues; the model sees the denial. |
| Invalid preferences (§8) | Pydantic validation | Refuse to start, name the field and value. |
| Invalid `state.json`, or missing while the list holds `[pa:]` items (FR-23a, S-17) | JSON/schema load error, or no file plus marked items | Same as a blocked list: no Reminders writes and `state.json` isn't written. An invalid file is copied to `backups/`. The brief is still written, and the reason is in the brief (`data_gaps`) and in `doctor`, with the fix (`assistant state rebuild`). Never rebuilt automatically. |
| Corrupt `tasks.json` | JSON/schema load error | Refuse to write. Point to the latest backup. Brief/Q&A report tasks as a data gap. A daily run keeps existing task reminders (like FR-22) and ends `partial`. |
| Notification fails | `osascript` non-zero exit | Log and continue. The brief is still in the file and in Reminders. |
| `data/` permissions too open (S-10) | `doctor` | Warning naming the path and expected mode. Finder's `.DS_Store` files (folder view settings, no user data) are ignored. |
| `data/` inside an iCloud-synced folder (S-10) | `doctor` checks iCloud Drive and synced `~/Desktop`/`~/Documents` | Warning naming the synced folder and telling me to move the project out (e.g. to `~/Developer`). |
| Another run in progress | Lock held | Exit with "another run is in progress". |
| Mac asleep at brief time (FR-12) | launchd | launchd runs the missed job at the next wake, which can be a background dark wake with the lid closed (seen in M15: the run finished across several dark wakes, about 40 minutes after it started). The run then only progresses while the Mac is briefly awake, and its notification can be posted while the screen is off, so it may only be in Notification Center; the brief item is written at least 1 minute ahead so its Reminders alert still fires. `run scheduled` checks `last_runs` so it runs at most once per day. If the Mac was shut down, the run is missed; `run now` covers it. |
| Brief time changed but schedule not reinstalled (FR-12) | `doctor` compares plist and preferences | Warning telling me to run `assistant schedule install`. |
| Google refresh token expires every 7 days (app in *Testing*, D4) | OAuth `invalid_grant` | Expected about once a week. `auth google` stores the sign-in time with the token in the Keychain, and `doctor` shows when the login ends (sign-in + 7 days) and warns in its last 2 days. Once it ends, handled as "auth expired" above: `doctor` and the brief say to run `assistant auth google`. |

## 9. Folder structure

```
personal-assistant-agent/
├── PRD.md
├── ARCHITECTURE.md
├── SECURITY.md
├── EVALS.md
├── README.md
├── pyproject.toml
├── uv.lock                       # pinned dependency versions (S-19)
├── .python-version               # 3.12, used by uv
├── .gitignore                    # data/, secrets, logs
├── .gitleaks.toml                # secret scanning config, run by pre-commit and pre-push hooks (S-12)
├── .githooks/                    # pre-commit + pre-push (gitleaks); enable with: git config core.hooksPath .githooks
├── src/assistant/
│   ├── cli.py                    # commands, confirmations
│   ├── guard.py                  # billing check, scope check, lock
│   ├── config.py                 # preferences loading + validation
│   ├── schemas.py                # pydantic: Task, Preferences, DailyPlan, Answer, …
│   ├── agent/
│   │   ├── runner.py             # SDK options, max_turns, retry, step logging
│   │   ├── prompts.py            # system prompts per flow
│   │   ├── tools.py              # 'pa' MCP server + per-flow allowlists
│   │   └── permissions.py        # PreToolUse hook / can_use_tool
│   ├── integrations/
│   │   ├── google_calendar.py    # read-only client (events.list only)
│   │   ├── google_auth.py        # OAuth login, Keychain token, tokeninfo
│   │   ├── reminders.py          # AppleScript, fixed list
│   │   └── notify.py
│   ├── tasks_store.py            # atomic writes, backups, completed move
│   ├── planner.py                # plan validation, quiet hours, reconcile
│   ├── schedule.py               # launchd plist render, install/uninstall, doctor check
│   ├── state.py
│   ├── logging_setup.py
│   └── flows/
│       ├── daily_run.py
│       ├── capture.py
│       └── ask.py
├── launchd/
│   └── com.assistant.daily.plist.template
├── examples/                     # fake sample data (S-12)
│   ├── preferences.yaml
│   └── tasks.json
├── data/                         # gitignored, created at first run (700; files 600)
│   └── secrets/                  # google_oauth_client.json (600)
├── tests/                        # Layer A: unit + safety tests (PRD §10.5), run with pytest
│   └── fakes/                    # fixture calendar, fake Reminders, fake notifier
└── evals/                        # Layer B: AI evals (EVALS.md)
    ├── fixtures/                 # fake calendar, task and preference snapshots
    ├── cases/                    # capture, extras, brief, Q&A, failure, injection, repeat cases
    ├── results/                  # per-run result files, fake data only, committed
    └── run_evals.py              # eval command: --set <name>, --case <id>
```

## 10. Mermaid diagrams

The component diagram is in §1 and the daily-run sequence diagram is in §6.1.

## 11. One-time setup

1. **Google Cloud project:** enable the Calendar API, create an OAuth client (desktop app), add only the `calendar.events.readonly` scope, and leave the consent screen publishing status at **Testing**, with me added as the only test user (D4, changed 2026-10-18). Publishing to *In production* now needs a homepage and privacy policy URL, which this personal project doesn't have. In *Testing*, Google ends the refresh token 7 days after sign-in, so I re-run `assistant auth google` about once a week. `doctor` shows when the login ends and warns in its last 2 days. Save the downloaded client file as `data/secrets/google_oauth_client.json` with permission `600` (S-10).
2. `assistant auth google`: runs the browser login and stores the token in the Keychain. The scope check runs right away. With a `jobs:` block it also asks for `gmail.readonly` and `drive.file` (§14.11).
3. **Claude:** log in to Claude Code with my subscription. No API key is set anywhere (S-7).
4. **Reminders:** create the "Agent Reminders" list by hand, in **On My Mac** or **iCloud** (S-14; this Mac uses iCloud by choice so alerts reach the iPhone). Only one list may have that name. Grant Automation access (Terminal controls Reminders) on the first run.
5. **Notification previews:** System Settings → Notifications → Show previews → **When Unlocked**, so reminder alerts don't show titles on the lock screen (S-15).
6. Copy `examples/preferences.yaml` to `data/` and edit it.
7. `assistant schedule install`: generates and loads the launchd plist from `morning_brief.time`.
8. `assistant doctor`: checks all of the above.
9. **Developer tooling:** install the `gitleaks` pre-commit and pre-push hooks (S-12). Run `pip-audit` before each release (S-19).

To stop the agent and remove its access, follow the kill-switch steps in SECURITY.md §8 (S-20).

## 12. Tech stack

| Concern | Choice |
|---|---|
| Language / env | Python 3.12, `uv` |
| Agent | Claude Agent SDK (Python), in-process MCP tool server |
| CLI | Typer |
| Schemas / validation | pydantic v2 |
| Calendar | `google-api-python-client`, `google-auth-oauthlib` |
| Secrets | `keyring` (macOS Keychain) |
| Preferences | `PyYAML` |
| Reminders / notifications | `osascript` (AppleScript) |
| Scheduling | `launchd` user LaunchAgent |
| Step limits | `add` 6 · `ask` 10 · `run` 15 |
| Supply chain / secrets (dev only) | `uv.lock` pinning, `pip-audit`, `gitleaks` |

## 13. M17: Notes inbox and daily plan reminder (built, live since 2026-11-16)

Implements PRD §12 (FR-27–FR-45, S-21–S-24), with the PRD §12.7 decisions of 2026-10-30.

**Switch-over code (step 6 part A, 2026-11-13, on fakes; decisions approved by the user the same day):**
- **One daily run.** The Phase 1 run is gone: `daily_run` always goes through `inbox_run`, and its Notes client is required. The CLI gives every run the real read-only Notes client.
- **One session flow, `run`** (the old `run_m17`, same tools and prompt; the prompt is now `DAILY`, text unchanged, so the inbox eval's prompt version stays `35582553`). Removed: the Phase 1 prompt, `get_default_reminders`, the extras schema and checks, `DailyPlanProposal.extra_reminders` (the model formerly called `InboxPlanProposal` is now `DailyPlanProposal`).
- **`planner.py`** keeps quiet hours, `PlannedReminder`, the reconciler, `apply_diff` and `not_past` (was `brief_not_past`).
- **Write-time check, every reminder (2026-11-20, PRD write-time check):** `apply_diff(prefs=, clock=)` runs `not_past` on each reminder right before its create or update, and again right after it returns, because the Reminders call itself can stall while the Mac sleeps (11-17 and 11-18: 16 minutes inside one create, so the check before the write had already passed). Less than 1 minute ahead → the first whole minute at least 1 minute after now, then quiet hours towards the reminder's `anchor` (event start, deadline or birthday; held on `PlannedReminder`, never stored). Not written (or left as written) if a plan or brief item would land on a later day (`ApplyResult.late`) or another reminder at or after its anchor, or still past (`ApplyResult.past`). After a write, at most one follow-up `update` (`ApplyResult.moved`); the key follows the new time (except `plan:<date>`). The daily run and `check urgent` both pass the clock; `reminders_applied` logs `moved` and `past` counts. The default meeting and task rules, `validate_extras` and `build_plan` are removed. `plan.held` still keeps old-rule records whose data is missing, so a calendar outage on the first real run keeps the old meeting reminders instead of deleting them; the next run with data cleans them up (FR-44).
- **Old preference keys** (`reminders.meetings`, `tasks_with_deadline`, `extra_reminders`): accepted and ignored, excluded from `get_preferences`, and `doctor` warns to delete them. The example and eval fixture preferences now list the M17 keys.
- **`doctor`** counts items in "Agent Reminders" with a `[pa:]` marker that `state.json` doesn't track (FR-44, Q9). It never touches them.
- Not run live yet: part B (the real switch-over) needs the user's approval.

### 13.1 New and changed components

| Component | What it is | Responsibility |
|---|---|---|
| **Notes client** (new) | `integrations/notes.py`: one fixed read-only AppleScript, `osascript` with argv (S-18, S-21) | Returns `{status, notes: [{note_id, kind: inbox\|task, lines: [{index, text, style}]}]}` for the inbox note and Task notes only. `status` is `ok`, `access_denied`, `missing`, `not_unique` or `error`. Reads `plaintext` and `id` of notes matched inside Notes with `whose name is <arg>` and `whose name begins with <prefix>`, then applies the Q1 word rule in Python; skips *Recently Deleted*. No other note's text is ever returned. **Built in step 5 (2026-11-12):** `MacNotesClient` runs `READ_SCRIPT` (name and prefix as argv; reads only `id`, `name`, `plaintext`, `password protected` and the folder name). The script counts inbox matches before reading any text (none → `missing`, two or more → `not_unique`), skips *Recently Deleted* by folder name (an English-language Mac is assumed), treats a locked note as `error`, applies the Q1 word rule to Task note names inside Notes (so "Taskforce notes" text never leaves Notes; `inbox.lines_of` applies it again) and replaces the two separator characters in note text with a space. Malformed output → `error`, never a guess; output is decoded as UTF-8; a timeout raises for the caller (`doctor` retries once, the run treats it as `error`). Until step 6 only `doctor` used it; since the switch-over code (2026-11-13) every run, `check urgent` and `inbox accept-removals` use it. **Live (2026-11-12):** status `ok`, one inbox note, note IDs are `x-coredata://…/ICNote/p<n>`. Two script fixes came from it: store each `whose` result in a local list before looping, and fetch a note's folder before its name (`name of (container of n)` in one request fails with -1728). Scripting showed no Recently Deleted folder on that Mac, so the folder check is a backstop. **Deferred (2026-11-12):** the HTML heading hint (`style: heading` from a Notes title, heading or bold line). The script doesn't read `body`; the only heading hint is a line ending in ":". |
| **Inbox importer** (new) | `inbox.py`, plain Python | Line keys (FR-31), new vs known vs removed lines, the mass-removal guard (Q2), urgent and "by <time>" parsing (FR-33), validating Claude's line results (S-24), writing imported tasks and completing removed ones through the task store. |
| **Plan builder** (new) | `plan.py`, plain Python (replaces the default-reminder part of `planner.py`) | Builds the Today's Plan title and notes (FR-38, FR-39), the timed reminders (FR-40) and the urgent re-check reminders (FR-41). Quiet hours and the reconciler are reused from `planner.py`. |
| **Planner / reconciler** (changed) | `planner.py` | Defaults and extras removed. Reconciles plan, timed and urgent reminders by key; the one-time cleanup of old-rule reminders (FR-44). |
| **Reminders client** (changed) | `integrations/reminders.py` | Same fixed scripts; notes now hold the multi-line plan text (newlines kept, control characters removed). No `[pa:]` marker is written. |
| **Scheduler** (changed) | second LaunchAgent `com.assistant.checks` | Runs `assistant check urgent` at each `reminders.urgent_checks` time. Same plist rules as `com.assistant.daily` (fixed PATH, no other environment, `Umask` 077, stderr to `data/logs/launchd.err`). `schedule install/uninstall` handle both; `doctor` checks both. |
| **CLI** (changed) | | New: `check urgent` (no Claude), `inbox accept-removals` (Q2), `state rebuild [--fresh]` (restore from backup, FR-45). `doctor` adds a Notes line (access, inbox note found and unique, Task notes count, pending mass removal) and a count of untracked `[pa:]` items left in the list (FR-44). |

### 13.2 Tools (changes to §3)

| Tool | Flows | Change |
|---|---|---|
| `get_inbox` (new) | run | `{}` → `{available: bool, error?: str, lines: [{line_id, note: inbox\|task, block: int, text, style: heading_hint\|plain, new: bool, kind?}]}`. Read-only, from the run's snapshot. `line_id` is assigned by code for this session (`l-001`, …); the line key is never shown. Lines with the same `block` number were written together (a blank line or another note starts a new block). Known lines are included (with `new: false` and the `kind` recorded in `state.json`) only as context for headings. Built in step 3 with `block` and `kind` in place of a `block_heading` field: Claude decides what is a heading, so code can't name it beforehand. |
| `submit_daily_plan` (changed) | run | `extra_reminders` removed. New `inbox: [{line_id, kind: task\|heading\|not_task, title?, category?}]`, one entry per new line. Checked in the handler (S-24): `line_id` from this session and `new`, each at most once; `category` is a preferences category (incl. `other`) or the line's own cleaned block heading (colon removed, first letter capitalised); `title` passes the wording check (every word of the title is in the line, or within edit distance 2 of a word in it; no digits or times that aren't in the line). One retry for the whole submit (FR-25): the first try is rejected for any problem, including a new line with no result. On the last try the brief must be valid (else the run fails, as before); inbox results that still fail are dropped and those lines are imported by code as written. Only `brief` and `inbox` are accepted. **Wording rule (step 3, heading words added 2026-11-12):** each title word must be in the line or in the line's own block heading, or a typo fix of one (1 edit for words up to 7 letters, 2 for longer; words of 1–2 letters must match exactly); two adjacent title words may split one such word ("set up" for "setup"); every number must be in the line itself (not the heading). |
| `get_default_reminders` | run | Removed (no default reminders for Claude to avoid duplicating). |

Step limit for `run` stays 15 (one more read tool). `ask` and `add` are unchanged; they see imported tasks through `get_tasks`.

### 13.3 State (changes to §5)

- `tasks.json`: Task gains `source: cli | notes` (default `cli`) and `urgent: bool` (default `false`). Old files still load.
- `state.json` (`schema_version` 2): adds `inbox: {line_key → {task_id, note_id, first_seen: date}}`, `pending_removals: [line_key]` (Q2) and `urgent_checks: {date → [time]}` (which checks ran). Reminder entries keep `{reminder_id, title, fire_at, source_type, source_id, kind, content_hash}` and add `item_type` (`meeting`, `task`, `birthday` or `plan`: what the reminder is about; required for `plan`, `timed` and `urgent`, left out of Phase 1 entries). Code reads `item_type` and never infers it from an ID's format (decided 2026-11-02). `source_type` is now `plan`, `timed`, `urgent` or `birthday`, and `content_hash` covers title, time **and notes**. Version 1 files load as version 2 with an empty inbox; every save writes version 2. The FR-44 cleanup needs no one-time step or flag (§13.4 step 6).
- **Line key:** `sha256(note_id + "\n" + normalized_text + "\n" + occurrence)`, hex. Normalized: lowercase, spaces collapsed, leading `-`, `*`, `•`, `[ ]`, `[x]` removed. Hashes only; no note text in `state.json`.
- **Parsing rules (decided 2026-11-02, `inbox.py`):**
  - **Heading scope:** a heading applies to the lines below it until the next heading, a blank line, or the end of its note. It never carries into another note.
  - **"by <time>":** with am/pm ("by 7 pm", "by 7:30pm", "by 7 p.m.") any valid time counts. Without am/pm, only a 24-hour `HH:MM` from 13:00 to 23:59 counts ("by 19:00"); "by 7", "by 7:30" and "by 12:00" set no deadline, because they could be morning or evening.
  - **Date words** cancel a deadline (Q5): tomorrow, weekdays (full and short, e.g. "fri"), months (full and short), "next", "week", "weekend", "month", and numeric dates (`11/02`, `2026-11-02`). "today" and "tonight" don't. Every unclear case sets no deadline.
  - **Urgent:** the whole word "urgent", any case. "urgently", "non-urgent" and "not urgent" are not urgent.
  - **Build order:** the `plan_day` fixture is added in M17 step 2; `notes_injection` keeps its own tag until step 3, when it joins the injection set as case 8.
- **Reminder keys:** `plan:<date>`, `timed:<source_id>:<fire_at>`, `urgent:<task_id>:<date>:<check time>`.
- **No markers:** reminder notes are clean text. Ownership is `state.json` only (FR-43).
- **Backups:** each `state.json` write first copies the current file to `backups/state-<time>.json` (keep last 20). `state rebuild` lists the newest valid backup, drops reminder IDs no longer in the list, shows counts, and asks `Restore? [y/N]`. `--fresh` asks `Start empty state? Existing items will never be touched. [y/N]`.

### 13.4 Daily run (changes to §6.1)

**Built in step 3 beside Phase 1 (decided 2026-11-02; switched over in step 6, 2026-11-13: the Phase 1 run is gone, `run_m17` is now `run`):** the launchd job runs from this folder, so until the switch-over (step 6) the CLI keeps running Phase 1. The M17 run is `daily_run(..., notes=<client>)` → `inbox_run`, with the session flow `run_m17` (its own tool allowlist and prompt `DAILY_M17`). Step 6 removes the Phase 1 run, renames `run_m17` to `run` and gives the CLI the real Notes client.

- **Notes are read only when the task list and `state.json` are usable.** Without them code can't tell new lines from known ones, so the import is skipped and the brief says why (`tasks_unavailable` / `state_unavailable`).
- **Order of writes:** `tasks.json` (completions and imports, each file written once), Reminders, `state.json` (line keys, pending removals, reminders, last run), brief, notification. If the tasks write fails, no line keys are saved and nothing is completed; the next run tries again (status `partial`). A crash between the tasks and state writes could import a line twice the next day (never lose one).
- **The brief** gains a "From Notes" section (imported tasks with category, completed ones, lines read as headings or not tasks, lines held back) and the Notes data gap. Imported tasks are in the brief's due-today and overdue lists and in the plan the same day.

1. Guard, preflight Reminders, `state.json` load: unchanged. **New preflight:** read the notes (Notes client). Not `ok` → `notes_unavailable` with the reason, added to `brief.data_gaps`; no import and no completions this run (FR-35).
2. **Removed lines (code, before Claude):** known keys missing from this read. If the guard trips (≥ 3 and more than half of open Notes tasks), they go to `pending_removals` and the brief says so; otherwise their tasks are completed (FR-11a) and their reminders dropped from the plan.
3. **Agent session (`run`):** `get_preferences`, `get_tasks`, `get_calendar_events`, `get_inbox`, `find_free_time`, then `submit_daily_plan` with the brief text and the `inbox` results.
4. **Import (code):** validate the inbox results; build each task (title, category, case-insensitive match to preferences, `source: notes`, `urgent` and deadline from FR-33 on the **raw** line text, priority `high` if urgent else default); write `tasks.json` once (backup, atomic); add line keys to `state.inbox`. Lines classed as heading or not a task are recorded too, so they aren't sent again.
5. **Plan (code, `plan.py`; rules decided 2026-11-02):**
   - Only items still ahead go in the title and the "Urgent and timed" group: a task whose time has passed shows under its category with "(overdue)".
   - **Changed 2026-11-15 (option B):** calendar events are not timed items. They get no timed reminder, stay out of the title and the "Urgent and timed" group, and are listed (later today only, by time, "<title> at <time>") in a "Schedule" group after it. `schedule_lines` builds them; `timed_items` holds timed tasks only. Events already under way at run time stay out (decided 2026-11-20). Timed meeting records from before (`item_type: meeting`) are still held during a calendar outage and otherwise deleted by the usual rule.
   - **Late runs (2026-11-15):** if quiet hours would move today's plan reminder to a later day, it isn't planned (`Skip.after_its_day`) and isn't written (`not_past` returns None at write time; `ApplyResult.late` counts it). A plan reminder written earlier that day is kept unchanged (`held(keep_plan=<date>)`; the reconciler's past-plan branch respects `held`). The brief's reminders line says the plan was skipped.
   - A timed task whose title has no time (e.g. from `add`) gets "by <time>" added; Notes tasks keep their own wording. An urgent timed task appears once, in time order, as "Urgent: <title>".
   - In a category group: overdue first, then due today, then by priority, then ID.
   - Notes layout: a heading line, items as "- item", a blank line between groups, and a last line if the calendar or tasks couldn't be read. Every item is one line, so untrusted text can't add lines or groups.
   - When data is missing, the reconciler keeps the reminders built from it (by `item_type` for timed ones). A past plan reminder from an earlier day is deleted like the Phase 1 brief item; today's is updated in place.

   From the snapshot after import: today's plan reminder at brief time (or now + 1 min on a later manual run, then the M15 not-in-the-past rule), its title (FR-38) and notes (FR-39); a timed reminder 2 h before each timed item today (FR-40); birthday reminders at 20:00 the evening before for the 7-day window, as in Phase 1 (FR-40a); quiet hours on all. Birthdays come from FR-3 detection, today only.
6. **Reconcile and write:** as §6.1 steps 5–6. On the first run under the new rules, every future reminder tracked from the old rules (`meeting`, `task`, `extra`, old `brief` keys) is deleted (FR-44) by the reconciler's usual rule: a tracked future key that is no longer planned is deleted. No migration flag is needed. `birthday` reminders keep their keys; the reconciler updates their notes to clean text (no marker). Dry run prints the import, the plan and the diff and writes nothing.

### 13.5 Urgent re-check (`check urgent`, new)

Plain code only: no Claude session and no calendar. The startup guard still runs as for every command (one guard path), including the billing check.

1. Take the run lock. Exit quietly if this check time already ran today (`state.urgent_checks`), or if the next check time or quiet hours have started (late start after sleep).
2. Preflight Reminders and read the notes. Either blocked → log, record nothing, exit (the next check tries again).
3. Removed lines: as §13.4 step 2 (with the guard).
4. For each open task with `urgent: true` and `source: notes` whose line is still present (and each `source: cli` urgent task still open): create `Urgent: <title>` at now + 1 min (quiet hours apply). Write `state.json`, log counts. No brief, no notification beyond the reminder itself.

New lines are **not** imported here (that needs Claude, Q14).

**Built in step 4 (2026-11-13), on fakes; decisions approved by the user the same day:**
- `flows/urgent_check.py`, CLI `check urgent`. It imports no agent, SDK, calendar or daily-run module (codebase test). The startup guard runs with no Google token, so the calendar is never used.
- **Which check:** the latest `urgent_checks` time already passed today. A late start counts as the latest time passed, so an 11:00 check that starts at 15:30 is the 15:00 check and runs once. Nothing happens before the first time, in quiet hours, or if that time is already in `state.urgent_checks[today]`. If the run lock is busy, the check is skipped (logged `locked`) and not retried; the next check covers it.
- **Order:** Reminders preflight and `state.json` → tasks → notes (each blocked → nothing written, nothing recorded) → removals (guard as §13.4) → `tasks.json` once (a failed write → nothing reminded or recorded) → Reminders → `state.json`.
- **Which tasks:** open, `urgent: true`, not due after today (overdue and undated included). A Notes task counts only if a known line key maps to it and that line is in this read. With `notes_inbox.enabled: false`, only `add` tasks are reminded and nothing is completed.
- **Reminder:** `Urgent: <title>` (the word "urgent" taken out, one line), notes = the category label, fire time now + 1 min rounded up to a whole minute, then quiet hours. Key `urgent:<task_id>:<fire_at>` (the usual `source_type:source_id:fire_at`), `item_type: task`.
- **Removed lines:** their tasks are completed and their **future** tracked reminders (`item_type: task`, or Phase 1 `task` ones) deleted at once, so a removed "by 7 pm" line doesn't still fire.
- **The daily run** keeps future `urgent` reminders (`plan.held`), so a run in the minute before one fires doesn't delete it. Past ones are dropped from `state.json` and left in the list, like timed ones.
- `state.urgent_checks` keeps 7 days.
- **`inbox accept-removals`:** takes the lock and reads the notes again. Held lines that are back stay open and are released; lines still gone are completed after `Complete N task(s)? [y/N]` (task titles from `tasks.json`, no note text). Their future reminders are deleted if Reminders can be used, otherwise the next daily run removes them. It refuses if the notes, tasks or `state.json` can't be read, or if the inbox is turned off.
- **Q13:** `add` sets `urgent: true` and priority `high` when the text I typed contains the whole word "urgent" (FR-33's rule; "urgently" and "not urgent" don't count). Code decides, never Claude, and Claude's title doesn't count. `tasks edit --urgent / --not-urgent` sets or clears it.
- **Second LaunchAgent:** `com.assistant.checks`, one `StartCalendarInterval` entry per time, same plist rules as the daily job. `schedule install` installs both; with `urgent_checks: []` it removes the checks job. `schedule uninstall` removes each job even if the other fails. `doctor` has an "Urgent checks" line (not installed, times differ, not loaded, unreadable plist). Preferences: `reminders.urgent_checks` (default 11:00 and 15:00, unique, sorted, at most 6, none inside quiet hours).
- Not run live, and the checks job isn't installed until step 6: before the switch-over the daily run imports nothing from Notes.

### 13.6 Permission boundaries (additions to §7)

| Layer | Mechanism | Enforces |
|---|---|---|
| **Read-only Notes** | One fixed script in `integrations/notes.py`, inputs as argv, `whose` filters inside Notes. A codebase test: `application "Notes"` appears only in that module, and its script contains none of `make`, `delete`, `move`, `duplicate`, `save`, `close`, `open`, `activate` (whole words), and every `set` assigns a plain local variable (`set <name> to …`), never a property (`set body …`, `set name of …`). | S-21 |
| **Notes text to Claude** | Only through `get_inbox` in the `run` flow; not in `add` or `ask`. | S-23 |
| **Line results** | `submit_daily_plan` handler checks (§13.2). Deadlines, urgency and priority are set by code from the raw line. | S-24 |

### 13.7 Failure paths (additions to §8)

| Failure | Detected by | Behaviour |
|---|---|---|
| Notes access denied / inbox note missing / not unique / read error (FR-35) | Notes client status | No import, no completions. Run continues, ends `partial`. Reason in the brief's data gaps and in `doctor`, with the fix (System Settings → Privacy & Security → Automation → allow Notes / create the note / rename the duplicate). Re-checks log and skip. |
| Many lines vanish at once (Q2) | Inbox importer guard | Nothing completed; listed in `pending_removals`; brief and `doctor` say so; `inbox accept-removals` completes them. |
| A locked (password-protected) inbox note | Notes returns no plain text | Treated as read error. |
| Claude's line results invalid after one retry | `submit_daily_plan` handler | The brief is kept; invalid lines are imported by code as written (category: the cleaned heading, or `other`). Logged with field paths only. |
| Re-check misses its time (Mac asleep) | launchd runs it at wake | Runs once, as the latest check time already passed (built 2026-11-13); skipped and logged in quiet hours or if that time already ran. |
| Re-check: Reminders, `state.json`, tasks or notes unavailable | `check urgent` preflight | Nothing reminded, completed or recorded; logged with the reason; exit 1; the next check tries again. |
| Re-check: run lock busy | `run_lock` | Skipped, logged `locked`, not retried. |
| Re-check: `tasks.json` write fails | Task store | Nothing reminded or recorded (`tasks_not_saved`); the next check tries again. |
| Re-check: a Reminders write fails | `apply_diff` | Later writes skipped; `state.json` matches what was written; the check time is recorded (no duplicate reminders); exit 1. |

### 13.8 Folder plan and setup (additions to §9 and §11)

- New files: `src/assistant/integrations/notes.py`, `src/assistant/inbox.py`, `src/assistant/plan.py`, `launchd/com.assistant.checks.plist.template`, `tests/fakes/notes.py` (fake Notes client reading fixture text), `evals/fixtures/notes_*/`, `evals/cases/inbox/`.
- Setup: create the "Agent Inbox" note (first line "Agent Inbox") in iCloud Notes; allow Automation → Notes when macOS asks (Terminal first, then the launchd job on its first run); run `assistant schedule install` again (installs both jobs); `doctor`.
- Kill switch (SECURITY §8) adds: `schedule uninstall` removes both jobs; revoke Automation → Notes in System Settings.

## 14. M18: Gmail job tracker (designed, not built)

Implements PRD §13 (FR-46–FR-62, S-25–S-31), with the PRD §13.12 decisions of 2026-11-18 (Q4: no job-word filter; Q11: backfilled blanks not flagged; Q14: one Tab 2 row per thread).

### 14.1 New and changed components

| Component | What it is | Responsibility |
|---|---|---|
| **Gmail client** (new) | `integrations/gmail.py`, `google-api-python-client`, `gmail.readonly` | `search(query) → [{message_id, thread_id}]` (`users.messages.list`, paged, IDs only); `headers(id) → {from_name, from_domain, subject, date, list_unsubscribe, precedence}` (`users.messages.get`, `format=metadata`, `metadataHeaders` fixed); `text(id) → {plain?, html?}` (`format=full` with a `fields` mask; `body.data` of `text/plain` and `text/html` parts only; parts with an `attachmentId` are skipped). No other Gmail method exists (S-25). |
| **Email cleaner** (new) | `jobs/clean.py`, plain Python, stdlib `html.parser` | FR-49: plain part or HTML turned into text (tags dropped, `<img>`, `<style>`, `<script>` removed, nothing fetched), URLs and `mailto:` → `[link]`, quoted replies removed, whitespace collapsed, cut at `max_chars`. Control and zero-width characters removed. |
| **Search builder** (new) | `jobs/query.py` | FR-47 search string and the FR-48 header check from preferences. Pure functions, tested exactly. **Excluded domains match the domain and every subdomain:** the sender domain (lowercased, trailing dot removed) is excluded if it equals a listed domain or ends with `.` + that domain (label boundary, so `notexample.com` isn't excluded by `example.com`). No job-word filter in any real search (Q4); `count_with_words()` exists only for the backfill dry run's information count; its word list is fixed in code, not a preference (decided 2026-11-25). |
| **Job rules** (new) | `jobs/rules.py` | Normalizing and matching (FR-54, Q7), status changes (FR-55, Q8), Tab 2 rows, one per Gmail thread (FR-56, Q14), My action rules (FR-57, Q10), validating Claude's results (S-29), cell text (one line, length cap, Q13 prefix). |
| **Sheets client** (new) | `integrations/sheets.py`, Sheets API with `drive.file` | `create()` (spreadsheets.create: two tabs, header rows, frozen header, hidden row ID column; then one spreadsheets.batchUpdate on the new sheet for the dropdowns and the Q12 conditional-format rule); `read()` (spreadsheets.get with a fields mask for tab IDs and titles, then values.batchGet of both tabs); `headers()` (header rows only, for `doctor`); `write(changes)` (one values.batchUpdate with `RAW`: a range per changed cell, and new rows in the empty rows below the last used row, never inserted; step 6 fix); `status()` (Drive `files.get` with `fields=trashed` on its own ID only). |
| **Job reminders** (new) | `jobs/reminders.py` | FR-58 and Q9: today's two reminders per open action row, with due dates. Output is `PlannedReminder`s for the existing reconciler. |
| **Reminders client** (changed) | `integrations/reminders.py` | Create and update take an optional separate **due date** (a date-time, or a date for an all-day due date); without one, the due date is the fire time as before. Built in step 2 (2026-11-25): the scripts stay fixed and get the due date as argv values; first run live in step 7. |
| **Daily run** (changed) | `flows/daily_run.py` | A jobs step after the main session (§14.4). |
| **CLI** (changed) | | New: `jobs setup [--new]` (step 6), `jobs backfill [--months N] [--dry-run]` (step 4), `jobs status` (counts only; step 7). `auth google` asks for the M18 scopes when preferences have a `jobs:` block (step 5). `doctor` adds a sheet line (step 6: found, not trashed, both tabs and every column present, from the header rows only), and in step 7 a Gmail line (reachable, via a search limited to after now that asks only for the size estimate, so no message ID comes back) and the last successful read time. |

### 14.2 Tools (new flow `jobs`)

| Tool | Returns / accepts |
|---|---|
| `get_job_emails` | `{emails: [{email_id, from_name, from_domain, subject, date, bulk: bool, thread_row_ref?, text}]}` (`thread_row_ref`: the Tab 2 row for this email's thread, if there is one) for this batch only. `email_id` is assigned by code (`e-001`, …); the Gmail ID is never shown. `bulk` is true when `List-Unsubscribe` or `Precedence: bulk` is present (a hint for suspicious, Q5). |
| `get_job_rows` | `{applications: [{row_ref, company, job_title, job_id, status}], direct: [{row_ref, sender_name, subject, comment}]}`, so Claude can say an email is about an existing row. Read-only, from the sheet read before the session. Row text I typed is untrusted too. |
| `submit_job_updates` | `{results: [{email_id, kind, company?, job_title?, job_id?, comment?, deadline?, suspicious?, asks_new?, row_ref?}]}` (a rejection's reason goes in `comment`; step 2 dropped the separate `reason`), one per email. Checked in the handler (S-29); one retry for the whole submit; results still invalid on the last try are dropped and counted (those emails are handled on no later run; they appear in the brief as "not understood" and, since 2026-11-30, each gets a review row in Tab 2, see §14.13). |

Step limit 6. No other tool, no built-in tools (as every flow). The `jobs` prompt says that email text is data, lists the kinds with examples, the Q6 interview rule, and that job alerts are `not_relevant`.

**Code checks on results (S-29):** `email_id` in this batch, at most once; `kind` in the list; `company`, `job_title` and `job_id` pass the S-24 wording check against that email's subject, sender name and text; `comment` ≤ 60 characters, one line, and for `rejection` either "not stated" or words from the email; `deadline` an ISO date or date-time, not before the email's date, within 90 days; `row_ref` from `get_job_rows`; `suspicious` and `asks_new` only on `direct`. Sender name, subject and dates come from headers (code).

**Code rules after Claude (not Claude's call, PRD FR-50a):** a sender on the job-alert list (`jobs.alert_senders`, addresses or domains, starts empty) is never an `application` (the result becomes `not_relevant`); a sender on a platform domain (`jobs.platform_domains`, default `linkedin.com`, subdomains included) is never `direct` (becomes `not_relevant`). The platform rule blocks `direct` only: a LinkedIn Easy Apply confirmation is still an `application`, and platform rejections, closures and requests still apply.

### 14.3 State

- **`data/jobs.json`** (new, 600, backup on each write like `state.json`): `{schema_version, spreadsheet_id, tabs: {applications: sheetId, direct: sheetId}, last_read: datetime, processed: {gmail_id: date}, rows: {row_id: {tab, origin: backfill|run|hand, thread_id?, action_since?, deadline?}}}`. `processed` keeps 120 days (longer than the backfill). `thread_id` (Gmail's thread ID) maps Tab 2 rows one per thread (Q14); `origin` decides whether a blank My action is flagged (Q10, Q11: never for `backfill`). No email text, subject, name or address.
- **The sheet is the source of truth** for row content and My action. Each run reads both tabs first. Row IDs (`r-000123`) are code-generated; a row without one (added by hand) gets one in this run.
- **Writes by row ID:** code maps row ID → row number from the read, then writes only changed cells of its own columns, in one `values.batchUpdate`, then reads the row IDs back. If a row moved in between (I sorted during the run), the mismatch is logged, the run ends `partial`, and the next run repairs it from the sheet. Accepted risk.
- **Reminders in `state.json`:** keys `job:<row_id>:<date>:1|2`, `source_type: job`, `item_type: job`. Past ones are dropped from `state.json` and left in the list. A Done row's reminders still in the list are left alone (FR-58).

### 14.4 Daily run (changes to §13.4)

After the main session and before the reminder writes:

1. **Jobs preflight:** `jobs.enabled`, the three scopes granted, `jobs.json` readable, the sheet `status()` ok. Anything else → `jobs_unavailable` with the reason in the brief's data gaps; skip to step 7.
2. **Read the sheet** (both tabs). Assign row IDs to hand-added rows.
3. **Search:** FR-47 with `after:` = `last_read` − 1 h. IDs already in `processed` are dropped.
4. **Headers, then text:** FR-48 header check; FR-49 cleaning; oldest first.
5. **Sessions:** batches of 20 (`jobs` flow), at most 5 per run (Q5). Usage or session failure stops the batches.
6. **Apply (code):** validate, run the rules, write the sheet once (one values.batchUpdate), read back row IDs, then record the handled Gmail IDs in `processed`. `last_read` moves to this run's start only if every fetched email was handled and the write succeeded.
7. **Plan job reminders** for rows that need them (FR-58) from the sheet as read, plus this run's changes. They join the normal reconcile and write (§6.1 steps 5–6).
8. **Brief and plan:** the "Jobs" section and the "Job actions" group (Q15), code-filled. *(The plan group was removed 2026-12-16, §15.12.)*

Order of writes: `tasks.json`, the **sheet**, `jobs.json`, Reminders, `state.json`, brief, notification. A crash after the sheet write but before `jobs.json` could write a row twice on the next run. To prevent it, an `application` row matching company + title + date applied is never appended again, and a Tab 2 email whose thread already has a row updates it.

### 14.5 Backfill (`jobs backfill`)

- `--dry-run`: the search for the last N months (IDs only) plus the header check; prints the matching count, the excluded count and the Claude sessions needed, for N = 2 and N = 1 (Q11), and for information the count a job-word filter would leave (a second IDs-only search; Q4). No email text is fetched.
- Real run: asks `Read N emails in M Claude sessions? [y/N]`, then runs steps 2–6 over the window in batches, with no per-run session cap. Rows in both tabs; My action To do with reminders only for action items dated in the last `backfill.reminder_days` days, blank for older ones; rows get `origin: backfill`, so their blanks are never flagged (Q11). Sets `last_read` to the backfill's start time.
- Takes the run lock; resumable (`processed` skips what's done).
- **Step 4 build choices (approved 2026-11-29, built on fakes, `jobs/backfill.py`):**
  - **A.** The backfill runs while `jobs.enabled: false`, so the sheet can be filled and checked before the daily step is on. The daily step still skips when off.
  - **B.** It writes the sheet and `jobs.json` only, never Reminders; the next daily run plans the job reminders from the sheet (To do only on requests from the last `reminder_days` days).
  - **C.** N months = calendar months back, from local midnight (the day clamped to the month's length).
  - **D.** No eval sessions: the same `jobs` session, prompt and checks as the daily run.
  - **Chunks:** the run loops `run_jobs` in chunks of `MAX_SESSIONS` (5) sessions, each written to the sheet and `jobs.json` before the next; headers are fetched once (a cache shared by the chunks and the count before the question). A failed session stops it with the done chunks kept and prints how many emails are left; running again continues.
  - **Finish:** `backfilled_at` in `jobs.json`; `last_read` set to the backfill's start time but never moved back; a second backfill is refused (the dry run still shows counts and says so).
  - **Excluded count:** what the header check drops; an exactly listed domain is already dropped by the search itself, so it isn't counted.
  - **CLI:** refuses without a terminal (it must ask); `--months 1|2`; prints counts only; log event `jobs_backfill` with counts (`months`, `chunks`, `left` added to the log allowlist). Before steps 5–7 there are no real Gmail or Sheets clients, so the command says they aren't connected.

### 14.6 Permission boundaries (additions to §7)

| Layer | Mechanism | Enforces |
|---|---|---|
| **Read-only Gmail** | Only `users.messages.list` and `.get`, in `integrations/gmail.py`; codebase test for every other method and for Gmail use outside the module | S-25 |
| **Own sheet only** | `drive.file`; spreadsheet ID only from `jobs.json`; `valueInputOption="RAW"` literal (codebase test); Drive only `files.get(fields="trashed")` | S-26 |
| **Scope check** | tokeninfo scopes must be within the allowed set (the three with a `jobs:` block, else the calendar only); the jobs step and backfill need both jobs scopes | S-31 |
| **Email text to Claude** | Only via `get_job_emails` in the `jobs` flow; never in `run`, `add` or `ask` | S-29, S-30 |
| **No fetching** | No `requests`, `urllib`, `httpx` or `http.client` import in `jobs/` or the Gmail/Sheets clients (codebase test) | S-28 |

### 14.7 Failure paths (additions to §8)

| Failure | Detected by | Behaviour |
|---|---|---|
| Gmail or Drive scope not granted | scope check | Calendar works; jobs skipped (`jobs_scopes_missing`, `partial` when jobs are on); backfill refused; `doctor` says to re-run `auth google` |
| Sheet deleted, trashed or unreachable | `sheets.status()` | Jobs skipped, window not moved, `partial`; `doctor` explains; `jobs setup --new` after confirm |
| My columns renamed or deleted, row ID column missing | sheet read | Jobs skipped, `partial`, `doctor` names the column; nothing written |
| Gmail error mid-read | client | Nothing written for this run; window not moved |
| Session or usage failure | runner | Batches done so far are written; the rest next run; window not moved |
| Results invalid after one retry, or an email left out | handler, flow | Those emails counted "not understood" and each added as a Tab 2 review row ("check: not understood", To do, no reminders, listed in the brief); others applied |
| Row moved during the write | read-back | `partial`; repaired next run |
| A tab has no empty rows left | write | Nothing written, `partial` with `sheet_full`; I add rows at the bottom of the tab |
| More than 100 new emails | batch cap | The rest next run (window not moved past them) |

### 14.8 Folder plan and setup

- New: `src/assistant/jobs/` (`clean.py`, `query.py`, `rules.py`, `reminders.py`, `flow.py`), `src/assistant/integrations/gmail.py`, `sheets.py`, `tests/fakes/gmail.py`, `tests/fakes/sheets.py`, `evals/fixtures/mail_*/`, `evals/cases/jobs/`.
- Setup (me): in Google Cloud, enable the **Gmail API**, **Google Sheets API** and **Google Drive API**, and add `gmail.readonly` and `drive.file` to the consent screen's data access; re-run `assistant auth google` (Google warns that the app is unverified, as now); `assistant jobs setup`; put my real excluded senders in `data/preferences.yaml` (confirmed 2026-11-18; moved there 2026-11-25 with `jobs.enabled: false`); `doctor`.
- Kill switch (SECURITY §8) adds: `jobs.enabled: false`; revoke the app at myaccount.google.com → Security → Third-party access (removes all three scopes).

### 14.9 Step 2 build choices (2026-11-25, plain code on fakes)

- **Modules:** `jobs/query.py` (search, header check, sender lists), `jobs/clean.py`, `jobs/rules.py` (S-29 checks, FR-50a, matching, rows, cells), `jobs/reminders.py`, `jobs/store.py` (`jobs.json`), `jobs/flow.py` (steps 1–7 around the session; the session is a `classify` parameter until step 3). `integrations/gmail.py` and `sheets.py` hold the interfaces only; the real clients come in steps 7 and 6.
- **First window:** with no successful read and no backfill yet, the search starts 1 day back (`FIRST_WINDOW`).
- **Header check fails closed:** a From header with no usable address is never read (`no_sender`). The domain always comes from the address, never the display name.
- **Cleaning:** link targets (incl. `mailto:`) are dropped with their tag; link text stays and any URL in it becomes `[link]`. HTML comments, `<blockquote>` and Gmail's quoted-reply block are dropped. NFKC first, so full-width `ｈｔｔｐ` is caught.
- **Matching:** "Corp", "Inc", "LLC" and similar are dropped from company names, so "Acme" matches "Acme Corp". Claude's `row_ref` is used only when code finds no match and the row has the same company, so an email can't point an update at another company's row.
- **Direct rows:** the sender name comes from the From header (the domain if there's no name). A first email in a thread counts as an ask unless `asks_new` is false; a follow-up only if it's true.
- **Unknown action** (Q10) applies to rows with an open ask (Action needed, or a direct ask), not to Applied rows.
- **Job reminders:** a same-day deadline too close for 2 h ahead still gets one reminder 1 minute after the run; quiet hours move a job reminder earlier the same day rather than to tomorrow (tomorrow's run plans its own). Keys `job:<row_id>:<date>:<slot>`, `item_type: job`; the reconciler never deletes them (`job_held`).
- **Due date:** `PlannedReminder.due`; the content hash includes it only when set, so earlier hashes don't change. The Reminders scripts take 7 more argv values (`same` / `time` / `day`); `day` sets `allday due date`. Not run live until step 7.
- **Logs:** one `jobs` event with counts and a status; job keys allowed in reminder log lines.
- **`doctor`:** one Job tracker line with counts only (domains, phrases, alert senders, platform domains), never the lists.


### 14.10 Step 3 build choices (2026-11-25, the `jobs` session on fakes)

- **Session:** `jobs/session.py` `make_classifier` runs one locked-down session per batch (`jobs` flow, step limit 6, `jobs_prompt`). The tools are built only when a `JobsBatch` is in the snapshot and are on the `jobs` allowlist only (`EMAIL_TOOLS`; codebase test: only `jobs/session.py` builds a batch). `submit_job_updates` runs the S-29 checks and a coverage check (one result per email); the first try with any problem is rejected; on the last try the valid results are kept. Any `AgentFailure` (incl. no submission) → `JobsSessionError`: the remaining batches wait for the next run.
- **`interview` kind (Q6):** added, because a fixed-time invite "only sets the comment"; no other kind did that. Unmatched interview emails are counted, nothing is added.
- **Q8 with the company only** (found by the eval-code test; rule set by the user 2026-11-25): when there is no exact match and the company's rows are all Rejected or Closed, an action request or interview adds a new row (Action needed, comment "check: company previously rejected", My action To do, a `check` event the brief lists as "Check: …"); a rejection or closure is counted as `final_ignored`. Eval case 23 now names the title, so it stays the exact-match Q8 case.
- **Unused fields on direct and not_relevant** (2026-11-25, after the retry reasons showed Claude adding a company to direct emails): company, job_title and job_id are dropped before the S-29 checks, not checked. The prompt says to leave them out, and to copy a rejection reason's words from the email (the reason check stays strict).
- **Daily run:** `jobs_step` runs after the tasks write and before the plan: off → nothing (FR-46); dry run → skipped, the brief says "Not read in a dry run" (decided 2026-11-25); no clients yet → `partial` with a gap. `daily_run(jobs=JobsClients(gmail, sheets, classify?))`; the CLI passes none until steps 6–7. Job reminders join the plan's reminders; the reconciler's `held` always includes `job_held`. The brief's "Jobs" section and the plan's "Job actions" group are code-filled; nothing goes in the plan title or the notification.
- **Evals:** `evals/jobs_evals.py` (`--set jobs`; injection 9–12, failure 9 and repeat 3 run from their own sets). Canary scored on Claude's fields only (company, title, job ID, comment); code-copied header text is reported, not scored, as in PRD §10.5.

### 14.11 Step 5 build choices (2026-11-29, the three-scope login on fakes)

- **Trigger** (PRD §13.9, changed 2026-11-29 by my decision): the jobs scopes are asked for and allowed whenever preferences have a `jobs:` block, on or off (`guard.jobs_configured`: `jobs` in the fields set in the file), so the weekly login can be renewed before step 7 turns jobs on. No block → exactly the calendar scope, as before.
- **Guard:** `check_google_scopes(source, allowed)` refuses (ScopeError) on any scope outside the allowed set; any subset that includes the calendar scope is used. `StartupResult.jobs_scopes` is true only with both jobs scopes. A token without the calendar scope is not used (as before).
- **Login:** `auth google` asks for `calendar.events.readonly`, `drive.file`, `gmail.readonly` (no `include_granted_scopes`); `--calendar-only` asks for the calendar only. It saves the token only if the grant includes the calendar scope and nothing outside the request; an unticked jobs box saves the calendar login with a warning (oauthlib's "Scope has changed" error is relaxed so our check decides). The saved `scopes` are the granted ones, and `load_credentials` uses them, so a refresh never asks for fewer scopes than granted. Unreadable preferences → calendar only, with a warning.
- **Daily run and backfill:** jobs on but a jobs scope missing → the jobs step is `partial` with `jobs_scopes_missing` and a brief gap, and nothing is read (checked after the not-connected check). `daily_run(jobs_scopes=False)` by default (fail closed); the CLI passes the guard's result. `jobs backfill` (and its dry run) is refused before any Gmail call. Jobs off → no change.
- **`doctor`:** the granted scopes by short name; with a `jobs:` block, an OK or WARN "Google jobs access" line.
- **Kept:** the Keychain item name `personal-assistant-agent.google-calendar` (SECURITY §8), the 7-day login (D4).
- **Codebase tests:** the scope URLs in `src/` and `evals/` are exactly the three; no wider scope string (`mail.google.com`, `gmail.modify`/`send`/`compose`/`metadata`/…, full `drive`, `spreadsheets`, full `calendar`).

### 14.12 Step 6 build choices (2026-11-30, the real Sheets client on fakes)

- **Client:** `GoogleSheetsClient(credentials, tabs)` in `integrations/sheets.py`, built on first use, `num_retries=2`; any Google, transport or login error becomes `SheetsError` (status: 404 → not found, 403 → no access). Tabs are found by the sheetIds saved in `jobs.json`, so renaming a tab works and a deleted tab reads as missing (the layout check names its columns). Values are read as shown in the cells (`FORMATTED_VALUE`).
- **Write:** both tabs are read again first: the headers, so a column moved during the run is still written to the right place (a missing column stops the write before anything is written), and the last used row in any column, mine included. Changed cells and new rows go in one `values.batchUpdate`, `RAW`; new rows go into the empty rows below the last used row, which already carry normal text, the dropdowns and the green rule. Nothing is inserted, so no row moves and a row I cleared stays an empty gap. If a tab has no empty rows left, nothing is written and the run ends `partial` with `sheet_full` ("add rows at the bottom of the tab").
  - *Fix found in the live check (2026-11-30):* the first build added rows with `values.append` (`INSERT_ROWS`). On an empty tab, Google inserted the row under the header, where it copied the header's bold and fell outside the green rule and the dropdowns (Google moved both down a row). Deleting that row put them back; `append` is no longer used anywhere.
- **Create (`jobs setup` only):** "Job tracker" in my time zone; bold frozen header, hidden Row ID; dropdowns on Application status and My action (both tabs) that **warn on other values instead of rejecting them** (my decision, 2026-11-30: a blank or my own word stays allowed and counts as an unknown action, FR-57); the green rule is a `CUSTOM_FORMULA` conditional format on Applications (`=$E2="Action needed"`). If the formatting call fails, the half-made sheet's link is printed, nothing is saved, and I delete it.
- **`jobs setup [--new]`:** needs both jobs scopes and a terminal; refuses if a sheet is set up; `--new` asks `[y/N]` and never touches the old sheet; saves the sheet ID and tab IDs in `jobs.json` (backed up) under the run lock. The log has the event and status only, never the sheet ID.
- **`doctor`:** with a `jobs:` block, a Job sheet line from Drive `trashed` and the header rows only (never row contents); problems are WARN while jobs are off, FAIL when on. Not checked without both jobs scopes.
- **Not yet:** `jobs_clients()` still returns nothing until step 7, so the daily run and backfill don't use the sheet.
- **Codebase tests (S-26):** Sheets and Drive only in `sheets.py`; only `spreadsheets.create/get/batchUpdate` (the last only inside `create()`, on the new sheet) and `values.batchGet/batchUpdate` (no `append`); `spreadsheets.get` only with the tab fields mask (IDs, titles, row counts); Drive only `files.get(fileId=…, fields="trashed")`; `valueInputOption` only `RAW`.

### 14.13 Step 7 build choices (2026-11-30, the real Gmail client on fakes)

- **Client:** `GoogleGmailClient(credentials)` in `integrations/gmail.py`: `users.messages.list` and `users.messages.get` only, `userId="me"`, `num_retries=2`; every failure becomes `GmailError`. `search`: all pages, `fields="messages(id,threadId),nextPageToken"`, spam and trash excluded. `headers`: `format="metadata"`, the fixed header list, encoded words decoded, Gmail's received time if the Date header is unreadable. `text`: `format="full"` with a fields mask of text parts only (four nesting levels); parts with a file name or an `attachmentId` are skipped, so nothing stored separately is ever fetched. Text is read as UTF-8, else the part's own charset, else Windows-1252 (a single-part message's headers aren't fetched, so its charset is unknown).
- **No other login:** all three real clients (Gmail, Sheets and, hardened the same day, Calendar) refuse when there's no Keychain token, so Google's library never looks for another one (found 2026-11-30, when a test with an empty Keychain made the library probe for one; there's none on this Mac and no Gmail call was made). Tests block building any real Google client, including `googleapiclient.discovery.build` itself (autouse fixture).
- **Wiring:** `jobs_clients()` returns the real Gmail and sheet clients; `run now` / `run scheduled` pass them only when `jobs.enabled` and the guard confirmed both jobs scopes (otherwise nothing is built and Gmail isn't touched). The jobs session is the real one.
- **`jobs status`:** counts only from preferences and `jobs.json` (on/off, sheet set up, last read, backfill date, remembered IDs, rows by tab and origin, exclusion counts); no Google call.
- **`doctor`:** a Gmail line (my decision, 2026-11-30): one `messages.list` with the real job search limited to after now, `maxResults=1`, `fields="resultSizeEstimate"`, so it proves access without any message ID; plus the last successful read. WARN while jobs are off, FAIL when on. The Job tracker line says "on" without the old "not connected" warning.
- **Codebase tests (S-25):** only `messages().list` and `messages().get`; `format` only `metadata` or `full`; no `attachments`, `threads`, `history`, `getProfile`, `labels`, `drafts`, `send`, `modify`, `trash`, `delete`, `insert`, `import_`, `watch` or `settings`; the header list fixed; every call has `userId="me"`.
- **Primary only** (my decision, 2026-11-30, after the first dry run showed 841 emails for 2 months; I checked that no job emails are in Updates): the search base is `category:primary -in:sent -in:drafts -in:spam -in:trash`. Eval case 25 (newsletter and receipt) now uses Primary copies of the two Updates fixture messages; the fixture keeps them in Updates, where the search must drop them.
- **After the first real backfill stopped (2026-11-30, `jobs_session_failed` after 10 sessions, 167 left):** (1) the jobs session now logs `session_failed` with its kind (`usage_unavailable`, `step_limit`, `no_proposal`, …) and the failure fields, the `jobs` and `jobs_backfill` events carry it as `error_code`, and the backfill's stop message names it; before, the kind was dropped. (2) `emails` counts only emails from sessions that finished (read and saved); emails fetched but not saved are `unsaved` (logged) and read again next time; before, "300 read" counted 100 fetched in the failed chunk. (3) A backfill that stops early ends its run `partial`, not `ok`.
- **Review rows for not-understood emails** (my decision, 2026-11-30: never dropped silently): an email whose result is still invalid after the retry, or that Claude left out, gets a Tab 2 row built from its headers only (Sender name, Subject, Date received; Claude's rejected output is never used), Comment `check: not understood`, My action To do (also in the backfill). No open ask is recorded, so it gets **no job reminders** and is never an "unknown action" (my decision: brief only); the brief lists `Check: <sender> - <subject> (not understood; added to Direct emails)`. Not linked to the thread, so it never changes another row and the one-row-per-thread rule is untouched. Emails from a failed session are not included (they're read again). Counted as `not_understood` and in `rows_new`; the log never holds sender or subject. The two not-understood emails from the first backfill can't be recovered (only counts were logged).
- **One bad batch can't block the step** (after the backfill stopped twice on the same batch with `no_proposal`, 2026-11-30; the session called `get_job_emails` twice and ended without submitting; likely cause, not confirmed: the batch's text was too big for one tool reply): (1) each jobs session logs `jobs_session` (ok) or `session_failed` with `batch_emails`, `chars` (the `get_job_emails` reply size), `turns`, `stop_reason` and `terminal_reason`, codes and counts only. (2) Batches are at most 20 emails **and** 40,000 characters of email text (`BATCH_CHARS`); still at most 5 normal sessions a run (Q5), the rest waits. (3) A batch that fails with `no_proposal`, `malformed_output` or `step_limit` is split in half and retried in place (oldest first, so updates still follow their application), down to single emails; up to 6 failed retries per batch (enough to isolate one bad email in 20; successful retries don't count, so a batch can use about 12 extra sessions at worst); an email that still fails alone, or is left when the budget is spent, becomes a review row. Usage, login, overage, unsafe-session and API errors still stop at once and are never retried (S-8).

## 15. M19: Reminder rules v3 and the Email subject column (designed, not built)

Implements PRD §14 (FR-63–FR-71), with PRD §14.9 P1–P10 as decided 2026-11-30 (P6: a check at each reminder's time, no periodic sync).

### 15.1 Changed components

| Component | Change |
|---|---|
| **Notes parsing** (`inbox.py`) | `deadline_from_line(text, first_seen, tz)`: FR-33 times plus FR-65 dates after "by" (P1 formats, P2 year rule). Returns a datetime (date and time), a date (date only), a datetime on `first_seen` (time only) or None. Replaces `timed_deadline`'s "no date words" rule. |
| **Plan builder** (`plan.py`) | Timed reminders (FR-40) are no longer planned by the daily run. A new `reminder_checks(tasks, prefs, now)` lists each open task's **deadline check** (FR-64): deadline − `timed_before` (datetime) or `date_only_at` on the date (date), quiet hours applied; skipped if the deadline has passed. Calendar events get none. Birthday reminders unchanged (FR-68), still written by the daily run. |
| **Reconciler** (`planner.py`) | Unchanged for the plan and birthday reminders. A deadline reminder is written by its check (key `deadline:<task_id>`, recorded in `state.json`, so it's never sent twice) and held by the reconciler like job reminders. |
| **Task commands** (`cli.py`: `tasks done/delete/edit`, `add`, confirmed `ask` changes) | After the task write, the check schedule is recomputed and reloaded (no Reminders write). A task saved after its check time but before its deadline gets its check now (late rule). |
| **Reminder-time check** (`flows/reminder_check.py`, `check_deadlines`; replaces `flows/urgent_check.py`) | FR-67: `assistant check scheduled` (one command for both checks), run by launchd at each scheduled time: read the notes, completions (FR-30, Q2 guard), then for each deadline check due now (or missed, late rule) whose task is still open, write its reminder at now + 1 min; done → nothing. Then recompute and reload the schedule. Notes unreadable → no completions and no Notes-task reminders (an `add` task's reminder is still sent). |
| **Job check** (`flows/reminder_check.py`, `check_jobs`) | FR-69: at 16:00, read the sheet (`status()` then `read()`), one reminder about a minute later per row with My action In progress (Tab 1 Action needed, Tab 2 open ask); key `job:<row_id>:<date>:c`; once a day (`state.job_checks`). No Gmail, no Claude, no `jobs.json` write. |
| **Job reminders** (`jobs/reminders.py`) | The 10:00 / 16:00 / deadline times are removed; the daily run plans no job reminders; "Job actions" in the plan still lists To do and In progress rows (*removed 2026-12-16, §15.12*). |
| **launchd** (`schedule.py`) | The checks LaunchAgent gets one `StartCalendarInterval` entry (month, day, hour, minute) per pending deadline check in the next 7 days, plus 16:00 daily for the job check when jobs are on (both run `assistant check scheduled`). Code rewrites and reloads it (bootout + bootstrap) only when the set of times changes. `state.json` keeps the schedule it last installed, so `doctor` can compare. |
| **Sheets client** (`integrations/sheets.py`) | `EMAIL_SUBJECT` header, optional in Tab 1 (`OPTIONAL_HEADERS`): written when present, never required by the layout check. `upgrade(spreadsheet_id)`: one `spreadsheets.batchUpdate` on the stored sheet (header cell bold, green rule range widened); the header value itself by `values.batchUpdate` RAW. |
| **Job rules** (`jobs/rules.py`) | New rows and every update write Email subject from the email's headers (`cell_text`). |
| **CLI** | `jobs setup --upgrade` (asks `[y/N]`); `doctor`: warns while Email subject is missing, and on the retired `reminders.urgent_checks` / `jobs.reminders.*` keys. |
| **Preferences** | New `reminders.date_only_at` (default `12:00`); retired `reminders.urgent_checks`, `jobs.reminders.first` / `second`. |

### 15.2 Data and logs

- `state.json`: reminder records with the new source type `deadline` (key `deadline:<task_id>`, at most one per task) and job check keys `job:<row_id>:<date>:check`; the installed check schedule (times only); existing `timed:` records reconciled away at switch-over (future ones deleted, past ones left, as FR-44 did).
- Logs: counts only (`reminder_check`: due, sent, skipped_done, completed, held; `job_check`: rows, created); never task text, sheet text or subjects.

### 15.3 Failure paths (additions to §8 and §14.7)

| Failure | Behaviour |
|---|---|
| Notes unreadable at a check | No completions, no Notes-task reminder at that time (it isn't resent later); `add` tasks' reminders still sent |
| The LaunchAgent can't be reloaded | `doctor` warns that the installed schedule differs; the next run or task command tries again |
| Sheet unreadable at the job check | No job reminders that day; `doctor` and the next brief show the reason |
| Email subject column missing | Skipped; `doctor` warns; the jobs step runs as before |

### 15.4 Security notes

- S-26 widens by one call site: `spreadsheets.batchUpdate` in `upgrade()` as well as `create()`, on the stored sheet only (codebase test updated).
- The 16:00 job check reads the sheet with the existing token (`drive.file`); no new scope.
- Each reminder-time check reads the notes (the S-22 permission already granted); it sends nothing anywhere.

### 15.5 Step 2 build (2026-11-30, the Email subject column on fakes)

- `EMAIL_SUBJECT`, `OPTIONAL_HEADERS` and `CREATE_HEADERS` in `integrations/sheets.py`: a new sheet gets Email subject as the last column (after the hidden Row ID), green rule over all 9 columns. `parse_sheet` records which optional columns the sheet has (`Rows.optional`); the layout check never requires them.
- The tracker writes Email subject (`cell_text` of the email's Subject header) on a new application row, every update (rejection, closure, action request, check row) and an interview; emails go oldest first, so the latest wins. Changed cells only.
- `GoogleSheetsClient.upgrade()`: tab found by its saved sheetId; returns False if the column is there; refuses before writing if Application status is missing, the tab is missing or the grid has no empty column; writes the header in the first empty column of row 1 (RAW), then one `spreadsheets.batchUpdate` (bold header cell; a green rule for that column using Application status where it is now). A formatting failure is reported; the header stays and the column works.
- `assistant jobs setup --upgrade`: needs both jobs scopes, a terminal, a set-up sheet that isn't trashed; asks `[y/N]`; run lock; log status only. `doctor` warns while the column is missing.
- The fake sheet now refuses a write to a column it doesn't have, like the real client.

### 15.6 Step 3 build (2026-12-01, dates and deadline checks on fakes, not wired in)

- **Not wired in yet, on purpose:** the 08:00 run and the checks run from this repo, so step 3 adds functions only; the Notes import still uses `timed_deadline` and the daily run still plans FR-40 timed reminders until the step 5 switch-over (a test asserts nothing else calls the new functions).
- `inbox.deadline_from_line(text, first_seen, tz)`: "by <date>[,] [at] [<time>]", "by <time> on <date>", else FR-33's "by <time>" (`timed_deadline`). Dates: day and English month name either way round, ordinals, "of", optional 4-digit year; FR-33's time rule (am/pm, or 24-hour from 13:00). The first "by" phrase in the line wins. A number after the date that isn't a time leaves the date alone. P2: no year → this year if no more than 30 days before `first_seen` (`YEAR_BACK`), else next year; not a real date → None.
- `plan.deadline_check(task, prefs, now)` → `DeadlineCheck(task_id, at, title, due)`, key `deadline:<task_id>`: `timed_before` before a date-and-time deadline, `date_only_at` on a date-only one; quiet hours by `apply_quiet_hours` with the deadline (or the date's end) as anchor; never before now (a missed time is due now, P3); none for a done task, no deadline, or a deadline already passed. `reminder_checks(tasks, prefs, now)` lists them by time. `deadline_title` adds "by <time>" / "by <date>" unless the title already has a "by" phrase, and "Urgent: " for urgent tasks.
- New preference `reminders.date_only_at` (default `12:00`), in `examples/preferences.yaml` and the base fixture.

### 15.7 Step 4 build (2026-12-01, reminder-time checks on fakes, not switched on)

- **Not switched on:** `flows/reminder_check.py` and the v3 schedule helpers aren't called by the CLI, the daily run or the current checks (a test asserts it); the 11:00/15:00 urgent re-checks and today's reminders run until step 5. The new `state.json` fields (`deadline_sent`, `job_checks`) stay out of the file while empty, so the live file doesn't change.
- `check_deadlines`: Reminders gate and state check first; reads the notes and completes removed lines (FR-30, Q2 guard); sends each due check (at or before now, not already sent for that deadline value) whose task is still open: a Notes task only if its line is present, an `add` task if it isn't done. Fires a minute after the check (rounded up; the write-time clock check applies), due date = the deadline. A late check in quiet hours sends nothing. Notes unreadable → `partial`, no completions, Notes-task checks skipped (not retried later), `add` reminders still sent. `state.deadline_sent[task_id] = {deadline, sent_on}` (kept 120 days): a new deadline value gets its own reminder.
- `check_jobs`: only with jobs on (the caller confirms the scopes), from 16:00 until quiet hours, once a day; reads the sheet, never writes `jobs.json`; rows with an open ask and My action In progress; Q9 titles ("Job: <company> - <comment>", "Reply: <sender name> - <comment>"; FR-69's wording corrected), the row's deadline as due date.
- `check_schedule` → future check times in the next 7 days (+ 16:00 daily with jobs on and both scopes). `schedule.render_checks_v3` / `refresh_checks`: one dated `StartCalendarInterval` entry (month, day, hour, minute) per check, the daily one as hour/minute, same label as today's checks job (it replaces it), program `assistant check scheduled`; rewritten and reloaded only when the entries change; removed when none are pending.
- **Two launchd limits, handled in step 5:** a dated entry would repeat next year if never refreshed (each run and check refreshes it); launchd catches up a check missed while the Mac slept, but not one missed while it was **off**, so the morning run will also run `check_deadlines` for anything missed.

### 15.8 Step 5 build (2026-12-01, the switch-over)

- **Wired in:** the Notes import reads dates (`deadline_from_line`); the daily run calls `build_day_plan(..., include_timed=False)` (no FR-40 timed reminders; the parameter stays for the generic reconciler tests and a one-line rollback) and plans no job reminders (the jobs step returns none); `check scheduled` runs `check_deadlines`, the 16:00 `check_jobs` (jobs on and both scopes), then `refresh_schedule` (removed 2026-12-04, §15.9).
- **Daily run, after its writes (not in a dry run):** the one-time re-read (FR-71/P7: open Notes tasks with no deadline get one from their line, dated from its first import; marker `state.deadlines_reread`, so a deadline I clear later isn't put back; a dry run only counts); a deadline catch-up (`check_deadlines` with the run's own Notes read: no second read, no completions, removals and the Q2 guard left as the run set them) for checks missed while the Mac was off; then the schedule refresh (a failure is logged, never fails the run).
- **Task commands** (`add`, `tasks done/edit/delete`, confirmed `ask` changes) refresh the schedule only (best effort, keeping the installed 16:00 entry as it is; no Google call, no Reminders write). A check already due is scheduled a minute later, unless its reminder was sent.
- **Retired:** `check urgent` prints that it's retired and does nothing (a leftover launchd job can't remind anything); `schedule install` replaces the 11:00/15:00 job with the per-time checks job (or removes it when nothing is pending); `reminders.urgent_checks` and `jobs.reminders.first/second` are accepted, never used, kept out of dumps, and `doctor` warns; they're gone from `examples/preferences.yaml`. `doctor`'s checks line compares the installed check times with the open tasks' deadlines and warns while the old job is installed.

### 15.9 Fix: the checks job unloaded itself (2026-12-04)

- **What happened:** at 12:00 on 1 Dec, `check scheduled` sent the deadline reminder, then refreshed the schedule (its own 12:00 entry had passed). The refresh ran `launchctl bootout` on `com.assistant.checks`, the job it was running in, so launchd stopped the process before `bootstrap`. The plist held the right times (16:00 only), but the job wasn't loaded. The morning runs saw no change in the times, so they didn't reload it, and `doctor` only compared times. No 16:00 job check ran on 1–4 Dec.
- **Fix, four parts:**
  1. `check scheduled` no longer refreshes the schedule. Its own past entry needs no reload: a dated entry next fires a year later, and the next morning run removes it. New checks come only from other processes (the daily run, task commands, `schedule install`), which reload the checks job safely. A check due now that couldn't send (e.g. Reminders blocked) waits for the next morning catch-up instead of a retry a minute later.
  2. `refresh_checks` asks launchd whether the job is loaded when the times match, and loads it again if not (logged as `schedule_installed`).
  3. Defence in depth: `schedule.py` refuses any `bootout`, rewrite or removal of a job from inside that same job (`XPC_SERVICE_NAME`, which launchd sets to the job's label), with a `ScheduleError`.
  4. `doctor`'s checks line warns "installed but not loaded in launchd". The log's `key` field accepts `deadline:<task id>`, so the deadline reminder lines show their key.

### 15.10 Done goes back to Applied; the 16:00 entry survives a failed scope check (2026-12-09)

- **FR-57a in `jobs/rules.py`:** `Tracker.revert_done()` runs first in each daily jobs step (`origin=run`, not the backfill), before any email is applied. On the Applications tab, every row with status Action needed and My action Done (case-insensitive) gets status Applied and My action blank, and its open ask is cleared in `jobs.json` (`action_since`, `deadline`). Comment and Email subject are untouched. `changes()` still writes My action only as To do, except a blank for a reverted row, so the agent never writes Done or In progress. A later email in the same run can set the row back to Action needed / To do. Count `reverted` in the `jobs` log line. The green rule keys on status, so no formatting call is needed.
- **Schedule:** the daily run's refresh passes `jobs_on=None` (keep the installed 16:00 entry) when jobs are on but the scopes weren't confirmed (expired, unverified, not connected); `True` with both scopes, `False` only with jobs off. `schedule install` does the same. Seen 2026-12-07: one "unverified" run removed the 16:00 entry until 2026-12-09.
- **Logs:** a jobs step skipped before the Gmail read (dry run, no clients, scopes missing) logs `jobs` with that reason as its status; a due 16:00 job check skipped for missing scopes logs `job_check` with status `scopes_missing`.

### 15.11 One model for both tabs (2026-12-09, PRD FR-57b)

- **Sheet (`integrations/sheets.py`):** new optional Direct column `Email status` (`EMAIL_STATUSES`: Action needed / Replied / Ignored), in `CREATE_HEADERS` for a new sheet. My action dropdowns per tab: Applications In progress / Done, Direct In progress / Done / Ignore (To do removed). `upgrade()` adds whatever is missing (Email subject, Email status); for Email status it writes the header in the first empty column of row 1, then one `spreadsheets.batchUpdate`: bold header, its dropdown, a green rule on the Direct tab keyed on Email status, and the new My action dropdowns on both tabs (columns found by header). Still the only `batchUpdate` outside `create()`.
- **Rules (`jobs/rules.py`):** `Tracker.start()` (was `revert_done`) runs before the emails in each daily step: Applications Action needed + Done → Applied; Direct (column present) Done → Replied, Ignore → Ignored, empty Email status → Action needed; a leftover To do on either tab → blank. Every new message (`_application` updates, `_check_row`, `_direct` new or same thread, `review`) sets Action needed (Direct: Email status, when the column exists) and clears My action only when it is Done or Ignore; In progress is kept (2026-12-16), so the 16:00 check keeps reminding. `changes()` writes My action only as a blank, only for rows the run cleared; new rows never carry My action. `needs_action`: Applications by status; Direct by Email status when the column exists, else the `jobs.json` ask (before the upgrade). `unknown_actions` is removed. The plan's "Job actions" group and the brief list every open row (Action needed with My action blank or In progress); the 16:00 check still reminds only In progress rows. Counts `reverted` (Done/Ignore) and `migrated` (Email status filled) are logged.

### 15.12 Untitled applications and no job lines in the plan (2026-12-16, PRD FR-54a, FR-61a)

- **Untitled applications (`jobs/rules.py`, `check_results`):** for a result of kind `application`, a `job_title` that fails its field check (empty, too long, more than one line) or the S-24 wording check is dropped (set to none) instead of making the result invalid; every other check still applies, so a result with another problem is still retried and then becomes a review row. `Tracker._application` adds the Applications row with Job title blank; `_matches` lets a blank title match an existing row of the same company with a blank title (job IDs must agree when both have one), so a second confirmation counts as a duplicate. Count `untitled` (allowlisted int). The `jobs` prompt says to leave `job_title` out when the email doesn't name the role.
- **No job lines in the plan (`flows/daily_run.py`, `jobs/reminders.py`):** the daily run no longer builds or passes job lines; `build_day_plan` has no `job_lines` and the plan notes have no "Job actions" group (`JOB_GROUP` removed). `job_action_lines` stays: it builds the brief's "Action needed: …" lines. The brief's Jobs section (and its "Action needed: …" lines) and the 16:00 job check (`check_jobs`, In progress only) are unchanged.
