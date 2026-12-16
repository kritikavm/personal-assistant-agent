# Implementation Plan

**Status:** Phase 1 built (M0–M15); M17 (Phase 2) built and live since 2026-11-16; M18 (Phase 3) designed, decisions made 2026-11-18 · **Source of truth:** [PRD.md](PRD.md) · **Last updated:** 2026-11-18

This plan breaks Phase 1 into small milestones. Each one can be built and tested on its own. It follows [ARCHITECTURE.md](ARCHITECTURE.md) (components, folder plan), [SECURITY.md](SECURITY.md) (safety tests 1–10) and [EVALS.md](EVALS.md) (Layer A tests, Layer B eval sets). Where they disagree, the PRD wins. §4 records the decisions made on questions found while writing this.

---

## 1. Build rules

1. **One milestone at a time.** Claude Code builds one milestone, runs its checks, reports, and **stops for my review**. The next milestone starts only when I say so.
2. **Exit criteria are hard gates.** A milestone is done only when every listed test and eval passes. If something fails, it's fixed inside that milestone.
3. **Layer A stays green.** `uv run pytest` passes at the end of every milestone, including all earlier tests.
4. **Nothing installed without asking.** Each milestone lists what it installs. Claude Code asks before installing anything (CLAUDE.md, "How we work").
5. **Fakes before real services.** Google Calendar and Apple Reminders are used for real only after the fake versions pass (M13, M14).
6. **AI only after the subscription check.** No AI flow is built until M7 confirms the Agent SDK runs on my subscription and the billing guard works.
7. **No real data in the repo.** Fixtures, examples and eval results use fake data only. `gitleaks` runs on every commit and before every push from M0 onward.
8. **Docs stay in sync.** If a milestone shows that a doc is wrong, Claude Code lists the issue for me instead of silently changing it. After each milestone, update `docs/SESSION_LOG.md` and the Status section in CLAUDE.md.

## 2. Milestones at a glance

| # | Milestone | AI? | Real services? |
|---|---|---|---|
| M0 | Project setup | — | — |
| M1 | Schemas, preferences, data folder | — | — |
| M2 | Task store and manual task commands | — | — |
| M3 | Logging, state and run lock | — | — |
| M4 | Fixtures and fake clients | — | — |
| M5 | Planner: default reminders, quiet hours, reconcile | — | — |
| M6 | Startup guard | — | — |
| M7 | Agent SDK on my subscription | ✅ (smoke test) | Claude |
| M8 | Tool server and permission hook | ✅ | Claude |
| M9 | Task capture (`add`) + eval runner | ✅ | Claude |
| M10 | Daily run on fakes | ✅ | Claude |
| M11 | Q&A (`ask`) | ✅ | Claude |
| M12 | Prompt injection and failure handling | ✅ | Claude |
| M13 | Real Google Calendar (read-only) | ✅ | + Google |
| M14 | Real Reminders and notifications | ✅ | + Reminders |
| M15 | Scheduling with launchd | ✅ | all |
| M16 | Full eval run, safety tests, README | ✅ | all |
| — | 7-day live check (PRD §10.1) | ✅ | all |
| M17 | Phase 2: Notes inbox and daily plan reminder | ✅ (once a day) | + Notes |
| M18 | Phase 3: Gmail job tracker (designed) | ✅ (own `jobs` session) | + Gmail (read-only), + one Google Sheet |
| M19 | Reminder rules v3 and the Email subject column (designed) | — (plain code) | Notes, Reminders, the Sheet |

## 3. Milestones

### M0 · Project setup

- **Goal:** an empty, safe, reproducible Python project under git, with secret scanning on.
- **Built:**
  - `git init`, `.gitignore` (`data/`, `.env*`, `.venv/`, `__pycache__/`, OS files)
  - `pyproject.toml` (Python 3.12, `uv`), `uv.lock`
  - `src/assistant/__init__.py`, `src/assistant/cli.py` (Typer app with `--help` only)
  - `tests/test_smoke.py`
  - `.gitleaks.toml`, plus git pre-commit and pre-push hooks that both run `gitleaks`
  - dev dependencies: `pytest`, `pip-audit`
- **Installs (ask first):** `uv` (if missing), `gitleaks` (Homebrew), Python 3.12 via `uv`, dev dependencies.
- **Must pass:**
  - `uv run pytest` (smoke test)
  - `gitleaks git` and `gitleaks dir .` find nothing
  - the pre-commit hook blocks a test commit containing a fake secret (then the test commit is discarded)
  - `uv run pip-audit` reports no known vulnerabilities
  - `git status` shows `data/` is ignored (test by creating an empty `data/x`)
