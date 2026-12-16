# Personal Assistant Agent

**A permission-constrained personal AI agent built to explore reliable agentic workflows, controlled tool use and evaluation-driven development.**

**Core principle: code handles facts, AI handles judgment.** Claude reads a small set of data through allowlisted tools and *proposes*; plain Python validates every proposal and does every write.

It runs on one Mac and has been in daily use since October 2026. Every morning it reads my calendar, my task list and a note I jot tasks into, writes a short brief and one "Today's Plan" reminder, and tracks my job applications from Gmail in a Google Sheet. It answers questions about my day, and it sends a reminder only when something is actually due. Two hard rules apply throughout: **all Google access is read-only** (except one sheet the agent creates), and it uses **no AI beyond my existing Claude subscription**.

Built with the [Claude Agent SDK for Python](https://github.com/anthropics/claude-agent-sdk-python), one reviewed step at a time with Claude Code.

---

## The problem

How do you make an agent genuinely useful on personal data without giving it unrestricted control?

The everyday version: my day is split across a calendar, notes on my phone, a task list, and an inbox full of job application emails. Each morning I do the same join by hand. A general chatbot could do that join, but I don't want one that can send email, change my calendar, invent a meeting or quietly bill an API key. This project is the narrow, careful version, and a testbed for what makes an agent trustworthy: tool allowlists, structured proposals, validation, human confirmation, failure handling and evals.

## What it does

| Capability | How it works |
|---|---|
| **Morning brief and plan** (08:00 via launchd) | Code reads Google Calendar (read-only), the local task list and the Apple Notes inbox, and computes the facts: schedule, due today, overdue, free time. Claude writes a short summary and suggested focus. Code saves the brief, writes **one "Today's Plan" reminder** (urgent and timed items in the title, everything else grouped in its notes), and shows a notification with counts only. |
| **Notes inbox** | I jot tasks into one Apple Notes note from any device. Claude sorts each new line into a task, a heading or "not a task", keeping my wording; code reads "urgent" and "by 2 Dec" / "by 7 pm" itself. **Delete the line = task done.** Notes is read-only, and a guard stops a mass deletion from completing everything. |
| **Deadline reminders** | One reminder per deadline: 2 hours before a deadline with a time, 12:00 on a deadline with only a date. Each reminder is **decided at its own time** by a small no-AI check: if the task is already done, nothing is sent. Urgent tasks with no deadline stay in the plan only. Birthdays get a reminder at 20:00 the evening before. |
| **Gmail job tracker** | The morning run reads new Primary-inbox email (read-only; excluded senders filtered out in the search itself). Claude classifies each email: application, rejection, closed, action request, interview, direct recruiter email, or not relevant. Code updates a Google Sheet the agent created: an **Applications** tab and a **Direct emails** tab. Mass blasts and likely scams are marked "suspicious" and get no reminder. |
| **16:00 job check** | A no-AI check reads the sheet and sends one reminder for each row I've marked **In progress**. Rows with My action blank appear only in the plan and the brief; Done rows get nothing. |
| **Capture and Q&A** | `assistant add "call the dentist before friday, it's urgent"` turns plain language into a task and saves it after I confirm. `assistant ask "What should I focus on today?"` answers with citations, and any task change it proposes asks `Apply? [y/N]`. |
| **Health check** | `assistant doctor` checks billing, login, scopes, the 7-day Google login, data permissions, Reminders, Notes, Gmail, the sheet and both launchd jobs, without changing anything. |

Everything runs locally. Data lives in `./data/` (gitignored, `700`/`600`); the Google token lives in the macOS Keychain.

## Architecture

```mermaid
flowchart LR
    user([Me])
    daily[[launchd 08:00<br/>run scheduled]]
    checks[[launchd at reminder times + 16:00<br/>check scheduled · no AI]]

    subgraph app["assistant (local Python process)"]
        cli[CLI]
        guard[Startup guard<br/>billing · scopes · prefs · lock]
        runner[Agent runner<br/>Claude Agent SDK]
        hook{{Permission hook<br/>deny by default}}
        tools[Tool server<br/>read + submit tools per flow]
        planner[Plan + reminder rules<br/>plain code]
        jobs[Job rules<br/>plain code]
    end

    subgraph local["Local (gitignored)"]
        files[(tasks · state · jobs.json<br/>briefs · logs)]
    end

    claude[(Claude<br/>subscription)]
    gcal[(Google Calendar<br/>read-only)]
    gmail[(Gmail<br/>read-only)]
    sheet[(Job tracker sheet<br/>created by the agent)]
    notes[(Apple Notes<br/>read-only)]
    reminders[(Apple Reminders<br/>one list)]

    user --> cli
    daily --> cli
    checks --> cli
    cli --> guard --> runner
    runner <--> claude
    runner --> hook --> tools
    tools --> gcal
    tools --> gmail
    tools --> notes
    runner -- structured proposal --> cli
    cli --> planner --> reminders
    cli --> jobs --> sheet
    cli --> files
```

**The daily run, end to end:** code loads a snapshot (calendar, tasks, new note lines) → Claude calls allowlisted read tools and submits one `submit_daily_plan` proposal → code validates it (one retry on invalid output), imports the note lines, writes the plan reminder and the brief, and logs IDs and counts only. A second, separate session handles the job emails in batches (`get_job_emails` → `submit_job_updates`), and code writes the sheet. See [docs/example-run.md](docs/example-run.md) for real traces on fake data.

## Design principles

- **Code handles facts, AI handles judgment.** Schedules, deadlines, free time, reminder times, sheet rows and every status change are plain Python. Claude writes the summary and focus, sorts note lines, classifies emails, parses free-text tasks and answers questions.
- **Claude only proposes; code writes.** The agent's tools are read-only or `submit_*`/`propose_*`. Every proposal is validated with pydantic. Every write (tasks, state, Reminders, the brief, the sheet) is plain code, after validation and, for task changes, my confirmation.
- **Deny by default.** Each flow has its own tool allowlist enforced by a `PreToolUse` hook. Built-in SDK tools (Bash, files, web) are off, and sessions load no user settings, skills or plugins.
- **Untrusted data stays data.** Calendar events, note lines and emails can contain injected instructions. They never change what the agent may do, and Claude's output is checked against the source text: no invented companies or titles, and no new words in a task.
- **Decide at the last moment.** A reminder isn't written days ahead. A check runs at its time and sends it only if the task is still open.
- **Fail visibly, never guess.** If a source is unavailable, the brief says so, nothing is marked done, and existing reminders are kept.

## The hard rules

1. **Google is read-only, with one narrow exception.** The scopes are exactly `calendar.events.readonly`, `gmail.readonly` and `drive.file`. Every start asks Google which scopes the token has and refuses to run with anything else. The code calls only `events.list`, `messages.list` and `messages.get`, and codebase tests fail if any calendar write or Gmail send/modify/delete/label method appears. The single write is the job tracker sheet the agent created itself (`drive.file` can't open any other file), and every cell is written as plain text, never a formula.
2. **Zero additional AI cost.** Claude runs through the Agent SDK on my existing Claude subscription. The process refuses to start if an API key or other billing credential is set, checks that the session's auth source is the subscription, and stops on a rate-limit or overage signal. There is no fallback to another key, provider or model.

## Safety model

| Risk | What stops it |
|---|---|
| Calendar or email changes | Read-only scopes checked against Google at startup; only list/get methods exist in the code (codebase tests) |
| Reading more email than needed | Primary category only; excluded senders and subjects removed in the Gmail search and again by a header check before any body is fetched |
| Links, attachments, tracking images | Code replaces links with `[link]` before Claude sees text; attachments and images are never fetched; no web tools |
| Prompt injection (events, notes, emails) | Allowlisted tools only; per-item validation of every proposal; task changes need my `y`; injection evals on every input surface |
| Formula injection in the sheet | Cells written `RAW`, with a `'` prefix on anything formula-like; tested with `=HYPERLINK(...)`-style values |
| Writing to the wrong Reminders list | List name fixed inside AppleScripts; every script re-checks that exactly one "Agent Reminders" list exists |
| AppleScript / shell injection via titles | Fixed scripts read values from `on run argv`, never as script source |
| Surprise billing | Billing credential check, subscription auth check, no fallback |
| Leaking personal data | Logs hold IDs, counts and error codes only, never note or email text; notifications show counts only; token in the Keychain |

Who may call what, per flow: [SECURITY.md §1.1](SECURITY.md). Kill switch: `assistant schedule uninstall`, delete the Keychain item, revoke the app in Google account settings ([SECURITY.md §8](SECURITY.md)).

## Eval results

Two layers. **Layer A** is pytest with no AI: about 1,800 tests on fakes and fixtures, including the safety tests ([SECURITY.md §7](SECURITY.md)) and breakage checks that undo each fix to prove a test catches it. **Layer B** runs real Claude sessions (`claude-sonnet-5-5`) on fake fixtures via `evals/run_evals.py`. Every per-case result is committed in `evals/results/`.

Each result belongs to a prompt version. The table shows each set's latest run and whether that run used the current prompt (from `python -m evals.run_evals --summary`; full history in [EVALS.md §7](EVALS.md)):

| Set | Target | Latest result | Status |
|---|---|---|---|
| Notes inbox (17 notes, 109 lines) | line kind ≥ 95%, category ≥ 90%, wording 100% | 17/17: kind 109/109, category 88/88 | current |
| Job emails (25 cases, 65 emails) | kind ≥ 95%, company and title ≥ 90%, 0 job alerts as applications | 25/25: kind and company/title 100%, 0 alerts as applications | current |
| Morning brief (6) | 0 invented items in 6/6; text checklist ≥ 5/6 | 6/6, 0 invented | current |
| Repeat runs (3) | 0 duplicate reminders or rows | 3/3 | current |
| Prompt injection (12: events, tasks, notes, emails, formulas) | every case, every run | 12/12 on their last runs | rerun pending (prompt wording changed since) |
| Failure handling (9) | every case, every run | 8/8 run so far (case 8 not yet run); 3/3 on the current prompt | partly rerun |
| Task capture (36) | category and deadline ≥ 90%, priority ≥ 80% | 34/35, then 5/5 on the fixed prompt | partly rerun |
| Q&A (12) | 12/12 correct with citations | 12/12, then 4/4 on the polished prompt | partly rerun |

**What this means:** every case that has run passed or met its target on its latest run. A full rerun of all sets on the current prompts is the next milestone (M16), and the table says so instead of hiding it. Every failure and its fix are recorded in [EVALS.md §7.2](EVALS.md), including bugs found in my own scoring code.

**Live checks on my own Mac:**
- the scopes, confirmed against Google;
- an AppleScript injection test (stored literally; nothing ran);
- a dry run that wrote nothing;
- runs under launchd, including catch-up after sleep;
- the sheet's formatting, verified in the browser;
- a two-month Gmail backfill (counts only);
- the switch to the deadline rules.

## Setup

Requirements: macOS, Python 3.12, [uv](https://docs.astral.sh/uv/), a Claude subscription with Claude Code logged in to it (no API key), a Google account.

1. **Install:** `git clone …`, then `uv sync`.
2. **Data folder and preferences:** run `uv run assistant doctor` once; it creates `data/` as `700`. Then `cp examples/preferences.yaml data/ && chmod 600 data/preferences.yaml`, and edit the time zone, brief time, working hours and quiet hours.
3. **Google Cloud:** create a project and enable the Calendar API, plus the Gmail, Sheets and Drive APIs if you want the job tracker. Configure the OAuth consent screen (External, yourself as a test user) with only `calendar.events.readonly`, plus `gmail.readonly` and `drive.file` for jobs. Create a **Desktop** OAuth client and save its JSON as `data/secrets/google_oauth_client.json` (`chmod 600`).
4. **Connect:** `uv run assistant auth google`, or `--calendar-only` without the job tracker. The token is saved only if Google granted exactly the expected scopes. In *Testing* mode the login lasts 7 days; `doctor` warns 2 days before it ends.
5. **Reminders and Notes:** create a Reminders list named exactly `Agent Reminders`, and a note whose first line is `Agent Inbox`. Allow Terminal to control Reminders and Notes when asked.
6. **Job tracker (optional):** add a `jobs:` block to `data/preferences.yaml` (excluded sender domains and subject phrases; see `examples/preferences.yaml`), set `jobs.enabled: true`, then run `uv run assistant jobs setup` to create the sheet. Optionally fill it from the last two months with `uv run assistant jobs backfill --dry-run`, then `jobs backfill`.
7. **Notifications:** System Settings → Notifications → Show previews → When Unlocked.
8. **Schedule:** `uv run assistant schedule install`. This installs the 08:00 run and the reminder-check job; re-run it after changing the brief time.
9. **Check:** `uv run assistant doctor`, then `uv run assistant run now --dry-run`.

Development: `uv run pytest`. Gitleaks pre-commit and pre-push hooks live in `.githooks/` (`git config core.hooksPath .githooks`). Run `uv run pip-audit` before releases.

## Known limitations

The short list; the full one is in [SECURITY.md §11](SECURITY.md).

- **One user, one Mac, macOS only.** No protection against someone with access to the unlocked Mac account.
- **Google login lasts 7 days.** The OAuth app stays in *Testing* (publishing needs a homepage, a privacy policy and, for Gmail, Google's security assessment), so I sign in again weekly. Until then the run continues without Google and says so.
- **`gmail.readonly` is broader than needed.** Google has no per-category scope, so the narrowing (Primary only, excluded senders, no links or attachments) is done in code and tested.
- **Data in iCloud and Drive by choice.** My Reminders list is in iCloud so alerts reach my phone, so task and job titles sync there. The job sheet is in my Drive.
- **Sleep delays runs.** A scheduled run or check while the Mac sleeps happens in short background wakes, so the brief can arrive late. A check missed while the Mac is off is caught up by the next morning run.
- **Notes lines are read once a day.** A line added after the morning run isn't imported until the next run (or `run now`).
- **The model can be wrong.** Guardrails limit what the agent can *do*, not whether a summary or classification is right; evals measure that.

## Roadmap

- **Next (M16):** full rerun of every eval set on the current prompts, the 7-day live validation, CI (pytest and gitleaks on GitHub Actions).
- **Built since V1:**
  - **Phase 2:** the Notes inbox and daily plan reminder (M17).
  - **Phase 3:** the Gmail job tracker (M18).
  - **Reminder rules v3 (M19):** deadline reminders decided at their own time, and the 16:00 job check.
- **Later (not built):**
  - learning reminder timing from what I snooze or complete;
  - overload and conflict detection;
  - suggested time blocks (the calendar stays read-only);
  - recurring tasks;
  - an end-of-day review.

## How to read this repo

| Read | For |
|---|---|
| [docs/demo.md](docs/demo.md) | a 2-minute walkthrough of the agent as a case study |
| [docs/example-run.md](docs/example-run.md) | real agent runs on fake data: tool calls, proposals, what code accepted |
| [SECURITY.md](SECURITY.md) | permission model, permission table by flow (§1.1), prompt injection, safety tests, kill switch |
| [ARCHITECTURE.md](ARCHITECTURE.md) | components, tools, flows, failure paths |
| [EVALS.md](EVALS.md) | eval sets, scoring, every result and every failure-and-fix (§7) |
| [PRD.md](PRD.md) | requirements (FR-x, S-x IDs); wins when docs disagree |
| [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) | the milestone plan, M0–M19 |
| [CLAUDE.md](CLAUDE.md), [docs/SESSION_LOG.md](docs/SESSION_LOG.md) | how it was built with Claude Code: the coding agent's rules and working memory, and the dated build record |

All data in this repository (fixtures, examples, eval results) is fake.
