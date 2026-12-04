# Demo: a permission-constrained agent in 2 minutes

A short talk-through of this project as an agentic AI case study. Everything shown uses **fake fixtures only** (`evals/fixtures/`), never real calendar, note, email or task data. One step uses a single Claude session on the subscription; you can replace it by showing the saved result.

**Before you start:** run `uv sync`, and open these in tabs: [README.md](../README.md) at the architecture diagram, [SECURITY.md §1.1](../SECURITY.md), and [docs/example-run.md](example-run.md).

---

### 0:00–0:20 · The problem

> "How do you make an agent useful on personal data without giving it unrestricted control? Mine runs my mornings: it reads my calendar, a note I jot tasks into, and my job application emails. It writes one plan reminder, tracks applications in a Google Sheet, and reminds me only when something is really due. Two hard rules: Google access is read-only apart from the one sheet it created, and there's no AI cost beyond my existing subscription."

### 0:20–0:40 · Architecture

Show the README diagram.

> "One principle: code handles facts, AI handles judgment. Code computes the schedule, deadlines, free time, reminder times and every sheet change. Claude, through the Agent SDK, gets allowlisted read tools and one `submit` tool per flow. A `PreToolUse` hook denies everything else, and built-in tools like Bash, files and web are switched off. Reminders aren't written days ahead: a small no-AI check runs at each reminder's time and sends it only if the task is still open."

### 0:40–1:10 · One agentic workflow

Run one job-email case: a mixed day of 20 fake emails (1 Claude session, about 30 seconds):

```
uv run python -m evals.run_evals --set jobs --case 22
```

Or, with no session, walk through [docs/example-run.md](example-run.md).

> "Code has already searched the inbox, removed excluded senders, stripped links and dropped attachments. Claude reads the batch and returns a kind for each email: application, rejection, action request, recruiter email, or noise like job alerts. Code checks every result: the company and title must appear in the email, the comment must be short, and a deadline must be a real date. One too-long reason was rejected, and the retry passed. Only then does code write the sheet, as plain text, so a formula in an email can't run."

### 1:10–1:35 · Safety boundaries

Show SECURITY §1.1, then run:

```
uv run pytest -q tests/test_startup_guard.py tests/test_permissions.py tests/test_reminders.py tests/test_jobs_safety.py tests/test_notes.py
```

> "These are safety tests running with no AI:
> - a token with any extra Google scope is refused at startup;
> - no calendar write, Gmail send or modify, or Notes write exists in the code;
> - tool calls outside the allowlist are denied;
> - an API key in the environment stops the process;
> - formula-looking cell values are stored as text.
>
> On my real Mac, a reminder titled with `do shell script "touch /tmp/pwned"` was stored literally and nothing ran."

### 1:35–1:50 · Eval numbers

```
uv run python -m evals.run_evals --summary
```

> "Evals are versioned by prompt. Job emails 25/25 and the Notes inbox 17/17 on the current prompts. All 12 prompt-injection cases passed on their last runs, across events, tasks, notes and emails. A full rerun on the current prompts is the next milestone, and the table says so instead of hiding it."

### 1:50–2:00 · Closing

> "The interesting part isn't the brief; it's the boundary. Narrow tools, structured proposals, code-owned writes, decisions made at the last moment, and evals that make every prompt change visible. That's the pattern I'd use for any agent touching real data."