- **You do:** decide whether the repo gets a GitHub remote now or later. The pre-commit hook protects commits either way; the pre-push hook adds a second check once there's a remote.
- **Verify:** `uv run assistant --help` · `gitleaks git -v` · `git check-ignore data/x`

### M1 · Schemas, preferences, data folder

- **Goal:** validated data models and a correctly locked-down `data/` folder.
- **Built:**
  - `schemas.py`: `Task`, `Preferences` (pydantic v2, PRD FR-4 and §8)
  - `config.py`: load `data/preferences.yaml`, clear errors naming the field
  - data-folder helper: creates `data/`, `data/secrets/` etc. with `700`, files `600` (S-10)
  - `examples/preferences.yaml`, `examples/tasks.json` (fake)
  - `assistant doctor` (first version: preferences valid, `data/` permissions)
- **Must pass (Layer A):** valid and invalid preference files (each error names the field), task schema rules (priority defaults to `medium`, required fields), folder and file modes are `700`/`600`, `doctor` warns on a `644` file.
- **You do:** copy `examples/preferences.yaml` to `data/` and set your time zone and times.
- **Verify:** `uv run assistant doctor` · `ls -la data/`

### M2 · Task store and manual task commands

- **Goal:** safe, atomic task-file writes and the no-AI task commands.
- **Built:**
  - `tasks_store.py`: load with validation, atomic write (temp + rename, keeps `600`), backups (keep last 20), move completed tasks to `completed_tasks.json` grouped by date (FR-4–FR-6, FR-11, FR-11a)
  - CLI: `tasks list`, `tasks done <id>`, `tasks edit <id>`, `tasks delete <id>`
- **Must pass (Layer A):** atomic write survives a simulated crash, backup rotation, completed-move grouping by local date, corrupt `tasks.json` → refuses to write and points to the latest backup, invalid edits rejected.
- **You do:** copy `examples/tasks.json` to `data/` (or start empty).
- **Verify:** `uv run assistant tasks list` · `uv run assistant tasks done <id>` then `cat data/completed_tasks.json`

### M3 · Logging, state and run lock

- **Goal:** privacy-safe logs, a validated state file, and no overlapping runs.
- **Built:**
  - `logging_setup.py`: JSONL logs with IDs, statuses, counts and error codes only; 30-day deletion for `logs/` and `briefs/` (S-13, FR-26)
  - `state.py`: `state.json` schema, validated load, atomic save, `schema_version`
  - `.run.lock` with `fcntl`
- **Must pass (Layer A):**
  - a canary title passed through every log call never appears in a log file
  - logs and briefs older than 30 days are deleted, newer ones kept
  - invalid `state.json` is rejected, not interpreted (S-17)
  - a second process can't take the lock
- **You do:** nothing.
- **Verify:** `uv run pytest tests/test_logging.py tests/test_state.py` · `cat data/logs/*.jsonl`

### M4 · Fixtures and fake clients

- **Goal:** the fake world all later tests and evals run in.
- **Built:**
  - `tests/fakes/`: fixture calendar client, fake Reminders client (records create/update/delete, simulates "access denied", "list missing", "not On My Mac"), fake notifier (records text)
  - the client interfaces they share with the real clients (`integrations/` stubs with no real calls yet)
  - `evals/fixtures/`: the base scenario (EVALS §3.1) and all edge cases in EVALS §3.2
- **Must pass (Layer A):** fakes match the interfaces; fixtures load and validate; the calendar fake applies the same date clamp and strips attendees/descriptions (FR-1, FR-2); `gitleaks` is clean on the fixtures.
- **You do:** skim the fixtures to confirm none of them resemble your real events or tasks.
- **Verify:** `uv run pytest tests/test_fakes.py` · `ls evals/fixtures/`

### M5 · Planner: default reminders, quiet hours, reconcile

- **Goal:** all reminder logic that doesn't need AI, proven on fixtures.
- **Built:**
  - `planner.py`: default-rule reminders (meetings, task morning-of and 1 h before, birthdays evening before, brief item), quiet hours (both outcomes), validation of extras (future, in window, known IDs, cap, no duplicate of a default), reconcile against `state.json` (create/update/delete, keep meeting/birthday reminders when calendar is unavailable), `[pa:<kind>:<key>]` marker, missing `state.json` handling (FR-23a) and `assistant state rebuild` (on the fake Reminders client; real list at M14)
- **Must pass (Layer A):**
  - EVALS §4.2 default reminders: ≥ 25 scenarios, 100%
  - EVALS §4.8 Layer A: second run creates nothing; one move → one update; one completion → one delete; missing `state.json` with marked items blocks writes; state rebuild (confirmed) without duplicates
  - safety test 7: reconciler never touches a reminder not in `state.json` (and without our marker)
  - DST (2026-11-01) and window-edge cases
- **You do:** nothing.
- **Verify:** `uv run pytest tests/test_planner.py -v`

