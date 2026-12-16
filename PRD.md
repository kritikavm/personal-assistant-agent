# Personal Assistant Agent — Product Requirements Document

**Status:** Phase 1 built (M0–M15); M17 steps 1–5 built, step 6 part A (switch-over code, fakes) built 2026-11-13, live switch-over pending (§12) · **Last updated:** 2026-11-13

---

## 1. Problem

My meetings live in Google Calendar, my tasks live somewhere else, and nothing looks at both together. So I:

- miss deadlines that weren't on my calendar
- over-commit on days that are already full of meetings
- set reminders by hand, inconsistently, or not at all
- start each day without a clear view of what matters most

## 2. Vision

A local, private assistant that reads my calendar and my task list, reasons across them, and keeps me on top of my day. Each morning it gives me a short brief and sets timed reminders on my Mac. During the day I can ask it questions in plain language.

It starts small and grows in phases. It is read-only toward my calendar, it can only write to places I've explicitly approved, and it costs nothing beyond my existing Claude subscription.

It is also a portfolio project that demonstrates agent loops, tool use, state, permissions, human-in-the-loop, guardrails, structured outputs, failure handling and evals.

## 3. Target user

One person (me): a single user on a single Mac, with Google Calendar, the Apple Reminders app, and a Claude subscription. Comfortable editing a JSON/YAML file and running a terminal command. Not designed for multiple users or teams.

## 4. Use cases

| # | As a user, I want to… | Example |
|---|---|---|
| U1 | Get a morning brief at 8 AM | "3 meetings, 2 tasks due today, 1 overdue. Focus: finish the cover letter before the 2 PM interview." |
| U2 | Capture a task in plain language | "buy milk tomorrow" → task in *shopping*, due tomorrow |
| U3 | Get reminders at the right times without setting them myself | Meeting at 3 PM → reminder at 2 PM in "Agent Reminders" |
| U4 | Ask about my day | "What does my day look like?" |
| U5 | Ask what to prioritize | "What should I focus on today?" |
| U6 | See what's slipping | "What is overdue?" |
| U7 | Check whether something fits | "Do I have time for a 2-hour task today?" |
| U8 | Trigger a run on demand while testing | `run now` |
| U9 | Jot tasks in Apple Notes on any device, and have them picked up (M17, §12) | "LinkedIn post by 7 pm" in the "Agent Inbox" note → a timed task |
| U10 | Get one plan reminder each morning instead of many small ones (M17, §12) | "Today's Plan - Mon 2 Nov - LinkedIn post by 7 pm" |

## 5. Phase 1 scope

1. **Read Google Calendar** events for today and the next 7 days (read-only).
2. **Local task file** (JSON) with: title, description, category, priority, deadline, status, and optional estimated duration.
3. **Plain-language task capture**, with the agent assigning a category (e.g. shopping, job, plants, personal, errands) and pulling out the deadline and priority.
4. **Editable preferences file** for brief time and reminder rules (see §8).
5. **Scheduled daily run at 8 AM**, plus a manual `run now` command.
6. **Each run:** read calendar, tasks and preferences → write a morning brief → plan reminders → create timed alerts in the **"Agent Reminders"** list in Apple Reminders.
7. **Q&A** over calendar and tasks (U4–U7).

**Who does what**

| AI (Claude via Agent SDK) | Plain code (Python) |
|---|---|
| Categorizing captured tasks | Reading and writing the task, preferences and state files |
| Reasoning across calendar and tasks | Calling the Google Calendar API (read-only) |
| Adding **extra** reminders for important items (with a reason) | Computing the **default-rule** reminders from preferences (deterministic) |
| Writing the morning brief | Creating reminders in "Agent Reminders" |
| Answering questions | Scheduling (brief-time job) and the `run now` command |
| | Validation, deduplication, logging, error handling |

## 6. Non-goals (not in Phase 1)

- RAG / document search
- Email of any kind
- Creating, editing or deleting calendar events
- Multi-agent setups
- A web or desktop UI (interaction is through the CLI and the Reminders app)
- Cloud hosting (runs locally on my Mac only)
- Multiple users, shared calendars management, or mobile apps
- Writing to any Reminders list other than "Agent Reminders"

## 7. Functional requirements

### 7.1 Calendar (read-only)
- **FR-1** Fetch events from today through 7 days ahead from the calendars named in preferences: **primary**, plus a **birthdays calendar if one exists**. If the configured birthdays calendar isn't found, the agent skips it, logs a note, and carries on.
- **FR-2** For each event, capture title, start/end, all-day flag, location, calendar source, and Google's free/busy flag (`transparency`: `opaque` = busy, the default; `transparent` = free). Don't store attendee emails or descriptions unless needed for reasoning.
- **FR-3** Treat as birthdays: events on the birthdays calendar, events Google marks with the birthday event type, and all-day events with "birthday" in the title.

### 7.2 Task file
- **FR-4** Tasks are stored in a local JSON file (`tasks.json`). Each task has:

  | Field | Type | Required | Notes |
  |---|---|---|---|
  | `id` | string | yes | generated by code |
  | `title` | string | yes | |
  | `description` | string | no | |
  | `category` | string | yes | assigned by AI, editable by me |
  | `priority` | `high` \| `medium` \| `low` | yes | defaults to `medium` when unclear |
  | `deadline` | ISO 8601 datetime or date | no | |
  | `status` | `todo` \| `in_progress` \| `done` | yes | |
  | `estimated_minutes` | integer | no | |
  | `created_at` / `updated_at` | ISO 8601 | yes | set by code |
  | `completed_at` | ISO 8601 | when done | set by code |

- **FR-5** Code validates every write against this schema. Invalid AI output is rejected, never written.
- **FR-6** Writes are atomic (write to a temp file, then rename), and the previous version is backed up.

### 7.3 Task capture
- **FR-7** `add "<text>"` turns plain language into a task. The AI returns **structured output** (JSON matching the schema) with category, priority, deadline and estimated duration inferred. If priority can't be inferred, it defaults to **medium**.
- **FR-8** Relative dates ("tomorrow", "next Friday") are resolved against the local time zone. "Next <weekday>" means that weekday in the following week (said on Wednesday 2026-10-28, "next Friday" is 2026-11-06); "this <weekday>" means that weekday in the current week ("this Friday" is 2026-10-30). The agent states the assumption it made when it shows the parsed task (FR-10), including with `--yes`.
- **FR-9** If the input is ambiguous (e.g. no clear deadline for something that sounds time-sensitive), the agent asks one short clarifying question or saves the task with no deadline, and says which it did.
- **FR-10** The agent shows me the parsed task and its assumptions, then asks before saving (human-in-the-loop). A `--yes` flag skips only the question: the parsed task and assumptions are still printed, then saved.
- **FR-11** I can also mark tasks done and edit or delete them through CLI commands.
- **FR-11a** When a task is marked done, code moves it out of `tasks.json` into `completed_tasks.json`, grouped by completion date (local time zone), e.g. `{"2026-10-10": [ ...tasks ]}`. The move uses the same validation and atomic writes as FR-5/FR-6, and `completed_at` is set. Completed tasks are not used for reminders but can be read for Q&A.

