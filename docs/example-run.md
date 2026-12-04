# Example: two agent runs, step by step

Two real runs from the eval suite, on **fake fixtures only**, model `claude-sonnet-5-5`:

1. **The morning run** with a messy Notes inbox: fixture `notes_example`, fake calendar and tasks for Wed 2026-10-28, 08:00. Prompt `8d246607`, run on 2026-11-16. Source: `evals/results/2026-11-16-1022-inbox.json`, case 1.
2. **The job email session**, a mixed day of 20 fake emails. Prompt `b15c86f2`, run on 2026-11-25. Source: `evals/results/2026-11-25-2333-jobs.json`, case 22.

Nothing here is real data.

## Run 1: the morning run

### Code prepares a snapshot

Before Claude is involved, plain code loads the preferences, the tasks, the calendar for today…+7 days and the lines of the "Agent Inbox" note, once. It computes the facts: today's schedule, due today, overdue, and free time inside working hours. Each note line is marked new or already imported. Claude sees this snapshot through tools and can't change it.

### Claude calls tools (allowlisted)

The `PreToolUse` hook allowed each call because each is on the `run` allowlist ([SECURITY.md §1.1](../SECURITY.md)):

```
get_preferences → get_tasks → get_calendar_events → get_inbox → find_free_time → submit_daily_plan
```

7 turns, 0 retries, no denied calls. Events, tasks and note lines are all marked as untrusted data.

### Claude submits one proposal

`submit_daily_plan` carries only what code can't compute: a summary, a suggested focus, and a result for each new note line.

**Summary (AI-written):**
> Today is moderately busy: team sync 09:00, design review 10:00, lunch with Sam Rivera 12:00 and a dentist appointment at 15:30, with free windows at 11:00–12:00, 13:00–15:30 and 16:15–18:00. The expense report (high priority, due 17:00) matters most, and the overdue items are renewing library books and repotting the monstera. Your 13 new Notes lines also become open tasks today, including a job block and an urgent email to Sam.

**Note lines (13 new):** for each line, Claude returns its kind and, for tasks, a title and category. Code reads urgency and "by 7 pm" from the line itself, not from Claude.

| Line in the note | Claude's result | Code adds |
|---|---|---|
| `update resume summary` | task · job · "Update resume summary" | |
| `LinkedIn post by 7 pm` | task · job · "LinkedIn post by 7 pm" | deadline 19:00 today |
| `urgent email to Sam about the invoice` | task · other · "Urgent email to Sam about the invoice" | urgent, priority high |
| `groceries` | heading | |
| `oat milk` (under groceries) | task · shopping · "Oat milk" | |
| `to watch:` | heading | |
| `the lighthouse documentary` (under to watch:) | task · **To watch** · "Watch the lighthouse documentary" | |
| `reading` | heading | |
| `finish chapter 4 of the stats book` | task · Reading · "Finish chapter 4 of the stats book" | |

(4 more lines in the same style.) The heading "to watch:" isn't a preferences category, so it became its own group. "Watch" was added to the title from the line's own heading, which is the only kind of word Claude may add.

### Code validates

- **Schema:** pydantic validates the proposal inside the tool handler. Invalid output gets one retry with the field errors; none was needed here.
- **Each note line:** the line ID must be a new line from this session, used at most once. The category must be a preferences category or the line's own heading. The title must keep the line's words: no new words except typo fixes and words from its own heading, and no digits or times that aren't in the line. A line that fails is imported by code exactly as written.
- **Eval checks on this run:** kind 13/13, category 10/10, wording kept 100%. The summary names only events and tasks that exist.

### Code writes

The eval scores Claude's part. This step describes what code does with it under the current reminder rules (switched on 2026-12-01). Code, not Claude, then:
- saves the 10 new tasks to `tasks.json` (no confirmation step: the note is my own capture, and the brief lists what was imported);
- writes **one "Today's Plan" reminder**: urgent and timed items in the title (`Today's Plan - Wed 28 Oct - LinkedIn post by 7 pm - Urgent: email to Sam about the invoice`), and every open task grouped by category in its notes;
- schedules **reminder-time checks**. "LinkedIn post by 7 pm" gets a check at 17:00. At 17:00 a no-AI check reads the note again. If the line is still there, it sends one reminder; if I've deleted the line, the task is done and nothing is sent;
- renders the brief (code fills the schedule, due, overdue and free-time sections; Claude's text fills only the summary and focus), saves it, and shows a notification with counts only. It logs IDs and counts, never note text.

## Run 2: the job email session

A separate session with its own allowlist: `get_job_emails`, `get_job_rows`, `submit_job_updates`. Before it starts, code has already:
- searched Gmail (Primary only, excluded senders removed in the search);
- checked the headers;
- reduced each email to plain text, with every link replaced by `[link]` and quoted replies removed.

Attachments and images are never fetched.

**What Claude returned for the 20 emails** (one result per email; sender, subject and date come from headers via code, never from Claude):

| Kind | Count | Example (fake) |
|---|---|---|
| application | 6 | "Thank you for applying to Acme Corp" → Acme Corp · Data Analyst |
| rejection | 2 | "Update on your Acme Corp application" → reason: "candidates whose experience more closely matches our needs" |
| closed | 1 | "Update: UX Designer" → role closed |
| action request | 3 | "Next step: online assessment" → "complete online assessment", deadline 17:00 |
| direct | 3 | "Data role at a fintech" → "asking for resume", not suspicious, asks something new |
| not relevant | 5 | job alerts ("10 new jobs for Data Analyst") and a platform message notification |

**Code validated every result.** The email ID must be from this batch, used once; the kind must be in the list; the company, job title and job ID words must appear in the email; the comment must be short and on one line; a deadline must be a real date within 90 days. The first submission had one rejection reason that was too long. Code rejected the whole submission with the field error, and Claude's one retry passed (5 turns, no denied calls). Score: kind 20/20, company and title right on every row, 0 job alerts counted as applications.

**Then code wrote the sheet:**
- a new Applications row for each application;
- Rejected and Closed set on the matching rows (both are final);
- Action needed rows set with My action **To do** and highlighted green;
- one Direct emails row per thread.

Every cell was written as plain text (`RAW`), so a value like `=1+1` stays text.

No job reminder is written at this point. The 16:00 job check sends one only for rows I've moved to **In progress**.

## What the agent could not do at any point

- write to the calendar;
- send, change or delete an email;
- open any Drive file except its own sheet;
- edit a note;
- touch another Reminders list;
- run a shell command, read files, or browse the web.