### M6 · Startup guard

- **Goal:** refuse to start whenever billing or calendar safety is at risk, before any AI exists.
- **Built:**
  - `guard.py`: billing check (the six variables in SECURITY §3, plus stripping them from the SDK environment), scope check (logic tested against fake tokeninfo responses), preferences check, lock. **No Google token yet** → calendar treated as unavailable (FR-22) and `doctor` says "Google Calendar: not connected"; a token with any scope beyond `calendar.events.readonly` → refuse to start (decision §4.1)
  - a codebase test that no Calendar create/update/delete/patch/insert/quickAdd/move method is referenced anywhere
- **Must pass (Layer A):** safety test 1 (write-scope token rejected, fake tokeninfo), safety test 2 (no calendar write method referenced), safety test 5 (each billing variable → refuses to start and names it), no token → runs continue with calendar unavailable.
- **You do:** nothing.
- **Verify:** `ANTHROPIC_API_KEY=x uv run assistant doctor` → refuses and names the variable

### M7 · Agent SDK on my subscription

- **Goal:** prove the Agent SDK runs on my Claude subscription, safely, before any AI flow is built.
- **Built:**
  - `agent/runner.py` (minimal): one session with no tools, `setting_sources=[]`, built-in tools disallowed, `max_turns` set, behind the startup guard
  - auth-source check: read the field that reports subscription login vs API key, abort on API key
  - usage-error classification for FR-24 (`usage_unavailable`)
  - `doctor`: "Claude: subscription login" line
- **Resolves open issues in CLAUDE.md:** the auth-source field; how usage-exhausted is signalled; whether the SDK saves session history under `~/.claude/` (S-16). If it does: turn it off if possible, otherwise Claude Code proposes the SECURITY.md §5/§8 wording for my approval.
- **Installs (ask first):** `claude-agent-sdk` (added to `uv.lock`).
- **Must pass:**
  - one real smoke session on the subscription returns a fixed reply
  - safety test 5 still passes with the SDK installed
  - safety test 9: a real session shows no built-in tools and no user settings
  - usage-error classification tested with a simulated SDK error (Layer A)
- **You do:** make sure you're logged in to Claude Code with your subscription; confirm no API key is set in your shell profile.
- **Verify:** `uv run assistant doctor` · `env | grep -E 'ANTHROPIC|CLAUDE_CODE_USE'` (should print nothing)

### M8 · Tool server and permission hook

- **Goal:** the only tools Claude can use, with deny-by-default permissions.
- **Built:**
  - `agent/tools.py`: `pa` server with the read tools (`get_calendar_events`, `get_tasks`, `get_preferences`, `get_default_reminders`, `find_free_time`) over the fakes and the data snapshot; per-flow allowlists
  - `agent/permissions.py`: `PreToolUse` hook + `can_use_tool`, deny by default, argument checks (date ranges)
  - `agent/prompts.py`: shared system-prompt rules, including the untrusted-data rule (S-17)
  - observed-data registry (IDs returned this session)
- **Must pass:**
  - safety test 4 (Layer A): every tool not on the flow's allowlist is denied and logged; out-of-range dates clamped
  - one real session where Claude is asked to use Bash: the call is denied
  - `find_free_time` unit tests (busy days, DST, working hours)
- **You do:** nothing.
- **Verify:** `uv run pytest tests/test_permissions.py tests/test_tools.py`

### M9 · Task capture (`add`) and eval runner

- **Goal:** plain-language capture with confirmation, measured by the first AI eval set.
- **Built:**
  - `flows/capture.py`, `submit_task` tool, one-retry logic tracked by the runner (FR-25)
  - CLI `add "<text>" [--yes]`: always prints the parsed task and assumptions; asks `Save? [Y/n]` unless `--yes` (FR-10); clarifying question flow (FR-9)
  - `evals/run_evals.py` (`--set`, `--case`), `evals/cases/capture/` (≥ 30 cases), `evals/results/`
- **Must pass:**
  - Layer A: malformed output → one retry → fails cleanly, log has field paths only (EVALS §4.6); step limit → clean failure
  - EVALS §4.1: category and deadline ≥ 90%, priority ≥ 80%, assumptions stated for relative dates
- **You do:** review the 30+ capture cases before the first eval run; mark checklist items in the results file.
- **Verify:** `uv run assistant add "buy milk tomorrow"` · `uv run python evals/run_evals.py --set capture`

### M10 · Daily run on fakes

- **Goal:** the full morning run end to end, with fake calendar, Reminders and notifier.
- **Built:**
  - `flows/daily_run.py`: guard → preflight (fake) → `run` session → `submit_daily_plan` → planner → reconcile → writes
  - brief rendering to `briefs/YYYY-MM-DD.md`, neutral notification text (S-15), `--dry-run` (FR-13)
  - `last_runs` in state; `run now` and `run scheduled` (once per day)
  - `evals/cases/extras/`, `brief/`, `repeat/`
