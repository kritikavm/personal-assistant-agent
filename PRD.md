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
- Email (e.g. read-only Gmail to spot deadlines and action items), with its own minimum scope and permission checks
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
- **FR-33 Urgent and timed (plain code).** Read by code from the line's own text, not by Claude:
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
  2. **Schedule** *(added 2026-11-15)*: calendar events with a start time later today, by time, as "<title> at <time>"
  3. **Birthdays** (today's)
  4. **Job**, 5. **Plants**, 6. **Learning**
  7. other categories, including heading groups like "On watch", alphabetically
  8. **Others** (category `other`)

  Which tasks: every open task, except tasks whose deadline is after today (they appear from their due day). Overdue tasks get "(overdue)" after the title. The order is a preferences value (`plan.category_order`).
- **FR-40a Birthday reminders (kept from Phase 1).** Each birthday in the 7-day window keeps its reminder at 20:00 the evening before (`reminders.birthdays.evening_before`), titled with the event title, computed by code as in Phase 1 (FR-3 detection, quiet hours).
- **FR-40 Timed reminders.** Each timed task today gets **one** reminder 2 hours before (changed 2026-11-15, option B: calendar events get none) (`reminders.timed_before`, default `120m`), titled as in FR-38. It is skipped if that time has already passed at run time (it's in the plan title anyway). Quiet hours apply (§8 rule).
- **FR-41 Urgent re-checks (plain code, no Claude).** At **11:00** and **15:00** (`reminders.urgent_checks`), code reads the notes again (no Claude session, no calendar). For each urgent Notes task whose line is still there, it creates a reminder `Urgent: <title>` firing 1 minute later (§12.7 Q8). Lines that are gone are completed as in FR-30. If the notes can't be read, nothing is reminded or completed, and the next check tries again. A check that starts late (Mac asleep) runs once, and is skipped if the next check time or quiet hours have already started.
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