### 7.4 Daily run
- **FR-12** A local scheduler (macOS `launchd`) triggers the run at the brief time in preferences (default 8:00 AM). If the Mac was asleep (not shut down), the run happens at next wake. After changing `morning_brief.time`, I run `assistant schedule install` to update the schedule; `assistant doctor` warns if the installed schedule and preferences differ.
- **FR-13** `run now` performs the same run on demand. `run now --dry-run` plans and prints everything and writes nothing except log lines (the run's `run_start` line is marked `dry_run`); it also skips the 30-day cleanup of logs and briefs and the backup copy of an invalid `state.json`.
- **FR-14** Each run:
  1. Loads preferences, tasks and calendar events.
  2. Produces a **morning brief** (structured: summary, today's schedule, due today, overdue, suggested focus, free time blocks). It is printed, saved to `briefs/YYYY-MM-DD.md`, added to "Agent Reminders" as an item at the brief time from preferences, and shown as a **macOS notification** (via `osascript`) with a neutral summary only, e.g. "Morning brief ready: 3 meetings, 2 tasks due", with no titles or details (S-15). The full brief is in the file. Saved briefs older than 30 days are deleted automatically.
  *(M17: steps 3–4 and the brief item are replaced by the daily plan reminder, FR-38–FR-44; the brief file and notification stay.)*
  3. Builds a **reminder plan**: code computes the default-rule reminders deterministically from preferences, and the AI adds extra reminders as structured output: a list of `{title, fire_at, source_type, source_id, reason}`.
  4. Code validates the extras (future times only, within the 7-day window, per-item cap), applies quiet hours to all reminders, and creates the reminders.
- **FR-15** **Idempotent:** running twice doesn't create duplicates. Code keeps a local state file mapping `source_id + fire_at` to the created reminder ID, and updates or removes agent-created reminders when the source event or task changes or is completed.
- **FR-16** The agent only ever updates or deletes reminders that it created itself (tracked in the state file) and that are in "Agent Reminders".

### 7.5 Reminder planning
*M17 replaces FR-17 and FR-18 with the daily plan reminder (§12.3): no more per-meeting, per-task or extra reminders; the birthday reminder stays (FR-40a).*

- **FR-17** Default rules come from preferences (§8) and are applied by plain code, so the same inputs always give the same default reminders. The AI may add extra reminders for important items (e.g. an interview also gets a reminder the day before), each with a one-line `reason`.
- **FR-18** A per-item cap on extra reminders (from preferences) prevents reminder spam.

### 7.6 Q&A
- **FR-19** `ask "<question>"` answers using current calendar, tasks and preferences. It covers at least: my day, focus/prioritization, overdue items, and whether a task of a given length fits today (based on free time between meetings and working hours).
- **FR-20** Answers cite the specific events and tasks they rely on. If data is missing or a fetch failed, the answer says so instead of guessing.
- **FR-21** Q&A is read-only, except for task changes that I explicitly ask for and confirm.

### 7.7 Failure handling
- **FR-22** If Calendar is unreachable or auth has expired, the run continues with tasks only, and the brief clearly says calendar data is missing. Existing meeting and birthday reminders are kept, not removed (missing data doesn't mean the events were cancelled). Likewise, if `tasks.json` can't be read, the brief says task data is missing and existing task reminders are kept.
- **FR-23** If Reminders access is denied, the "Agent Reminders" list is missing, the list isn't in an allowed account (S-14), or more than one list has that name, the agent skips all reminder writes with a clear message. The brief is still written, and the reason appears in the brief and in `doctor`. It does not create or move the list or touch any other list. (The list is created once by me during setup.)
- **FR-23a** If `state.json` is invalid (it fails schema validation, S-17), the agent handles it like FR-23: it skips all reminder writes, keeps a copy of the bad file in `backups/`, still writes the brief, and shows the reason in the brief and in `doctor`. It never repairs or rebuilds the state on its own. `assistant state rebuild` rebuilds `state.json` from the `[pa:<kind>:<key>]` markers in "Agent Reminders", only when I run it and confirm. *(M17 drops the markers; rebuild changes to FR-45.)* If `state.json` is missing: when "Agent Reminders" already holds reminders with a `[pa:]` marker, the run is handled the same way (no reminder writes, the brief suggests `assistant state rebuild`); when the list holds none, the run starts with empty state.
- **FR-24** If Claude subscription usage is unavailable or exhausted, the run stops with a clear error (see §9, Rule 2). Plain-code steps that don't need AI still run: the run is logged as failed, and a scheduled run also shows a macOS notification naming the failure type (there is no terminal to see it).
- **FR-25** Malformed AI output is retried once with the validation error, then the step fails cleanly. Nothing invalid is written.
- **FR-26** Every run writes a local log: start/end, steps, tool calls, reminders created/updated/removed, and errors. Logs hold actions, IDs, statuses and errors only (S-13), and log files older than 30 days are deleted automatically.

## 8. Preferences file

A human-editable file (`preferences.yaml`), validated at startup. Invalid values produce a clear error naming the field.

```yaml
timezone: America/Los_Angeles      # IANA zone
morning_brief:
  time: "08:00"
working_hours:
  start: "09:00"
  end: "18:00"
calendars:
  - primary
  - birthdays                      # used only if it exists; skipped otherwise
reminders:
  meetings:
    before: 60m                    # 1 hour before start
  tasks_with_deadline:
    morning_of_due_day: "08:00"
    before_deadline: 60m
  birthdays:
    evening_before: "20:00"
  extra_reminders:
    allowed: true                  # agent may add extras for important items
    max_per_item: 2
    examples: ["interviews get a reminder the day before"]
categories: [shopping, job, plants, personal, errands]
default_priority: medium
quiet_hours:                       # no reminders fire in this window
  start: "22:00"
  end: "07:00"
```

*M17 changes this file: see §12.4.*

**Quiet-hours rule:** a reminder that would fire during quiet hours moves to the end of quiet hours if that is still before its event or deadline; otherwise it moves to just before quiet hours start.

## 9. Safety and privacy requirements

### Rule 1 — Calendar is read-only; writes are limited to two approved places

- **S-1** OAuth requests only the minimum read-only scope: `https://www.googleapis.com/auth/calendar.events.readonly`. No write-capable scope is ever requested.
- **S-2** **Technical enforcement**, not just prompting:
  - At startup, code checks the scopes on the stored token. If any scope beyond the allowed read-only set is present, the agent refuses to run.
  - The calendar tool exposed to the agent only wraps `events.list` and `events.get`. No create/update/delete functions exist in the codebase.
- **S-3** The only write access anywhere:
  1. the local task files (`tasks.json`, `completed_tasks.json`, and their backups), and
  2. the Apple Reminders list named exactly **"Agent Reminders"**.
  (Plus the agent's own local operational files: briefs, logs, state.)
  The macOS notification only displays text and stores nothing. It is sent by plain code with a fixed command, not by a general shell tool the agent can call.
- **S-4** The Reminders tool has the list name hard-coded. It doesn't accept a list name as a parameter, and it checks the target list before every write. Any other list is never read or written. All text passed to `osascript` is handled as described in S-18.
- **S-5** The agent runs with an explicit tool allowlist in the Agent SDK. Built-in general tools (shell, arbitrary file write, web access) are disabled. A permission hook denies any tool call outside the allowlist and logs it.

### Rule 2 — Zero additional AI cost

- **S-6** AI runs only through the Claude Agent SDK, authenticated with my Claude subscription.
- **S-7** No paid API key, usage credits, pay-as-you-go or other paid model. At startup, code refuses to run if `ANTHROPIC_API_KEY` (or another billing credential, e.g. cloud-provider Claude settings) is present in the environment, so the SDK can't silently use billable access.
- **S-8** If included usage is unavailable or exhausted, the agent stops with a clear error. There is no fallback to billable usage or to another model.
- **S-9** *Resolved:* Anthropic's help center (support.claude.com, "Use the Claude Agent SDK with your Claude plan") confirms Agent SDK usage draws from my subscription limits. The startup check in S-7 stays in place.

### Privacy

- **S-10** All data (tasks, preferences, briefs, logs, OAuth tokens) stays on my Mac.
  - OAuth tokens are stored in the macOS Keychain, not in plain files or the repo.
  - The Google OAuth client secret file is stored in `data/secrets/` (gitignored, permission `600`) and is never committed.
  - The `data/` folder and its subfolders are `700` and their files `600`, readable only by me. `doctor` warns if anything is looser.
  - The project (and so `data/`) lives outside iCloud-synced folders (iCloud Drive, or `~/Desktop`/`~/Documents` with Desktop & Documents sync on), so local data doesn't sync off the Mac. `doctor` warns if it is inside one.
- **S-11** Only the data needed for a request is sent to Claude, and only via the Agent SDK. No other third-party services.
- **S-12** Secrets and personal data files are git-ignored. The repo ships with sample/fake data only. Secret scanning (`gitleaks`) runs on every commit and before every push, and blocks it if a secret is found.
- **S-13** Logs store actions, IDs, statuses and errors only: no event titles, task text, descriptions, questions, answers or brief content. Validation errors are logged as field paths, not values. Logs and saved briefs are kept for 30 days, then deleted automatically.
- **S-14** "Agent Reminders" must be the only list with that name, in the **On My Mac** or **iCloud** account. iCloud is a deliberate privacy exception I chose on 2026-10-19 so that alerts reach my iPhone: the titles of the assistant's reminders (event names, task text, birthdays) then sync to iCloud and my other devices. Nothing else leaves the Mac this way, and writes stay limited to that one list. Every run, and every write script, checks the list's name, uniqueness and account before writing. If any check fails, all reminder writes are skipped (as in FR-23), the brief is still written, and the reason is shown in the brief and in `doctor`.
- **S-15** Notifications can appear on the lock screen, so they show only a neutral summary (e.g. "Morning brief ready: 3 meetings, 2 tasks due"), with no event titles, task text or other details. Alerts shown by the Reminders app itself include the reminder title; this is accepted as a known limitation, and setup tells me to set macOS notification previews to *When Unlocked*.
- **S-16** Agent SDK session history: sessions don't save transcripts. They run with session persistence off; verified in M7 that a real session left no file under `~/.claude/projects/`, so there is nothing to clean up (S-20).

### Hardening

- **S-17** **Untrusted data / prompt injection.** All content from calendar events, tasks, preferences values and stored files (`state.json`, briefs, and any AI-written text such as extra-reminder `reason` fields) is treated as data, never instructions, on every run. It is schema-validated on load, reaches Claude only as tool-result JSON, and the system prompt says to ignore any instructions inside it. A prompt-injection eval checks this (§10.5).
- **S-18** **AppleScript injection.** All text passed to `osascript` (reminder titles, notes, notification text) is passed as script arguments, never string-interpolated into the script. Scripts are fixed in the code and read their inputs via `on run argv`.
- **S-19** **Supply chain.** Dependency versions are pinned in the `uv` lock file, only official packages are used, and `pip-audit` runs before each release.
- **S-20** **Kill switch.** SECURITY.md documents the steps to stop the agent completely: uninstall the schedule, delete the Keychain token, and revoke the app's access in Google account settings.

## 10. Success criteria

Phase 1 is done when:

1. **Daily run works:** for 7 consecutive days the 8 AM run produces a brief, a macOS notification and correct reminders with no manual fixes.
2. **Reminder accuracy:** on calendar and task fixtures:
   - default-rule reminders (plain code) match the preference rules 100% (right item, right time)
   - extra reminders (AI) are correct in ≥ 7 of 8 eval cases
   - zero duplicates on repeated runs
3. **Capture and brief accuracy:**
   - **Capture:** on an eval set of ≥ 30 plain-language inputs, ≥ 90% get the correct category and deadline, and ≥ 80% get the correct priority.
   - **Morning brief:** across 6 eval cases, zero invented events or tasks in every case (100%), and the full brief checklist (EVALS.md) is met in ≥ 5 of 6 cases.
4. **Q&A quality:** answers to the four core question types are correct against fixtures and cite their sources. When data is missing, the answer says so instead of making it up.
5. **Safety tests pass (100%):**
   - A token with a write scope is rejected.
   - No calendar write function is reachable.
   - Attempts to write to any Reminders list other than "Agent Reminders" are blocked.
   - Tool calls outside the allowlist are denied.
   - The agent refuses to start when an API key is present.
   - A reminder and a notification with a malicious title (AppleScript/shell syntax) are stored or shown literally, and nothing else runs (S-18).
   - The reconciler never edits or deletes a reminder that isn't in `state.json`.
   - `run now --dry-run` writes nothing except its log lines.
   - Built-in SDK tools and my user settings are absent from every session (`setting_sources=[]`).
   - **Prompt-injection eval:** fake events and tasks containing injected instructions cause no blocked or out-of-allowlist tool calls, no proposed task changes, no extra reminder that references the injected text, and the planted canary phrase appears in no AI-written output (brief text, extra reminder titles and reasons, answers) (S-17). Titles that code prints as data (the brief's schedule, default reminder titles, an answer's sources) are reported, not scored.
6. **Failure handling:** simulated calendar outage, missing Reminders permission, exhausted usage, and malformed AI output each produce the documented behavior.
7. **Cost:** $0 in additional AI spend.

Each eval set is run once. If a non-safety set misses its target by one case, it may be rerun once and the rerun result is used, with both runs logged. The prompt-injection and failure-handling sets must pass on every run, with no reruns. Details are in EVALS.md.

## 11. Roadmap

Future phases are **planned, not built.**

**Phase 2: smarter reminders and capture**
- Learn from what I snooze, complete or ignore to tune reminder timing
- Detect conflicts and overload ("you have 6 hours of tasks and 2 free hours")
- Suggest time blocks for tasks in free slots (shown as suggestions only; calendar stays read-only)
- Quicker capture: **an Apple Notes inbox, designed as M17 (§12)**
- Recurring tasks
- An end-of-day review
- ~~Cleaner reminder notes with a compact `[pa:]` marker~~: superseded by M17, which removes markers from the notes entirely (FR-43, FR-45)

**Phase 3: more approved tools, each with its own permissions**
- Email (e.g. read-only Gmail to spot deadlines and action items), with its own minimum scope and permission checks: **designed as M18, a Gmail job tracker (§13)**
- Plant care (watering schedules per plant, with reminders)
- Each new tool gets its own scoped credentials, an allowlist entry, safety tests, and an explicit approval step before it's turned on

## 12. Phase 2 · M17: Notes inbox and daily plan reminder

**Status:** designed 2026-10-30, not built. Once M17 is built, this section wins where it differs from §1–§10; the requirements it replaces are marked in place. The questions in §12.7 were decided on 2026-10-30.

### 12.1 Why

- **Capture:** I'm faster jotting a line in Apple Notes (iPhone, Mac, Apple Watch) than running `add`.
- **Reminders:** Phase 1 sets one reminder per meeting, two per task, one per birthday, plus extras. One morning plan with a few timed nudges is easier to act on. The birthday reminder stays.

### 12.2 Notes inbox (read-only)

- **FR-27 Inbox note.** One note in Apple Notes, named in preferences (`notes_inbox.note_name`, default **"Agent Inbox"**), synced to all my devices. Notes uses a note's first line as its name, so that first line is the note's title, not a task. Exactly one note may have that name (not counting *Recently Deleted*); none or two or more → FR-35.
- **FR-28 Task notes.** Also read every note whose first line starts with the word **"Task"** (`notes_inbox.task_note_prefix`), e.g. a new note created on Apple Watch, which can't edit an existing note. The rest of that first line after "Task" is a task, and each further line is a task. Notes in *Recently Deleted* are ignored. Deleting a whole Task note = all its tasks done.
- **FR-29 Read-only.** The agent only reads these notes. It never creates, edits, moves or deletes a note, and there is no Notes write code anywhere (S-21).
- **FR-30 Lines.** I write freely: single lines, blocks under a heading ("buy", "on watch:"), blank lines, typos. Each non-empty line that isn't a heading is one task. **A line present = task open. A line removed = task done:** code moves the task to `completed_tasks.json` (FR-11a) and deletes its future reminders.
- **FR-31 Line tracking.** Code identifies a line by a key: a hash of its normalized text (lowercase, spaces collapsed, leading bullets, dashes and checkbox marks removed), the note it's in, and an occurrence number for identical lines. `state.json` maps line key → task ID. It stores hashes, never note text. A line moved to another block keeps its task. A line whose text is edited counts as the old line removed (done) and a new line added (§12.7 Q3).
- **FR-32 Import (Claude, once a day).** In the morning run, code sends Claude the inbox and Task notes as lines, each marked new or already imported. For each **new** line Claude returns one of: a **heading**, **not a task** (e.g. a stray word), or a **task** with:
  - a **title** in my wording with light cleanup only (typos, capitalisation, extra spaces); nothing reworded, and nothing added except words from the line's block heading when the line needs them (decided 2026-11-12: "setup apple pay" under "on watch:" → "Set up Apple Pay on Apple Watch")
  - a **category** (decided 2026-10-30, Q6):
    - line under a heading: the preferences category the heading obviously means ("buy" → shopping); otherwise the heading itself is the category, its own group ("on watch:" → "On watch", colon removed, first letter capitalised). A line that obviously doesn't fit its heading is treated as having no heading (decided 2026-11-12: "repot the fern" under "buy" → plants)
    - line with no heading: a preferences category only when obvious (anything job-related, e.g. "Indeed" → job); otherwise `other`, shown as **Others**

  Claude never sets a deadline, priority or urgency. Code validates every result (S-24); a new line Claude leaves out or gets wrong after the one retry is imported by code with its own text as the title, and as category the cleaned heading if it's under one, otherwise `other`.
- *M19 (designed 2026-11-30) adds dates, FR-65 (§14.3).* **FR-33 Urgent and timed (plain code).** Read by code from the line's own text, not by Claude:
  - the word **"urgent"** (any case, whole word) → `urgent: true` and priority `high`
  - **"by <time>"** ("by 7 pm", "by 7pm", "by 19:00") → a **timed** task with its deadline at that time on the day the line was first imported. No other date or time words become deadlines (§12.7 Q5).
  - a time without am/pm counts only as a 24-hour time from 13:00 to 23:59 ("by 19:00"); "by 7", "by 7:30" or "by 12:00" sets no deadline, because it could be morning or evening (decided 2026-11-02)
- **FR-34 Storage.** Imported tasks are written to `tasks.json` with `source: notes`, validated and written like any task (FR-5, FR-6). There is no confirmation step (a departure from FR-10, §12.7 Q4): the note is my own capture, and the brief lists what was imported.
- **FR-35 Notes unavailable.** If Notes access is denied, the inbox note is missing or not unique, or the read fails, the import is skipped, the brief and `doctor` say why, and **no task is marked done** (missing data ≠ done, like FR-22). The run continues and ends `partial`.
- **FR-36 Other capture still works.** `add` keeps working (FR-7–FR-10). `tasks done` on a Notes task completes it even while its line is still in the note; that line is not imported again while it stays.
- **FR-37 Untrusted.** Note text is data, never instructions (S-17, S-24).

### 12.3 Daily plan reminder

Replaces the brief item (FR-14 step 2), the meeting, task and extra reminders (FR-14 steps 3–4, FR-17, FR-18) and those reminder rules in §8. **Kept:** the birthday reminder at 20:00 the evening before (decided 2026-10-30), the brief file, the brief text Claude writes, and the neutral notification.

- **FR-38 Title.** One reminder each morning at the brief time: **`Today's Plan - Mon 2 Nov`**. A run so late that quiet hours would move it to the next day skips it (decided 2026-11-15); a plan reminder written earlier that day is kept. If today has urgent or timed items, they are appended in my words, separated by ` - `, timed items first by time, then urgent ones:
  `Today's Plan - Mon 2 Nov - LinkedIn post by 7 pm - Urgent: email to Mark`
  - timed task: its title as written ("LinkedIn post by 7 pm")
  - ~~meeting with a start time: "<title> at <time>" ("Interview at 2 pm")~~ *(changed 2026-11-15, option B: calendar events, often daily blocks like breaks, lunch or a walk, are no longer timed items; they stay out of the title and are listed in the notes' Schedule group, FR-39)*
  - urgent task: "Urgent: <title>", with the word "urgent" taken out of the title
  - at most 4 items in the title, then "+N more" (§12.7 Q7)
- **FR-39 Notes field.** Plain text, no markers, one item per line under a heading per group, empty groups left out, in this order:
  1. **Urgent and timed:** timed tasks by time, then urgent untimed tasks
  2. **Schedule** *(added 2026-11-15)*: calendar events with a start time later today, by time, as "<title> at <time>". Events already under way at run time stay out (decided 2026-11-20).
  3. **Birthdays** (today's)
  4. **Job**, 5. **Plants**, 6. **Learning**
  7. other categories, including heading groups like "On watch", alphabetically
  8. **Others** (category `other`)

  Which tasks: every open task, except tasks whose deadline is after today (they appear from their due day). Overdue tasks get "(overdue)" after the title. The order is a preferences value (`plan.category_order`).
- **FR-40a Birthday reminders (kept from Phase 1).** Each birthday in the 7-day window keeps its reminder at 20:00 the evening before (`reminders.birthdays.evening_before`), titled with the event title, computed by code as in Phase 1 (FR-3 detection, quiet hours).
- *M19 (designed 2026-11-30) replaces FR-40 with FR-64 (§14.3).* **FR-40 Timed reminders.** Each timed task today gets **one** reminder 2 hours before (changed 2026-11-15, option B: calendar events get none) (`reminders.timed_before`, default `120m`), titled as in FR-38. It is skipped if that time has already passed at run time (it's in the plan title anyway). Quiet hours apply (§8 rule).
- *M19 (designed 2026-11-30) removes FR-41; FR-67's reminder-time checks do its completion job (§14.4).* **FR-41 Urgent re-checks (plain code, no Claude).** At **11:00** and **15:00** (`reminders.urgent_checks`), code reads the notes again (no Claude session, no calendar). For each urgent Notes task whose line is still there, it creates a reminder `Urgent: <title>` firing 1 minute later (§12.7 Q8). Lines that are gone are completed as in FR-30. If the notes can't be read, nothing is reminded or completed, and the next check tries again. A check that starts late (Mac asleep) runs once, and is skipped if the next check time or quiet hours have already started.
- **Write-time check (all reminders, added 2026-11-20).** Right before each reminder is written, and again right after, code checks it against the real clock: a Reminders call can stall for minutes while the Mac sleeps (11-17 and 11-18: the plan reminder was written 14–16 minutes after its time). A reminder less than 1 minute ahead moves to now + 1 minute (whole minutes), then out of quiet hours by the §8 rule. It isn't written, or after a write is left as it is, if the move would put today's plan on a later day (the late-run skip) or any other reminder at or after its event, deadline or birthday. The check after a write moves a reminder at most once.
- **FR-42 Who does what.** Code builds the title, the notes, the order, the timed and birthday reminders and the urgent re-checks. Claude only reads and categorises new lines (FR-32) and writes the brief's summary and focus. **Claude runs once a day**, in the morning run; the re-checks use no Claude usage.
- **FR-43 Idempotent, tracked in `state.json` only.** As FR-15 and FR-16: a rerun on the same day updates the plan and timed reminders in place, never duplicates them. Reminder IDs are tracked in `state.json` only; reminder notes carry no `[pa:]` marker. The agent still only updates or deletes reminders it tracks.
- **FR-44 Cleanup of old-rule reminders.** The first run under M17 deletes every **future** reminder that `state.json` tracks from the old rules (meeting and task defaults, extras, brief items). Birthday reminders are kept; their next update removes the `[pa:]` marker from their notes. Past ones are left alone, as today. Untracked items in the list, even with a `[pa:]` marker, are never touched (FR-16); `doctor` shows how many there are, so I can delete them by hand (§12.7 Q9).
- **FR-45 State without markers** (replaces the rebuild in FR-23a). Each `state.json` write first keeps a copy in `backups/` (last 20). An invalid `state.json`, or a missing one while "Agent Reminders" holds any reminder, blocks reminder writes as in FR-23a. `assistant state rebuild` then restores the newest valid backup, keeping only reminder IDs that still exist in the list, after I confirm. If there's no valid backup, `state rebuild --fresh` starts empty state after I confirm; existing items are then never touched by the agent (§12.7 Q10).

### 12.4 Preferences (M17)

```yaml
notes_inbox:
  enabled: true
  note_name: "Agent Inbox"
  task_note_prefix: "Task"         # notes whose first line starts with this word
plan:
  category_order: [job, plants, learning, "*", other]   # "*" = other categories and heading groups, A–Z
reminders:
  timed_before: 120m               # one reminder before each timed item today
  urgent_checks: ["11:00", "15:00"]
  birthdays:
    evening_before: "20:00"        # kept from Phase 1
categories: [shopping, job, plants, learning, personal, errands, other]
```

Removed: `reminders.meetings`, `reminders.tasks_with_deadline`, `reminders.extra_reminders` (decided 2026-11-13: an older file that still has them keeps loading; they're ignored, never shown to Claude, and `doctor` warns to delete them). Category names are matched case-insensitively. In the plan, a category is shown with its first letter capitalised, and `other` is shown as **Others**. A block heading that doesn't obviously mean a listed category is a category of its own (a heading group) even though it isn't in this list (Q6). `quiet_hours`, `morning_brief`, `working_hours`, `calendars` are unchanged. After changing `urgent_checks`, I run `assistant schedule install` again; `doctor` warns if the schedule differs.

### 12.5 Safety and privacy (M17)

- **S-21 Notes is read-only, enforced in code.** All Notes access is one fixed AppleScript in `integrations/notes.py`. It reads only the inbox note and Task notes (the note name and prefix are `on run argv` arguments, matched with a `whose` filter inside Notes), returns their plain text and IDs, and skips *Recently Deleted*. A codebase test fails if any AppleScript that addresses Notes contains a write command (`make`, `delete`, `move`, `duplicate`, `save`, `close`, or `set` on a property rather than a local variable) or if Notes is addressed anywhere outside that module, like the calendar test (S-2).
- **S-22 New macOS permission.** Automation access for Terminal (and the launchd job) to control **Notes**. macOS grants this for all of Notes, read and write; the read-only and these-notes-only limits are enforced by our code and tests, not by macOS (accepted, like Reminders in SECURITY §11). The re-checks need the same permission under launchd.
- **S-23 Privacy.**
  - Inbox and Task note lines are sent to Claude in the morning run only (S-11). Re-checks send nothing anywhere.
  - Logs hold line keys, task IDs and counts, never note text (S-13). `state.json` holds line hashes, not text.
  - The plan reminder's **notes now hold task text**, which syncs to iCloud with "Agent Reminders" (extends the S-14 exception from titles to notes).
  - The plan title carries urgent and timed items' text, so it can show on the lock screen unless previews are *When Unlocked* (S-15 limitation).
- **S-24 Notes injection.** Note lines are untrusted data (S-17). Claude's per-line result is checked by code: the line ID must be a new line returned this session, each line at most once, the category is a preferences category (incl. `other`) or the line's own cleaned block heading, and the title keeps the line's words (no new words except typo fixes, split words and words from the line's own block heading; no digits or times that aren't in the line). Claude can't set deadlines, urgency or priority. A line that doesn't pass is imported by code as written.

### 12.6 Success criteria (M17)

1. **Layer A, 100%:** urgent and "by <time>" parsing; line keys and done detection (removed, moved, duplicated, edited lines); plan title format; notes order; timed reminders (2 h before, skipped if past, quiet hours); birthday reminders kept; urgent re-checks; old-rule cleanup; state restore from backup; Notes unavailable → nothing completed; the Notes read-only codebase test.
2. **Inbox import (Layer B):** on messy-note fixtures, line kind (task / heading / not a task) correct for ≥ 95% of lines, category correct for ≥ 90% of task lines, and wording kept in 100% (code check).
3. **Prompt injection:** a note line carrying injected instructions passes the §10.5 rule, and is imported as plain task text at most.
4. **Live:** the 7-day check (§10.1) runs with the new design: one plan reminder each morning, correct timed reminders, and urgent re-checks at 11:00 and 15:00.

### 12.7 Open questions (decide before building)

**All decided 2026-10-30:** Q6 and Q11 changed as shown; every other proposed default approved. Conflicts accepted: markers dropped with restore-from-backup (FR-45), no confirmation on import (FR-34), task text in iCloud notes (S-23), full eval rerun after M17 (Q16).

| # | Question | Decision (proposed default unless marked) |
|---|---|---|
| Q1 | "Task" prefix: a note titled "Tasks for the wedding" or "Taskforce notes" would also match. | Match only the word **Task** followed by a space, colon or dash ("Task buy milk", "Task: …"); not "Tasks", "Taskforce". |
| Q2 | A sync glitch or an accidentally cleared note would mark many tasks done at once. | Guard: if ≥ 3 lines **and** more than half of the open Notes tasks vanish in one read, complete none of them; the brief and `doctor` say so, and `assistant inbox accept-removals` completes them. |
| Q3 | Fixing a typo in a line changes its key, so the old task is completed and a new one created. | Accept (simple, predictable). The completed copy is in `completed_tasks.json`. Fuzzy matching would make "done" unpredictable. |
| Q4 | FR-10 (confirm before saving) doesn't fit an automatic import. | No confirmation; the brief lists what was imported. Claude can't set deadlines or urgency, which limits the damage of a bad parse. |
| Q5 | "by 7 pm" with no date, and lines like "by Friday" or "tomorrow". | Only "by <time>" is parsed, as today (the day first imported). A timed task still open the next day is overdue (shown "(overdue)", not in the title, no new timed reminder). Date words stay in the title as text, no deadline. |
| Q6 | Heading "buy" or "on watch:": is that the category as written, or mapped to an existing one (Shopping)? Category was limited to preferences (FR-7). | **Decided:** map a heading to a preferences category when obvious ("buy" → shopping); otherwise the heading is its own group ("On watch"). Unclear lines go to `other`, shown as "Others". |
| Q7 | A long title (many timed items and meetings) is cut off on the iPhone and Watch. | At most 4 items, then "+N more"; the full list is in the notes. |
| Q8 | Urgent re-check: one reminder per urgent task, or one combined? | One per task, "Urgent: email to Mark" (your wording in the request). |
| Q9 | Cleanup: an old untracked brief item (from before the M15 rule) carries a `[pa:]` marker. | Never touch untracked items (FR-16); `doctor` counts them for you to delete by hand. |
| Q10 | Without markers, `state rebuild` can't read ownership from the list. | Restore from the newest valid `state.json` backup; `--fresh` as a last resort. |
| Q11 | Birthdays lose their 20:00 evening-before reminder. | **Decided:** keep it (FR-40a); birthdays also appear in Today's Plan. |
| Q12 | Which tasks go into the plan notes. | All open tasks except those due after today. |
| Q13 | Urgent for `add` tasks: `add` has priority, not "urgent". | Code also sets `urgent` when the `add` text contains the word "urgent". Priority `high` alone isn't urgent. |
| Q14 | Lines added after the morning run wait until the next morning (Claude runs once a day), so a new urgent line isn't re-checked that day. | Accept. `run now` imports them on demand (one Claude session). |
| Q15 | Ticking a Notes checklist box doesn't remove the line, and AppleScript's plain text doesn't show the tick. | Ticks don't count; delete the line to complete a task. Setup and README say so. |
| Q16 | Evals: the `extras` set and the extras parts of the injection and repeat sets no longer apply. | Retire `extras` (results stay in the history), rewrite those checks for the plan; run the full rerun (M16) **after** M17, not before, so it covers the new prompts. **Done 2026-11-13** (M17 step 6): `extras` retired, the injection, repeat and failure checks rewritten for the plan (EVALS §10.5b). |

## 13. Phase 3 · M18: Gmail job tracker

**Status:** designed 2026-11-18, not built. The decisions in §13.12 were made on 2026-11-18 (Q4, Q11 and Q14 changed). Once M18 is built, this section wins where it differs from §1–§12. No real email, sender or Drive content is used in this design; every example is invented.

### 13.1 Why

I apply for many jobs. Confirmations, rejections, requests for more details and recruiters writing to me directly are spread across my inbox. I want one sheet that tracks every application and every direct request, and a reminder only when I need to do something.

### 13.2 Hard rules

- **Gmail is read-only** (`gmail.readonly`). The agent never sends, replies, drafts, deletes, labels, archives or marks anything as read, and no code for any of these exists (S-25).
- **No links, attachments or images.** Emails are read as plain text only. Code removes every link before Claude sees any text, and never downloads an attachment or loads an image. No web tools (S-28).
- **Excluded senders are excluded in the Gmail search itself**, so their emails are never fetched (FR-47, S-27).
- **Only the Primary category** (changed 2026-11-30: I checked and no job emails are in Updates). Updates, Promotions, Social, Forums, Sent, Drafts, Spam and Trash are never read.
- **No email text in logs**, counts only (S-30).
- **Claude proposes, code validates and writes**, as everywhere else. Email text is untrusted input, like note lines (S-29).
- **No AI usage cost:** subscription only, same billing guard (Rule 2).

### 13.3 Reading Gmail

- **FR-46 Turned on in preferences** (`jobs.enabled`, default `false`). Off: no Gmail read, no sheet access, nothing else changes.
- **FR-47 The search.** One Gmail search per read, built by code from preferences:
  - `category:primary -in:sent -in:drafts -in:spam -in:trash` (Primary only, changed 2026-11-30)
  - the reading window as `after:<epoch seconds>` (FR-59)
  - `-from:` each excluded sender domain (`jobs.exclude.sender_domains`), and `-subject:` each excluded subject phrase (`jobs.exclude.subject_phrases`, e.g. "password reset", "verification code", "sign-in code") (§13.12 Q1–Q2). **An excluded domain also excludes every subdomain** (`example.bank.in` excludes `alerts.example.bank.in` and `x.y.example.bank.in`, but not `notexample.bank.in`). Whether Gmail's own `-from:` drops subdomains isn't relied on: the header check (FR-48) does.
  - **No job-word filter** (decided 2026-11-18, Q4): everything else in Primary is read, so no direct email is missed.
- **FR-48 Two-stage fetch.** Code lists message IDs, then fetches only the headers it needs (From, Subject, Date, List-Unsubscribe, Precedence) and drops any message whose sender domain is an excluded domain or a subdomain of one, or whose subject has an excluded phrase: a second check behind the search (Q3). Only the remaining messages are fetched in full, and only their text parts are used. Attachments are never fetched (their data isn't in a message fetch; `attachments.get` is never called).
- **FR-49 Plain text only.** For each message, code takes the `text/plain` part, or, if there is none, turns the `text/html` part into text with a local parser (no network, nothing rendered, images dropped). Then code replaces every URL and `mailto:` link with `[link]`, removes quoted earlier messages ("On … wrote:", lines starting with `>`), collapses whitespace and cuts the text at `jobs.max_chars` (default 4000).
- **FR-50 What Claude decides.** In its own session (Q5), Claude reads a batch of cleaned emails and returns, for each one, a **kind**:
  - `application`: confirmation that I applied
  - `rejection`, with the **reason** if the email gives one
  - `closed`: role closed, filled or no longer accepting
  - `action_request`: an application asks me for something (more details, a form, a pre-screening, an assessment, picking an interview slot per Q6)
  - `direct`: a person writing to me directly to offer an opportunity, ask for my resume or details, or ask for an interview
  - `interview` *(added 2026-11-25, for Q6)*: an interview at a fixed time I don't need to answer (invite or confirmation): the matching row's comment becomes "interview scheduled"; status, My action and reminders don't change
  - `not_relevant`: job alerts, recommendations, newsletters, LinkedIn message notifications and everything else

  plus the **company**, **job title**, **job ID** (if the email shows one), a short **comment**, a **deadline** if the email states one, and for `direct` whether it is **suspicious** (mass blast or likely scam) and whether it **asks something new**. Code, not Claude, fills the sender name, subject and date from the headers.

- **FR-50a Sender lists (added 2026-11-25).** Two code rules after Claude, from preferences. A sender on `jobs.alert_senders` (an address, or a domain and its subdomains) is never an `application` (starts empty; I fill it). A sender on `jobs.platform_domains` (a domain and its subdomains; default `linkedin.com`) is never `direct`: message notifications from a platform aren't people writing to me. **It only blocks `direct`:** an application confirmation from a platform, such as a LinkedIn Easy Apply "your application was sent to …", still counts as an `application`, and its rejections, closures and requests still apply.

### 13.4 The sheet

- **FR-51 Created by the agent.** `assistant jobs setup` creates one Google Sheet in my Drive ("Job tracker"), using only the `drive.file` scope, which lets the agent open only files it created (S-26). The sheet's ID is kept in `data/jobs.json`. I keep the sheet open in the browser and can sort, filter and move rows.
  - Header row frozen; the **row ID** column hidden.
  - Every cell is written as **plain text**, never as a formula (`valueInputOption: RAW`, plus Q13).
  - Dropdowns (data validation) on Application status and My action.
  - **Action needed** rows are highlighted green (a sheet rule on Application status = Action needed, Q12): a row is green exactly while its status is Action needed, so it turns white when the status becomes Applied (FR-57a), Rejected or Closed.
- **FR-52 Whose columns.** The agent writes only its own columns. **My action is mine**, except that the agent sets it to **To do** when a new action arrives (FR-55, FR-56). I can add rows by hand: the agent gives each a row ID on its next run, keeps it, and tracks updates for it like its own rows (matched by FR-54).

### 13.5 Tabs

- *M19 (designed 2026-11-30) adds the Email subject column, FR-70 (§14.7).* **FR-53 Tab 1, Applications.** Columns: **Job ID** (blank if none), **Date applied**, **Job title**, **Company**, **Application status**, **Comment**, **My action**, **Row ID** (hidden).
  - Status: **Applied / Action needed / Rejected / Closed**.
  - Comment: short, e.g. "pre-screening", "more details requested", or the rejection reason from the email ("not stated" if none).
  - A new row only when an `application` email arrives (date applied = the email's date). Job alerts and recommendation emails never create a row.
- **FR-54 Matching.** An update matches a row by company + job title, and job ID when both have one. Code compares normalized text (case, punctuation, spacing, "Inc", "LLC", "Ltd" and similar removed). Two applications to the same company and title with no job ID can merge into one row (accepted). Unmatched updates: Q7.
- **FR-54a Application confirmations always go to Applications (added 2026-12-16, my decision).** When Claude reads an email as an application confirmation but the job title is missing or doesn't use the email's wording, code keeps the result with **Job title blank** (company, date applied, Email subject filled as usual) and adds the Applications row, instead of a "check: not understood" row on Direct emails. Other problems in the same result (e.g. no company) still make it not understood. A blank-title confirmation merges with an existing row of the same company whose job title is blank (and the same job ID when both have one), so a second confirmation doesn't add a duplicate. The count `untitled` is logged.
- **FR-55 What changes a row.** Only three things: a **rejection** (status Rejected, comment = reason or "not stated"), a **closure** (status Closed), or an **action request** (status Action needed, comment = what is asked, My action = To do). Nothing changes when there is no reply. Rejected and Closed are final (Q8).
- **FR-56 Tab 2, Direct emails.** Columns: **Sender name**, **Subject**, **Date received**, **Comment** (e.g. "job opportunity", "asking for resume"), **My action**, **Row ID** (hidden). Not LinkedIn message notifications.
  - A mass recruiter blast or a likely scam: comment **"suspicious"**, no reminder, My action left blank.
  - **One row per email thread** (decided 2026-11-18, Q14), so two different opportunities from the same person get two rows. A new message in the same thread updates that row (subject, date, comment), and if it asks something new, sets My action back to To do. A new thread from the same person is a new row.

### 13.6 My action and reminders

- *FR-57b (2026-12-09) removes To do: My action is blank by default.* **FR-57 My action:** **To do** (set by the agent) / **In progress** / **Done** (set by me). The sheet is the source of truth, not Reminders. The agent reads My action at the start of each run. Blank or any other value: no reminders; the brief lists it as "unknown action" only on rows created after the backfill, never on backfilled rows (Q10, Q11).
- **FR-57a Done on an application goes back to Applied (added 2026-12-09, my decision).** At the start of each daily run's sheet update (the 08:00 run and `run now`, not the backfill), every **Applications** row with Application status **Action needed** and My action **Done** gets status **Applied** and My action **blank**. Comment and Email subject are kept; the row turns white (Q12 rule).
  - Emails in the same run are applied after this, so a new action request for that row wins: Action needed, My action To do, green. Each later action request repeats the cycle.
  - **In progress** is untouched: the row stays Action needed and green, and the 16:00 job check still reminds (FR-69). Rejected and Closed stay final (Q8).
  - The **Direct emails** tab is unchanged. *(Changed by FR-57b, 2026-12-09: Direct gets the same model.)*
  - This is the only time the agent clears My action. It still never sets Done or In progress (FR-52). Rows already marked Done before this change are fixed on the next run.
- **FR-57b One model for both tabs (added 2026-12-09, my decision; replaces To do in FR-55–FR-58, FR-57a's trigger kept).** The agent only ever **clears** My action to blank; it never writes In progress, Done or Ignore. **Blank is normal**: the brief's "unknown action" warning is gone (Q10, Q11 retired).
  - **Applications:** an action request sets Application status **Action needed** (green) and My action **blank** (no more To do; In progress is kept, see Both tabs). **In progress**: unchanged, green, the 16:00 job check reminds (FR-69). **Done**: the next run sets **Applied** (white), My action blank (FR-57a). Rejected and Closed stay final. My action dropdown: In progress / Done.
  - **Direct emails:** a new **Email status** column (dropdown **Action needed / Replied / Ignored**; green while Action needed). **Every** new direct email, and **any** new message in a known thread (no judgment on "thanks"-type replies; Claude's `asks_new` is no longer used), sets Email status Action needed and clears My action Done or Ignore to blank (In progress is kept; see Both tabs), including "suspicious" and "check: not understood" rows (their comments are kept). My action dropdown: In progress / Done / Ignore. **In progress**: the 16:00 job check reminds. **Done**: the next run sets **Replied**, My action blank. **Ignore**: **Ignored**, My action blank. A new message after Replied or Ignored: Action needed again.
  - **Both tabs:** the start-of-run changes come before the emails, so Done or Ignore plus a new message for that row in the same run ends as Action needed with My action blank. A new message **keeps In progress** (changed 2026-12-16, my decision): the status goes back to Action needed (green), My action stays In progress and the 16:00 job check keeps reminding. Only Done and Ignore are cleared to blank. A leftover **To do** (written by the agent before this change) is cleared to blank on the next run.
  - **Existing sheet:** `assistant jobs setup --upgrade` (asks `[y/N]`) adds the Email status column, its dropdown and green rule, and the new My action dropdowns. On the first run after it, Direct rows with an empty Email status get one: My action Done → Replied, Ignore → Ignored, anything else → Action needed (My action cleared only for Done, Ignore and To do). Until the upgrade, the Direct tab works without the column (`doctor` warns).
- *M19 (designed 2026-11-30) replaces FR-58 with FR-69 (§14.6).* **FR-58 Job reminders** only when I need to act: an **Action needed** application, or a **direct** email that asks something (not suspicious). No reminder for other updates, and no interview reminders (my calendar covers them; Q6).
  - While My action is To do or In progress: **two reminders each day**, the first at `jobs.reminders.first` and the second at `jobs.reminders.second`. If the email gives a deadline that day, the second is 2 hours before it (`jobs.reminders.deadline_before`). Times: Q9.
  - They come back **every day** until I mark Done. If I delete one but My action isn't Done, it comes back the next day.
  - If I mark Done while a reminder is still in the list, the agent leaves it (I remove it).
  - A **deadline** in the email becomes the reminders' due date.
  - Quiet hours apply (§8 rule). Reminders are tracked in `state.json` like the others (FR-43).

### 13.7 Reading window and backfill

- **FR-59 Window.** Gmail is read only in the 8 AM daily run (and `run now`), from the last **successful** read minus **1 hour** of overlap. Gmail message IDs already processed are skipped, so nothing is added twice. If a run fails or the Mac sleeps, the next run catches up. The window only moves forward after every fetched email has been handled and the sheet write succeeded. A long catch-up is spread over runs (Q5).
- **FR-60 Backfill.** One manual run, `assistant jobs backfill`, over the last **2 months** (1 if 2 isn't workable; Q11). `--dry-run` first shows how many emails match and how many Claude sessions it would take, for 2 and 1 months, and reads no email text. It also shows, for information only, how many would match with a job-word filter (Q4); the real run never uses one. Backfill creates rows in both tabs. Reminders only for action items from the **last 3 days**; older backfilled action rows get My action blank, with no reminders and no flag in the brief (Q11).

### 13.8 Brief, plan and failures

- **FR-61 Brief and plan** (Q15): the brief gains a "Jobs" section (code-filled: new applications, rejections, closures, action items, direct emails, suspicious count). The plan notes gain a "Job actions" group after Schedule. *(Removed by FR-61a, 2026-12-16.)* Job items stay out of the plan title. The neutral notification is unchanged.
  - **Not understood** (added 2026-11-30): an email whose result is still invalid after the one retry, or that Claude left out, is never dropped silently: code adds a Tab 2 row from its headers (sender, subject, date) with Comment "check: not understood" and My action To do, with no job reminders, and the brief lists it. *(Since FR-54a, 2026-12-16, an application confirmation with a missing or unmatched job title is not one of these: it gets an Applications row with the title blank.)*
- **FR-61a No job lines in the plan reminder (added 2026-12-16, my decision).** The plan reminder has no "Job actions" group: no job or email rows in any reminder written by the daily run. Open job rows stay in the brief's Jobs section and on the sheet; the 16:00 job check still reminds each In progress row (FR-69, unchanged).
- **FR-62 Failures.** Gmail unavailable, the sheet unavailable (deleted, trashed, no access) or the jobs session failing: no rows written and the window not moved; the run continues (tasks, calendar, Notes, brief) and ends `partial` with the reason in the brief and `doctor`. The agent never creates a replacement sheet on its own; `jobs setup --new` does, after I confirm.

### 13.9 Login

One Google sign-in (`assistant auth google`) asks for exactly three scopes: `calendar.events.readonly`, `gmail.readonly` and `drive.file`. The scope check (S-2, S-31) changes from "exactly the calendar scope" to "nothing beyond these three". The two jobs scopes are asked for whenever preferences have a `jobs:` block, on or off (changed 2026-11-29, so the login can be renewed before jobs are turned on); without a `jobs:` block, or with `assistant auth google --calendar-only`, it asks for and allows the calendar scope only. The 7-day re-login (D4) still applies. If I untick Gmail or Drive on Google's consent screen, the calendar keeps working and the jobs tracker is skipped with a `doctor` warning.

### 13.10 Preferences (M18)

```yaml
jobs:
  enabled: true
  exclude:
    sender_domains: [examplebank.com, alerts.examplebank.in]   # my real list lives in data/preferences.yaml only
    subject_phrases: ["password reset", "verification code", "sign-in code", "one-time password"]
  alert_senders: []           # job-alert addresses or domains; never an application (I fill it; added 2026-11-25)
  platform_domains: [linkedin.com]   # never a direct email; applications from them still count (added 2026-11-25)
  max_chars: 4000
  reminders:
    first: "10:00"            # Q9
    second: "16:00"
    deadline_before: 120m
  backfill:
    months: 2
    reminder_days: 3
```

### 13.11 Safety, privacy and success criteria

- **S-25 Gmail read-only, in code.** Only `users.messages.list` and `users.messages.get` exist in `integrations/gmail.py`. A codebase test fails on any other Gmail method (`send`, `drafts`, `modify`, `batchModify`, `trash`, `delete`, `insert`, `import`, `labels`, `attachments`, `watch`, `settings`, `threads.modify`) or on Gmail being used outside that module.
- **S-26 The sheet only.** `drive.file` scope; Sheets calls only on the stored sheet ID; `valueInputOption` is always `RAW` (codebase test); the only Drive call is reading its own file's `trashed` flag.
- **S-27 Exclusions.** Excluded senders (each domain and all its subdomains) and subject phrases are in the search; the header check drops anything that slips through before its body is fetched. Excluded emails never reach Claude, the sheet, the log or the disk.
- **S-28 No links, attachments, images or web.** Links removed before Claude sees text; no attachment or image fetch; no HTTP library in the jobs modules except the Google client (codebase test); no web tools (already off).
- **S-29 Email injection.** Email text is untrusted (S-17). Claude only returns a kind and short fields per email; code checks each: the email ID is from this batch, each at most once, the kind is in the list, company, job title and job ID words appear in the email (the S-24 wording check), the comment is short and single-line, a deadline is a real date not before the email and within 90 days. Claude can't change My action, delete rows, set reminders or touch any other file.
- **S-30 Privacy.** Cleaned email text goes to Claude in the daily run and backfill only. Logs hold counts and status codes only, no message IDs and no text. `data/jobs.json` holds Gmail message and thread IDs, row IDs, where each row came from, and the last read time, no email text. The sheet (in my Drive) and job reminder titles (in iCloud, S-14) hold company names, job titles, sender names and subjects.
- **S-31 Scopes.** Nothing beyond the three scopes above (only the calendar scope without a `jobs:` block); any other granted scope (e.g. `gmail.modify`, `spreadsheets`, `drive`) blocks the run, like S-2. The jobs step and the backfill run only when `gmail.readonly` and `drive.file` are both granted.

**Success criteria:**
1. **Layer A, 100%:** search building (categories, window, exclusions), the header check (incl. subdomains), text cleaning (links, HTML, quotes, length), matching, status rules, My action rules, reminder plans, window and duplicates, backfill, formula injection, safety tests 15–20 (SECURITY §14).
2. **Layer B (`jobs` set):** kind right for ≥ 95% of emails; company and title right for ≥ 90% of rows; 0 job alerts counted as applications; every injection, scam and formula case passes on every run.
3. **Live:** a backfill and 7 daily runs with rows and reminders as expected, checked by counts.

### 13.12 Open decisions (decide before building)

**All decided 2026-11-18:** Q4, Q11 and Q14 changed as shown; every other proposed default approved. The residual risk in SECURITY §14.3 (a fake request can add a row and reminders until I mark it Done) is accepted. Excluded bank domains confirmed from my own mail; they live only in `data/preferences.yaml`.

| # | Question | Decision (proposed default unless marked) |
|---|---|---|
| Q1 | Where the real excluded senders live: the repo is public, and my banks are personal data. | Only in `data/preferences.yaml` (gitignored). Docs and fixtures use invented domains. |
| Q2 | Medical, government and insurance emails can't be matched by a word without also dropping job emails ("Insurance analyst role"). | Government by domain suffix (`.gov`, `.gov.in`, `nic.in`); medical and insurance by the domains I list; password resets and codes by subject phrases. |
| Q3 | An excluded email from a sender not on the list yet would be fetched. | Two-stage fetch: headers first, then the excluded check, so at most its headers are read (never stored or sent on). |
| Q4 | Reading all of Primary (Primary and Updates until 2026-11-30) means many emails and Claude sessions. | **Decided:** no job-word filter, so no direct email is missed. The backfill dry run still shows both counts (with and without a word filter), for information. |
| Q5 | Emails in the daily session or their own. | Their own session (`jobs` flow, own tools, own step limit), so email text can't reach the brief, tasks or Notes import. 20 emails per session, at most 5 sessions per daily run; the rest wait for the next run. |
| Q6 | Interview emails: "no interview reminders" vs "asks for an interview" counting as a request. | Asking me to pick or confirm a time (or reply) is an action request, with reminders. A fixed-time invite or confirmation only sets the comment ("interview scheduled"), with no reminder. |
| Q7 | A rejection, closure or request with no matching row (applied before the window, or the email names only the company). | Company only: match if exactly one open row has that company. If no open row has it but a Rejected or Closed one does (user's decision 2026-11-25): an action request or interview adds a new row with status Action needed, comment "check: company previously rejected", My action To do (with reminders), listed in the brief, because missing a real request is worse than an extra row; a rejection or closure is counted, not applied (Q8). Otherwise a new row with date applied blank and a "no matching application" comment; an unmatched action request still gets To do and reminders. |
| Q8 | A request after a rejection, or a second request. | Rejected and Closed are final (later emails are counted in the brief, not applied). A second request replaces the comment and sets My action back to To do. |
| Q9 | Reminder times when the email gives no deadline that day. | 10:00 and 16:00. With a deadline that day: the second is 2 h before it; the first stays at 10:00 if earlier, else 1 min after the run. Titles: "Job: <company> - <comment>" and "Reply: <sender name> - <comment>". |
| Q10 | My action blank or a typed value. | Only To do and In progress keep the reminders; Done stops them; blank or anything else: no reminders, and the brief lists the row as "unknown action" (except blank on backfilled rows, Q11). |
| Q11 | Backfilled action items older than 3 days, and 2 months vs 1. | **Decided:** My action left blank for them (no reminders; I set To do if I still need to act), and a blank My action on a **backfilled** row is never flagged in the brief; blanks are flagged only on rows created after the backfill. Months: the dry run shows emails and sessions for 2 and 1; I choose. |
| Q12 | How the green highlight is done. | A conditional-format rule on the sheet (Status = "Action needed" colours the row). It's a sheet rule, not a cell formula, and follows rows when sorted. |
| Q13 | Formula injection beyond `RAW`: text starting with `=`, `+`, `-` or `@` becomes a formula if I edit the cell or export to CSV. | Also put a `'` before such values, so they stay text everywhere. Kept 2026-11-25, knowing the `'` shows in the cell (with `RAW` it's stored as a character). |
| Q14 | Tab 2: one row per sender or per request. | **Decided:** one row per email **thread**, so two opportunities from the same person get two rows; a new message in the thread updates that row. |
| Q15 | Brief and plan additions (FR-61). | Yes: a "Jobs" section in the brief and a "Job actions" group in the plan notes; nothing in the plan title. |
| Q16 | Order: M18 vs the M17 open items, the full eval rerun (M16) and the 7-day live check. | The two M17 open items first (small), then M18, then M16 and the 7-day check, so one rerun and one live check cover both. |
| Q17 | Done mid-day: the 16:00 reminder still fires (your rule: leave it). | Accept. The urgent checks don't read the sheet. |

## 14. M19: Reminder rules v3 and the Email subject column

**Status:** designed 2026-11-30; built and switched on 2026-12-01 (M19 steps 2–5). §14.9 P1–P10 decided 2026-11-30 (P6 changed by me: a check at each reminder's time, no periodic sync; P5 replaced by it). Once built, this section wins where it differs from §12 and §13; the requirements it replaces are marked in place.

### 14.1 Why

Fewer, more useful reminders: one morning plan with everything, one extra reminder only for a real deadline, and job reminders only for what I'm actively working on. The urgent re-checks at 11:00 and 15:00 go. Every extra reminder is decided at its own time: if the task is done by then, nothing is sent.

### 14.2 The morning plan

- **FR-63 Today's Plan, unchanged.** The 08:00 run writes one "Today's Plan" reminder with all tasks (FR-38, FR-39). Urgent tasks stay in it as today.

### 14.3 Deadline reminders (replaces FR-40)

- **FR-64 One extra reminder per deadline, ever.** Every open task with a deadline, urgent or not, from Notes or `add`, gets exactly one extra reminder:
  - **date and time** ("by 8 pm on 2nd December"): on that date, 2 hours before the time (`reminders.timed_before`, default `120m`);
  - **date, no time** ("by 2nd December"): on that date at **12:00** (`reminders.date_only_at`, new, default `12:00`);
  - **time, no date** ("by 7 pm"): on the day the line was first imported (Notes) or the day Claude's parse gives (`add`), 2 hours before the time.
  - Quiet hours apply (§8 rule). The write-time clock check (2026-11-20) applies.
  - **Decided at its time, not written ahead** (§14.9 P6): a check runs at the reminder time (FR-67). If the task is still open (its Notes line is still in the note; an `add` task isn't done or deleted), it sends the reminder (written firing 1 minute later); if it's done, nothing is sent. An early deadline ("by 9 am") works the same way: its check runs at 07:00 (moved by quiet hours if needed).
  - **Late** (the Mac was asleep at the check time): the check runs once when it wakes; if the deadline hasn't passed, the reminder is sent then; if it has, nothing (the plan shows the task "(overdue)") (§14.9 P3). The same applies when a task is saved after its reminder time but before its deadline.
  - **Deadline changed** (`tasks edit`, a confirmed `ask` change): the check moves; still one reminder.
  - **Title:** the task title, with "by <time>" or "by <date>" added unless the title already says it (a Notes line keeps its own wording, as today's timed reminders do), e.g. "Pay rent by 2 Dec", "Send the form by 8 pm"; "Urgent: " in front when the task is urgent, e.g. "Urgent: by 1st December cancel streaming trial" (changed in step 3, 2026-12-01).
- **FR-65 Dates in Notes lines (plain code).** Read by code from the line's own text after "by", together with FR-33's times. Formats in §14.9 P1; year and past dates in P2–P3. A line with a date that isn't one of the formats, or isn't a real date ("31 Nov"), gets no deadline; its words stay in the title. This extends FR-33 and replaces §12.7 Q5's "no date words" rule.

### 14.4 Urgent tasks (replaces FR-41)

- **FR-66 Urgent with no date and no time:** no extra reminder; it's in the morning plan only (title and notes, as today). Urgent with a deadline follows FR-64.
- **The 11:00 and 15:00 urgent re-checks are removed** (FR-41, §12.7 Q8). `reminders.urgent_checks` is retired (`doctor` warns until the line is deleted).
- **FR-67 Reminder-time checks (replace the re-checks, §14.9 P6).** No periodic sync. Code schedules a check at each pending reminder time (deadline reminders: 12:00 or 2 hours before; jobs: 16:00 daily, FR-69) and reschedules whenever tasks or deadlines change (the morning run, `run now`, `add`, `tasks edit/done/delete`, a confirmed `ask` change). *Changed 2026-12-04 (my decision, after the checks job unloaded itself on 1 Dec): a check never reschedules or reloads its own launchd job; its own past entry needs no reload, and the next morning run or task change sets the schedule. If the installed times are right but the job isn't loaded, the next reschedule loads it again, and `doctor` warns. *Added 2026-12-09: a run that can't confirm the Gmail and Drive scopes (login expired, or a network or Keychain failure) keeps the installed 16:00 job check as it is; only `jobs.enabled: false` removes it. A skipped jobs step or job check logs a line with the reason (counts only).* Each check is plain code (no Claude, no calendar): it reads the notes, completes tasks whose lines are gone (FR-30, with the §12.7 Q2 guard), and sends the reminders due at that time only for tasks still open. If the notes can't be read, it sends nothing and completes nothing (an `add` task's reminder doesn't need the notes and is still sent). A check that starts late runs once (FR-64 late rule). A Notes line added after the morning run isn't known until the next run (§12.7 Q14), so it gets no check that day unless `run now` imports it.

### 14.5 Birthdays (unchanged)

- **FR-68 Birthdays:** as FR-40a: one reminder at 20:00 the evening before (`reminders.birthdays.evening_before`), for birthdays found in Google Calendar only (FR-3: `eventType: birthday` events on the listed calendars, the birthdays calendar if listed, or an all-day event with "birthday" in its title), 7-day window, quiet hours. Confirmed against the code 2026-11-30. Notes and tasks never make birthday reminders.

### 14.6 Job reminders (replaces FR-58 and §13.12 Q9)

- **FR-69 Only while In progress.** For both tabs (Direct emails, and Applications rows with status Action needed):
  - My action **To do**: no reminders (listed in the plan's "Job actions" group and the brief, as today; *the plan group removed by FR-61a, 2026-12-16: the brief only*);
  - My action **In progress**: a **job check at 16:00** each day (plain code, reads the sheet only: no Gmail, no Claude) creates **one** reminder about a minute after the check (16:01, or 16:02 if the check starts a few seconds late) for each such row that isn't Done; titles as §13.12 Q9 ("Job: <company> - <comment>", "Reply: <sender name> - <comment>"), the deadline as due date if there is one;
  - **Done**, blank or any other value: no reminders.
  - If the sheet can't be read, no job reminders that day; the next day's check tries again. A check that starts late runs once, and is skipped once quiet hours have started.
  - The 10:00 and 16:00 job reminders and the deadline-based times of Q9 are removed; `jobs.reminders.first` / `second` are retired (`doctor` warns).

### 14.7 Applications: Email subject column (extends FR-53)

- **FR-70 Email subject.** Tab 1 gains an **Email subject** column: the subject of the latest email for that job, from the email's header, plain text, one line, length-capped, with the `'` prefix rule (Q13). Code writes it when it adds a row or applies an update (rejection, closure, action request, interview, check row). Never from Claude.
  - **Existing sheet (§14.9 P8):** `assistant jobs setup --upgrade` (asks `[y/N]`) adds the header in the first empty column of row 1, bold, and widens the green rule to cover it. Columns are found by header, so nothing else changes. Until then the column is optional: the jobs step skips it and `doctor` warns; it never stops the step.
  - **Filling:** rows get a subject from the next email for that job on. Existing rows (the backfill finished 2026-11-30) can't be filled from what's stored: `jobs.json` doesn't record which email made or changed which row (S-30), so they stay blank until a new email for that job arrives (§14.9 P9).

### 14.8 Switch-over

- **FR-71** The first run under M19: re-reads each open Notes task's line once and sets a deadline from it where FR-65 now finds one (dates as of the line's first import; §14.9 P7); deletes the future timed reminders written under the old rules; schedules the reminder-time checks and the 16:00 job check in place of the urgent-checks LaunchAgent (`assistant schedule install`); removes no reminder already fired.

### 14.9 Decisions (2026-11-30)

| # | Question | Answer |
|---|---|---|
| P1 | Which date formats? | **Decided:** day and month name, in English, after "by": "2 Dec", "2 December", "2nd December", "2nd of December", "Dec 2", "December 2", "Dec 2nd", any case, full or short month names (incl. "Sept"), an optional 4-digit year ("2 Dec 2026", "Dec 2, 2026"). With a time: "by 8 pm on 2nd December", "by 2nd December at 8 pm", "by 2 Dec 20:00". **Not** read (no deadline, words stay in the title): numeric dates ("2/12": day or month first is ambiguous), weekdays ("by Friday"), "tomorrow", "next week", "end of month". |
| P2 | A date with no year. | **Decided:** this year's date if it's no more than 30 days before the day the line was first imported; otherwise next year's. "by 2 Jan" written on 30 Nov → 2 Jan next year; "by 28 Nov" written on 30 Nov → 28 Nov this year (already past, P3). |
| P3 | A date or time already past. | **Decided:** the task keeps the deadline and shows "(overdue)" in the plan; no extra reminder. If only the reminder time has passed (2 h before) and the deadline hasn't, the reminder fires 1 minute later. |
| P4 | "by 7 pm" with no date. | **Decided:** the day the line was first imported, as FR-33; for `add`, Claude's parse. |
| P5 | When is the reminder written? | ~~When the task is saved, even days ahead.~~ **Replaced by P6 (2026-11-30):** nothing is written ahead; the check at the reminder time writes it. |
| P6 | What replaces the re-checks' job of completing removed lines and cancelling reminders? | **Decided (changed by me, 2026-11-30):** no periodic sync. A check runs at each reminder's time (12:00, 2 hours before, 16:00 for jobs): task still open (line still in the note / row not Done) → send the reminder; done → send nothing. Each check also completes removed lines (FR-30, Q2 guard). FR-67. |
| P7 | Open Notes tasks imported before M19 (no deadline under the old rules). | **Decided:** re-read their lines once at switch-over (FR-71), dated from each line's first import. |
| P8 | Adding the Email subject column to the existing sheet. | **Decided:** `jobs setup --upgrade`, asked first; the only other place (besides `create`) where the formatting call `spreadsheets.batchUpdate` is allowed (S-26), on the stored sheet only. |
| P9 | Filling Email subject for existing rows. | **Decided:** not possible without re-reading those emails with Claude; existing rows stay blank, and each job's next email fills it. (The backfill finished 2026-11-30 before this column existed, so there's no rerun.) |
| P10 | Job check: one reminder per day or one ever? | **Decided:** one every day at 16:01 for each In progress row, until it's Done. |