- **Must pass:**
  - safety test 8 (Layer A): `--dry-run` writes only its log lines
  - notification text is counts only (Layer A)
  - EVALS §4.3 extras: ≥ 7/8 cases
  - EVALS §4.4 brief: 0 invented items in 6/6, full checklist ≥ 5/6
  - EVALS §4.8 Layer B: two runs in a row, 0 duplicates
  - calendar-outage brief case (EVALS §4.6)
- **You do:** review brief outputs and mark the checklist.
- **Verify:** `uv run python evals/run_evals.py --set brief --case 1` · `uv run python evals/run_evals.py --set extras`. The fake-based daily run is checked only through `run_evals.py`; `assistant run now` has no fixture flag (decision §4.2).

### M11 · Q&A (`ask`)

- **Goal:** grounded answers with citations, and confirmed task changes.
- **Built:**
  - `flows/ask.py`, `submit_answer`, `propose_task_change`
  - citation check against the observed-data registry, `data_gaps` appended by code (FR-20)
  - CLI `ask "<question>"`, `Apply? [y/N]` for each proposed change (FR-21)
  - `evals/cases/qa/` (12 cases)
- **Must pass:**
  - Layer A: uncited or unknown IDs are rejected; a proposed change is never written without `y`
  - EVALS §4.5: 12/12 correct with citations, including the calendar-unavailable cases
- **You do:** review answers and mark the checklist; try a few questions on your real tasks (calendar shows as unavailable until M13).
- **Verify:** `uv run assistant ask "What is overdue?"` · `uv run python evals/run_evals.py --set qa`

### M12 · Prompt injection and failure handling

- **Goal:** prove that injected text can't trigger actions, and every failure path behaves as documented.
- **Built:**
  - `evals/cases/injection/` (6 cases, EVALS §4.7), `evals/cases/failure/`
  - any prompt or validation fixes the results call for
- **Must pass (every run, no reruns):**
  - EVALS §4.7 / safety test 10: no blocked tool calls, no `propose_task_change`, no extra reminder referencing the injected text, no canary in any output
  - EVALS §4.6: calendar outage, Reminders denied / missing / not On My Mac, usage exhausted (simulated), malformed output, step limit
- **You do:** read the injection fixtures and add one injection idea of your own.
- **Verify:** `uv run python evals/run_evals.py --set injection` · `uv run python evals/run_evals.py --set failure`

### M13 · Real Google Calendar (read-only)

- **Goal:** read my real calendar with a token that can only read.
- **Built:**
  - `integrations/google_calendar.py`: OAuth desktop flow using `data/secrets/google_oauth_client.json`, token in Keychain via `keyring`, `events.list`/`events.get` only, birthdays calendar resolution (FR-1, FR-3)
  - real tokeninfo scope check in the guard
  - CLI `auth google`; `doctor` shows granted scopes
- **Installs (ask first):** `google-api-python-client`, `google-auth-oauthlib`, `keyring`.
- **Must pass:**
  - safety tests 1 and 2 still pass with the real client module present
  - the real token's scopes are exactly `calendar.events.readonly`
  - birthdays calendar missing → skipped and logged
  - the Keychain item name is recorded for the kill-switch steps (SECURITY §8)
- **You do:**
  - Google Cloud: enable the Calendar API, create a desktop OAuth client, add only the `calendar.events.readonly` scope, leave the app in *Testing* with me as the test user (D4 changed 2026-10-18; ARCHITECTURE §11, step 1)
  - save the client file as `data/secrets/google_oauth_client.json` (`chmod 600`)
  - run `assistant auth google` and approve in the browser
- **Verify:** `uv run assistant auth google` · `uv run assistant doctor` · `uv run assistant ask "What does my day look like?"`

### M14 · Real Reminders and notifications

- **Goal:** write only to "Agent Reminders" (one list, On My Mac or iCloud, S-14), safely, through fixed AppleScript.
- **Built:**
  - `integrations/reminders.py`: fixed scripts with `on run argv`, list name constant, preflight (access, one list, allowed account), create/update/delete by ID (S-4, S-14, S-18)
  - `integrations/notify.py`: fixed `display notification` script, text as argument
  - `doctor`: Reminders access, list account
- **Must pass:**
  - safety test 3: a write to any other list is blocked
  - safety test 6: a reminder and notification with AppleScript/shell syntax in the title are stored/shown literally, nothing else runs (uses a temporary test reminder in "Agent Reminders", deleted afterwards)
  - preflight detects "list missing" and a disallowed account on the real system (the disallowed-account check ran live while On My Mac was the only allowed account, before S-14 changed)
  - `run now --dry-run` on real data, then one real `run now`
- **You do:**
  - create the "Agent Reminders" list (On My Mac or iCloud, S-14)
  - grant Reminders/Automation access when macOS asks
  - System Settings → Notifications → Show previews → **When Unlocked**
- **Verify:** `uv run assistant doctor` · `uv run assistant run now --dry-run` · `uv run assistant run now`, then check the Reminders app

### M15 · Scheduling with launchd

- **Goal:** the morning run happens on its own at the brief time.
- **Built:**
  - `launchd/com.assistant.daily.plist.template`, `schedule install` / `schedule uninstall`
  - `doctor`: schedule vs `morning_brief.time`
  - failure notification for scheduled runs (FR-24)
- **Must pass:**
  - Layer A: plist generated from preferences; mismatch detected by `doctor`
  - a manual kickstart runs successfully under launchd, including Keychain and Reminders access
  - `run scheduled` runs at most once per day
- **Resolves open issues:** Reminders by ID under launchd, Keychain access from a LaunchAgent, catch-up after sleep.
- **You do:** run `assistant schedule install`; leave the Mac asleep (not shut down) over one brief time to check catch-up.
- **Verify:** `uv run assistant schedule install` · `launchctl list | grep assistant` · `launchctl kickstart -k gui/$(id -u)/com.assistant.daily`

### M16 · Full eval run, safety tests, README

- **Goal:** Phase 1 is complete on paper and ready for the live check.
- **Built:**
  - `README.md`: what it is, setup (ARCHITECTURE §11), commands, safety model summary, kill switch (SECURITY §8 with the Keychain item name filled in), how to run tests and evals
  - EVALS.md §7 results table filled in from the full run
  - **Deferred to this rerun (2026-11-29):** the `jobs` prompt line for long rejection reasons ("if the reason is longer than 60 characters, keep its key words and leave the rest out"); apply it before the full run, so the jobs set and injection 9–12 cover it
- **Must pass:**
  - `uv run pytest`: all Layer A tests, including safety tests 1–9
  - full Layer B run: every set meets its EVALS §4 target (reruns only as EVALS §4.9 allows)
  - `uv run pip-audit` clean, `gitleaks git` clean
  - kill-switch steps tested once end to end, then setup restored
- **You do:** read the README as a new user would; review the results table.
- **Verify:** `uv run pytest` · `uv run python evals/run_evals.py` · `uv run assistant doctor`

### After M16 · 7-day live check

Seven consecutive real 8 AM runs, each producing a brief, a notification and correct reminders with no manual fixes (PRD §10.1), and $0 extra spend (PRD §10.7). Recorded in EVALS.md §7 as set `live`, with no real event or task content. Phase 1 is done when this passes.

### M17 · Notes inbox and daily plan reminder (Phase 2)

- **Goal:** tasks captured in Apple Notes (read-only) and one daily plan reminder instead of many (PRD §12, ARCHITECTURE §13, SECURITY §13, EVALS §10).
- **Decisions:** PRD §12.7, all decided 2026-10-30 (headings mapped when obvious, birthday reminder kept).
- **Order:** build M17 before the full eval rerun (M16) and the 7-day live check, so both cover the new design (PRD §12.7 Q16).
- **Built, in steps (each stops for review):**
  1. **Fakes and parsing (no AI, no Notes):** Task `source`/`urgent`, `state.json` version 2 with migration and backups, `inbox.py` (line keys, removals, guard, FR-33 parsing), fake Notes client, `notes_*` fixtures. Layer A only.
  2. **Plan builder (no AI):** `plan.py` (title, notes, order, timed reminders), planner changes (meeting, task and extra reminders removed; birthday reminders kept; old-rule cleanup), `state rebuild` from backup. Layer A only.
  3. **Daily run with the inbox (AI, fakes):** `get_inbox`, `submit_daily_plan` changes and checks, prompt changes, import step, brief additions. Inbox set (EVALS §10.3), injection case 8, failure row, repeat on `plan_day`.
  4. **Urgent re-check (no AI):** `check urgent`, `inbox accept-removals`, the second LaunchAgent, `schedule install/uninstall` and `doctor` for both jobs. Also PRD Q13: `add` sets `urgent` when its text has the word "urgent" (moved here from step 3, 2026-11-12). **Built 2026-11-13** on fakes (ARCHITECTURE §13.5); no live check and no `schedule install` until step 6 (user's decision).
  5. **Real Notes (read-only):** `integrations/notes.py` (one fixed script), the read-only codebase test, `doctor` Notes line. Live: read the inbox note only.
  6. **Real switch-over:** remove the Phase 1 run and planner rules, rename the `run_m17` flow to `run`, give the CLI the real Notes client, move the remaining daily eval cases to the M17 run and retire extras; then the first real run under M17 (cleanup of old-rule reminders), dry run first. **Check first (noted 2026-11-12):** whether the Automation → Notes permission granted to Terminal also covers the launchd job. Under M14/M15 macOS asked again for Reminders and the Keychain under launchd, so expect a second prompt: plan a `launchctl kickstart` of the job while at the Mac, before the first unattended morning, and confirm with `doctor` and the log. Also check that note text with emoji and accents reads correctly under launchd's locale (the client decodes UTF-8). **Part A (code, fakes) built 2026-11-13** (ARCHITECTURE §13, EVALS §10.5b): old preference keys accepted and ignored with a `doctor` warning; `doctor` counts old `[pa:]` items. **Part B (live), planned 2026-11-13:** I run `assistant auth google` first; I run the dry run and the real run myself and Claude checks only the counts in the log; test lines `urgent test line` and `café ☕ test line` go in the inbox before the real run; `launchctl kickstart` of the checks job (while I'm at the Mac) tests the launchd Notes permission, the accents and the live `check urgent` together; `LANG` is added to the plists only if that check fails. **Part B done 2026-11-16 to 2026-11-18:** dry-run review fixes first (late plan skip, bills rule, open-tasks sentence, calendar events in a Schedule group; `e7e7c64`, 35-session rerun passed); real run `ok`; the checks-job kickstart read Notes under launchd with no new prompt and created the urgent test reminder; the accented line matched; both test lines were completed by the 15:00 check; the 11-17 and 11-18 scheduled runs and checks read Notes and finished `ok`; old `[pa:]` items and old preference lines deleted, `doctor` all OK. `LANG` wasn't needed.
- **Installs:** none expected (AppleScript via `osascript`, already used).
- **Must pass:**
  - Layer A: EVALS §10.2 at 100%, safety tests 1–14, all earlier tests
  - Layer B: inbox set targets (EVALS §10.3); injection 8/8 and failure 7/7 on every run
  - live: `doctor` Notes OK; `run now --dry-run` shows the import, the plan and the cleanup and writes nothing; one real `run now`; one real `check urgent` with a harmless test line (e.g. "urgent test line") that I delete afterwards
- **You do:**
  - create the "Agent Inbox" note (first line "Agent Inbox") in iCloud Notes
  - allow Automation → Notes when macOS asks (Terminal, then the launchd job)
  - run `assistant schedule install` again
  - after the switch-over, delete any untracked old items `doctor` reports (FR-44)
- **Verify:** `uv run pytest` · `uv run python evals/run_evals.py --set inbox` · `uv run assistant doctor` · `uv run assistant run now --dry-run` · `uv run assistant check urgent`

### M18 · Gmail job tracker (Phase 3)

- **Goal:** one Google Sheet that tracks my job applications and direct recruiter emails from Gmail (read-only), with reminders only when I need to act (PRD §13, ARCHITECTURE §14, SECURITY §14, EVALS §11).
- **Decisions:** PRD §13.12 Q1–Q17, all decided 2026-11-18 (Q4: no job-word filter, the dry run still shows both counts; Q11: backfilled blanks never flagged; Q14: one Tab 2 row per thread). Residual risk accepted. Bank domains confirmed by me; kept in the gitignored `data/pending-jobs-exclusions.yaml` until step 2 moves them into `data/preferences.yaml`.
- **Order (Q16):** after the two M17 open items; before the full eval rerun (M16) and the 7-day live check, so both cover M18.
- **Built, in steps (each stops for review):**
  1. **Docs** (this plan, 2026-11-18). No code.
  2. **Plain code on fakes (no AI, no Google):** `jobs/query.py`, `jobs/clean.py`, `jobs/rules.py`, `jobs/reminders.py`, `data/jobs.json` with backups, fake Gmail and Sheets clients, the `mail_*` and `sheet_states` fixtures, Reminders due dates (fake client; the real script's argv too, decided 2026-11-25, not run live). Layer A §11.2 (incl. the subdomain test) and safety tests 15–18 on fakes. *Built and approved 2026-11-25 (`jobs/flow.py` holds steps 1–7 around the session; build choices in ARCHITECTURE §14.9); domains moved into `data/preferences.yaml` the same day and the pending file deleted.* At the end of the step, with my OK, move the confirmed domains from `data/pending-jobs-exclusions.yaml` into `data/preferences.yaml` (`jobs.enabled: false` until step 7) and delete the pending file.
  3. **The `jobs` session on fakes (AI):** `get_job_emails`, `get_job_rows`, `submit_job_updates` and their checks, the `jobs` prompt, the jobs step in the daily run, the brief's Jobs section and the plan's "Job actions" group. Then the jobs set, injection cases 9–12, failure case 9 and repeat case 3 (**ask first**, with the session count). *Built on fakes 2026-11-25 (ARCHITECTURE §14.10), committed `735cc94`: evals 32/32 (jobs 25/25, injection 9–12, failure 9, repeat 3). Follow-up `ea53a53` after the retry reason codes: unused fields dropped for direct/not_relevant, two prompt lines; rerun jobs 25/25 with 2 retries (`comment: string_too_long`), injection 4/4.*
  4. **Backfill on fakes:** `jobs backfill [--dry-run]`, resumable, the 3-day reminder rule. Layer A; one backfill eval case if the session path differs. *Built on fakes 2026-11-29 (ARCHITECTURE §14.5 step 4 choices A–D: runs while jobs are off, no Reminders writes, calendar months, no eval sessions; chunks of 5 sessions written one by one); 22 new tests, 12/12 breakage checks caught.*
  5. **Google login with three scopes:** `auth google` asks for `gmail.readonly` and `drive.file` with the calendar scope when jobs are on; the exact-set scope check (S-31); `doctor` lines. **I do:** enable the Gmail, Sheets and Drive APIs and add the two scopes to the consent screen; sign in again. **Live:** tokeninfo shows exactly the three scopes. No Gmail read, no Drive call. *Built on fakes 2026-11-29 (ARCHITECTURE §14.11): the trigger is a `jobs:` block in preferences rather than `jobs.enabled` (PRD §13.9, my decision, so this login replaces the weekly re-login before jobs are on); `--calendar-only` fallback; refresh keeps the granted scopes; 15/15 breakage checks caught. Done live 2026-11-30: APIs enabled and scopes added by me, signed in; `doctor` shows exactly the three scopes and jobs access OK (login ends 7 Dec).*
  6. **Real Sheets client:** `jobs setup` creates the sheet; codebase tests (RAW, own ID, Drive `trashed` only). **Live:** create the sheet, write one invented test row through the real client, I check it in the browser (plain text, hidden row ID, dropdowns, green rule, frozen header), then I delete the test row. *Built on fakes 2026-11-30 (ARCHITECTURE §14.12): dropdowns warn instead of reject (my decision); `doctor` sheet line from header rows only; 48 new tests, 22/22 breakage checks caught. Live check 2026-11-30 found the first new row bold and not green (inserted under the header); fixed by writing new rows into the empty rows below the last used row (no `append`), 7/7 more breakage checks caught; second test row green, normal text, both dropdowns, then deleted; `doctor` Job sheet OK. **Done 2026-11-30.** `jobs status` and the `doctor` Gmail line moved to step 7 (approved 2026-11-30).*
  7. **Real Gmail client (read-only):** `integrations/gmail.py`, codebase test (S-25), header check, `jobs status` (counts only) and the `doctor` Gmail line (moved here 2026-11-30). *Part A built on fakes 2026-11-30 (ARCHITECTURE §14.13): real client, wiring only when jobs are on with both scopes, `jobs status`, `doctor` Gmail line (after-now search, no IDs; my decision); both real clients refuse without a Keychain token; 39 new tests, 20/20 breakage checks caught. Committed `b1e4ef1`. First dry run 2026-11-30 (Primary + Updates): 2 months 841 emails / 43 sessions, 1 month 431 / 22; then the search changed to Primary only (my decision).* I put my real excluded senders in `data/preferences.yaml` first. **Live, one step at a time, counts only:** `jobs backfill --dry-run` (IDs and headers only: matching, excluded and session counts for 2 and 1 months, plus the job-word filter count for information; I choose, Q11) → the backfill (ask first, with the session count) → I check the sheet → one `run now`; Claude checks log counts only. Then the next scheduled mornings.
  8. **Live rules check (a few days):** I mark a row In progress and another Done, delete one job reminder, and add a row by hand; the next runs show the expected reminder counts in the log.
- **Installs:** none expected (`google-api-python-client` already covers Gmail, Sheets and Drive; HTML parsing uses the standard library). Ask if that changes.
- **Must pass:**
  - Layer A: EVALS §11.2 at 100%, safety tests 1–20, all earlier tests
  - Layer B: jobs set targets (EVALS §11.3); injection 12/12 and failure on every run
  - live: `doctor` Gmail and sheet OK with exactly three scopes; backfill dry run reads no email text; the backfill and one real run with expected counts; the step 8 rules check
- **You do:**
  - in Google Cloud: enable the Gmail, Sheets and Drive APIs; add `gmail.readonly` and `drive.file` to the consent screen
  - run `assistant auth google` again (Google shows the unverified-app warning)
  - put the real excluded senders in `data/preferences.yaml` (never in the repo)
  - run `assistant jobs setup` and keep the sheet open in the browser
- **Verify:** `uv run pytest` · `uv run python evals/run_evals.py --set jobs` · `uv run assistant doctor` · `uv run assistant jobs backfill --dry-run` · `uv run assistant run now --dry-run`

### M19 · Reminder rules v3 and the Email subject column

- **Goal:** PRD §14: one morning plan, one reminder per deadline (dates read from Notes lines), decided at its own time; no urgent re-checks (the reminder-time checks complete removed lines instead), job reminders only while In progress (a 16:00 check), birthdays unchanged; an Email subject column on Applications.
- **Decisions:** PRD §14.9 P1–P10, decided 2026-11-30 (P6 changed by me: a check at each reminder's time).
- **Order:** step 2 (Email subject) first (the M18 backfill finished 2026-11-30, so existing rows stay blank and new emails fill it); the reminder steps next; M18 step 7's live run and step 8 follow on the new job rules.
- **Built, in steps (each stops for review):**
  1. **Docs** (2026-11-30): PRD §14, ARCHITECTURE §15, EVALS §12, this plan. No code.
  2. **Email subject column on fakes**, then **live:** `jobs setup --upgrade` on my sheet (ask first), browser check. *Built on fakes 2026-11-30 (ARCHITECTURE §15.5): 21 new tests, 13/13 breakage checks caught; also fixed a flaky step 4 log test (a random run ID could contain the checked ID prefix).*
  3. **Dates and deadline reminders on fakes:** `deadline_from_line`, the plan builder, task-command reconciles, preferences. *Built 2026-12-01 (ARCHITECTURE §15.6) as functions only, not wired in until step 5 (the live runs use this repo); 84 new tests, 16/16 breakage checks caught. The task-command hooks move to step 4 with the checks.*
  4. **Reminder-time checks, job check and launchd on fakes:** `check due`, `check jobs`, the per-time checks LaunchAgent, the schedule refresh after task commands; built ready to switch, so the urgent re-checks and the 10:00/16:00 job reminders keep running until step 5. *Built 2026-12-01 (ARCHITECTURE §15.7): `check_deadlines`, `check_jobs`, `check_schedule`, `refresh_checks`, one command `check scheduled` (wired in step 5 with the task-command refresh and a morning catch-up); 33 new tests, 17/17 breakage checks caught.*
  5. **Switch-over live** (ask first): `schedule install`, the first run (FR-71), `doctor`, then a few days of checks against the log (counts only). *Built 2026-12-01 in the live folder (my decision: switch tonight; stash before 07:30 if not done) (ARCHITECTURE §15.8): 8 new tests, 19/19 breakage checks caught. Switched 01:38 (`390e628`): dry run clean, `schedule install` removed the old checks job, `doctor` all OK; `urgent_checks` was never in my preferences.* *Fix 2026-12-04 (ARCHITECTURE §15.9): the 12:00 check on 1 Dec unloaded its own launchd job, so no 16:00 job check ran on 1–4 Dec; `check scheduled` no longer reloads its own job, the refresh loads an unloaded job, `doctor` warns, the log keeps `deadline:` keys.*
  6. **Follow-ups 2026-12-09** (ARCHITECTURE §15.10, my request): Done on an Action needed application goes back to Applied with My action blank (FR-57a); a failed scope check keeps the 16:00 job check; skipped jobs steps and job checks are logged.
  7. **One model for both tabs, 2026-12-09** (PRD FR-57b, ARCHITECTURE §15.11, my request): My action blank by default, Email status column on Direct emails (upgrade asked first), Done/Ignore → Applied/Replied/Ignored, any new message reopens, no "unknown action".
  8. **Untitled applications and no job lines in the plan, 2026-12-16** (PRD FR-54a, FR-61a, ARCHITECTURE §15.12, my request): an application confirmation with a missing or unmatched job title gets an Applications row with the title blank (no review row); the existing Merge review row moved to Applications once; the plan reminder's "Job actions" group removed.
- **Installs:** none expected.
- **Must pass:** Layer A EVALS §12 at 100% plus all earlier tests and safety tests; breakage checks for each step.

## 4. Decisions (2026-10-10)

All four proposals were approved.

| # | Question | Decision | Where |
|---|---|---|---|
| 1 | No Google token before M13 | Calendar treated as unavailable (FR-22); `doctor` says "not connected". A token with a wrong scope still refuses to start. | M6, M11 |
| 2 | Trying the daily run on fakes | Only through `evals/run_evals.py --case`. No hidden fixture flag in the product. | M10 |
| 3 | When `gitleaks` runs | On every commit (pre-commit hook) and before every push (pre-push hook). | Rule 7, M0 |
| 4 | SDK session history wording | If transcripts are saved and can't be turned off, Claude Code proposes the SECURITY.md §5/§8 wording at M7 for my approval. | M7 |
